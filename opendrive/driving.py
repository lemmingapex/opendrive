"""Driving assists: how fast a car may go right now, given the track and traffic.

The driver's throttle says how fast they *want* to go. With the track map the
hub also knows what's coming, so it can let cars go much faster on the
straights and still get round the corners:

- `curve_limit` brakes in time for the next curve. Tighter (inside) lanes
  are slower.
- `traffic_limit` stops a car from ramming a slower one ahead in its lane.
  Closing in gently and bumping is still possible: it's a toy.

Everything here is plain arithmetic on millimetres and mm/s: no I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .cars import LANE_OFFSETS
from .track import CURVE_RADIUS_MM, TrackMap

LOOKAHEAD_MM = 1500.0
RADIO_DELAY_S = 0.12  # position reports and commands each take a while
FOLLOW_GAP_MM = 150.0  # car centers this close: match the speed of the car ahead (cars are ~85 mm long)
FOLLOW_GAIN = 4.0  # mm/s faster than the car ahead, per mm of extra room


@dataclass(frozen=True)
class Spot:
    """Where a car is, in track terms (the same for cars driving either way round)."""

    mm: float  # from the line, forwards along the lap
    lane: int  # 0 = left ... 3 = right, as seen driving forwards
    forward: bool
    speed: float


def track_lane(lane: int, backwards: bool) -> int:
    """A car's own lane number, as seen by a car driving forwards."""
    return len(LANE_OFFSETS) - 1 - lane if backwards else lane


def ahead_mm(a: Spot, b: Spot, lap_mm: float) -> float:
    """How far a must drive, in its own direction, to reach b (0..lap)."""
    return ((b.mm - a.mm) if a.forward else (a.mm - b.mm)) % lap_mm


def curve_speed(turn: int, lane: int, center_speed: float) -> float:
    """Top speed for a lane of a curve: grip allows the same sideways pull in every lane."""
    radius = CURVE_RADIUS_MM - turn * LANE_OFFSETS[lane]
    return center_speed * math.sqrt(radius / CURVE_RADIUS_MM)


def curve_limit(track: TrackMap, spot: Spot, center_speed: float, brake: float) -> float:
    """The fastest the car can go here and still slow down for every curve ahead."""
    lap, n = track.lap_mm, len(track)
    mm = spot.mm % lap
    i = next((k for k, p in enumerate(track.pieces) if p.start <= mm < p.end), 0)
    here = track.pieces[i]
    limit = math.inf
    distance = 0.0  # to the start of the piece being looked at
    delay_mm = spot.speed * RADIO_DELAY_S
    for step in range(n):
        p = track.pieces[(i + step) % n if spot.forward else (i - step) % n]
        if p.turn:
            room = max(0.0, distance - delay_mm)
            v = curve_speed(p.turn, spot.lane, center_speed)
            limit = min(limit, math.sqrt(v * v + 2 * brake * room))
        distance += (here.end - mm if spot.forward else mm - here.start) if step == 0 else p.length
        if distance > LOOKAHEAD_MM:
            break
    return limit


def traffic_limit(me: Spot, others: list[Spot], lap_mm: float) -> float:
    """Don't ram a slower car ahead in the same lane."""
    limit = math.inf
    for o in others:
        if o.lane != me.lane:
            continue
        gap = ahead_mm(me, o, lap_mm)
        if gap > lap_mm / 2 or gap > LOOKAHEAD_MM:
            continue
        along = o.speed if o.forward == me.forward else 0.0
        if along >= me.speed and gap > FOLLOW_GAP_MM:
            continue
        limit = min(limit, max(0.0, along + FOLLOW_GAIN * (gap - FOLLOW_GAP_MM)))
    return limit
