"""Race mode: line up on the grid, count down on the cars' lights, race, results.

Phases: idle -> grid -> countdown -> racing -> results -> idle.

- grid: the hub drives every entrant slowly round to the painted start
  line, each in its own lane, and the car brakes itself on the line. Lanes
  keep the cars' left-to-right order, so no car cuts across another.
  Throttles are locked.
- countdown: three red blinks on every car's engine lights, then green.
  Touching the throttle before green is a jump start (time penalty).
- racing: laps count from the start signal; live positions come from laps
  plus pieces driven since the line, and gaps from the time each car first
  reached the same piece of the same lap. Finished cars keep driving (a victory
  lap is safer than a parked car on a live track).
- results: standings stay up until someone starts a new race or goes back
  to free drive.

Modes: a plain race; a battle race (the same, with weapons: see battle.py);
and last car standing (weapons, three lives each, laps don't matter).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from . import protocol
from .battle import Battle, BattleSettings
from .cars import Car, assign_lanes
from .protocol import Effect
from .race import LapCounter

log = logging.getLogger(__name__)

IDLE, GRID, COUNTDOWN, RACING, RESULTS = "idle", "grid", "countdown", "racing", "results"
ACTIVE = (GRID, COUNTDOWN, RACING)

RACE, BATTLE, LAST = "race", "battle", "last"  # modes
MODES = {RACE: "Race", BATTLE: "Battle race", LAST: "Last car standing"}

RED, GREEN, OFF = "#ff0000", "#00ff00", "#000000"
THROTTLE_THRESHOLD = 0.05


@dataclass
class RaceSettings:
    grid_speed: int = 350  # mm/s while lining up
    grid_timeout: float = 75.0  # room for a few laps of a big track; cars not on the grid by then don't start
    line_ask_mm: float = 220.0  # this far onto piece 34, ask a car that missed its code to brake at the line
    stall_seconds: float = 3.0  # asked to brake, but no line by now: it stalled on the way
    stuck_seconds: float = 5.0  # no sign of moving while lining up: push it...
    give_up_seconds: float = 12.0  # ...and after this long, start without it
    uturn_seconds: float = 1.5  # after a U-turn, the track codes tell by now whether it worked
    lane_settle_seconds: float = 1.5  # a lane change (and its speed-up) must finish before stopping on the grid
    lane_assign_seconds: float = 3.0  # wait this long for every car to know its lane before assigning grid lanes
    beat_seconds: float = 1.0  # one countdown light
    jump_start_penalty: float = 2.0
    finish_timeout: float = 20.0  # after the winner finishes, everyone else gets this long
    last_timeout: float = 300.0  # last car standing: then whoever has most lives and health wins
    gone_seconds: float = 8.0  # last car standing: a car that stays disconnected this long is out...
    all_gone_seconds: float = 30.0  # race: over when every car still racing has been off the track this long
    off_track_seconds: float = 15.0  # ...and so is one that isn't put back on the track: it can't be hit there
    battle: BattleSettings = field(default_factory=BattleSettings)


@dataclass
class Entry:
    car: Car
    driver: str
    lane: int | None = None  # grid lane, assigned once the cars know where they are
    laps: LapCounter = field(default_factory=LapCounter)
    gridded: bool = False
    dns: bool = False  # did not start
    lane_sent_at: float | None = None
    stopping_since: float | None = None  # asked to brake on the line
    pushed_at: float = 0.0  # it seemed stuck
    last_uturn_at: float = 0.0
    wrong_way_reads: int = 0  # track codes in a row, while lining up, that say it's facing backwards
    jump_start: bool = False
    hold_until: float = 0.0
    reaction: float | None = None
    finish_time: float | None = None
    place: int | None = None
    gone_since: float | None = None  # lost its connection


class RaceAborted(Exception):
    pass


class Race:
    def __init__(self, emit: Callable[[dict], None], settings: RaceSettings | None = None):
        self.emit = emit
        self.settings = settings or RaceSettings()
        self.phase = IDLE
        self.mode = RACE
        self.battle: Battle | None = None
        self.blocked_lanes: Callable[[], set[int]] = set  # lanes with a dead car standing in them
        self.cars: Callable[[], dict[str, Car]] = dict  # every car the hub knows
        # What the map says about a car (the hub knows):
        self.driving_backwards: Callable[[Car], bool] = lambda car: False
        self.map_piece: Callable[[Car], int | None] = lambda car: None  # the piece it's on, None = can't tell
        self.total_laps = 0
        self.countdown = 0
        self.entries: dict[str, Entry] = {}
        self.go_at: float | None = None
        self.results: list[dict] = []
        self.on_phase: Callable[[str], Awaitable[None]] | None = None
        self.only_line_up = False  # drive to the line, then stop there: no race
        self._parked: dict[str, tuple[int, int]] = {}  # cars left standing on the line -> lane, car.trips
        self._task: asyncio.Task | None = None
        self._spawned: set[asyncio.Task] = set()

    @property
    def active(self) -> bool:
        return self.phase in ACTIVE

    def is_entrant(self, car_id: str) -> bool:
        return self.phase != IDLE and car_id in self.entries

    # -- control ---------------------------------------------------------------

    def start(self, entrants: list[tuple[Car, str]], laps: int, mode: str = RACE, only_line_up: bool = False) -> None:
        if self.active:
            raise RuntimeError("a race is already running")
        self.mode = mode
        self.only_line_up = only_line_up
        self.battle = None
        self.total_laps = 0 if mode == LAST else laps
        self.entries = {car.id: Entry(car, driver) for car, driver in entrants}
        self.results = []
        self.go_at = None
        self.countdown = 0
        self.phase = GRID  # right away, so a second click can't start a second race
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
            if self.only_line_up:
                await self._set_phase(IDLE)
                return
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
        parked = self._parked_lanes()
        others = {lane for car_id, lane in parked.items() if car_id not in self.entries}  # they stay where they are
        if all(car_id in parked for car_id in self.entries):
            # Nobody moved since the last line-up. (If only some did, all go
            # round again: the others would be standing in the way.)
            for car_id, e in self.entries.items():
                e.lane, e.gridded = parked[car_id], True
                self.emit({"kind": "gridded", "carId": car_id})
        for e in self.entries.values():
            if e.gridded:
                continue
            if e.car.on_charger:
                self._out_of_grid(e, f"{e.car.name} is on its charger: it sits this one out")
            else:
                e.car.set_speed(s.grid_speed, 800)
        started = time.monotonic()
        deadline = started + s.grid_timeout
        while time.monotonic() < deadline:
            for e in self.entries.values():
                if e.gridded or e.dns:
                    continue
                if not e.car.connected:
                    e.dns = True
                elif e.car.off_track:
                    self._out_of_grid(e, f"{e.car.name} isn't on the track: it sits this one out")
                elif e.stopping_since is not None and time.monotonic() - e.stopping_since > s.stall_seconds:
                    # Braking for the line is a slow crawl, and dirty wheels or a
                    # bumpy track can stop a car short of it. Give it a push.
                    e.stopping_since = time.monotonic()
                    self._drive_on(e)
                else:
                    self._help_if_stuck(e, time.monotonic(), started)
            waiting = [e for e in self.entries.values() if not e.dns]
            if any(e.lane is None for e in waiting) and (
                all(e.car.calibrated for e in waiting) or time.monotonic() - started > s.lane_assign_seconds
            ):
                lanes = assign_lanes([e.car for e in waiting], self.blocked_lanes() | others)
                for e in waiting:
                    e.lane = lanes[e.car.id]
            if all(e.gridded or e.dns for e in self.entries.values()):
                break
            await asyncio.sleep(0.1)
        for e in self.entries.values():
            if not e.gridded and not e.dns:
                e.dns = True
                e.car.set_speed(0, 2500)
                self.emit({"kind": "info", "text": f"{e.car.name} didn't make it to the grid"})
        self._parked = {car_id: (e.lane, e.car.trips) for car_id, e in self.entries.items() if e.gridded} | {
            car_id: self._parked[car_id] for car_id in parked if car_id not in self.entries}
        if not any(e.gridded for e in self.entries.values()):
            raise RaceAborted("No cars made it to the line" if self.only_line_up else
                              "No cars made it to the grid: race cancelled")
        if self.mode == LAST and len(self._racers()) < 2:
            raise RaceAborted("Last car standing needs at least two cars on the grid")

    def _help_if_stuck(self, e: Entry, now: float, started: float) -> None:
        """One car stuck against something mustn't keep everybody waiting."""
        still_for = now - max(started, e.car.moved_at)
        if still_for > self.settings.give_up_seconds:
            self._out_of_grid(e, f"{e.car.name} is stuck: it sits this one out")
        elif still_for > self.settings.stuck_seconds and now - e.pushed_at > self.settings.stuck_seconds:
            e.pushed_at = now
            self._drive_on(e)

    def _parked_lanes(self) -> dict[str, int]:
        """Cars still standing on the line where a line-up left them, and their lanes."""
        cars = self.cars()
        return {car_id: lane for car_id, (lane, trips) in self._parked.items()
                if (car := cars.get(car_id)) and car.connected and car.trips == trips
                and not car.target_speed and not car.delocalized and not car.on_charger}

    def _out_of_grid(self, e: Entry, text: str) -> None:
        e.dns = True
        if e.car.connected:
            e.car.set_speed(0, 2500)
        self.emit({"kind": "info", "text": text})

    def _on_grid_position(self, e: Entry, piece: int, now: float) -> None:
        if e.gridded or e.dns:
            return
        car = e.car
        on_start = piece in (protocol.PIECE_START, protocol.PIECE_FINISH)
        # Reading the start/finish piece backwards = facing the wrong way round.
        # Other pieces can be laid backwards, so they need the map to tell, and
        # two in a row, because cars misread a code now and then. Asking on
        # every piece matters: a U-turn often spins a full circle, and waiting
        # for the start/finish piece would allow only one try a lap.
        wrong_way = car.reading_backwards if on_start else self.driving_backwards(car)
        e.wrong_way_reads = e.wrong_way_reads + 1 if wrong_way else 0
        if wrong_way:
            if (on_start or e.wrong_way_reads >= 2) and now - e.last_uturn_at > self.settings.uturn_seconds:
                e.last_uturn_at = now
                e.wrong_way_reads = 0
                e.lane_sent_at = None  # its left and right just swapped
                self._spawn(car.u_turn())
            return
        if e.lane_sent_at is None and car.calibrated and e.lane is not None:
            e.lane_sent_at = now
            self._spawn(car.go_to_lane(e.lane))
            return
        # The line is the joint at the end of piece 34. Ask the car to brake
        # itself there, but only from the first half of 34: any later and the
        # request could miss the line. A car that isn't in its lane yet, or
        # was asked too late, goes round again.
        if piece == protocol.PIECE_FINISH and car.location is not None and car.location % 2 == 0:
            self._stop_on_line(e, now)

    def _stop_on_line(self, e: Entry, now: float) -> None:
        """The car is on the first half of piece 34: brake at the line, if it's ready to."""
        settled = e.lane_sent_at is not None and now - e.lane_sent_at > self.settings.lane_settle_seconds
        if e.stopping_since is None and settled and e.car.in_lane:
            e.stopping_since = now
            self._spawn(e.car.stop_at_next_joint())

    def on_joint(self, car: Car, now: float) -> None:
        """The car rolled over a joint between two pieces."""
        e = self.entries.get(car.id)
        if e is None or self.phase != GRID or e.gridded or e.dns:
            return
        piece = self.map_piece(car)
        if e.stopping_since is not None and piece not in (None, protocol.PIECE_START):
            # The map was a joint ahead of the car, so it braked too early: drive on.
            e.stopping_since = None
            self._drive_on(e)
        if e.stopping_since is None:
            # Cars often miss the one code on 34 that's early enough to brake
            # for, and going round again takes a whole lap. The map knows too.
            if piece == protocol.PIECE_FINISH:
                self._spawn(self._stop_on_line_soon(e))
            return
        # On the line. The car is already braking; this makes the stop stick.
        e.gridded = True
        car.set_speed(0, 2500)
        self.emit({"kind": "gridded", "carId": car.id})

    def _drive_on(self, e: Entry) -> None:
        """Get a car going that braked by itself. Sent straight to the car:
        set_speed() skips a speed it was already told."""
        self._spawn(e.car.send(protocol.set_speed(self.settings.grid_speed, 800)))

    async def _stop_on_line_soon(self, e: Entry) -> None:
        """Just rolled onto piece 34. Asked right away, the car would crawl the
        whole piece and might stall, so wait until about where the code is."""
        await asyncio.sleep(self.settings.line_ask_mm / self.settings.grid_speed)
        if self.phase == GRID and not e.gridded and not e.dns and self.map_piece(e.car) == protocol.PIECE_FINISH:
            self._stop_on_line(e, time.monotonic())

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
        if self.mode != RACE:
            self.battle = Battle([(e.car.id, e.driver) for e in racers], self.emit,
                                 lives=self.mode == LAST, settings=self.settings.battle)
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
            if self.mode == LAST:
                if self._last_car_standing(racers, now):
                    return
                continue
            still_racing = [e for e in racers if e.finish_time is None and e.car.connected]
            if not still_racing:
                return
            for e in still_racing:
                e.gone_since = (e.gone_since or now) if e.car.off_track else None
            if all(e.gone_since and now - e.gone_since > self.settings.all_gone_seconds for e in still_racing):
                return
            finish_times = [e.finish_time for e in racers if e.finish_time is not None]
            if finish_times and now - self.go_at - min(finish_times) > self.settings.finish_timeout:
                return

    def _last_car_standing(self, racers: list[Entry], now: float) -> bool:
        for e in racers:
            missing = not e.car.connected or e.car.off_track
            e.gone_since = (e.gone_since or now) if missing else None
            patience = self.settings.off_track_seconds if e.car.connected else self.settings.gone_seconds
            if e.gone_since and now - e.gone_since > patience:
                self.battle.eliminate(e.car.id, now)
        return len(self.battle.alive()) <= 1 or now - self.go_at > self.settings.last_timeout

    def _on_line(self, e: Entry, now: float, after: int) -> dict | None:
        """Returns the lap just completed, if any."""
        if e.finish_time is not None:
            return None  # victory lap: doesn't count
        lap = e.laps.crossed(now, after)
        if not lap or lap["kind"] != "lap":
            return None
        car = e.car
        self.emit({
            "kind": "lap", "race": True, "carId": car.id, "car": car.name, "driver": e.driver,
            "lap": lap["lap"], "of": self.total_laps or None, "time": lap["time"], "best": lap["best"],
        })
        if self.total_laps and e.laps.laps >= self.total_laps:
            e.finish_time = now - self.go_at
            # By time, not by who we heard from first: fast cars may take a second to confirm they crossed.
            finished = sorted((o for o in self.entries.values() if o.finish_time is not None), key=lambda o: o.finish_time)
            for place, o in enumerate(finished, 1):
                o.place = place
            self.emit({"kind": "finish", "carId": car.id, "car": car.name, "driver": e.driver,
                       "place": e.place, "time": round(e.finish_time, 2)})
            self._spawn(car.set_color(car.color, Effect.THROB, 30))
            if self.battle:
                self.battle.finish(car.id)
        return lap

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

    def on_line(self, car: Car, at: float, after: int = 0) -> dict | None:
        """The car crossed the finish line (a valid crossing) at time `at`. Returns the lap it completed."""
        e = self.entries.get(car.id)
        if e is not None and self.phase == RACING and not e.dns:
            return self._on_line(e, at, after)
        return None

    def on_transition(self, car: Car, now: float, step: int = 1) -> None:
        e = self.entries.get(car.id)
        if e is not None and self.phase == RACING:
            e.laps.on_transition(now, step)

    def locked(self, car_id: str, now: float) -> bool:
        """The race is driving this car (or holding it), whatever its driver does."""
        e = self.entries.get(car_id)
        if e is None or self.phase in (IDLE, RESULTS):
            return False
        return self.phase in (GRID, COUNTDOWN) or (not e.dns and now < e.hold_until)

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
        if self.mode == LAST and self.battle:
            order = [self.entries[f.car_id] for f in self.battle.ranking()]
            return order + [e for e in self.entries.values() if e.car.id not in self.battle.fighters]

        def key(e: Entry):
            if e.dns:
                return (3, 0.0, 0, 0.0)
            if e.finish_time is not None:
                return (0, e.finish_time, 0, 0.0)
            return (1, -e.laps.laps, -e.laps.pieces_into_lap, e.laps.piece_entered_at)

        return sorted(self.entries.values(), key=key)

    def gaps(self) -> dict[str, float]:
        """Seconds behind the leader, for cars still racing.

        Compares when each car first reached its current piece of its current
        lap with when the leader reached that same point.
        """
        order = [e for e in self.standings() if not e.dns]
        if not order or self.phase != RACING or self.mode == LAST:
            return {}
        leader = order[0]
        out = {}
        for e in order[1:]:
            if e.finish_time is not None:
                continue
            key = (e.laps.laps, e.laps.pieces_into_lap)
            mine, theirs = e.laps.splits.get(key), leader.laps.splits.get(key)
            if mine is not None and theirs is not None and mine >= theirs:
                out[e.car.id] = round(mine - theirs, 1)
        return out

    def _fastest_lap(self) -> float | None:
        return min((e.laps.best_lap for e in self.entries.values() if e.laps.best_lap), default=None)

    def _result_rows(self) -> list[dict]:
        fastest = self._fastest_lap()
        rows = []
        for i, e in enumerate(self.standings()):
            f = self.battle.fighters.get(e.car.id) if self.battle else None
            if self.mode == LAST and not e.dns:
                status = "out" if f is None or f.out_at is not None else "finished"
            else:
                status = "dns" if e.dns else "finished" if e.finish_time is not None else "dnf"
            rows.append({
                "place": i + 1 if status in ("finished", "out") else None,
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
                "takedowns": f.takedowns if f else None,
                "knockouts": f.knockouts if f else None,
                "lives": f.lives if f else None,
                "survived": round(f.out_at - self.go_at, 1) if f and f.out_at else None,
            })
        return rows

    def snapshot(self, now: float) -> dict:
        positions = {e.car.id: i + 1 for i, e in enumerate(self.standings())}
        fastest = self._fastest_lap()
        gaps = self.gaps()
        entries = {}
        for car_id, e in self.entries.items():
            entries[car_id] = {
                "pos": positions[car_id],
                "driver": e.driver,
                "lap": min(self.total_laps or 999, e.laps.laps + 1),
                "lapsDone": e.laps.laps,
                "gridded": e.gridded,
                "dns": e.dns,
                "jumpStart": e.jump_start,
                "penalty": round(max(0.0, e.hold_until - now), 1),
                "reaction": round(e.reaction, 3) if e.reaction is not None else None,
                "finishTime": round(e.finish_time, 2) if e.finish_time is not None else None,
                "place": e.place,
                "gap": gaps.get(car_id),
                "bestLap": e.laps.best_lap,
                "lastLap": e.laps.last_lap,
                "fastest": fastest is not None and e.laps.best_lap == fastest,
                "battle": self.battle.fighter_snapshot(car_id, now)
                if self.battle and car_id in self.battle.fighters else None,
            }
        return {
            "phase": self.phase,
            "mode": self.mode,
            "modeName": MODES[self.mode],
            "onlyLineUp": self.only_line_up,
            "battle": self.battle.snapshot() if self.battle and self.phase == RACING else None,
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
