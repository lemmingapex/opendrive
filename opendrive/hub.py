"""The hub: cars, players, who drives what, and what everyone sees.

Transport-agnostic: clients are any object with `async send(dict)` and a
`role` / `player_id`; the web server owns the actual WebSockets.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from . import protocol
from .cars import BleCar, Car
from .race import LapCounter
from .racing import COUNTDOWN, GRID, Race, RaceSettings

log = logging.getLogger(__name__)

# Distinct, saturated colors: shown in the UI and on the car's engine LEDs.
PALETTE = ["#ff2d55", "#0a84ff", "#30d158", "#ffd60a", "#bf5af2", "#ff9f0a", "#64d2ff", "#ffffff"]


@dataclass
class Settings:
    max_speed: int = 1000  # mm/s at full throttle
    min_speed: int = 250  # mm/s at the bottom of the slider (below this cars stall)
    accel: int = 1200  # mm/s^2 when speeding up
    brake: int = 2500  # mm/s^2 when slowing down
    lane_h_speed: int = 600
    lane_h_accel: int = 6000
    flip_lanes: bool = False  # set if the lane buttons move the car the wrong way
    deadman_seconds: float = 1.0  # stop a car if its phone goes quiet this long
    claim_grace_seconds: float = 30.0  # keep a car reserved for a dropped phone
    scan_seconds: float = 5.0
    sim_cars: int = 0
    race: RaceSettings = field(default_factory=RaceSettings)


@dataclass
class Player:
    id: str
    name: str
    client: object | None = None
    car_id: str | None = None
    throttle: float = 0.0
    last_input: float = 0.0
    disconnected_at: float | None = None
    ignore_input_until: float = 0.0  # after a forced stop, drop in-flight throttle


class Hub:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.cars: dict[str, Car] = {}
        self.laps: dict[str, LapCounter] = {}
        self.players: dict[str, Player] = {}
        self.clients: set = set()
        self.scanning = False
        self.join_url = ""
        self._dirty = True
        self._events: list[dict] = []
        self._warned_low: set[str] = set()
        self._tasks: list[asyncio.Task] = []
        self.race = Race(self._emit, settings.race)
        self.race.on_phase = self._on_race_phase

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._broadcast_loop(), name="broadcast"),
            asyncio.create_task(self._watchdog_loop(), name="watchdog"),
        ]
        if self.settings.sim_cars:
            await self._add_sim_cars(self.settings.sim_cars)
        else:
            self._tasks.append(asyncio.create_task(self._maintenance_loop(), name="maintenance"))

    async def stop(self) -> None:
        self.race.abort()
        for task in self._tasks:
            task.cancel()
        cars = list(self.cars.values())
        log.info("Stopping and disconnecting %d car(s)...", len(cars))
        await asyncio.gather(*(asyncio.wait_for(car.disconnect(), 5) for car in cars), return_exceptions=True)

    # -- cars --------------------------------------------------------------------

    def _next_color(self) -> str:
        used = {car.color for car in self.cars.values()}
        return next((c for c in PALETTE if c not in used), PALETTE[len(self.cars) % len(PALETTE)])

    def _add_car(self, car: Car) -> None:
        same_name = sum(1 for c in self.cars.values() if c.name.split(" #")[0] == car.name)
        if same_name:
            car.name = f"{car.name} #{same_name + 1}"
        car.lane_h_speed = self.settings.lane_h_speed
        car.lane_h_accel = self.settings.lane_h_accel
        self.cars[car.id] = car
        self.laps[car.id] = LapCounter()
        self._dirty = True
        log.info("Found %s (%s)", car.name, car.id)

    async def _add_sim_cars(self, count: int) -> None:
        from .sim import SimCar

        models = [8, 9, 10, 11, 12, 16, 18, 19]
        for i in range(count):
            self._add_car(SimCar(i, models[i % len(models)], self._next_color(), self._on_car_event))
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
                car = BleCar(device, model, self._next_color(), self._on_car_event)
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
        if kind == "position":
            now = time.monotonic()
            self.race.on_position(car, msg["piece"], now)
            lap = self.laps[car.id].update(msg["piece"], now)
            # Racers get lap events from the race itself.
            if lap and lap["kind"] == "lap" and not (self.race.active and self.race.is_entrant(car.id)):
                driver = self._driver_of(car.id)
                self._emit({**lap, "carId": car.id, "car": car.name, "driver": driver.name if driver else None})
        elif kind == "transition":
            self.race.on_transition(car, time.monotonic())
        elif kind == "delocalized":
            self._emit({"kind": "offtrack", "carId": car.id, "car": car.name})
        elif kind == "vehicle_status" and msg["low_battery"] and car.id not in self._warned_low:
            self._warned_low.add(car.id)
            self._emit({"kind": "lowbattery", "carId": car.id, "car": car.name})
            self.info(f"{car.name} battery is low: charge it soon")
        elif kind == "vehicle_status" and not msg["low_battery"]:
            self._warned_low.discard(car.id)
        elif kind == "status" and msg["status"] == "disconnected" and car.want_connected:
            self.info(f"{car.name} lost connection, retrying...")
        self._dirty = True

    def _driver_of(self, car_id: str) -> Player | None:
        return next((p for p in self.players.values() if p.car_id == car_id), None)

    async def stop_all(self) -> None:
        self.race.abort()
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

    def _stop_player_car(self, player: Player) -> None:
        player.throttle = 0.0
        car = self.cars.get(player.car_id or "")
        if car and car.connected:
            car.set_speed(0, self.settings.brake)

    def _apply_throttle(self, player: Player) -> None:
        car = self.cars.get(player.car_id or "")
        if not car or not car.connected:
            return
        s = self.settings
        t = max(0.0, min(1.0, player.throttle))
        speed = 0 if t < 0.02 else round(s.min_speed + t * (s.max_speed - s.min_speed))
        car.set_speed(speed, s.accel if speed >= car.target_speed else s.brake)

    async def _tell_player(self, player: Player, **extra) -> None:
        if player.client:
            await player.client.send({"type": "you", "playerId": player.id, "name": player.name, "carId": player.car_id, **extra})

    async def handle(self, client, msg: dict) -> None:
        """Dispatch one message from a phone or the dashboard."""
        kind = msg.get("type")
        if kind == "hello":
            await self._hello(client, msg)
            return

        if kind == "raceStart":
            await self.start_race(msg.get("laps", 3))
            return
        if kind == "raceAbort":
            if self.race.active:
                await self.stop_all()
                self.info("Race aborted")
            return
        if kind == "raceEnd":
            self.race.end()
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

        if kind == "input":
            player.last_input = now
            if now < player.ignore_input_until:
                return
            try:
                throttle = float(msg.get("throttle", 0))
            except (TypeError, ValueError):
                throttle = 0.0
            player.throttle = throttle if 0.0 <= throttle <= 1.0 else 0.0  # also rejects NaN
            if player.car_id and not self.race.allow_throttle(player.car_id, player.throttle, now):
                return  # the race controls this car right now (grid, countdown, penalty)
            self._apply_throttle(player)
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
        try:
            if kind == "lane":
                direction = 1 if msg.get("dir", 1) > 0 else -1
                await car.change_lane(-direction if self.settings.flip_lanes else direction)
            elif kind == "uturn":
                await car.u_turn()
            elif kind == "identify":
                asyncio.create_task(car.identify())
        except Exception as e:
            log.warning("%s: command %s failed: %s", car.name, kind, e)
        self._dirty = True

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
        player.client = client
        player.disconnected_at = None
        player.throttle = 0.0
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
        if holder and holder is not player:
            await player.client.send({"type": "error", "message": f"{car.name} is taken by {holder.name}"})
            return
        if player.car_id and player.car_id != car_id:
            self._stop_player_car(player)
        player.car_id = car_id
        player.throttle = 0.0
        await self._tell_player(player)
        self._dirty = True
        if not car.connected and await self._try_connect(car) is False:
            return
        asyncio.create_task(car.identify())

    # -- race mode -------------------------------------------------------------

    async def start_race(self, laps) -> None:
        if self.race.active:
            self.info("A race is already running")
            return
        try:
            laps = max(1, min(50, int(laps)))
        except (TypeError, ValueError):
            laps = 3
        entrants = []
        for player in self.players.values():
            car = self.cars.get(player.car_id or "")
            if player.client and car and car.connected:
                entrants.append((car, player.name))
        if not entrants:
            self.info("To race, at least one player needs to pick a connected car")
            return
        self.race.start(entrants, laps)
        self.info(f"Race: {laps} lap{'s' if laps != 1 else ''}, {len(entrants)} car{'s' if len(entrants) != 1 else ''}. Lining up!")

    async def _on_race_phase(self, phase: str) -> None:
        """Grid and countdown: zero every racer's throttle on their phone."""
        reasons = {GRID: "Race! Your car is driving to the grid", COUNTDOWN: "Countdown! Hands off the throttle"}
        if phase not in reasons:
            return
        for player in list(self.players.values()):
            if player.car_id and self.race.is_entrant(player.car_id):
                await self._force_stop(player, reasons[phase])

    # -- broadcasting ----------------------------------------------------------

    def info(self, text: str) -> None:
        log.info(text)
        self._emit({"kind": "info", "text": text})

    def _emit(self, event: dict) -> None:
        self._events.append({"type": "event", **event})
        self._dirty = True

    def snapshot(self) -> dict:
        cars = []
        for car in self.cars.values():
            laps = self.laps[car.id]
            driver = self._driver_of(car.id)
            cars.append({
                **car.snapshot(),
                "driver": driver.name if driver else None,
                "driverOnline": bool(driver and driver.client),
                "laps": laps.laps,
                "lastLap": laps.last_lap,
                "bestLap": laps.best_lap,
            })
        return {
            "type": "state",
            "cars": cars,
            "scanning": self.scanning,
            "sim": bool(self.settings.sim_cars),
            "joinUrl": self.join_url,
            "maxSpeed": self.settings.max_speed,
            "race": self.race.snapshot(time.monotonic()),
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
