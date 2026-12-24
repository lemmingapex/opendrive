"""Battle: weapons, health and energy, with physical consequences.

A Battle runs alongside a race (see racing.py). Every tick the hub tells it
where each car is on the track map (`Spot`s); drivers fire through
`action()`. What a hit does to the real car comes out of two methods the
hub reads all the time:

- `speed_effect(car)`: a multiplier and a cap for the car's speed. Effects
  only ever change the speed the *driver* asked for: a car whose driver lets
  go of the throttle always stops.
- `light(car)`: what its engine lights should show (None = its own color).

Nothing here stops a car dead: a parked car on a live track gets rammed, so
even a knocked-out car crawls along in its lane.

Everything is measured in mm along the lap, so it needs the track map.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Callable

from .driving import Spot, ahead_mm
from .protocol import Effect

HP = 100
ENERGY = 100.0

# What the phones show, and what the numbers mean. Distances in mm.
WEAPONS = {
    "blaster": {"name": "Blaster", "icon": "🔫", "energy": 12, "cooldown": 0.4},
    "mine": {"name": "Mine", "icon": "💣", "energy": 35, "cooldown": 1.0},
    "tractor": {"name": "Tractor", "icon": "🧲", "energy": 10, "cooldown": 0.5, "hold": True},
    "emp": {"name": "EMP", "icon": "⚡", "energy": 60, "cooldown": 2.0},
    "shield": {"name": "Shield", "icon": "🛡️", "energy": 30, "cooldown": 3.0},
    "boost": {"name": "Boost", "icon": "🚀", "energy": 25, "cooldown": 2.0},
}


@dataclass
class BattleSettings:
    energy_regen: float = 12.0  # per second
    crawl_speed: int = 320  # mm/s for knocked-out and zapped cars: just above where cars stall

    blaster_range: float = 900.0  # about 1.5 pieces
    blaster_damage: int = 10
    blaster_slow: float = 0.6
    blaster_slow_seconds: float = 0.6

    mine_damage: int = 25
    mine_spin_seconds: float = 1.0
    mine_arm_seconds: float = 3.0  # its owner can't hit it until then
    mine_life: float = 60.0
    mines_each: int = 2

    tractor_range: float = 1200.0
    tractor_drain: float = 22.0  # energy per second while it's pulling
    tractor_slow: float = 0.7
    tractor_draft: float = 1.15

    emp_range: float = 700.0
    emp_seconds: float = 1.5
    emp_damage: int = 5

    shield_seconds: float = 3.0
    boost_factor: float = 1.3
    boost_seconds: float = 2.0

    knockout_seconds: float = 4.0
    safe_seconds: float = 2.0  # untouchable after coming back
    lives: int = 3  # last car standing only
    sudden_death_seconds: float = 60.0  # last car standing: from then on, hits do more damage
    sudden_death_factor: float = 2.5
    sudden_death_reach: float = 100.0  # and blasters reach this much further every second (mm), up to the whole lap

    zones: int = 2
    zone_energy: float = 50.0
    zone_hp: int = 15
    zone_respawn: float = 6.0


@dataclass
class Fighter:
    car_id: str
    driver: str
    lives: int | None = None  # None = endless
    hp: int = HP
    energy: float = ENERGY
    takedowns: int = 0
    knockouts: int = 0
    out_at: float | None = None  # out of the battle for good
    done: bool = False  # finished the race: can't shoot or be shot
    down_until: float = 0.0  # knocked out
    is_down: bool = False
    safe_until: float = 0.0
    slow_until: float = 0.0
    spin_until: float = 0.0
    emp_until: float = 0.0
    shield_until: float = 0.0
    boost_until: float = 0.0
    hit_until: float = 0.0  # red flash
    charged_until: float = 0.0  # green flash after a power zone
    tractor_on: bool = False
    pulling: str | None = None  # car caught in this car's tractor beam
    pulled_by: str | None = None

    def __post_init__(self):
        self.ready_at: dict[str, float] = {}

    @property
    def fighting(self) -> bool:
        return self.out_at is None and not self.done and not self.is_down


@dataclass
class Mine:
    id: int
    owner: str
    mm: float
    lane: int
    armed_for_owner_at: float
    expires_at: float


@dataclass
class Zone:
    id: int
    mm: float = 0.0
    lane: int = 0
    active: bool = False
    respawn_at: float = 0.0


class Battle:
    def __init__(self, fighters: list[tuple[str, str]], emit: Callable[[dict], None], *,
                 lives: bool = False, settings: BattleSettings | None = None, rng: random.Random | None = None):
        self.settings = settings or BattleSettings()
        self.emit = emit
        self.rng = rng or random.Random()
        self.has_lives = lives
        self.fighters = {cid: Fighter(cid, driver, self.settings.lives if lives else None) for cid, driver in fighters}
        self.mines: list[Mine] = []
        self.zones = [Zone(i) for i in range(self.settings.zones)]
        self.spots: dict[str, Spot] = {}
        self.lap_mm = 0.0
        self._last_tick: float | None = None
        self._started_at: float | None = None
        self.sudden_death = False
        self._sudden_death_at = 0.0
        self._next_id = 0

    # -- queries ---------------------------------------------------------------

    def alive(self) -> list[Fighter]:
        return [f for f in self.fighters.values() if f.out_at is None]

    def ranking(self) -> list[Fighter]:
        """Last car standing order: who's still in, then who lasted longest."""
        return sorted(self.fighters.values(), key=lambda f: (
            f.out_at is not None, -(f.out_at or 0.0), -(f.lives or 0), -f.hp, -f.takedowns))

    def speed_effect(self, car_id: str, now: float) -> tuple[float, float | None]:
        """(multiplier, cap in mm/s or None) for the speed the driver asks for."""
        f = self.fighters.get(car_id)
        if f is None or f.done or f.out_at is not None:
            return 1.0, None
        s = self.settings
        if f.is_down or now < f.spin_until or now < f.emp_until:
            return 1.0, s.crawl_speed
        factor = 1.0
        if now < f.slow_until:
            factor *= s.blaster_slow
        if f.pulled_by:
            factor *= s.tractor_slow
        if now < f.boost_until:
            factor *= s.boost_factor
        elif f.pulling:
            factor *= s.tractor_draft
        return factor, None

    def light(self, car_id: str, now: float) -> tuple[str, Effect, int] | None:
        f = self.fighters.get(car_id)
        if f is None or f.done or f.out_at is not None:
            return None
        if f.is_down:
            return "#ff0000", Effect.THROB, 15
        if now < f.hit_until or now < f.spin_until:
            return "#ff0000", Effect.THROB, 60
        if now < f.emp_until:
            return "#4060ff", Effect.THROB, 80
        if now < f.shield_until or now < f.safe_until:
            return "#ffffff", Effect.THROB, 30  # pulsing: a silver car is always white
        if now < f.charged_until:
            return "#00ff40", Effect.STEADY, 0
        return None

    # -- the clock -------------------------------------------------------------

    def tick(self, now: float, spots: dict[str, Spot], lap_mm: float) -> None:
        """Move the battle on. `spots` holds only cars whose position is known."""
        dt = 0.0 if self._last_tick is None else min(0.5, now - self._last_tick)
        self._last_tick = now
        before, self.spots, self.lap_mm = self.spots, spots, lap_mm
        self._started_at = self._started_at or now
        if self.has_lives and not self.sudden_death and now - self._started_at >= self.settings.sudden_death_seconds:
            self.sudden_death = True
            self._sudden_death_at = now
            self.emit({"kind": "suddendeath"})
        for f in self.fighters.values():
            f.energy = min(ENERGY, f.energy + self.settings.energy_regen * dt)
            if f.is_down and now >= f.down_until:
                f.is_down = False
                f.hp, f.energy = HP, ENERGY
                f.safe_until = now + self.settings.safe_seconds
                self.emit({"kind": "respawn", "carId": f.car_id, "driver": f.driver})
        self._pull(now, dt)
        self.mines = [m for m in self.mines if now < m.expires_at]
        for z in self.zones:
            if not z.active and now >= z.respawn_at and lap_mm:
                self._place_zone(z)
        for f in self.fighters.values():
            a, b = before.get(f.car_id), spots.get(f.car_id)
            if a and b and f.fighting:
                self._drive_over(f, a, b, now)

    def _drive_over(self, f: Fighter, a: Spot, b: Spot, now: float) -> None:
        moved = ahead_mm(a, b, self.lap_mm)
        if a.forward != b.forward or moved > 500:
            return  # turned round, or its position was corrected: not a drive-over
        for m in list(self.mines):
            if m.lane != b.lane or (m.owner == f.car_id and now < m.armed_for_owner_at):
                continue
            if 0 < self._ahead(a, m.mm) <= moved:
                self.mines.remove(m)
                self._hit(f, m.owner, "mine", self.settings.mine_damage, now)
        for z in self.zones:
            if z.active and z.lane == b.lane and 0 < self._ahead(a, z.mm) <= moved and f.fighting:
                z.active = False
                z.respawn_at = now + self.settings.zone_respawn
                f.energy = min(ENERGY, f.energy + self.settings.zone_energy)
                f.hp = min(HP, f.hp + self.settings.zone_hp)
                f.charged_until = now + 0.6
                self.emit({"kind": "pickup", "carId": f.car_id, "driver": f.driver})

    def _ahead(self, a: Spot, mm: float) -> float:
        return ((mm - a.mm) if a.forward else (a.mm - mm)) % self.lap_mm

    def _place_zone(self, z: Zone) -> None:
        z.mm = self.rng.uniform(0.0, self.lap_mm)
        others = {o.lane for o in self.zones if o.active and o is not z}
        z.lane = self.rng.choice([n for n in range(4) if n not in others])
        z.active = True

    # -- weapons ---------------------------------------------------------------

    def action(self, car_id: str, weapon: str, now: float, on: bool = True) -> bool:
        """A driver pressed (or, for hold weapons, released) a weapon button."""
        f, spec = self.fighters.get(car_id), WEAPONS.get(weapon)
        if f is None or spec is None:
            return False
        if weapon == "tractor" and not on:
            self._let_go(f)
            return True
        if not on or not f.fighting or now < f.emp_until or now < f.ready_at.get(weapon, 0.0):
            return False
        if f.energy < spec["energy"] or car_id not in self.spots:
            return False
        f.energy -= spec["energy"]
        f.ready_at[weapon] = now + spec["cooldown"]
        f.safe_until = 0.0  # shooting ends the protection after a comeback
        getattr(self, f"_fire_{weapon}")(f, self.spots[car_id], now)
        return True

    def _targets(self, f: Fighter, now: float) -> list[tuple[float, Fighter, Spot]]:
        """Every car that can be hit, nearest ahead first."""
        me = self.spots.get(f.car_id)
        if me is None:
            return []
        out = []
        for o in self.fighters.values():
            spot = self.spots.get(o.car_id)
            if o is not f and spot and o.fighting and now >= o.safe_until:
                out.append((ahead_mm(me, spot, self.lap_mm), o, spot))
        return sorted(out, key=lambda t: t[0])

    def blaster_range(self, now: float) -> float:
        """Two evenly matched cars can circle a big track for minutes without
        getting near each other, so in sudden death nowhere stays out of reach."""
        s = self.settings
        grown = s.sudden_death_reach * (now - self._sudden_death_at) if self.sudden_death else 0.0
        return s.blaster_range + grown

    def in_sights(self, car_id: str, now: float) -> Fighter | None:
        """Who a blaster shot would hit right now: the nearest car ahead, at most a lane over."""
        f, me, reach = self.fighters[car_id], self.spots.get(car_id), self.blaster_range(now)
        return next((o for d, o, spot in self._targets(f, now) if d <= reach and abs(spot.lane - me.lane) <= 1), None)

    def _fire_blaster(self, f: Fighter, me: Spot, now: float) -> None:
        s = self.settings
        target = self.in_sights(f.car_id, now)
        self.emit({"kind": "shot", "weapon": "blaster", "carId": f.car_id, "target": target.car_id if target else None})
        if target and self._hit(target, f.car_id, "blaster", s.blaster_damage, now):
            target.slow_until = now + s.blaster_slow_seconds

    def _fire_mine(self, f: Fighter, me: Spot, now: float) -> None:
        s = self.settings
        mine_count = [m for m in self.mines if m.owner == f.car_id]
        if len(mine_count) >= s.mines_each:
            self.mines.remove(mine_count[0])
        self._next_id += 1
        self.mines.append(Mine(self._next_id, f.car_id, me.mm % self.lap_mm, me.lane,
                               now + s.mine_arm_seconds, now + s.mine_life))
        self.emit({"kind": "shot", "weapon": "mine", "carId": f.car_id, "target": None})

    def _fire_tractor(self, f: Fighter, me: Spot, now: float) -> None:
        f.tractor_on = True
        self._pull(now, 0.0)
        self.emit({"kind": "shot", "weapon": "tractor", "carId": f.car_id, "target": f.pulling})

    def _fire_emp(self, f: Fighter, me: Spot, now: float) -> None:
        s = self.settings
        self.emit({"kind": "shot", "weapon": "emp", "carId": f.car_id, "target": None})
        for d, o, _ in self._targets(f, now):
            if min(d, self.lap_mm - d) <= s.emp_range and self._hit(o, f.car_id, "emp", s.emp_damage, now):
                o.emp_until = now + s.emp_seconds
                self._let_go(o)

    def _fire_shield(self, f: Fighter, me: Spot, now: float) -> None:
        f.shield_until = now + self.settings.shield_seconds
        self.emit({"kind": "shot", "weapon": "shield", "carId": f.car_id, "target": None})

    def _fire_boost(self, f: Fighter, me: Spot, now: float) -> None:
        f.boost_until = now + self.settings.boost_seconds
        self.emit({"kind": "shot", "weapon": "boost", "carId": f.car_id, "target": None})

    def _pull(self, now: float, dt: float) -> None:
        """Tractor beams: who is pulling whom right now, and what it costs."""
        for f in self.fighters.values():
            f.pulled_by = None
        for f in self.fighters.values():
            f.pulling = None
            if not f.tractor_on:
                continue
            f.energy -= self.settings.tractor_drain * dt
            if f.energy <= 0 or not f.fighting or now < f.emp_until:
                f.energy = max(0.0, f.energy)
                self._let_go(f)
                continue
            me = self.spots.get(f.car_id)
            for d, o, spot in self._targets(f, now):
                if me and d <= self.settings.tractor_range and spot.lane == me.lane and now >= o.shield_until:
                    f.pulling, o.pulled_by = o.car_id, f.car_id
                    break

    def _let_go(self, f: Fighter) -> None:
        f.tractor_on = False
        if f.pulling and f.pulling in self.fighters:
            self.fighters[f.pulling].pulled_by = None
        f.pulling = None

    # -- damage ----------------------------------------------------------------

    def _hit(self, target: Fighter, by_id: str, weapon: str, damage: int, now: float) -> bool:
        """Returns whether the hit landed (a shield soaks up one hit)."""
        if not target.fighting or now < target.safe_until:
            return False
        shielded = now < target.shield_until
        if self.sudden_death:
            damage = round(damage * self.settings.sudden_death_factor)
        if shielded:
            target.shield_until = 0.0
        else:
            target.hp -= damage
            target.hit_until = now + 0.5
            if weapon == "mine":
                target.spin_until = now + self.settings.mine_spin_seconds
        by = self.fighters.get(by_id)
        self.emit({"kind": "hit", "weapon": weapon, "carId": target.car_id, "driver": target.driver, "byCar": by_id,
                   "by": by.driver if by else None, "damage": 0 if shielded else damage, "shielded": shielded})
        if target.hp <= 0:
            self._knock_out(target, by if by is not target else None, weapon, now)
        return not shielded

    def _knock_out(self, f: Fighter, by: Fighter | None, weapon: str, now: float) -> None:
        f.hp = 0
        f.is_down = True
        f.down_until = now + self.settings.knockout_seconds
        f.knockouts += 1
        f.boost_until = f.slow_until = f.emp_until = f.spin_until = 0.0
        self._let_go(f)
        if by:
            by.takedowns += 1
            if by.fighting:  # the prize: a full recharge
                by.energy = ENERGY
                by.hp = min(HP, by.hp + 30)
        if f.lives is not None:
            f.lives -= 1
        self.emit({"kind": "takedown", "weapon": weapon, "carId": f.car_id, "driver": f.driver,
                   "byCar": by.car_id if by else None, "by": by.driver if by else None, "lives": f.lives})
        if f.lives == 0:
            self.eliminate(f.car_id, now)

    def eliminate(self, car_id: str, now: float) -> None:
        """Out for good: no lives left, or its car is gone."""
        f = self.fighters.get(car_id)
        if f is None or f.out_at is not None:
            return
        f.out_at = now
        f.is_down = False
        self._let_go(f)
        self.emit({"kind": "out", "carId": car_id, "driver": f.driver, "left": len(self.alive())})

    def finish(self, car_id: str) -> None:
        """Crossed the finish line: put the weapons away for the victory lap."""
        f = self.fighters.get(car_id)
        if f:
            f.done = True
            self._let_go(f)

    # -- reporting ---------------------------------------------------------------

    def fighter_snapshot(self, car_id: str, now: float) -> dict:
        f = self.fighters[car_id]
        aim = self.in_sights(car_id, now) if f.fighting else None
        return {
            "aim": aim.driver if aim else None,
            "hp": max(0, f.hp),
            "energy": round(f.energy),
            "takedowns": f.takedowns,
            "lives": f.lives,
            "down": round(f.down_until - now, 1) if f.is_down else 0,
            "out": f.out_at is not None,
            "done": f.done,
            "shield": now < f.shield_until,
            "safe": now < f.safe_until,
            "boost": now < f.boost_until,
            "zapped": now < f.emp_until,
            "pulling": f.pulling,
            "pulledBy": f.pulled_by,
        }

    def snapshot(self) -> dict:
        return {
            "suddenDeath": self.sudden_death,
            "mines": [{"id": m.id, "owner": m.owner, "mm": round(m.mm), "lane": m.lane} for m in self.mines],
            "zones": [{"id": z.id, "mm": round(z.mm), "lane": z.lane} for z in self.zones if z.active],
            "weapons": {k: {"name": w["name"], "icon": w["icon"], "energy": w["energy"]} for k, w in WEAPONS.items()},
        }
