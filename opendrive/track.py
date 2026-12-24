"""Track map: learn the layout from what the cars report, then follow cars on it.

Learning the layout (the original app's "scan lap"):

- Every position report names the road piece the car is on (34 = the
  finish half of the start/finish straight, 33 = its start half, 17/18/20/
  23... = curves, 36/39/40/51... = straights). Ids say what *kind* of piece
  it is, not which one: a track can have several 18s.
- Every transition message (sent as the car rolls onto the next piece)
  says how far each wheel travelled on the piece it just left. On a curve
  the inside wheel travels less, which gives the turn direction.
- Pieces can be laid either way round. A car reads a piece laid against
  the direction of travel backwards (position flag 0x40), so the map
  records which pieces are flipped. A flipped curve turns the other way.
- The painted line is the joint from piece 34 onto piece 33, so 33 is the
  first piece of a lap and 34 the last.
- One clean lap from the line back to it, read in order, is the map.
  Geometry is the standard kit's: straights 560 mm, curves 90 degrees.

Following cars: a `CarTracker` per car keeps an index into the map. Each
transition moves it one piece (backwards while the car drives backwards
round the track: the 0x40 flag on a piece that isn't flipped), and
position reports correct it. That gives running order, a dot on the
dashboard map, and lap validity: a lap only counts if the car drove (close
to) every piece since the line, which stops U-turn shuttles over the line.
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from . import protocol

log = logging.getLogger(__name__)

STRAIGHT_MM = 560.0
CURVE_RADIUS_MM = 280.0  # of the road's center line
CURVE_MM = CURVE_RADIUS_MM * math.pi / 2
PIECE_MM = {protocol.PIECE_FINISH: 340.0, protocol.PIECE_START: 220.0}  # measured: 34 + 22 cm
ROAD_HALF_WIDTH_MM = 92.0
KNOWN_STRAIGHTS = protocol.PIECE_STRAIGHTS | {protocol.PIECE_START, protocol.PIECE_FINISH, protocol.PIECE_INTERSECTION}
CURVE_MIN_WHEEL_DIFF_CM = 4  # an unknown piece with a bigger left/right difference is a curve
MIN_PIECES = 4
CLOSE_TOLERANCE_MM = 60.0
MAX_SEGMENTS = 80  # remembered pieces per car: enough for two laps of a big track


@dataclass
class Piece:
    id: int
    turn: int  # -1 left, 0 straight, +1 right, as seen driving forwards
    length: float  # mm along the road's center line
    flipped: bool = False  # laid against the direction of the lap: cars read it backwards
    # Start pose, filled in by TrackMap: mm, with y pointing down the screen,
    # and heading in radians (0 = +x). Seen from above, a left turn makes
    # the heading smaller.
    x: float = 0.0
    y: float = 0.0
    heading: float = 0.0
    start: float = 0.0  # distance from the finish line to this piece's start

    @property
    def end(self) -> float:
        return self.start + self.length

    def pose(self, s: float, offset: float = 0.0) -> tuple[float, float, float]:
        """Point `s` mm into the piece, `offset` mm right of center (as driven)."""
        h = self.heading
        nx, ny = -math.sin(h), math.cos(h)  # unit vector to the right of travel
        if not self.turn:
            return self.x + math.cos(h) * s + nx * offset, self.y + math.sin(h) * s + ny * offset, h
        t, r = self.turn, CURVE_RADIUS_MM
        cx, cy = self.x + t * nx * r, self.y + t * ny * r  # center of the turn
        a = t * s / r
        ux, uy = -t * nx, -t * ny  # center -> car, at the start of the piece
        ux, uy = ux * math.cos(a) - uy * math.sin(a), ux * math.sin(a) + uy * math.cos(a)
        radius = r - t * offset
        return cx + ux * radius, cy + uy * radius, h + a


def piece_length(piece_id: int, turn: int, measured_cm: float | None = None) -> float:
    if turn:
        return CURVE_MM
    if piece_id in PIECE_MM:
        return PIECE_MM[piece_id]
    if piece_id in protocol.PIECE_STRAIGHTS or not measured_cm:
        return STRAIGHT_MM
    return float(measured_cm) * 10  # unknown piece (jump, ramp...): trust the wheels


class TrackMap:
    """The track as an ordered loop of pieces, starting at the finish line."""

    def __init__(self, layout: list[tuple]):
        """layout: (piece id, turn, length mm[, flipped]) per piece, from the finish line."""
        self.pieces = [Piece(int(pid), int(turn), float(length), bool(rest and rest[0]))
                       for pid, turn, length, *rest in layout]
        self.stale = False  # set when cars report pieces this map doesn't have
        x = y = h = dist = 0.0
        for p in self.pieces:
            p.x, p.y, p.heading, p.start = x, y, h, dist
            x, y, h = p.pose(p.length)
            dist += p.length
        turns = h / (2 * math.pi)
        self.closed = math.hypot(x, y) < CLOSE_TOLERANCE_MM and abs(turns - round(turns)) < 0.01

    @classmethod
    def from_pieces(cls, pieces: list[tuple]) -> "TrackMap":
        """(piece id, turn[, flipped]) per piece, with standard lengths."""
        return cls([(pid, turn, piece_length(pid, turn), bool(rest and rest[0])) for pid, turn, *rest in pieces])

    @property
    def lap_mm(self) -> float:
        return self.pieces[-1].end if self.pieces else 0.0

    def __len__(self) -> int:
        return len(self.pieces)

    def signature(self) -> tuple:
        return tuple((p.id, p.turn, p.flipped) for p in self.pieces)

    def candidates(self, piece_id: int) -> list[int]:
        return [i for i, p in enumerate(self.pieces) if p.id == piece_id]

    def describe(self) -> str:
        left = sum(1 for p in self.pieces if p.turn < 0)
        right = sum(1 for p in self.pieces if p.turn > 0)
        straight = len(self.pieces) - left - right
        flipped = sum(1 for p in self.pieces if p.flipped)
        parts = [f"{len(self.pieces)} pieces", f"{self.lap_mm / 1000:.1f} m a lap"]
        curves = " and ".join(f"{n} {d}" for n, d in ((left, "left"), (right, "right")) if n)
        parts.append(f"{curves} curve{'s' if left + right != 1 else ''}" if curves else "no curves")
        parts.append(f"{straight} straight{'s' if straight != 1 else ''}")
        if flipped:
            parts.append(f"{flipped} laid backwards")
        text = ", ".join(parts)
        return text if self.closed else text + " (the loop doesn't close: unknown pieces?)"

    def bounds(self) -> tuple[float, float, float, float]:
        xs, ys = [], []
        for p in self.pieces:
            for k in range(9):
                for off in (-ROAD_HALF_WIDTH_MM, ROAD_HALF_WIDTH_MM):
                    x, y, _ = p.pose(p.length * k / 8, off)
                    xs.append(x)
                    ys.append(y)
        return min(xs), min(ys), max(xs), max(ys)

    def snapshot(self) -> dict:
        return {
            "closed": self.closed,
            "stale": self.stale,
            "lapMm": round(self.lap_mm),
            "curveRadius": CURVE_RADIUS_MM,
            "roadHalfWidth": ROAD_HALF_WIDTH_MM,
            "bounds": [round(v) for v in self.bounds()],
            "summary": self.describe(),
            "pieces": [
                {"id": p.id, "turn": p.turn, "len": round(p.length, 1), "x": round(p.x, 1), "y": round(p.y, 1),
                 "h": round(p.heading, 5), "start": round(p.start, 1), "flipped": p.flipped}
                for p in self.pieces
            ],
        }

    # -- persistence -------------------------------------------------------------

    def to_json(self) -> str:
        return json.dumps({"version": 2, "pieces": [[p.id, p.turn, p.length, p.flipped] for p in self.pieces]})

    @classmethod
    def from_json(cls, text: str) -> "TrackMap":
        pieces = [tuple(piece) for piece in json.loads(text)["pieces"]]
        ids = [piece[0] for piece in pieces]
        # Maps saved by earlier versions began at the finish piece.
        first = ids.index(protocol.PIECE_START) if protocol.PIECE_START in ids else 0
        return cls(pieces[first:] + pieces[:first])


def load_map(path: Path | None) -> TrackMap | None:
    if path is None or not path.exists():
        return None
    try:
        return TrackMap.from_json(path.read_text())
    except (ValueError, KeyError, TypeError) as e:
        log.warning("Ignoring unreadable track map %s: %s", path, e)
        return None


def save_map(track: TrackMap, path: Path | None) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(track.to_json())
    except OSError as e:
        log.warning("Could not save the track map to %s: %s", path, e)


# ------------------------------------------------------------------------------
# Learning the layout
# ------------------------------------------------------------------------------


@dataclass
class Segment:
    """One piece as one car drove over it."""

    piece: int | None = None
    left_cm: int | None = None
    right_cm: int | None = None
    read_backwards: bool = False  # flag 0x40 while on it
    whole: bool = False  # began at a transition, so the wheel distances cover all of it
    broken: bool = False  # a missed transition, a U-turn or a flag flip: unusable


class LapRecorder:
    """Turns one car's message stream into pieces, and finds clean laps in it."""

    def __init__(self):
        self.segments: deque[Segment] = deque(maxlen=MAX_SEGMENTS)
        self._cur = Segment()

    def clear(self) -> None:
        self.segments.clear()
        self._cur = Segment()

    def position(self, piece: int, read_backwards: bool) -> None:
        cur = self._cur
        if cur.piece is not None and cur.piece != piece:
            # A new piece without a transition: keep both, but neither is usable.
            cur.broken = True
            self.segments.append(cur)
            cur = self._cur = Segment(broken=True)
        if cur.piece is not None and cur.read_backwards != read_backwards:
            cur.broken = True  # turned round on this piece
        cur.piece = piece
        cur.read_backwards = read_backwards

    def u_turn(self) -> None:
        self._cur.broken = True

    def transition(self, left_cm: int | None, right_cm: int | None) -> None:
        cur = self._cur
        cur.left_cm, cur.right_cm = left_cm, right_cm
        prev = self.segments[-1] if self.segments else None
        if (cur.piece is None and cur.whole and prev and prev.piece == protocol.PIECE_FINISH
                and not prev.read_backwards and _usable(prev)):
            # 33 is so short that its report sometimes goes missing, but it's
            # the other half of the same physical piece: it always follows 34.
            cur.piece = protocol.PIECE_START
        self.segments.append(cur)
        self._cur = Segment(whole=True)

    def clean_laps(self) -> list[list[Segment]]:
        """Complete laps driven forwards, line to line, oldest first.

        Forwards is defined by the start/finish piece: driving over it the
        right way, the car doesn't read it backwards. In between, any U-turn
        breaks a segment, so a lap between two forward crossings with no
        broken segment was driven forwards all the way round.
        """
        segs = list(self.segments)
        starts = [i for i, s in enumerate(segs)
                  if s.piece == protocol.PIECE_START and not s.read_backwards and _usable(s)]
        laps = []
        for i, j in zip(starts, starts[1:]):
            lap = segs[i:j]
            if len(lap) >= MIN_PIECES and all(_usable(s) for s in lap):
                laps.append(lap)
        return laps


def _usable(s: Segment) -> bool:
    return s.whole and not s.broken and s.piece is not None and s.left_cm is not None


def _turn(piece_id: int, wheel_diff_cm: float, laps: int) -> int:
    """Turn direction from (right - left) wheel distance, summed over laps."""
    if piece_id in KNOWN_STRAIGHTS:
        return 0
    if piece_id not in protocol.PIECE_CURVES and abs(wheel_diff_cm) < CURVE_MIN_WHEEL_DIFF_CM * laps:
        return 0
    return 1 if wheel_diff_cm < 0 else -1  # inside wheel travels less: left wheel shorter = left turn


def map_from_laps(laps: list[list[Segment]]) -> TrackMap | None:
    """Build a map from one or more clean laps that agree on the piece order."""
    if not laps:
        return None
    ids = [(s.piece, s.read_backwards) for s in laps[0]]
    if any([(s.piece, s.read_backwards) for s in lap] != ids for lap in laps[1:]):
        return None
    layout = []
    for k, (pid, flipped) in enumerate(ids):
        diff = sum(lap[k].right_cm - lap[k].left_cm for lap in laps)
        turn = _turn(pid, diff, len(laps))
        measured = sum((lap[k].left_cm + lap[k].right_cm) / 2 for lap in laps) / len(laps)
        layout.append((pid, turn, piece_length(pid, turn, measured), flipped))
    return TrackMap(layout)


# ------------------------------------------------------------------------------
# Following a car around the map
# ------------------------------------------------------------------------------


class CarTracker:
    """Where one car is on the map, which way it's going, and when it crosses the line.

    Feed it every position (with the car's 0x40 "reading backwards" flag),
    every transition and every U-turn; it returns a list of events:

    - {"kind": "step", "delta": n}: the car moved n pieces (negative = backwards)
    - {"kind": "line", "at": t, "valid": bool | None, "after": k}: crossed the
      finish line forwards at time t. valid is False if the car skipped most
      of the lap, None if that can't be known (no map, or not located yet).
      `after` = pieces already driven past the line when it was confirmed.
    - {"kind": "mismatch", "piece": id}: a piece the map doesn't have.

    Direction: a car reading a piece backwards is driving backwards round
    the track only if that piece isn't laid backwards itself. Without a map,
    only the start/finish piece (which defines "forwards") can tell.
    Without a map, laps fall back to "drove off the finish piece forwards".
    """

    def __init__(self, track: TrackMap | None = None):
        self.recorder = LapRecorder()
        self.backwards = False  # driving the wrong way round the track
        self.entered_at = 0.0
        self.lane_offset = 0.0  # mm right of the center line, seen driving forwards (the hub knows)
        self._travelled = 0.0  # mm into the current piece, by dead reckoning
        self._moved_at = 0.0
        self._last_seen: int | None = None
        self._prev_seen: int | None = None
        self.set_map(track)

    def set_map(self, track: TrackMap | None) -> None:
        self.map = track
        self.index: int | None = None
        self.steps: int | None = None  # net pieces driven since the line (None = unknown)
        self._pending_lines: list[tuple[float, int | None]] = []  # crossings (time, steps) no code has confirmed yet
        if self.mapped:
            self._resume_from_recording()

    def _resume_from_recording(self) -> None:
        """Place the car on a new map from the pieces it drove since its last crossing.

        Without this, a car would be "somewhere, laps unknown" until it next
        crossed the line, and that first crossing can't be checked.
        """
        cur = self.recorder._cur
        segs = list(self.recorder.segments) + [cur]
        for k in range(len(segs) - 2, -1, -1):
            s = segs[k]
            if s.piece == protocol.PIECE_START and not s.read_backwards and _usable(s):
                break
        else:
            return
        since = segs[k:]
        if len(since) > len(self.map) or not cur.whole or cur.broken:
            return
        for i, seg in enumerate(since):
            if seg is cur and seg.piece is None:
                continue  # just rolled onto this piece: no report from it yet
            expected = self.map.pieces[i]
            if (seg is not cur and not _usable(seg)) or seg.piece != expected.id or seg.read_backwards != expected.flipped:
                return
        self.index = self.steps = len(since) - 1
        self.backwards = False

    @property
    def mapped(self) -> bool:
        return self.map is not None and not self.map.stale

    @property
    def located(self) -> bool:
        return self.mapped and self.index is not None

    def mark_start(self) -> None:
        """Race start: the car is on the grid, so a full lap is needed from here."""
        self._pending_lines = []
        self.steps = 0 if self.located and self.index == 0 else None
        # It's standing on the line: its first report there isn't a crossing.
        self._prev_seen, self._last_seen = protocol.PIECE_FINISH, protocol.PIECE_START

    def _enter(self, now: float) -> None:
        self.entered_at = self._moved_at = now
        self._travelled = 0.0

    def on_uturn(self) -> None:
        self.recorder.u_turn()
        if self.located:
            self._travelled = max(0.0, self.map.pieces[self.index].length - self._travelled)
        self.backwards = not self.backwards
        self._pending_lines = []

    def on_position(self, piece: int, read_backwards: bool, now: float) -> list[dict]:
        self.recorder.position(piece, read_backwards)
        if self.mapped and not self.map.candidates(piece):
            # Usually a misread, which says nothing about where the car is: stay put.
            return [{"kind": "mismatch", "piece": piece}]
        new_piece = piece != self._last_seen
        if new_piece:
            self._prev_seen, self._last_seen = self._last_seen, piece

        if not self.mapped:
            if piece in (protocol.PIECE_START, protocol.PIECE_FINISH):
                self.backwards = read_backwards
            left_finish = self._prev_seen == protocol.PIECE_FINISH  # in case 33 went unreported
            if new_piece and not self.backwards and (piece == protocol.PIECE_START or left_finish):
                return [{"kind": "line", "at": now, "valid": None, "after": 0}]
            return []

        events: list[dict] = []
        was_located = self.index is not None
        if not was_located or self.map.pieces[self.index].id != piece:
            found = self._locate(piece, read_backwards)
            if found is not None:
                if was_located:
                    delta = _circular(found - self.index, len(self.map))
                    if self.steps is not None:
                        self.steps += delta
                    events.append({"kind": "step", "delta": delta})
                self.index = found
                self._enter(now)
            elif was_located:
                self.index = None  # lost: wait for a piece that pins it down
                self.steps = None  # and don't blame the driver for pieces nobody counted
        if self.index is not None:
            self.backwards = read_backwards != self.map.pieces[self.index].flipped

        if self._pending_lines:
            events += self._confirm_lines()
        elif not was_located and self.index == 0 and new_piece and not self.backwards:
            # Located by the start piece itself: count the crossing, unverified.
            events.append({"kind": "line", "at": now, "valid": None, "after": 0})
            self.steps = 0
        return events

    def _confirm_lines(self) -> list[dict]:
        """A code was read: now it's sure whether the car really crossed the line.

        At speed, or with bad grip, a car may read nothing for several pieces,
        sometimes for more than a lap. So this can be about more than one crossing.
        """
        pending, self._pending_lines = self._pending_lines, []
        if self.backwards or self.index is None:
            return []
        n, events, line = len(self.map), [], 0  # line = steps at the last crossing
        for k, (at, steps) in enumerate(pending):
            if self.steps is None or steps is None:
                if self.index == n - 1:
                    continue  # more likely still before the line
                valid = None
            elif steps > self.steps:
                break  # the code says the car is further back: it hasn't crossed yet
            else:
                valid, line = steps - line >= n - 1, steps
            events.append({"kind": "line", "at": at, "valid": valid, "after": self.index if k == len(pending) - 1 else 0})
        if events:
            self.steps = self.index if self.steps is None else self.steps - line
        return events

    def on_transition(self, now: float, left_cm: int | None = None, right_cm: int | None = None) -> list[dict]:
        self.recorder.transition(left_cm, right_cm)
        step = -1 if self.backwards else 1
        if not self.mapped:
            return [{"kind": "step", "delta": step}]
        if self.index is None:
            return []
        self.index = (self.index + step) % len(self.map)
        self._enter(now)
        if self.steps is not None:
            self.steps += step
        if step == 1 and self.index == 0:
            self._pending_lines.append((now, self.steps))
        elif step != 1:
            self._pending_lines = []
        return [{"kind": "step", "delta": step}]

    def _locate(self, piece: int, read_backwards: bool) -> int | None:
        cands = self.map.candidates(piece)
        n = len(self.map)
        if len(cands) > 1 and self._prev_seen is not None:
            narrowed = []
            for k in cands:
                backwards = read_backwards != self.map.pieces[k].flipped
                came_from = (k + 1) % n if backwards else (k - 1) % n
                if self.map.pieces[came_from].id == self._prev_seen:
                    narrowed.append(k)
            cands = narrowed or cands
        if len(cands) > 1 and self.index is not None:
            nearest = min(abs(_circular(k - self.index, n)) for k in cands)
            cands = [k for k in cands if abs(_circular(k - self.index, n)) == nearest]
        if len(cands) > 1:  # as near ahead as behind: it's still going the way it was
            same_way = [k for k in cands if (read_backwards != self.map.pieces[k].flipped) == self.backwards]
            cands = same_way or cands
        return cands[0] if len(cands) == 1 else None

    def mm(self, now: float, speed: float) -> float | None:
        """Best guess of the distance from the line, forwards along the map.

        Call it often: it adds up the distance driven since the last call, so
        a car that slows down or stops on a piece stays where it is.
        """
        if not self.located:
            return None
        p = self.map.pieces[self.index]
        if p.turn:  # the map measures along the center line: the outside lane is longer, the inside one shorter
            speed *= CURVE_RADIUS_MM / (CURVE_RADIUS_MM - p.turn * self.lane_offset)
        self._travelled = min(p.length * 0.95, self._travelled + max(0.0, speed) * max(0.0, now - self._moved_at))
        self._moved_at = max(now, self._moved_at)
        return p.end - self._travelled if self.backwards else p.start + self._travelled

    def progress(self, now: float, speed: float) -> dict | None:
        """Where to draw the car: distance from the line along the map."""
        if not self.located:
            return None
        p = self.map.pieces[self.index]
        return {"i": self.index, "mm": round(self.mm(now, speed)), "lo": round(p.start), "hi": round(p.end), "rev": self.backwards}


def _circular(delta: int, n: int) -> int:
    """Shortest signed distance around a loop of n pieces."""
    delta %= n
    return delta - n if delta > n / 2 else delta
