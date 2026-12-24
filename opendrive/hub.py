"""The hub: cars, players, who drives what, and what everyone sees.

Transport-agnostic: clients are any object with `async send(dict)` and a
`role` / `player_id`; the web server owns the actual WebSockets.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import protocol
from .bots import MAX_BOTS, NAMES, SKILLS, BotDriver, View
from .cars import LANE_OFFSETS, BleCar, Car, assign_lanes, nearest_lane, pick_color
from .driving import Spot, curve_plan, curve_speed, lane_change_accel, track_lane, traffic_limit
from .protocol import Effect
from .race import LapCounter
from .racing import COUNTDOWN, GRID, IDLE, LAST, MODES, RACE, RACING, RESULTS, Race, RaceSettings
from .records import HANDICAPS, Records, track_key
from .track import CarTracker, TrackMap, load_map, map_from_laps, save_map

log = logging.getLogger(__name__)

# Top speeds to choose from on the dashboard, mm/s on the straights. Curves have their own limit.
SPEED_LEVELS = {"chill": 700, "normal": 1000, "fast": 1400, "insane": 1800}


@dataclass
class Settings:
    max_speed: int = 1000  # mm/s at full throttle
    min_speed: int = 300  # mm/s at the bottom of the slider (at 265 real cars ignore lane changes)
    curve_speed: int = 850  # mm/s in the middle of a curve: about as fast as real cars go round without fishtailing
    # The Insane speed level is meant to be dangerous. The hub looks after the
    # car up to this throttle; above it, bends get faster, up to a likely crash.
    insane_curve_speed: int = 1000  # some sliding, but cars stay on
    insane_full_curve_speed: int = 1500  # in bends at full throttle: real cars crash now and then at 1450, at once at 1600
    insane_safe_throttle: float = 0.75
    insane_accel: int = 2500  # mm/s^2, so short straights are enough to get fast
    insane_curve_brake: int = 2000
    accel: int = 1500  # mm/s^2 when speeding up
    curve_brake: int = 1500  # mm/s^2 when slowing down for a curve: gentle, or the back slides out
    brake: int = 2500  # mm/s^2 when stopping, or for something in the way
    lane_h_speed: int = 600
    lane_h_accel: int = 6000
    flip_lanes: bool = False  # set if the lane buttons move the car the wrong way
    deadman_seconds: float = 1.0  # stop a car if its phone goes quiet this long
    claim_grace_seconds: float = 30.0  # keep a car reserved for a dropped phone
    scan_seconds: float = 5.0
    sim_cars: int = 0
    race: RaceSettings = field(default_factory=RaceSettings)
    records_file: Path | None = None  # drivers, best laps and handicaps
    track_file: Path | None = None  # where the learned track map is kept between runs
    map_speed: int = 400  # mm/s for the mapping lap
    map_timeout: float = 60.0  # long enough to reach the line and drive a lap of a big track
    mismatches_before_stale: int = 2  # times one unknown piece is reported before the map is distrusted...
    mismatch_window: float = 60.0  # ...within this long. Cars misread about 1 code in 400, as a random piece


class MappingFailed(Exception):
    pass


@dataclass
class Player:
    id: str
    name: str
    client: object | None = None
    car_id: str | None = None
    throttle: float = 0.0
    last_input: float = 0.0
    disconnected_at: float | None = None
    guest: bool = False  # bots and test drivers: keep them out of the records
    bot: BotDriver | None = None
    ignore_input_until: float = 0.0  # after a forced stop, drop in-flight throttle


class NoPhone:
    """What a bot has instead of a phone: nobody reads the messages."""

    async def send(self, message: dict) -> None:
        pass


class Hub:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.cars: dict[str, Car] = {}
        self.laps: dict[str, LapCounter] = {}
        self.trackers: dict[str, CarTracker] = {}
        self.track: TrackMap | None = load_map(settings.track_file)
        self.track_version = 1 if self.track else 0
        self._track_snapshot = self.track.snapshot() if self.track else None
        self.mapping: dict | None = None  # the mapping lap in progress
        self._map_task: asyncio.Task | None = None
        self._mismatches: dict[int, list[float]] = {}  # unknown piece -> when it was reported
        self.records = Records(settings.records_file)
        self.obstacles: dict[str, dict] = {}  # cars that lost their connection on the track: car id -> {car, lane}
        self.spots: dict[str, Spot] = {}  # where every located car is, updated 20x a second
        self._lights: dict[str, tuple | None] = {}  # what the battle last put on each car's lights
        self.players: dict[str, Player] = {}
        self.clients: set = set()
        self.scanning = False
        self.join_url = ""
        self._dirty = True
        self._events: list[dict] = []
        self._warned_low: set[str] = set()
        self._told_off: set[str] = set()  # cars reported off the track, until they read a code again
        self._tasks: list[asyncio.Task] = []
        self.race = Race(self._emit, settings.race)
        self.race.on_phase = self._on_race_phase
        self.race.blocked_lanes = self.blocked_lanes
        self.race.driving_backwards = self._driving_backwards
        self.race.map_piece = self._map_piece
        self.race.cars = lambda: self.cars

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._broadcast_loop(), name="broadcast"),
            asyncio.create_task(self._watchdog_loop(), name="watchdog"),
            asyncio.create_task(self._drive_loop(), name="drive"),
        ]
        if self.settings.sim_cars:
            await self._add_sim_cars(self.settings.sim_cars)
        else:
            self._tasks.append(asyncio.create_task(self._maintenance_loop(), name="maintenance"))

    async def stop(self) -> None:
        self.race.abort()
        await self._cancel_mapping()
        for task in self._tasks:
            task.cancel()
        cars = list(self.cars.values())
        log.info("Stopping and disconnecting %d car(s)...", len(cars))
        await asyncio.gather(*(asyncio.wait_for(car.disconnect(), 5) for car in cars), return_exceptions=True)

    # -- cars --------------------------------------------------------------------

    def _color_for(self, model_id: int | None) -> str:
        return pick_color(model_id, {car.color for car in self.cars.values()})

    def _add_car(self, car: Car) -> None:
        same_name = sum(1 for c in self.cars.values() if c.name.split(" #")[0] == car.name)
        if same_name:
            car.name = f"{car.name} #{same_name + 1}"
        car.lane_h_speed = self.settings.lane_h_speed
        car.lane_h_accel = self.settings.lane_h_accel
        self.cars[car.id] = car
        self.laps[car.id] = LapCounter()
        self.trackers[car.id] = CarTracker(self.track)
        self._dirty = True
        log.info("Found %s (%s)", car.name, car.id)

    async def _add_sim_cars(self, count: int) -> None:
        from .sim import SimCar

        models = [8, 9, 10, 11, 12, 16, 18, 19]
        for i in range(count):
            self._add_car(SimCar(i, models[i % len(models)], self._color_for(models[i % len(models)]), self._on_car_event))
        await asyncio.gather(*(car.connect() for car in self.cars.values()))

    async def scan(self) -> None:
        if self.scanning or self.settings.sim_cars:
            return
        from bleak import BleakScanner
        from bleak.exc import BleakError

        self.scanning = True
        self._dirty = True
        new_cars: list[Car] = []
        try:
            found = await BleakScanner.discover(timeout=self.settings.scan_seconds, return_adv=True)
            for address, (device, adv) in found.items():
                if not protocol.is_anki_advertisement(adv.service_uuids, adv.manufacturer_data):
                    continue
                existing = self.cars.get(address)
                if isinstance(existing, BleCar):
                    existing.device = device  # fresher handle helps reconnects
                    continue
                model = protocol.model_from_manufacturer_data(adv.manufacturer_data)
                car = BleCar(device, model, self._color_for(model), self._on_car_event)
                self._add_car(car)
                new_cars.append(car)
        except (BleakError, OSError) as e:
            self.info(f"Bluetooth scan failed: {e}")
        finally:
            self.scanning = False
            self._dirty = True

        if not new_cars:
            log.info("Scan finished: no new cars")
        # Connect one at a time: parallel connects are flaky on some adapters.
        for car in new_cars:
            await self._try_connect(car)

    async def _try_connect(self, car: Car) -> bool:
        try:
            await car.connect()
            log.info("Connected to %s", car.name)
            return True
        except Exception as e:
            log.warning("Could not connect to %s: %s", car.name, e)
            self.info(f"Could not connect to {car.name}")
            return False

    async def _maintenance_loop(self) -> None:
        """Find cars when there are none, and reconnect cars that dropped."""
        while True:
            try:
                if not self.cars:
                    await self.scan()
                for car in list(self.cars.values()):
                    if car.want_connected and car.status == "disconnected":
                        await self._try_connect(car)
            except Exception:
                log.exception("Maintenance loop error")
            await asyncio.sleep(5)

    def _on_car_event(self, car: Car, msg: dict) -> None:
        kind = msg["type"]
        tracker = self.trackers.get(car.id)
        if kind == "position" and tracker:
            now = time.monotonic()
            self._told_off.discard(car.id)
            self._on_track_events(car, tracker.on_position(msg["piece"], car.reading_backwards, now), now)
            self.race.on_position(car, msg["piece"], now)  # after the tracker: it asks which way the car faces
        elif kind == "transition" and tracker:
            now = time.monotonic()
            events = tracker.on_transition(now, msg.get("left_wheel_cm"), msg.get("right_wheel_cm"))
            self._on_track_events(car, events, now)
            self.race.on_joint(car, now)
            self._learn_track(car, tracker)
        elif kind == "uturn" and tracker:
            tracker.on_uturn()
        elif kind == "delocalized":
            if car.id not in self._told_off:  # lying on its side with the wheels spinning, a car says so every second
                self._told_off.add(car.id)
                self._emit({"kind": "offtrack", "carId": car.id, "car": car.name})
        elif kind == "vehicle_status" and msg["low_battery"] and car.id not in self._warned_low:
            self._warned_low.add(car.id)
            self._emit({"kind": "lowbattery", "carId": car.id, "car": car.name})
            self.info(f"{car.name} battery is low: charge it soon")
        elif kind == "vehicle_status" and not msg["low_battery"]:
            self._warned_low.discard(car.id)
        elif kind == "status" and msg["status"] == "disconnected" and car.want_connected:
            self._on_car_lost(car)
        elif kind == "status" and msg["status"] == "connected":
            self.obstacles.pop(car.id, None)
        self._dirty = True

    def _on_track_events(self, car: Car, events: list[dict], now: float) -> None:
        for ev in events:
            if ev["kind"] == "step":
                self.laps[car.id].on_transition(now, ev["delta"])
                self.race.on_transition(car, now, ev["delta"])
            elif ev["kind"] == "line":
                if self._mapping_car(car.id):
                    continue  # the mapping lap isn't anyone's lap
                if self.race.phase in (GRID, COUNTDOWN) and self.race.is_entrant(car.id):
                    continue  # driving to the line isn't a lap, good or bad
                if ev["valid"] is False:
                    driver = self._driver_of(car.id)
                    self._emit({"kind": "badlap", "carId": car.id, "car": car.name, "driver": driver.name if driver else None})
                    continue
                lap = self.laps[car.id].crossed(ev["at"], ev["after"])
                race_lap = self.race.on_line(car, ev["at"], ev["after"])
                driver = self._driver_of(car.id)
                racing = self.race.active and self.race.is_entrant(car.id)
                counted = race_lap if racing else lap if lap and lap["kind"] == "lap" else None
                if counted and driver and not driver.guest and ev["valid"]:
                    self._record_lap(car, driver, counted["time"])
                # Racers get lap events from the race itself.
                if counted and not racing:
                    self._emit({**lap, "carId": car.id, "car": car.name, "driver": driver.name if driver else None})
            elif ev["kind"] == "mismatch":
                self._on_map_mismatch(car, ev["piece"])

    def _driver_of(self, car_id: str) -> Player | None:
        return next((p for p in self.players.values() if p.car_id == car_id), None)

    def _record_lap(self, car: Car, driver: Player, seconds: float) -> None:
        level = self.records.lap(driver.id, driver.name, car.name, track_key(self.track), seconds)
        if level:
            self._emit({"kind": "record", "level": level, "carId": car.id, "car": car.name, "driver": driver.name, "time": seconds})

    # -- cars that drop out ------------------------------------------------------

    def _on_car_lost(self, car: Car) -> None:
        """Its connection dropped. If it was on the track, it's now an obstacle."""
        if car.lane is None or car.on_charger:  # picked up, on its charger, or never driven
            self.info(f"{car.name} lost connection, retrying...")
            return
        lane = track_lane(car.lane, self.trackers[car.id].backwards)
        self.obstacles[car.id] = {"carId": car.id, "car": car.name, "lane": lane}
        self._emit({"kind": "lost", "carId": car.id, "car": car.name, "lane": lane + 1})
        log.warning("%s lost its connection in lane %d", car.name, lane + 1)
        for other in self.cars.values():
            if other.connected and other.lane is not None and self._own_blocked(other) & {other.lane}:
                to = self._free_lane_near(other)
                if to is not None:
                    asyncio.create_task(self._go_to_lane(other, to))

    def _driving_backwards(self, car: Car) -> bool:
        """The map says the car is going the wrong way round (False if it can't tell)."""
        tracker = self.trackers[car.id]
        return tracker.located and tracker.backwards

    def _map_piece(self, car: Car) -> int | None:
        """The piece the map says a car is on, driving forwards (None if it can't tell)."""
        tracker = self.trackers[car.id]
        return tracker.map.pieces[tracker.index].id if tracker.located and not tracker.backwards else None

    def blocked_lanes(self) -> set[int]:
        """Lanes with a dead car in them, as seen by a car driving forwards."""
        return {o["lane"] for o in self.obstacles.values()}

    def _own_blocked(self, car: Car) -> set[int]:
        """The same lanes, numbered the way this car sees them."""
        return {track_lane(lane, self.trackers[car.id].backwards) for lane in self.blocked_lanes()}

    def _free_lane_near(self, car: Car) -> int | None:
        blocked, backwards = self._own_blocked(car), self.trackers[car.id].backwards
        taken = [track_lane(o.lane, self.trackers[o.id].backwards) for o in self.cars.values()
                 if o is not car and o.connected and o.lane is not None]
        free = [n for n in range(len(LANE_OFFSETS)) if n not in blocked]
        return min(free, key=lambda n: (abs(n - car.lane), taken.count(track_lane(n, backwards))), default=None)

    async def _go_to_lane(self, car: Car, lane: int) -> None:
        try:
            await car.go_to_lane(lane)
        except Exception as e:
            log.debug("%s: lane change failed: %s", car.name, e)

    async def _change_lane(self, player: Player, car: Car, direction: int) -> None:
        """One lane over, hopping across a lane that's blocked by a dead car."""
        blocked = self._own_blocked(car)
        lane = (car.lane if car.lane is not None else nearest_lane(car.offset or 0.0)) + direction
        while lane in blocked:
            lane += direction
        if blocked and not 0 <= lane < len(LANE_OFFSETS):
            await player.client.send({"type": "error", "message": "That lane is blocked by a stuck car"})
            return
        await car.go_to_lane(lane)

    async def stop_all(self) -> None:
        self.race.abort()
        await self._cancel_mapping()
        for car in self.cars.values():
            if car.connected:
                car.set_speed(0, self.settings.brake)
        for player in list(self.players.values()):
            await self._force_stop(player, "Race control stopped all cars")
        self._dirty = True

    async def _force_stop(self, player: Player, reason: str) -> None:
        """Stop a player's car and snap their phone's throttle back to zero."""
        self._stop_player_car(player)
        player.ignore_input_until = time.monotonic() + 0.5
        await self._tell_player(player, stopped=True, reason=reason)

    # -- players -------------------------------------------------------------

    def add_client(self, client) -> None:
        self.clients.add(client)

    def remove_client(self, client) -> None:
        self.clients.discard(client)
        player = self.players.get(getattr(client, "player_id", None) or "")
        if player and player.client is client:
            player.client = None
            player.disconnected_at = time.monotonic()
            self._stop_player_car(player)
            log.info("%s disconnected", player.name)
            self._dirty = True

    def _hub_is_driving(self, car_id: str | None) -> bool:
        return bool(car_id) and (self._mapping_car(car_id) or (
            self.race.phase == GRID and self.race.locked(car_id, time.monotonic())))

    def _stop_player_car(self, player: Player) -> None:
        player.throttle = 0.0
        car = self.cars.get(player.car_id or "")
        if self._hub_is_driving(player.car_id):
            return  # lining up and mapping go on without the driver, who may be back by the start
        if car and car.connected:
            car.set_speed(0, self.settings.brake)

    def _apply_throttle(self, player: Player) -> None:
        car = self.cars.get(player.car_id or "")
        if not car or not car.connected:
            return
        s = self.settings
        speed, brake = self._allowed_speed(player, car)
        if speed and car.target_speed and abs(speed - car.target_speed) < 20:
            return  # not worth a radio message, and every one is a small jerk
        if speed != car.target_speed:
            car.set_speed(speed, (s.insane_accel if self._insane else s.accel) if speed > car.target_speed else brake)

    @property
    def _insane(self) -> bool:
        return self.settings.max_speed >= SPEED_LEVELS["insane"]

    def _bend_speed(self, player: Player, throttle: float) -> float:
        """How fast the hub lets this driver into bends (mm/s on the center line)."""
        s = self.settings
        if not self._insane:
            return s.curve_speed
        if player.bot:  # bots lift off for bends
            return s.insane_curve_speed
        risk = max(0.0, (throttle - s.insane_safe_throttle) / (1 - s.insane_safe_throttle))
        return s.insane_curve_speed + risk * (s.insane_full_curve_speed - s.insane_curve_speed)

    def _allowed_speed(self, player: Player, car: Car) -> tuple[int, int]:
        """What the driver asks for, minus what the battle, the next curve and traffic take away.
        And how hard to brake, if that's slower than now."""
        s = self.settings
        t = max(0.0, min(1.0, player.throttle))
        in_curves = self._bend_speed(player, t)
        if t < 0.02:
            return 0, s.brake
        if car.off_track:
            return s.min_speed, s.brake  # racing its wheels on the carpet only makes them dirty; this is enough to find the track again
        top = max(s.min_speed, s.max_speed * self.records.handicaps.get(car.id, 100) / 100)
        speed = s.min_speed + t * (top - s.min_speed)
        if self.race.battle and self.race.phase == RACING:
            factor, cap = self.race.battle.speed_effect(car.id, time.monotonic())
            speed = min(speed * factor, cap if cap is not None else speed * factor)
        spot = self.spots.get(car.id)
        brake = s.brake
        if spot is None:  # no map, or lost: any curve could be next
            speed = min(speed, curve_speed(1, len(LANE_OFFSETS) - 1, min(in_curves, s.insane_curve_speed)))
        else:
            others = [o for cid, o in self.spots.items() if cid != car.id]
            pull, slow = (s.insane_accel, s.insane_curve_brake) if self._insane else (s.accel, s.curve_brake)
            planned, curve_brake = curve_plan(self.track, spot, speed, in_curves, pull, slow)
            if planned < speed:
                speed, brake = planned, min(s.brake, curve_brake)
            traffic = traffic_limit(spot, others, self.track.lap_mm)
            if traffic < speed:
                speed, brake = traffic, s.brake
        # Never below the crawl speed: a slower car can't steer out of the way.
        return round(max(s.min_speed, speed)), round(brake)

    def _update_spots(self, now: float) -> None:
        self.spots = {}
        for car in self.cars.values():
            tracker = self.trackers[car.id]
            speed = car.speed_now(now)
            lane = track_lane(car.lane if car.lane is not None else nearest_lane(car.offset or 0.0), tracker.backwards)
            tracker.lane_offset = LANE_OFFSETS[lane]
            mm = tracker.mm(now, speed)
            car.lane_h_accel = lane_change_accel(self.track, mm, speed, self.settings.lane_h_accel)
            if mm is None or not car.connected or car.delocalized or car.off_track:
                continue
            self.spots[car.id] = Spot(mm, lane, not tracker.backwards, speed)

    async def _drive_loop(self) -> None:
        """20x a second: follow the cars, run the battle, and keep every speed right."""
        while True:
            await asyncio.sleep(0.05)
            try:
                now = time.monotonic()
                self._update_spots(now)
                battle = self.race.battle if self.race.phase == RACING else None
                if battle and self.spots and self.track:
                    battle.tick(now, self.spots, self.track.lap_mm)
                    self._battle_lights(battle, now)
                    self._dirty = True
                elif not battle:
                    self._lights.clear()
                for player in self.players.values():
                    if (player.client and player.car_id and player.throttle > 0 and now >= player.ignore_input_until
                            and not self._mapping_car(player.car_id) and not self.race.locked(player.car_id, now)):
                        self._apply_throttle(player)
                self._stop_driverless_cars()
                self._drive_bots(now)  # last: a mistake in there mustn't touch anybody else's car
            except Exception:
                log.exception("Drive loop error")

    def _stop_driverless_cars(self) -> None:
        """Safety net: whatever went wrong, a car only moves for the hub or a held throttle."""
        driven = {p.car_id for p in self.players.values() if p.client and p.throttle > 0}
        for car in self.cars.values():
            if car.connected and car.target_speed and car.id not in driven and not self._hub_is_driving(car.id):
                log.warning("%s was moving without a driver: stopped", car.name)
                car.set_speed(0, self.settings.brake)

    def _battle_lights(self, battle, now: float) -> None:
        if self.race.go_at is None or now - self.race.go_at < 1.6:
            return  # still showing green
        for car_id in battle.fighters:
            car, want = self.cars.get(car_id), battle.light(car_id, now)
            if car and car.connected and want != self._lights.get(car_id):
                self._lights[car_id] = want
                asyncio.create_task(self._set_lights(car, *(want or (car.color,))))

    async def _set_lights(self, car: Car, color: str, effect: Effect = Effect.STEADY, cycles: int = 0) -> None:
        try:
            await car.set_color(color, effect, cycles)
        except Exception as e:
            log.debug("%s: lights failed: %s", car.name, e)

    async def _tell_player(self, player: Player, **extra) -> None:
        if player.client:
            await player.client.send({"type": "you", "playerId": player.id, "name": player.name, "carId": player.car_id,
                                      "profile": self.records.profile(player.id, track_key(self.track)), **extra})

    async def handle(self, client, msg: dict) -> None:
        """Dispatch one message from a phone or the dashboard."""
        kind = msg.get("type")
        if kind == "hello":
            await self._hello(client, msg)
            return

        if kind == "raceStart":
            await self.start_race(msg.get("laps", 5), str(msg.get("mode", RACE)), msg.get("bots", 0), str(msg.get("skill")))
            return
        if kind == "lineUp":
            self.line_up()
            return
        if kind == "raceAbort":
            if self.race.active:
                what = "Line-up stopped" if self.race.only_line_up else "Race aborted"
                await self.stop_all()
                self.info(what)
            return
        if kind == "raceEnd":
            self.race.end()
            return

        if kind == "mapTrack":
            await self.map_track()
            return

        if kind == "speedLevel":
            level = SPEED_LEVELS.get(str(msg.get("level")))
            if level and level != self.settings.max_speed:
                self.settings.max_speed = level
                self.info(f"Top speed: {msg['level']} ({level} mm/s)")
            return
        if kind == "handicap":
            car, percent = self.cars.get(str(msg.get("carId"))), msg.get("percent")
            if car and percent in HANDICAPS:
                self.records.set_handicap(car.id, percent)
                self.info(f"{car.name}: {percent}% of full speed")
            return
        if kind == "clearObstacle":
            gone = self.obstacles.pop(str(msg.get("carId")), None)
            if gone:
                self.info(f"Lane {gone['lane'] + 1} is clear again")
            return

        if kind in ("scan", "stopAll", "resetLaps"):
            if kind == "scan":
                asyncio.create_task(self.scan())
            elif kind == "stopAll":
                await self.stop_all()
                self.info("All cars stopped")
            else:
                for lap in self.laps.values():
                    lap.reset()
                self.info("Laps reset")
            self._dirty = True
            return

        player = self.players.get(getattr(client, "player_id", None) or "")
        if player is None or player.client is not client:
            return
        now = time.monotonic()

        if kind == "fire":
            self._fire(player, str(msg.get("weapon")), now, msg.get("on", True) is not False)
            return
        if kind == "input":
            try:
                throttle = float(msg.get("throttle", 0))
            except (TypeError, ValueError):
                throttle = 0.0
            self._set_throttle(player, throttle, now)
            return
        if kind == "claim":
            await self._claim(player, str(msg.get("carId", "")))
            return
        if kind == "release":
            self._stop_player_car(player)
            player.car_id = None
            await self._tell_player(player)
            self._dirty = True
            return

        car = self.cars.get(player.car_id or "")
        if car is None or not car.connected:
            return
        lining_up = self.race.phase in (GRID, COUNTDOWN) and self.race.is_entrant(car.id)
        if kind in ("lane", "uturn") and (lining_up or self._mapping_car(car.id)):
            return  # the hub is driving: button mashing mustn't keep a car from its place on the line
        try:
            if kind == "lane":
                direction = -1 if str(msg.get("dir", 1)).startswith("-") else 1
                await self._change_lane(player, car, -direction if self.settings.flip_lanes else direction)
            elif kind == "uturn":
                await car.u_turn()
            elif kind == "identify":
                asyncio.create_task(car.identify())
        except Exception as e:
            log.warning("%s: command %s failed: %s", car.name, kind, e)
        self._dirty = True

    def _set_throttle(self, player: Player, throttle: float, now: float) -> None:
        player.last_input = now
        if now < player.ignore_input_until:
            return
        player.throttle = throttle if 0.0 <= throttle <= 1.0 else 0.0  # also rejects NaN
        if player.car_id and self._mapping_car(player.car_id):
            return  # the hub is driving this car round the mapping lap
        if player.car_id and not self.race.allow_throttle(player.car_id, player.throttle, now):
            return  # the race controls this car right now (grid, countdown, penalty)
        self._apply_throttle(player)

    def _fire(self, player: Player, weapon: str, now: float, on: bool = True) -> None:
        if player.car_id and self.race.battle and self.race.phase == RACING and not self.race.locked(player.car_id, now):
            self.race.battle.action(player.car_id, weapon, now, on)

    async def _hello(self, client, msg: dict) -> None:
        client.role = msg.get("role", "controller")
        if client.role != "controller":
            self._dirty = True
            return
        pid = str(msg.get("playerId") or "")[:64]
        name = (str(msg.get("name") or "").strip() or "Driver")[:20]
        player = self.players.get(pid)
        if player is None:
            player = self.players[pid] = Player(id=pid, name=name)
        elif player.client is not None and player.client is not client:
            await player.client.send({"type": "error", "message": "Opened on another device"})
        player.name = name
        player.guest = bool(msg.get("guest"))
        player.client = client
        player.disconnected_at = None
        self._stop_player_car(player)
        client.player_id = pid
        log.info("%s joined", name)
        await self._tell_player(player)
        self._dirty = True

    async def _claim(self, player: Player, car_id: str) -> None:
        car = self.cars.get(car_id)
        if car is None:
            await player.client.send({"type": "error", "message": "That car is gone"})
            return
        if self.race.active and not self.race.is_entrant(car_id):
            await player.client.send({"type": "error", "message": "Race in progress: join the next one"})
            return
        holder = self._driver_of(car_id)
        if holder and holder.bot and not self.race.active:
            self._drop_bot(holder)  # people come first
        elif holder and holder is not player:
            await player.client.send({"type": "error", "message": f"{car.name} is taken by {holder.name}"})
            return
        self._stop_player_car(player)
        player.car_id = car_id
        await self._tell_player(player)
        self._dirty = True
        if not car.connected and await self._try_connect(car) is False:
            return
        asyncio.create_task(car.identify())

    # -- race mode -------------------------------------------------------------

    async def start_race(self, laps, mode: str = RACE, bots=0, skill: str = "medium") -> None:
        if self.race.active:
            self.info("A race is already running")
            return
        if self.mapping:
            self.info("Wait for the track map to finish before racing")
            return
        try:
            laps = max(1, min(50, int(laps)))
        except (TypeError, ValueError):
            laps = 5
        if mode not in MODES:
            mode = RACE
        if mode != RACE and (self.track is None or self.track.stale):
            self.info("Battles need the track map: press Map track first")
            return
        self._add_bots(bots, skill)
        entrants = []
        for player in self.players.values():
            car = self.cars.get(player.car_id or "")
            if player.client and car and car.connected:
                entrants.append((car, player.name))
        if not entrants:
            self.info("To race, at least one player needs to pick a connected car (or add bots)")
            return
        if mode == LAST and len(entrants) < 2:
            self.info("Last car standing needs at least two drivers: add a bot?")
            self._drop_bots()
            return
        self.race.start(entrants, laps, mode)
        length = "" if mode == LAST else f"{laps} lap{'s' if laps != 1 else ''}, "
        self.info(f"{MODES[mode]}: {length}{len(entrants)} car{'s' if len(entrants) != 1 else ''}. Lining up!")

        idle = [c.name for c in self.cars.values() if c.connected and not c.on_charger and not c.off_track
                and not self.race.is_entrant(c.id)]
        if idle:
            one = len(idle) == 1
            self.info(f"{', '.join(idle)} {'has' if one else 'have'} no driver: "
                      f"take {'it' if one else 'them'} off the track, or {'it is' if one else 'they are'} in the way")

    def line_up(self) -> None:
        """Bring every car on the track to the line, with or without a driver, and leave it there."""
        if self.race.active:
            self.info("A race is already running")
            return
        if self.mapping:
            self.info("Wait for the track map to finish first")
            return
        self._drop_bots()
        cars = [c for c in self.cars.values() if c.connected and not c.on_charger and not c.off_track]
        if not cars:
            self.info("To line up, put a connected car on the track")
            return
        drivers = {p.car_id: p.name for p in self.players.values() if p.client and p.car_id}
        self.race.start([(c, drivers.get(c.id, "")) for c in cars], 0, only_line_up=True)

    # -- bots --------------------------------------------------------------------

    def _bots(self) -> list[Player]:
        return [p for p in self.players.values() if p.bot]

    def _add_bots(self, count, skill: str) -> None:
        """Give cars nobody wants to bots, for one race."""
        self._drop_bots()
        try:
            count = max(0, min(MAX_BOTS, int(count)))
        except (TypeError, ValueError, OverflowError):
            count = 0
        free = [c for c in self.cars.values() if c.connected and not c.on_charger and not c.low_battery
                and not c.off_track and self._driver_of(c.id) is None]
        if count > len(free):
            self.info(f"Only {len(free)} free car{'s' if len(free) != 1 else ''} for the bots")
        for name, car in zip(NAMES[:count], free):
            # A secret id, so no phone can pretend to be the bot.
            player = Player(id=f"bot-{secrets.token_hex(8)}", name=name, client=NoPhone(), car_id=car.id, guest=True,
                            bot=BotDriver(car.id, SKILLS.get(skill, SKILLS["medium"])))
            self.players[player.id] = player
        self._dirty = True

    def _drop_bot(self, player: Player) -> None:
        self._stop_player_car(player)
        self.players.pop(player.id, None)
        self._dirty = True

    def _drop_bots(self) -> None:
        for player in self._bots():
            self._drop_bot(player)

    def _drive_bots(self, now: float) -> None:
        """Let every bot look at the race and press its buttons."""
        bots = self._bots()
        if not bots:
            return
        if self.race.phase == IDLE:
            self._drop_bots()
            return
        # After the finish they roll on with the people still driving: a car
        # parked on a live track gets hit.
        people = any(p.throttle > 0 for p in self.players.values() if not p.bot)
        for player in bots:
            car, entry = self.cars.get(player.car_id), self.race.entries.get(player.car_id)
            racing = self.race.phase == RACING and entry is not None and not entry.dns
            if car is None or not car.connected or not (racing or (self.race.phase == RESULTS and people and not car.off_track)):
                self._set_throttle(player, 0.0, now)
                continue
            fighter = self.race.battle.fighters.get(car.id) if self.race.battle else None
            done = not racing or entry.finish_time is not None or (fighter is not None and fighter.out_at is not None)
            moves = player.bot.decide(View(
                now=now, since_go=now - (self.race.go_at or now), me=self.spots.get(car.id),
                others=[s for cid, s in self.spots.items() if cid != car.id],
                lap_mm=self.track.lap_mm if self.track else 0.0, blocked=self.blocked_lanes(),
                battle=self.race.battle if racing else None, done=done))
            self._set_throttle(player, moves.throttle, now)
            if moves.weapon:
                self._fire(player, moves.weapon, now)
            if moves.uturn or moves.lane:  # on its own: a slow radio mustn't hold up the drive loop
                asyncio.create_task(self._steer_bot(player, car, moves.lane))

    async def _steer_bot(self, player: Player, car: Car, lane: int) -> None:
        """One lane over, or (lane 0) turn round."""
        try:
            await (self._change_lane(player, car, lane) if lane else car.u_turn())
        except Exception as e:
            log.debug("%s: bot command failed: %s", car.name, e)

    async def _on_race_phase(self, phase: str) -> None:
        """Grid and countdown: zero every racer's throttle on their phone."""
        if phase == RACING:
            for car_id in self.race.entries:
                if car_id in self.trackers:
                    self.trackers[car_id].mark_start()  # a full lap from the grid counts
            return
        if phase == RESULTS:
            await self._record_results()
            return
        reasons = {GRID: "Lining up: your car is driving to the start line" if self.race.only_line_up
                   else "Race! Your car is driving to the grid", COUNTDOWN: "Countdown! Hands off the throttle"}
        if phase not in reasons:
            return
        for player in list(self.players.values()):
            if player.car_id and self.race.is_entrant(player.car_id):
                await self._force_stop(player, reasons[phase])

    async def _record_results(self) -> None:
        rows = [r for r in self.race.results if r["status"] != "dns"]
        for r in rows:
            player = self._driver_of(r["carId"])
            if player and not player.guest:
                self.records.race(player.id, player.name, r["place"] == 1 and len(rows) > 1, r["takedowns"] or 0)
                await self._tell_player(player)

    # -- track map -------------------------------------------------------------

    def _mapping_car(self, car_id: str) -> bool:
        return bool(self.mapping and car_id in self.mapping["carIds"])

    def _mapping_cars(self) -> list[Car]:
        return [c for c in self.cars.values() if c.connected and not c.delocalized and not c.low_battery and not c.on_charger]

    async def map_track(self) -> None:
        if self.mapping:
            self.info("Already mapping the track")
            return
        if self.race.active:
            self.info("Can't map the track during a race")
            return
        cars = self._mapping_cars()
        if not cars:
            self.info("To map the track, put a connected, charged car on it")
            return
        names = [c.name for c in cars]
        self.mapping = {"carIds": [c.id for c in cars],
                        "cars": names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]}
        self._dirty = True
        self._map_task = asyncio.create_task(self._map_run(cars), name="map-track")

    async def _cancel_mapping(self) -> None:
        task = self._map_task
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.info("Track mapping stopped")

    async def _map_run(self, cars: list[Car]) -> None:
        """Drive every car slowly round until one has done a clean lap, line to line.

        All of them move, at the same gentle speed, because a car parked
        anywhere on the track would be in the way of a single mapping car.
        The first clean lap, from whichever car, becomes the map.
        """
        s = self.settings
        for car in cars:
            self.trackers[car.id].recorder.clear()
            driver = self._driver_of(car.id)
            if driver:
                await self._force_stop(driver, "Mapping the track: the hub is driving your car for a lap")
        self.info(f"Mapping the track: {self.mapping['cars']} will drive a slow lap")
        driving = list(cars)
        last_uturn = {car.id: 0.0 for car in cars}
        try:
            await asyncio.gather(*(car.set_color("#00ffff", Effect.THROB, 25) for car in cars), return_exceptions=True)
            for car in cars:
                car.set_speed(s.map_speed, 800)
            started = time.monotonic()
            deadline = started + s.map_timeout
            lanes_sent = False
            while True:
                await asyncio.sleep(0.1)
                now = time.monotonic()
                if not lanes_sent and (all(c.calibrated for c in driving) or now - started > 3):
                    lanes_sent = True  # a lane each, so they don't bump
                    lanes = assign_lanes(driving)
                    await asyncio.gather(*(c.go_to_lane(lanes[c.id]) for c in driving), return_exceptions=True)
                for car in list(driving):
                    if not car.connected or car.off_track:
                        driving.remove(car)
                        if car.connected:
                            car.set_speed(0, s.brake)
                        self.info(f"{car.name} {'came off the track' if car.connected else 'disconnected'} while mapping")
                        continue
                    # Only the start/finish piece says which way is forwards: other
                    # pieces may be laid backwards (and an old map may be out of date).
                    on_start = car.piece in (protocol.PIECE_START, protocol.PIECE_FINISH)
                    if on_start and car.reading_backwards and now - last_uturn[car.id] > s.race.uturn_seconds:
                        last_uturn[car.id] = now
                        await car.u_turn()
                    laps = self.trackers[car.id].recorder.clean_laps()
                    if laps:
                        self._install_map(map_from_laps(laps[-1:]), f"mapped by {car.name}")
                        return
                if not driving:
                    raise MappingFailed("no car is still driving")
                if now > deadline:
                    seen = {seg.piece for c in cars for seg in self.trackers[c.id].recorder.segments}
                    seen |= {c.piece for c in cars}
                    if seen == {None}:
                        raise MappingFailed("no car reported a road piece: are they on the track?")
                    if protocol.PIECE_FINISH not in seen:
                        raise MappingFailed("never found the start/finish piece")
                    raise MappingFailed("couldn't drive one clean lap")
        except MappingFailed as e:
            self.info(f"Track mapping failed: {e}")
        finally:
            for car in cars:
                if car.connected:
                    car.set_speed(0, s.brake)
                    asyncio.create_task(car.set_color(car.color))
            self.mapping = None
            self._dirty = True

    def _learn_track(self, car: Car, tracker: CarTracker) -> None:
        """Passive mapping: two clean laps in a row by any car can (re)build the map."""
        if self.mapping or self.race.active:
            return
        laps = tracker.recorder.clean_laps()
        if len(laps) < 2:
            return
        candidate = map_from_laps(laps[-2:])
        if candidate is None or not candidate.closed:
            return
        if self.track is not None and not self.track.stale and candidate.signature() == self.track.signature():
            return
        changed = self.track is not None and candidate.signature() != self.track.signature()
        self._install_map(candidate, f"{'changed: re-mapped' if changed else 'learned'} from {car.name}'s laps")

    def _install_map(self, track: TrackMap | None, how: str) -> None:
        if track is None:
            self.info("Track mapping failed: the laps didn't agree")
            return
        self.track = track
        self.track_version += 1
        self._track_snapshot = track.snapshot()
        self._mismatches.clear()
        for tracker in self.trackers.values():
            tracker.set_map(track)
        save_map(track, self.settings.track_file)
        self.info(f"Track {how}: {track.describe()}")

    def _on_map_mismatch(self, car: Car, piece: int) -> None:
        if self.track is None or self.track.stale:
            return
        now = time.monotonic()
        recent = [t for t in self._mismatches.get(piece, []) if now - t < self.settings.mismatch_window] + [now]
        self._mismatches[piece] = recent
        if len(recent) < self.settings.mismatches_before_stale:
            return
        self.track.stale = True
        self._track_snapshot = {**self._track_snapshot, "stale": True}
        self.info(f"{car.name} is on a piece the map doesn't have ({piece}). Track changed? "
                  "Press Map track, or just drive two clean laps")

    # -- broadcasting ----------------------------------------------------------

    def info(self, text: str) -> None:
        log.info(text)
        self._emit({"kind": "info", "text": text})

    def _emit(self, event: dict) -> None:
        self._events.append({"type": "event", **event})
        self._dirty = True

    def snapshot(self) -> dict:
        cars = []
        now = time.monotonic()
        for car in self.cars.values():
            laps = self.laps[car.id]
            driver = self._driver_of(car.id)
            cars.append({
                **car.snapshot(),
                "track": self.trackers[car.id].progress(now, car.speed_now(now)),
                "reversed": self.trackers[car.id].backwards,
                "driver": driver.name if driver else None,
                "bot": bool(driver and driver.bot),
                "driverOnline": bool(driver and driver.client),
                "laps": laps.laps,
                "lastLap": laps.last_lap,
                "bestLap": laps.best_lap,
                "handicap": self.records.handicaps.get(car.id, 100),
            })
        key = track_key(self.track)
        return {
            "type": "state",
            "cars": cars,
            "scanning": self.scanning,
            "sim": bool(self.settings.sim_cars),
            "joinUrl": self.join_url,
            "maxSpeed": self.settings.max_speed,
            "speedLevels": SPEED_LEVELS,
            "speedLevel": next((k for k, v in SPEED_LEVELS.items() if v == self.settings.max_speed), None),
            "obstacles": list(self.obstacles.values()),
            "records": {"track": self.records.tracks.get(key) if key else None, "table": self.records.table(key)},
            "race": self.race.snapshot(now),
            "track": {
                "version": self.track_version,
                "map": self._track_snapshot,
                "mapping": self.mapping,
            },
        }

    async def _broadcast(self, message: dict) -> None:
        await asyncio.gather(*(c.send(message) for c in list(self.clients)), return_exceptions=True)

    async def _broadcast_loop(self) -> None:
        """Up to 10 state updates/sec, and at least one every 2s as a liveness signal."""
        last_sent = 0.0
        while True:
            await asyncio.sleep(0.1)
            events, self._events = self._events, []
            for event in events:
                await self._broadcast(event)
            now = time.monotonic()
            if self._dirty or now - last_sent > 2:
                self._dirty = False
                last_sent = now
                await self._broadcast(self.snapshot())

    async def _watchdog_loop(self) -> None:
        """Safety: a phone that goes quiet (locked, out of Wi-Fi) stops its car."""
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            for player in list(self.players.values()):
                if player.client and player.throttle > 0 and now - player.last_input > self.settings.deadman_seconds:
                    log.info("%s: no input, stopping car", player.name)
                    await self._force_stop(player, "Signal lost: car stopped")
                    self._dirty = True
                if player.disconnected_at and now - player.disconnected_at > self.settings.claim_grace_seconds:
                    del self.players[player.id]
                    self._dirty = True
