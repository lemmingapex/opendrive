"""Simulated cars, for building UI and game logic without hardware.

A SimCar speaks the real wire protocol: it decodes the same command bytes a
physical car would receive and replies with encoded notifications, so the
whole stack above the transport is exercised.
"""

from __future__ import annotations

import asyncio
import math
import random
import struct
import time

from . import protocol
from .cars import Car
from .protocol import Msg
from .track import CURVE_RADIUS_MM, piece_length

# The real test oval, driven counter-clockwise: (road piece id, turn, laid
# backwards). Finish (34) + start (33) form the start/finish straight; curves
# turn left 90 degrees. The far straight is laid the other way round, as
# pieces often are, so cars read it backwards (flag 0x40) while going forwards.
SIM_LAYOUT = [(33, 0, False), (23, -1, False), (18, -1, False), (51, 0, True), (18, -1, False), (17, -1, False), (34, 0, False)]
SIM_TRACK = [(pid, piece_length(pid, turn)) for pid, turn, _ in SIM_LAYOUT]
WHEEL_TRACK_MM = 50  # distance between a car's left and right wheels

TICK = 0.05
POSITION_EVERY = 0.2  # seconds between position reports while moving
CURVE_SAFE_SPEED = 1150  # above this, a curve may throw the car off the track
LANE_CHANGE_STALL_SPEED = 280  # real cars ignore lane changes below about this


class SimCar(Car):
    kind = "sim"

    def __init__(self, index: int, model_id: int, color: str, on_event):
        super().__init__(f"sim-{index}", model_id, color, on_event)
        self._task: asyncio.Task | None = None
        self._piece_idx = index % len(SIM_TRACK)
        self._dist = 0.0
        self._dir = 1
        self._v = 0.0
        self._v_target = 0
        self._sim_accel = 1500
        # Physical lateral offset (mm). Like a real car, it starts wherever it
        # was placed, and only *believes* what SET_OFFSET tells it: `_bias`
        # is belief minus reality.
        self._x = (-31.5, 40.5, -4.5, 13.5)[index % 4]
        self._x_target = self._x
        self._bias = 0.0
        self._x_speed = 600
        self._stop_at_joint = False
        self.bad_uturns = 0  # this many U-turns spin a full circle, as real ones sometimes do
        self._mv = 4150 - 40 * index
        self._off_track_until = 0.0
        self._last_report = 0.0

    async def _open(self) -> None:
        await asyncio.sleep(0.3)  # pretend connection latency
        self._task = asyncio.create_task(self._run(), name=f"sim-{self.id}")

    async def _close(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        self._v = self._v_target = 0

    async def send(self, data: bytes) -> None:
        if self._task is None:
            raise ConnectionError(f"{self.name} is not connected")
        msg_id, p = data[1], data[2:]
        if msg_id == Msg.SET_SPEED:
            speed, accel, _ = struct.unpack("<hhB", p)
            self._v_target, self._sim_accel = max(0, speed), max(100, accel)
        elif msg_id == Msg.CHANGE_LANE:
            if self._v < LANE_CHANGE_STALL_SPEED:
                return
            h_speed, _, offset, _, _ = struct.unpack("<HHfBB", p)
            edge = protocol.fine_lane_offset(protocol.FINE_LANES - 1)
            # Offsets are in the car's own left/right; _x is the track's.
            self._x_target = max(-edge, min(edge, (offset - self._bias) * self._dir))
            self._x_speed = max(100, h_speed)
        elif msg_id == Msg.SET_OFFSET_FROM_ROAD_CENTER:
            (believed,) = struct.unpack("<f", p)
            self._bias = believed - self._x * self._dir
        elif msg_id == Msg.TURN:
            if self.bad_uturns > 0:
                self.bad_uturns -= 1
                return
            self._dir = -self._dir
            self._dist = SIM_TRACK[self._piece_idx][1] - self._dist
        elif msg_id == Msg.STOP_ON_TRANSITION:
            self._stop_at_joint = True
        elif msg_id == Msg.BATTERY_LEVEL_REQUEST:
            self._reply(protocol.encode_battery_response(int(self._mv)))
        elif msg_id == Msg.VERSION_REQUEST:
            self._reply(protocol.encode_version_response(0x2676))

    def _reply(self, data: bytes) -> None:
        asyncio.get_running_loop().call_later(0.01, self.handle_message, data)

    def _report_position(self) -> None:
        piece, length = SIM_TRACK[self._piece_idx]
        flipped = SIM_LAYOUT[self._piece_idx][2]
        # _x is across the track as seen driving forwards round the lap. The
        # codes are printed in the piece's own orientation.
        fine = max(0, min(protocol.FINE_LANES - 1, round(self._x / protocol.FINE_LANE_MM + 7.5)))
        if flipped:
            fine = protocol.FINE_LANES - 1 - fine
        read_backwards = (self._dir < 0) != flipped
        fraction = self._dist / length
        location = protocol.encode_location(piece, fine, 1 - fraction if read_backwards else fraction)
        flags = protocol.PARSEFLAG_REVERSE_PARSING if read_backwards else 0
        self._reply(protocol.encode_position_update(location, piece, self._x * self._dir + self._bias, int(self._v), flags))
        self._last_report = time.monotonic()

    def _wheel_cm(self, idx: int) -> tuple[float, float]:
        """How far each wheel travelled on piece `idx`, like a real car reports."""
        _, turn, _ = SIM_LAYOUT[idx % len(SIM_LAYOUT)]
        length = SIM_TRACK[idx % len(SIM_TRACK)][1]
        if not turn:
            return length / 10, length / 10
        radius = CURVE_RADIUS_MM - turn * self._x  # moving outwards widens the turn
        turn *= self._dir  # a left curve driven backwards turns right
        quarter = math.pi / 2
        left = (radius + turn * WHEEL_TRACK_MM / 2) * quarter / 10
        right = (radius - turn * WHEEL_TRACK_MM / 2) * quarter / 10
        return left, right

    async def _run(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(TICK)
            now = time.monotonic()
            dt, last = now - last, now

            if now < self._off_track_until:
                continue
            if self._off_track_until:
                self._off_track_until = 0.0
                self._report_position()

            step = self._sim_accel * dt
            self._v += max(-step, min(step, self._v_target - self._v))
            x_step = self._x_speed * dt
            self._x += max(-x_step, min(x_step, self._x_target - self._x))
            if self._v <= 0:
                continue

            self._mv = max(3400, self._mv - dt * 0.5)
            self._dist += self._v * dt
            piece_changed = False
            while self._dist >= SIM_TRACK[self._piece_idx][1]:
                self._dist -= SIM_TRACK[self._piece_idx][1]
                self._piece_idx = (self._piece_idx + self._dir) % len(SIM_TRACK)
                piece_changed = True

            if piece_changed and self._stop_at_joint:
                self._stop_at_joint = False
                self._v = self._v_target = 0
                self._dist = min(self._dist, 10.0)

            piece = SIM_TRACK[self._piece_idx][0]
            if piece_changed and piece in protocol.PIECE_CURVES and self._v > CURVE_SAFE_SPEED and random.random() < 0.5:
                self._v = 0
                self._off_track_until = now + 2.0
                self._reply(protocol.encode_delocalized())
                continue
            if piece_changed:
                left, right = self._wheel_cm(self._piece_idx - self._dir)
                self._reply(protocol.encode_transition_update(self._x * self._dir + self._bias, left_wheel_cm=left, right_wheel_cm=right))
            if piece_changed or now - self._last_report >= POSITION_EVERY:
                self._report_position()
