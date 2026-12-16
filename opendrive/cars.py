"""Cars: shared state + driving API, with a real Bluetooth implementation.

`Car` knows the Overdrive message flow (what to send on connect, how to
interpret notifications, lane bookkeeping, speed coalescing). Subclasses
only implement the transport: `_open`, `_close` and `send`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from . import protocol
from .protocol import Effect

log = logging.getLogger(__name__)

# Lateral offsets (mm from road center) of the four painted lanes. The track
# encodes 16 fine lanes 9 mm apart (-67.5 ... +67.5), 4 per painted lane;
# these are the centers of each group of 4.
LANE_OFFSETS = (-54.0, -18.0, 18.0, 54.0)

SPEED_COMMAND_INTERVAL = 0.04  # max ~25 speed commands/sec per car
LANE_RESYNC_SECONDS = 1.5  # after this, trust the car's reported offset again
KEEPALIVE_SECONDS = 20  # battery poll doubles as a link check
CALIBRATION_TOLERANCE_MM = 12.0  # re-tell the car its offset if it drifts this far
CALIBRATION_INTERVAL = 2.0

EventCallback = Callable[["Car", dict], None]


def nearest_lane(offset: float) -> int:
    return min(range(len(LANE_OFFSETS)), key=lambda i: abs(LANE_OFFSETS[i] - offset))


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

        self.lane: int | None = None
        self.target_speed = 0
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
            await self.send(protocol.set_offset_from_road_center(0.0))
            await self.send(protocol.version_request())
            await self.send(protocol.battery_request())
            await self.send(protocol.engine_color(self.color))
        except Exception:
            self._set_status("disconnected")
            await self._safe_close()
            raise
        self.target_speed = 0
        self.lane = None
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
        self.target_speed = int(speed_mm_s)
        if accel_mm_s2:
            self._accel = int(accel_mm_s2)
        self._speed_wake.set()

    async def _speed_pump(self) -> None:
        sent = None
        while True:
            await self._speed_wake.wait()
            self._speed_wake.clear()
            want = (self.target_speed, self._accel)
            if want != sent:
                try:
                    await self.send(protocol.set_speed(*want))
                    sent = want
                except Exception as e:
                    log.warning("%s: speed command failed: %s", self.name, e)
            await asyncio.sleep(SPEED_COMMAND_INTERVAL)

    async def change_lane(self, direction: int) -> int:
        """Move one lane left (-1) or right (+1). Returns the target lane index."""
        current = self.lane if self.lane is not None else nearest_lane(self.offset or 0.0)
        return await self.go_to_lane(current + direction)

    async def go_to_lane(self, lane: int) -> int:
        """Drive to one of the four painted lanes (0 = left ... 3 = right)."""
        target = max(0, min(len(LANE_OFFSETS) - 1, lane))
        self.lane = target
        self._last_lane_cmd_at = time.monotonic()
        await self.send(protocol.change_lane(LANE_OFFSETS[target], self.lane_h_speed, self.lane_h_accel))
        return target

    @property
    def reversed(self) -> bool:
        return bool(self.flags & protocol.PARSEFLAG_REVERSED)

    async def u_turn(self) -> None:
        await self.send(protocol.u_turn())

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
        if kind == "position":
            self.piece = msg["piece"]
            self.location = msg["location"]
            self.offset = msg["offset"]
            self.speed = msg["speed"]
            self.flags = msg["flags"]
            self.delocalized = False
            if time.monotonic() - self._last_lane_cmd_at > LANE_RESYNC_SECONDS:
                self._calibrate(msg["piece"], msg["location"])
                self.lane = nearest_lane(self.offset)
        elif kind in ("transition", "offset", "lane_result"):
            self.offset = msg["offset"]
            self.delocalized = False
        elif kind == "vehicle_status":
            self.low_battery = msg["low_battery"]
            self.on_charger = msg["on_charger"]
        elif kind == "delocalized":
            self.delocalized = True
            self.speed = 0
        elif kind == "battery":
            self.battery_mv = msg["mv"]
        elif kind == "version":
            self.version = msg["version"]
        elif kind == "unknown":
            log.debug("%s: unknown message %s", self.name, msg)
        self.on_event(self, msg)

    def _calibrate(self, piece: int, location: int) -> None:
        """Correct the car's idea of its lateral offset from what the track says.

        The car only knows its offset relative to what we last told it, but
        the location id tells us the true fine lane. Lane changes are
        absolute offsets, so a wrong belief puts the car in the wrong lane.
        """
        fine = protocol.fine_lane_from_location(piece, location)
        if fine is None or not self.connected:
            return
        true_offset = protocol.fine_lane_offset(fine)
        now = time.monotonic()
        if self.calibrated and (
            abs(true_offset - (self.offset or 0.0)) <= CALIBRATION_TOLERANCE_MM
            or now - self._last_calibration_at < CALIBRATION_INTERVAL
        ):
            return
        log.info("%s: calibrating offset %.1f -> %.1f mm (fine lane %d)", self.name, self.offset or 0.0, true_offset, fine)
        self.calibrated = True
        self._last_calibration_at = now
        self.offset = true_offset
        asyncio.create_task(self._send_quietly(protocol.set_offset_from_road_center(true_offset)))

    async def _send_quietly(self, data: bytes) -> None:
        try:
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
            "reversed": self.reversed,
            "delocalized": self.delocalized,
        }


class BleCar(Car):
    """A real car over Bluetooth LE (CoreBluetooth on macOS, BlueZ on Linux/Pi)."""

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
