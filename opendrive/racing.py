"""Race mode: line up on the grid, count down on the cars' lights, race, results.

Phases: idle -> grid -> countdown -> racing -> results -> idle.

- grid: the hub drives every entrant slowly to the finish piece, each in
  its own lane, and stops it there. Throttles are locked.
- countdown: three red blinks on every car's engine lights, then green.
  Touching the throttle before green is a jump start (time penalty).
- racing: laps count from the start signal; live positions come from laps
  plus pieces driven since the line. Finished cars keep driving (a victory
  lap is safer than a parked car on a live track).
- results: standings stay up until someone starts a new race or goes back
  to free drive.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from . import protocol
from .cars import Car
from .protocol import Effect
from .race import LapCounter

log = logging.getLogger(__name__)

IDLE, GRID, COUNTDOWN, RACING, RESULTS = "idle", "grid", "countdown", "racing", "results"
ACTIVE = (GRID, COUNTDOWN, RACING)

RED, GREEN, OFF = "#ff0000", "#00ff00", "#000000"
THROTTLE_THRESHOLD = 0.05


@dataclass
class RaceSettings:
    grid_speed: int = 350  # mm/s while lining up
    grid_timeout: float = 30.0  # cars not on the grid by then don't start
    lane_settle_seconds: float = 1.0  # a lane change must finish before stopping on the grid
    beat_seconds: float = 1.0  # one countdown light
    jump_start_penalty: float = 2.0
    finish_timeout: float = 20.0  # after the winner finishes, everyone else gets this long


@dataclass
class Entry:
    car: Car
    driver: str
    lane: int
    laps: LapCounter = field(default_factory=LapCounter)
    gridded: bool = False
    dns: bool = False  # did not start
    lane_sent_at: float | None = None
    last_uturn_at: float = 0.0
    jump_start: bool = False
    hold_until: float = 0.0
    reaction: float | None = None
    finish_time: float | None = None
    place: int | None = None


class RaceAborted(Exception):
    pass


class Race:
    def __init__(self, emit: Callable[[dict], None], settings: RaceSettings | None = None):
        self.emit = emit
        self.settings = settings or RaceSettings()
        self.phase = IDLE
        self.total_laps = 0
        self.countdown = 0
        self.entries: dict[str, Entry] = {}
        self.go_at: float | None = None
        self.results: list[dict] = []
        self.on_phase: Callable[[str], Awaitable[None]] | None = None
        self._task: asyncio.Task | None = None
        self._spawned: set[asyncio.Task] = set()

    @property
    def active(self) -> bool:
        return self.phase in ACTIVE

    def is_entrant(self, car_id: str) -> bool:
        return self.phase != IDLE and car_id in self.entries

    # -- control ---------------------------------------------------------------

    def start(self, entrants: list[tuple[Car, str]], laps: int) -> None:
        if self.active:
            raise RuntimeError("a race is already running")
        self.total_laps = laps
        self.entries = {car.id: Entry(car, driver, lane=i % 4) for i, (car, driver) in enumerate(entrants)}
        self.results = []
        self.go_at = None
        self.countdown = 0
        self._task = asyncio.create_task(self._run(), name="race")

    def abort(self) -> None:
        """Stop the race and every entrant car."""
        if self.phase == IDLE:
            return
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
        for e in self.entries.values():
            if e.car.connected:
                e.car.set_speed(0, 2500)
                self._spawn(e.car.set_color(e.car.color))
        self.phase = IDLE
        self.countdown = 0
        self.emit({"kind": "race", "phase": IDLE})

    def end(self) -> None:
        """Leave the results screen and go back to free drive."""
        if self.phase == RESULTS:
            self.phase = IDLE
            self.emit({"kind": "race", "phase": IDLE})

    async def _run(self) -> None:
        try:
            await self._grid()
            await self._countdown()
            await self._racing()
            await self._finish()
        except RaceAborted as e:
            self.emit({"kind": "info", "text": str(e)})
            self.abort()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Race failed")
            self.abort()

    async def _set_phase(self, phase: str) -> None:
        self.phase = phase
        log.info("Race phase: %s", phase)
        self.emit({"kind": "race", "phase": phase})
        if self.on_phase:
            await self.on_phase(phase)

    # -- phases ------------------------------------------------------------------

    async def _grid(self) -> None:
        await self._set_phase(GRID)
        s = self.settings
        for e in self.entries.values():
            e.car.set_speed(s.grid_speed, 800)
        deadline = time.monotonic() + s.grid_timeout
        while time.monotonic() < deadline:
            for e in self.entries.values():
                if not e.car.connected and not e.gridded:
                    e.dns = True
            if all(e.gridded or e.dns for e in self.entries.values()):
                break
            await asyncio.sleep(0.1)
        for e in self.entries.values():
            if not e.gridded and not e.dns:
                e.dns = True
                e.car.set_speed(0, 2500)
                self.emit({"kind": "info", "text": f"{e.car.name} didn't make it to the grid"})
        if not any(e.gridded for e in self.entries.values()):
            raise RaceAborted("No cars made it to the grid: race cancelled")

    def _on_grid_position(self, e: Entry, piece: int, now: float) -> None:
        if e.gridded or e.dns:
            return
        car = e.car
        if car.reversed:  # facing the wrong way round the track
            if now - e.last_uturn_at > 3:
                e.last_uturn_at = now
                self._spawn(car.u_turn())
            return
        if e.lane_sent_at is None and car.calibrated:
            e.lane_sent_at = now
            self._spawn(car.go_to_lane(e.lane))
        settled = e.lane_sent_at is not None and now - e.lane_sent_at > self.settings.lane_settle_seconds
        if piece == protocol.PIECE_FINISH and settled:
            e.gridded = True
            car.set_speed(0, 2500)
            self.emit({"kind": "gridded", "carId": car.id})

    async def _countdown(self) -> None:
        await self._set_phase(COUNTDOWN)
        racers = self._racers()
        half = self.settings.beat_seconds / 2
        for beat in (3, 2, 1):
            self.countdown = beat
            self.emit({"kind": "countdown", "value": beat})
            await self._lights(racers, RED)
            await asyncio.sleep(half)
            await self._lights(racers, OFF)
            await asyncio.sleep(half)

        now = time.monotonic()
        self.go_at = now
        self.countdown = 0
        for e in racers:
            e.laps.start_at(now, e.car.piece)
            if e.jump_start:
                e.hold_until = now + self.settings.jump_start_penalty
        await self._set_phase(RACING)
        self.emit({"kind": "go"})
        await self._lights(racers, GREEN)

    async def _racing(self) -> None:
        racers = self._racers()
        restore_at = self.go_at + 1.5
        restored = False
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            if not restored and now >= restore_at:
                restored = True
                for e in racers:
                    if e.finish_time is None:
                        self._spawn(e.car.set_color(e.car.color))
            still_racing = [e for e in racers if e.finish_time is None and e.car.connected]
            if not still_racing:
                return
            finish_times = [e.finish_time for e in racers if e.finish_time is not None]
            if finish_times and now - self.go_at - min(finish_times) > self.settings.finish_timeout:
                return

    def _on_race_position(self, e: Entry, piece: int, now: float) -> None:
        lap = e.laps.update(piece, now)
        if not lap or lap["kind"] != "lap" or e.finish_time is not None:
            return
        car = e.car
        self.emit({
            "kind": "lap", "race": True, "carId": car.id, "car": car.name, "driver": e.driver,
            "lap": lap["lap"], "of": self.total_laps, "time": lap["time"], "best": lap["best"],
        })
        if e.laps.laps >= self.total_laps:
            e.finish_time = now - self.go_at
            e.place = 1 + sum(1 for o in self.entries.values() if o is not e and o.finish_time is not None)
            self.emit({"kind": "finish", "carId": car.id, "car": car.name, "driver": e.driver,
                       "place": e.place, "time": round(e.finish_time, 2)})
            self._spawn(car.set_color(car.color, Effect.THROB, 30))

    async def _finish(self) -> None:
        self.results = self._result_rows()
        await self._set_phase(RESULTS)
        self.emit({"kind": "results", "results": self.results})
        self._spawn(self._restore_colors_later())

    async def _restore_colors_later(self, delay: float = 3.0) -> None:
        """Let finishers' celebration pulse run before going back to steady colors."""
        await asyncio.sleep(delay)
        if self.phase in (RESULTS, IDLE):
            await asyncio.gather(*(e.car.set_color(e.car.color) for e in self.entries.values() if e.car.connected),
                                 return_exceptions=True)

    # -- inputs from the hub -----------------------------------------------------

    def on_position(self, car: Car, piece: int, now: float) -> None:
        e = self.entries.get(car.id)
        if e is None:
            return
        if self.phase == GRID:
            self._on_grid_position(e, piece, now)
        elif self.phase == RACING and not e.dns:
            self._on_race_position(e, piece, now)

    def on_transition(self, car: Car, now: float) -> None:
        e = self.entries.get(car.id)
        if e is not None and self.phase == RACING:
            e.laps.on_transition(now)

    def allow_throttle(self, car_id: str, throttle: float, now: float) -> bool:
        """May the driver's throttle reach the car right now?"""
        e = self.entries.get(car_id)
        if e is None or self.phase in (IDLE, RESULTS):
            return True
        if self.phase == GRID:
            return False
        if self.phase == COUNTDOWN:
            if throttle > THROTTLE_THRESHOLD and not e.jump_start and not e.dns:
                e.jump_start = True
                self.emit({"kind": "jumpstart", "carId": car_id, "car": e.car.name, "driver": e.driver,
                           "penalty": self.settings.jump_start_penalty})
            return False
        # racing
        if e.dns:
            return True
        if now < e.hold_until:
            return False
        if e.reaction is None and not e.jump_start and throttle > THROTTLE_THRESHOLD:
            e.reaction = now - self.go_at
        return True

    # -- reporting ---------------------------------------------------------------

    def _racers(self) -> list[Entry]:
        return [e for e in self.entries.values() if not e.dns]

    def standings(self) -> list[Entry]:
        def key(e: Entry):
            if e.dns:
                return (3, 0.0, 0, 0.0)
            if e.finish_time is not None:
                return (0, e.finish_time, 0, 0.0)
            return (1, -e.laps.laps, -e.laps.pieces_into_lap, e.laps.piece_entered_at)

        return sorted(self.entries.values(), key=key)

    def _fastest_lap(self) -> float | None:
        return min((e.laps.best_lap for e in self.entries.values() if e.laps.best_lap), default=None)

    def _result_rows(self) -> list[dict]:
        fastest = self._fastest_lap()
        rows = []
        for i, e in enumerate(self.standings()):
            status = "dns" if e.dns else "finished" if e.finish_time is not None else "dnf"
            rows.append({
                "place": i + 1 if status == "finished" else None,
                "carId": e.car.id,
                "car": e.car.name,
                "color": e.car.color,
                "driver": e.driver,
                "status": status,
                "time": round(e.finish_time, 2) if e.finish_time is not None else None,
                "laps": e.laps.laps,
                "bestLap": e.laps.best_lap,
                "fastest": fastest is not None and e.laps.best_lap == fastest,
                "reaction": round(e.reaction, 3) if e.reaction is not None else None,
                "jumpStart": e.jump_start,
            })
        return rows

    def snapshot(self, now: float) -> dict:
        positions = {e.car.id: i + 1 for i, e in enumerate(self.standings())}
        fastest = self._fastest_lap()
        entries = {}
        for car_id, e in self.entries.items():
            entries[car_id] = {
                "pos": positions[car_id],
                "driver": e.driver,
                "lap": min(self.total_laps, e.laps.laps + 1),
                "lapsDone": e.laps.laps,
                "gridded": e.gridded,
                "dns": e.dns,
                "jumpStart": e.jump_start,
                "penalty": round(max(0.0, e.hold_until - now), 1),
                "reaction": round(e.reaction, 3) if e.reaction is not None else None,
                "finishTime": round(e.finish_time, 2) if e.finish_time is not None else None,
                "place": e.place,
                "bestLap": e.laps.best_lap,
                "lastLap": e.laps.last_lap,
                "fastest": fastest is not None and e.laps.best_lap == fastest,
            }
        return {
            "phase": self.phase,
            "laps": self.total_laps,
            "countdown": self.countdown,
            "elapsed": round(now - self.go_at, 2) if self.go_at and self.phase == RACING else None,
            "entries": entries if self.phase != IDLE else {},
            "results": self.results if self.phase == RESULTS else [],
        }

    # -- helpers -----------------------------------------------------------------

    async def _lights(self, entries: list[Entry], color: str) -> None:
        await asyncio.gather(*(e.car.set_color(color) for e in entries if e.car.connected), return_exceptions=True)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(self._quiet(coro))
        self._spawned.add(task)
        task.add_done_callback(self._spawned.discard)

    @staticmethod
    async def _quiet(coro) -> None:
        try:
            await coro
        except Exception as e:
            log.debug("race command failed: %s", e)
