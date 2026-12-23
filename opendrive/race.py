"""Lap counting and timing.

The hub's CarTracker (track.py) decides when a car crosses the finish line;
`crossed()` turns that into lap times. The first crossing just starts the
clock (lap 0 -> timing lap 1). Pieces driven since the line give a progress
measure for live positions, and the time each piece was first reached in
each lap gives time gaps between cars.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import protocol

MIN_LAP_SECONDS = 2.0  # ignore re-reads of the finish line / jitter


@dataclass
class LapCounter:
    line_piece: int = protocol.PIECE_START  # the first piece past the line
    laps: int = 0
    last_lap: float | None = None
    best_lap: float | None = None
    lap_started_at: float | None = None
    last_piece: int | None = None
    pieces_into_lap: int = 0  # net pieces driven since the finish line
    piece_entered_at: float = 0.0
    splits: dict = field(default_factory=dict)  # (laps, pieces_into_lap) -> first time reached

    def reset(self) -> None:
        self.laps = 0
        self.last_lap = None
        self.best_lap = None
        self.lap_started_at = None
        self.pieces_into_lap = 0
        self.splits = {}

    def start_at(self, now: float, piece: int | None) -> None:
        """Start timing lap 1 right now (race start) instead of at the first crossing."""
        self.reset()
        self.lap_started_at = now
        self.last_piece = piece
        self.piece_entered_at = now
        self.splits[(0, 0)] = now

    def on_transition(self, now: float, step: int = 1) -> None:
        self.pieces_into_lap += step
        self.piece_entered_at = now
        if step > 0:
            self.splits.setdefault((self.laps, self.pieces_into_lap), now)

    def update(self, piece: int, now: float) -> dict | None:
        """Feed a road piece report: entering the start piece crosses the line.

        The hub uses CarTracker instead; this is the simple map-less rule.
        """
        prev, self.last_piece = self.last_piece, piece
        if piece == prev or piece != self.line_piece:
            return None
        return self.crossed(now)

    def crossed(self, now: float, after: int = 0) -> dict | None:
        """The car crossed the line at `now`. Returns a lap event dict, if any.

        `after` = pieces it has already driven past the line by the time we knew.
        """
        if self.lap_started_at is None:
            self.lap_started_at = now
            self.pieces_into_lap = after
            return {"kind": "start"}

        lap_time = now - self.lap_started_at
        if lap_time < MIN_LAP_SECONDS:
            return None
        self.pieces_into_lap = after
        self.laps += 1
        self.splits.setdefault((self.laps, 0), now)
        self.last_lap = lap_time
        is_best = self.best_lap is None or lap_time < self.best_lap
        if is_best:
            self.best_lap = lap_time
        self.lap_started_at = now
        return {"kind": "lap", "lap": self.laps, "time": round(lap_time, 2), "best": is_best}
