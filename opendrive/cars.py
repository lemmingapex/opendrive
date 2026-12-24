"""Cars: shared state + driving API, with a real Bluetooth implementation.

`Car` knows the Overdrive message flow (what to send on connect, how to
interpret notifications, lane bookkeeping, speed coalescing). Subclasses
only implement the transport: `_open`, `_close` and `send`.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import time
from typing import Callable

from . import protocol
from .protocol import Effect

log = logging.getLogger(__name__)

# Lateral offsets (mm from road center) of the four lanes, 45 mm apart: fine
# lanes 0, 5, 10 and 15 of the 16 the track encodes. (Anki's own tools use
# +-68 and +-23.) Closer together than this, cars side by side touch.
LANE_OFFSETS = (-67.5, -22.5, 22.5, 67.5)

SPEED_COMMAND_INTERVAL = 0.04  # max ~25 speed commands/sec per car
LANE_RESYNC_SECONDS = 1.5  # after this, trust the car's reported offset again
KEEPALIVE_SECONDS = 20  # battery poll doubles as a link check
CALIBRATION_TOLERANCE_MM = 7.0  # re-tell the car its offset if it's off by about a fine lane
CALIBRATION_INTERVAL = 2.0
LANE_TOLERANCE_MM = 6.0  # one fine lane (9 mm) off the lane's center is out of lane
LANE_HOLD_READS = 2  # consecutive out-of-lane reports before steering back
LANE_HOLD_SPEED = 200  # mm/s sideways: gentle, so corrections don't upset the car
LANE_HOLD_ACCEL = 1500
# Measured on four real cars: at 265 mm/s lane changes are ignored, at 300-350
# they're slow and imprecise, from 420 they take about a second. So a slower
# car is briefly sped up to change lanes.
LANE_CHANGE_MIN_SPEED = 450
LANE_CHANGE_BOOST_SECONDS = 1.2
# Cars say "not on track" while parked, until they've driven for about half a
# second, and for about a second after a U-turn. Only believe it if it lasts.
OFF_TRACK_GRACE = 2.5

EventCallback = Callable[["Car", dict], None]


def nearest_lane(offset: float) -> int:
    return min(range(len(LANE_OFFSETS)), key=lambda i: abs(LANE_OFFSETS[i] - offset))


def assign_lanes(cars: list["Car"], blocked: set[int] = frozenset()) -> dict[str, int]:
    """A lane for each car, keeping their left-to-right order across the track.

    Lane changes then never cross another car's path. With fewer cars than
    lanes, pick the lanes that need the least moving. `blocked` lanes (a dead
    car is standing there) are only used if there's no other way.
    """
    order = sorted(cars, key=lambda c: c.offset or 0.0)
    n = len(LANE_OFFSETS)
    if len(order) > n:
        return {c.id: i * n // len(order) for i, c in enumerate(order)}
    free = [lane for lane in range(n) if lane not in blocked]
    if len(free) < len(order):
        free = list(range(n))
    best = min(itertools.combinations(free, len(order)),
               key=lambda lanes: sum(abs(LANE_OFFSETS[lane] - (c.offset or 0.0)) for lane, c in zip(lanes, order)))
    return {c.id: lane for c, lane in zip(order, best)}


# Each car's color on its engine light and on every screen, close to its paint
# so you can tell which car is yours. Black and dark cars go by their trim or a
# lighter shade: black can't be a light, or be seen on a dark screen. The first
# six are matched to photos of real cars, the rest to product pictures.
MODEL_COLORS = {
    8: "#0a6cff",  # Groundshock: blue
    9: "#ff2a2a",  # Skull: black with red
    10: "#ffcc00",  # Thermo: red with gold (red would look like Skull)
    11: "#3ddc3d",  # Nuke: green
    12: "#d5dee6",  # Guardian: silver
    14: "#ff8a1f",  # Big Bang: orange
    # Supertrucks
    15: "#9bf03a",  # Free Wheel: lime green and silver
    16: "#f5222d",  # X52: black and red
    17: "#8fd3ff",  # X52 Ice: white and blue
    # Fast & Furious Edition, and the white Nuke
    18: "#7393c7",  # MXT: blue-gray camouflage
    19: "#94a3b3",  # Ice Charger: gunmetal gray
    20: "#ffffff",  # Nuke Phantom: white
    # The older Anki Drive cars
    1: "#ffb000",  # Kourai: yellow
    2: "#b4bfcc",  # Boson: silver
    3: "#e8174b",  # Rho: dark red
    4: "#4b5cff",  # Katal: navy blue with gold
    5: "#ff6a13",  # Hadion: orange
    6: "#a24bf0",  # Spektrix: shimmering purple
    7: "#ff7a2e",  # Corax: dark gray with orange
}
OTHER_COLORS = ["#bf5af2", "#ff5fb0", "#3fe0e0", "#a88b6a"]  # unknown models, and cars whose color is taken
LOOKS_ALIKE = 20.0  # colors closer than this (CIE76 color difference) are easy to mix up


def _lab(color: str) -> tuple[float, float, float]:
    """'#rrggbb' in CIE Lab, where distance is about how different two colors look."""
    r, g, b = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
               for v in (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    x, y, z = (v ** (1 / 3) if v > 0.008856 else 7.787 * v + 16 / 116
               for v in ((0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.9505,
                         0.2126 * r + 0.7152 * g + 0.0722 * b,
                         (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.089))
    return 116 * y - 16, 500 * (x - y), 200 * (y - z)


def looks_alike(a: str, b: str) -> bool:
    return math.dist(_lab(a), _lab(b)) < LOOKS_ALIKE


def pick_color(model_id: int | None, used: set[str]) -> str:
    """The car's own color, or another one if a car that's here already looks much the same."""
    own = MODEL_COLORS.get(model_id)
    choices = [*([own] if own else []), *OTHER_COLORS, *MODEL_COLORS.values()]
    clear = (c for c in choices if not any(looks_alike(c, u) for u in used))
    unused = (c for c in choices if c not in used)  # a lot of cars: at least not exactly the same
    return next(clear, None) or next(unused, choices[len(used) % len(choices)])


class Car:
    kind = "base"

    def __init__(self, car_id: str, model_id: int | None, color: str, on_event: EventCallback):
        self.id = car_id
        self.model_id = model_id
        self.name = protocol.model_name(model_id)
        self.color = color
        self.on_event = on_event
        self.status = "discovered"  # discovered | connecting | connected | disconnected
        self.want_connected = False  # hub reconnects cars that drop while this is set
        self.lane_h_speed = 600
        self.lane_h_accel = 6000

        # Live telemetry, updated from notifications.
        self.battery_mv: int | None = None
        self.version: int | None = None
        self.piece: int | None = None
        self.location: int | None = None
        self.offset: float | None = None
        self.speed = 0
        self.flags = 0
        self.delocalized = False
        self.low_battery = False  # the car's own flag: more reliable than voltage
        self.on_charger = False
        self.on_track = True  # until the car says otherwise (status message 0x3F)
        self._off_since: float | None = None  # when it last lost the track, until it reads a code again

        self.lane: int | None = None  # the lane it's meant to be in; it steers back if it drifts
        self.true_offset: float | None = None  # last offset read from the track itself
        self._out_of_lane_reads = 0
        self.target_speed = 0
        self.driving_since: float | None = None  # when it last set off (None = stopped)
        self.moved_at = 0.0  # last sign that it's rolling: a track code or a joint
        self._speed_guess = 0.0  # see speed_now()
        self._speed_guess_at = 0.0
        self.trips = 0  # times it set off, turned round or reconnected: same number = it hasn't moved
        self._lane_boost_until = 0.0  # sped up for a lane change until then
        self._lane_cmd = 0  # counts lane commands, so a delayed one can tell it's outdated
        self._lane_pending = False  # a lane was picked while standing still
        self.calibrated = False
        self._last_calibration_at = 0.0
        self._accel = 1500
        self._speed_wake = asyncio.Event()
        self._last_lane_cmd_at = 0.0
        self._tasks: list[asyncio.Task] = []

    # -- transport hooks ---------------------------------------------------

    async def _open(self) -> None:
        raise NotImplementedError

    async def _close(self) -> None:
        raise NotImplementedError

    async def send(self, data: bytes) -> None:
        raise NotImplementedError

    # -- lifecycle ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self.status == "connected"

    async def connect(self) -> None:
        if self.status in ("connecting", "connected"):
            return
        self.want_connected = True
        self._set_status("connecting")
        try:
            await self._open()
            await self.send(protocol.sdk_mode(True))
            await self.send(protocol.set_speed(0, 2500))  # it may still be rolling from before it dropped out
            await self.send(protocol.set_offset_from_road_center(0.0))
            await self.send(protocol.version_request())
            await self.send(protocol.battery_request())
            await self.send(protocol.engine_color(self.color))
        except Exception:
            self._set_status("disconnected")
            await self._safe_close()
            raise
        self.target_speed = 0
        self.driving_since = None
        self.trips += 1
        self._forget_lane()
        self.calibrated = False
        self._tasks = [
            asyncio.create_task(self._speed_pump(), name=f"speed-{self.id}"),
            asyncio.create_task(self._keepalive(), name=f"keepalive-{self.id}"),
        ]
        self._set_status("connected")

    async def disconnect(self) -> None:
        self.want_connected = False
        self._cancel_tasks()
        if self.connected:
            try:
                await self.send(protocol.set_speed(0, 3000))
                await self.send(protocol.disconnect())
            except Exception:
                pass
        await self._safe_close()
        self._set_status("disconnected")

    def link_lost(self) -> None:
        """Subclasses call this when the transport drops unexpectedly."""
        self._cancel_tasks()
        self.target_speed = 0
        self.driving_since = None
        if self.status != "disconnected":
            log.warning("%s: connection lost", self.name)
            self._set_status("disconnected")

    async def _safe_close(self) -> None:
        try:
            await self._close()
        except Exception as e:  # already gone, adapter reset, etc.
            log.debug("%s: close failed: %s", self.name, e)

    def _cancel_tasks(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks = []

    def _set_status(self, status: str) -> None:
        self.status = status
        self.on_event(self, {"type": "status", "status": status})

    # -- driving -------------------------------------------------------------

    def set_speed(self, speed_mm_s: int, accel_mm_s2: int | None = None) -> None:
        """Non-blocking: the latest value wins and is sent by the speed pump."""
        was, self.target_speed = self.target_speed, int(speed_mm_s)
        if not self.target_speed:
            self.driving_since = None
        elif not was:
            self.driving_since = time.monotonic()
            self.trips += 1
        if accel_mm_s2:
            self._accel = int(accel_mm_s2)
        self._speed_wake.set()

    async def _speed_pump(self) -> None:
        sent = None
        while True:
            await self._speed_wake.wait()
            self._speed_wake.clear()
            want = (self._speed_now(), self._accel)
            if want != sent:
                try:
                    await self.send(protocol.set_speed(*want))
                    sent = want
                    if want[0] and self._lane_pending:
                        await self.go_to_lane(self.lane)  # picked while it stood still
                except Exception as e:
                    log.warning("%s: speed command failed: %s", self.name, e)
            await asyncio.sleep(SPEED_COMMAND_INTERVAL)

    def speed_now(self, now: float) -> float:
        """About how fast it's going now. Cars only say so when they read a
        track code, and in fast curves they often read none for a second. So
        start from what it last said, and follow the speed it was told since.
        """
        if not self.target_speed:
            return 0.0
        step = self._accel * max(0.0, now - self._speed_guess_at)
        self._speed_guess += max(-step, min(step, self._speed_now() - self._speed_guess))
        self._speed_guess_at = max(now, self._speed_guess_at)
        return self._speed_guess

    def _speed_now(self) -> int:
        if self.target_speed and time.monotonic() < self._lane_boost_until:
            return max(self.target_speed, LANE_CHANGE_MIN_SPEED)
        return self.target_speed

    def _end_lane_boost(self) -> None:
        if self._lane_boost_until:
            self._lane_boost_until = 0.0
            self._speed_wake.set()

    @property
    def _rolling(self) -> bool:
        """Moving long enough for its reported speed to mean something."""
        return self.driving_since is not None and time.monotonic() - self.driving_since > 0.5

    @property
    def off_track(self) -> bool:
        """It's really off the track, not just parked or turning round (see OFF_TRACK_GRACE)."""
        if self._off_since is None:
            return False
        if self.driving_since is None:
            return self.delocalized
        return time.monotonic() - max(self._off_since, self.driving_since) > OFF_TRACK_GRACE

    async def change_lane(self, direction: int) -> int:
        """Move one lane left (-1) or right (+1). Returns the target lane index."""
        current = self.lane if self.lane is not None else nearest_lane(self.offset or 0.0)
        return await self.go_to_lane(current + direction)

    async def go_to_lane(self, lane: int) -> int:
        """Drive to one of the four painted lanes (0 = left ... 3 = right)."""
        target = max(0, min(len(LANE_OFFSETS) - 1, lane))
        self.lane = target
        self._out_of_lane_reads = 0
        now = time.monotonic()
        self._last_lane_cmd_at = now
        self._lane_cmd += 1
        if not self.target_speed:
            self._lane_pending = True  # standing still: it can only turn once it's rolling
        elif self.target_speed < LANE_CHANGE_MIN_SPEED or not self._rolling:
            self._lane_pending = False
            asyncio.create_task(self._boosted_lane_change(target, self._lane_cmd))
        else:
            await self.send(protocol.change_lane(LANE_OFFSETS[target], self.lane_h_speed, self.lane_h_accel))
        return target

    async def _boosted_lane_change(self, lane: int, cmd: int) -> None:
        """Speed up, change lanes, then go back to the speed the driver asked for."""
        speed_now = self.speed if self._rolling else 0
        self._lane_boost_until = time.monotonic() + LANE_CHANGE_BOOST_SECONDS
        self._speed_wake.set()
        self._last_lane_cmd_at = time.monotonic()
        await asyncio.sleep(max(0.0, LANE_CHANGE_MIN_SPEED - speed_now) / max(500, self._accel) + 0.05)
        if cmd == self._lane_cmd and self.target_speed:
            await self._send_quietly(protocol.change_lane(LANE_OFFSETS[lane], self.lane_h_speed, self.lane_h_accel))
        await asyncio.sleep(max(0.0, self._lane_boost_until - time.monotonic()))
        if cmd == self._lane_cmd:
            self._end_lane_boost()

    @property
    def reading_backwards(self) -> bool:
        """The car reads its current piece backwards (flag 0x40).

        That's a piece laid the other way round, or the car driving
        backwards: not the same thing. CarTracker tells them apart.
        """
        return bool(self.flags & protocol.PARSEFLAG_REVERSE_PARSING)

    async def u_turn(self) -> None:
        """Turn round. Not reliable: real cars sometimes spin a full circle and
        carry on the way they were going, so check the next track codes."""
        self.trips += 1
        self._forget_lane()  # left and right just swapped
        self._last_lane_cmd_at = time.monotonic()  # let the turn finish before reading lanes again
        self.flags ^= protocol.PARSEFLAG_REVERSE_PARSING  # until the next code says which way it really faces
        await self.send(protocol.u_turn())
        self.on_event(self, {"type": "uturn"})

    async def stop_at_next_joint(self) -> None:
        """Brake at the next joint between pieces, timed by the car's own firmware."""
        await self.send(protocol.stop_on_transition())

    @property
    def in_lane(self) -> bool:
        """The track's last code says the car is in the lane it's meant to be in."""
        return (self.lane is not None and self.true_offset is not None
                and abs(self.true_offset - LANE_OFFSETS[self.lane]) <= LANE_TOLERANCE_MM)

    def _forget_lane(self) -> None:
        self.lane = None
        self.true_offset = None
        self._out_of_lane_reads = 0
        self._lane_pending = False
        self._lane_cmd += 1

    async def set_color(self, color: str, effect: Effect = Effect.STEADY, cycles_per_10_sec: int = 0) -> None:
        await self.send(protocol.engine_color(color, effect, cycles_per_10_sec))

    async def identify(self, seconds: float = 2.0) -> None:
        """Pulse the engine lights so a player can spot which car they picked."""
        try:
            await self.set_color(self.color, Effect.THROB, 40)
            await asyncio.sleep(seconds)
            if self.connected:
                await self.set_color(self.color)
        except Exception as e:
            log.debug("%s: identify failed: %s", self.name, e)

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_SECONDS)
            try:
                await self.send(protocol.battery_request())
            except Exception as e:
                log.warning("%s: keepalive failed: %s", self.name, e)

    # -- incoming ------------------------------------------------------------

    def handle_message(self, data: bytes) -> None:
        msg = protocol.decode(data)
        kind = msg["type"]
        if kind in ("position", "transition"):
            self.moved_at = time.monotonic()
        if kind == "position":
            self.piece = msg["piece"]
            self.location = msg["location"]
            self.offset = msg["offset"]
            self.speed = msg["speed"]
            self._speed_guess, self._speed_guess_at = float(self.speed), time.monotonic()
            self.flags = msg["flags"]
            self.delocalized = False
            self.on_track = True  # it just read a track code
            self._off_since = None
            fine = protocol.fine_lane_from_location(msg["piece"], msg["location"], self.reading_backwards)
            if fine is not None:
                self.true_offset = protocol.fine_lane_offset(fine)
                if time.monotonic() - self._last_lane_cmd_at > LANE_RESYNC_SECONDS and self.connected:
                    self._hold_lane()
        elif kind in ("transition", "offset", "lane_result"):
            self.offset = msg["offset"]
            self.delocalized = False
        elif kind == "vehicle_status":
            self.low_battery = msg["low_battery"]
            self.on_charger = msg["on_charger"]
            self.on_track = msg["on_track"]
            if self.on_track and not self.delocalized:
                self._off_since = None
            elif self._off_since is None:
                self._off_since = time.monotonic()
            if not self.on_track:  # picked up: it may be put down anywhere
                self._forget_lane()
                self.calibrated = False
        elif kind == "delocalized":
            self.delocalized = True
            if self._off_since is None:
                self._off_since = time.monotonic()
            self.speed = 0
            self._forget_lane()
        elif kind == "battery":
            self.battery_mv = msg["mv"]
        elif kind == "version":
            self.version = msg["version"]
        elif kind == "unknown":
            log.debug("%s: unknown message %s", self.name, msg)
        self.on_event(self, msg)

    def _hold_lane(self) -> None:
        """Keep the car's idea of its offset true, and the car in its lane.

        The car only knows its offset relative to what we last told it, but
        the track's codes give the true one, to the nearest 9 mm. Correcting
        the car's belief doesn't move it, so if it's out of its lane it's
        also steered back. A car without a lane yet takes the nearest one.
        """
        true, now = self.true_offset, time.monotonic()
        if self.lane is None:
            self.lane = nearest_lane(true)
        self._out_of_lane_reads = 0 if self.in_lane else self._out_of_lane_reads + 1
        commands = []
        if not self.calibrated or (abs(true - (self.offset or 0.0)) > CALIBRATION_TOLERANCE_MM
                                   and now - self._last_calibration_at >= CALIBRATION_INTERVAL):
            log.info("%s: calibrating offset %.1f -> %.1f mm", self.name, self.offset or 0.0, true)
            commands.append(protocol.set_offset_from_road_center(true))
        if self._out_of_lane_reads >= LANE_HOLD_READS:
            log.info("%s: at %.1f mm, steering back to lane %d", self.name, true, self.lane + 1)
            commands = [protocol.set_offset_from_road_center(true)]
            self._out_of_lane_reads = 0
            self._last_lane_cmd_at = now
            if 0 < self.target_speed < LANE_CHANGE_MIN_SPEED or not self._rolling:  # too slow to steer: speed up first
                self._lane_cmd += 1
                asyncio.create_task(self._boosted_lane_change(self.lane, self._lane_cmd))
            else:
                commands.append(protocol.change_lane(LANE_OFFSETS[self.lane], LANE_HOLD_SPEED, LANE_HOLD_ACCEL))
        if commands:
            self.calibrated = True
            self._last_calibration_at = now
            self.offset = true
            asyncio.create_task(self._send_quietly(*commands))

    async def _send_quietly(self, *commands: bytes) -> None:
        try:
            for data in commands:
                await self.send(data)
        except Exception as e:
            log.debug("%s: send failed: %s", self.name, e)

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "model": self.model_id,
            "kind": self.kind,
            "color": self.color,
            "status": self.status,
            "battery": protocol.battery_percent(self.battery_mv),
            "batteryMv": self.battery_mv,
            "lowBattery": self.low_battery,
            "onCharger": self.on_charger,
            "onTrack": self.on_track,
            "offTrack": self.off_track,
            "version": self.version,
            # Stopped cars stop reporting, so a stale speed would linger.
            "speed": self.speed if self.target_speed else 0,
            "targetSpeed": self.target_speed,
            "lane": self.lane,
            "offset": self.offset,
            "piece": self.piece,
            "location": self.location,
            "flags": self.flags,
            "calibrated": self.calibrated,
            "readingBackwards": self.reading_backwards,
            "delocalized": self.delocalized,
        }


class BleCar(Car):
    """A real car over Bluetooth LE (CoreBluetooth on macOS, BlueZ on Linux)."""

    kind = "ble"

    def __init__(self, device, model_id: int | None, color: str, on_event: EventCallback):
        super().__init__(device.address, model_id, color, on_event)
        self.device = device
        self.client = None
        self._write_char = None
        self._write_response = False
        self._write_lock = asyncio.Lock()

    async def _open(self) -> None:
        from bleak import BleakClient

        self.client = BleakClient(self.device, disconnected_callback=self._on_ble_disconnect, timeout=15)
        await self.client.connect()
        self._write_char = self.client.services.get_characteristic(protocol.WRITE_CHAR_UUID)
        if self._write_char is None:
            raise RuntimeError("device has no Anki write characteristic")
        # Prefer write-without-response: lower latency for rapid speed updates.
        self._write_response = "write-without-response" not in self._write_char.properties
        await self.client.start_notify(protocol.READ_CHAR_UUID, self._on_notify)

    async def _close(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            await client.disconnect()

    async def send(self, data: bytes) -> None:
        client = self.client
        if client is None or not client.is_connected:
            raise ConnectionError(f"{self.name} is not connected")
        async with self._write_lock:
            await client.write_gatt_char(self._write_char, data, response=self._write_response)

    def _on_notify(self, _char, data: bytearray) -> None:
        self.handle_message(bytes(data))

    def _on_ble_disconnect(self, client) -> None:
        if client is self.client:
            self.client = None
            self.link_lost()
