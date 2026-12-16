"""Lap counting from road-piece reports.

A lap is counted each time a car enters the finish piece from a different
piece. The first crossing just starts the clock (lap 0 -> timing lap 1).
Piece transitions within a lap give a progress measure for live positions.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import protocol

MIN_LAP_SECONDS = 2.0  # ignore re-reads of the finish line / jitter


@dataclass
class LapCounter:
    finish_piece: int = protocol.PIECE_FINISH
    laps: int = 0
    last_lap: float | None = None
    best_lap: float | None = None
    lap_started_at: float | None = None
    last_piece: int | None = None
    pieces_into_lap: int = 0  # transitions since the finish line
    piece_entered_at: float = 0.0

    def reset(self) -> None:
        self.laps = 0
        self.last_lap = None
        self.best_lap = None
        self.lap_started_at = None
        self.pieces_into_lap = 0

    def start_at(self, now: float, piece: int | None) -> None:
        """Start timing lap 1 right now (race start) instead of at the first crossing."""
        self.reset()
        self.lap_started_at = now
        self.last_piece = piece
        self.piece_entered_at = now

    def on_transition(self, now: float) -> None:
        self.pieces_into_lap += 1
        self.piece_entered_at = now

    def update(self, piece: int, now: float) -> dict | None:
        """Feed a road piece report. Returns a lap event dict when a lap completes."""
        prev, self.last_piece = self.last_piece, piece
        if piece == prev:
            return None
        if piece != self.finish_piece:
            return None

        self.pieces_into_lap = 0
        if self.lap_started_at is None:
            self.lap_started_at = now
            return {"kind": "start"}

        lap_time = now - self.lap_started_at
        if lap_time < MIN_LAP_SECONDS:
            return None
        self.laps += 1
        self.last_lap = lap_time
        is_best = self.best_lap is None or lap_time < self.best_lap
        if is_best:
            self.best_lap = lap_time
        self.lap_started_at = now
        return {"kind": "lap", "lap": self.laps, "time": round(lap_time, 2), "best": is_best}
