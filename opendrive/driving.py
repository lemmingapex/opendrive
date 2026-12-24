"""Driving assists: how fast a car may go right now, given the track and traffic.

The driver's throttle says how fast they *want* to go. With the track map the
hub also knows what's coming, so it can let cars go much faster on the
straights and still get round the corners:

- `curve_plan` picks one steady speed for a whole bend, however many curves it
  has, and one top speed for the straight before it. The car gets one gentle
  "speed up" and one gentle "slow down" per straight. Many small, hard speed
  changes, above all in a curve, make the back of the car slide out.
- `lane_change_accel` moves sideways more gently when the tires are busy.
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
# Swerving 45 mm at 6000 mm/s^2 takes 0.17 s and pulls harder than a curve does
# at full speed. At 2500 it's 0.27 s, at 1500 (in a curve, where the tires have
# work to do already) 0.35 s.
GENTLE_LANES_ABOVE = 600.0  # mm/s
LANE_ACCEL_STRAIGHT = 2500
LANE_ACCEL_CURVE = 1500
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


def bend_speed(track: TrackMap, i: int, lane: int, center_speed: float) -> float:
    """One speed for the whole bend that piece i is part of: what its tightest curve allows."""
    n, turns = len(track), []
    for way in (1, -1):
        for step in range(n):
            p = track.pieces[(i + way * step) % n]
            if not p.turn:
                break
            turns.append(p.turn)
    return min(curve_speed(turn, lane, center_speed) for turn in turns)


def _piece_at(track: TrackMap, mm: float) -> int:
    return next((k for k, p in enumerate(track.pieces) if p.start <= mm < p.end), 0)


def curve_plan(track: TrackMap, spot: Spot, want: float, center_speed: float, accel: float, brake: float) -> tuple[float, float]:
    """How fast to go here for a driver who wants `want`: (speed, how hard to brake if that's slower than now).

    On a straight there are two answers: first the top speed that leaves room
    to slow down gently, then, from the braking point on, the speed of the
    next bend. Where the car is decides which one, not how fast it says it's
    going, so the answer doesn't flicker and few radio messages are needed.
    """
    lap, n = track.lap_mm, len(track)
    way = 1 if spot.forward else -1
    mm = spot.mm % lap
    i = _piece_at(track, mm)
    if not track.pieces[i].turn:
        # Where it will be when the command reaches it. Not in a curve: speeding
        # up a moment late costs little, but a moment early the car slides off.
        mm = (mm + way * spot.speed * RADIO_DELAY_S) % lap
        i = _piece_at(track, mm)
    here = track.pieces[i]
    if here.turn:
        bend = bend_speed(track, i, spot.lane, center_speed)
        too_fast = spot.speed > bend + 200  # sliding is better than flying off
        return min(want, bend), 2 * brake if too_fast else brake
    room = here.end - mm if spot.forward else mm - here.start  # to the next bend
    length = here.length  # of the whole straight
    ends = []  # the bends after and before it
    for d in (way, -way):
        for step in range(1, n):
            k = (i + d * step) % n
            if track.pieces[k].turn:
                ends.append(bend_speed(track, k, spot.lane, center_speed))
                break
            length += track.pieces[k].length
            if d == way:
                room += track.pieces[k].length
    if not ends:
        return want, brake  # no curves at all
    after, before = ends
    # Speed up from the last bend, slow down for the next: where the two meet is the top speed.
    top = min(want, math.sqrt((2 * accel * brake * length + brake * before**2 + accel * after**2) / (accel + brake)))
    if top <= after:
        return top, brake
    if room > (top**2 - after**2) / (2 * brake):
        return top, brake
    # Normally `brake` is just right. Harder only if the car is faster than planned.
    return after, max(brake, (spot.speed**2 - after**2) / (2 * max(1.0, room)))


def lane_change_accel(track: TrackMap | None, mm: float | None, speed: float, normal: int) -> int:
    """How hard to swerve (mm/s^2). Slow cars need a firm push; fast ones slide if they get it."""
    if speed < GENTLE_LANES_ABOVE:
        return normal
    in_curve = False
    if track and mm is not None:
        in_curve = any(p.turn and p.start <= mm % track.lap_mm < p.end for p in track.pieces)
    return min(normal, LANE_ACCEL_CURVE if in_curve else LANE_ACCEL_STRAIGHT)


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
