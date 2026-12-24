"""Computer drivers, to fill the grid when there are more cars than people.

A bot is an ordinary player without a phone. The hub asks each `BotDriver`
what to do 20 times a second and handles the answer exactly like a phone's
input, so bots get no special powers: the same speed limits, energy, jump
start rules and safety stops apply.

Everything here is decisions on plain numbers: no cars, no network.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .battle import WEAPONS, Battle
from .cars import LANE_OFFSETS
from .driving import Spot, ahead_mm

NAMES = ("Bolt", "Ziggy", "Turbo")
MAX_BOTS = len(NAMES)

CRUISE = 0.3  # throttle after the race is over for it
CLEAR_MM = 320.0  # don't cut in front of, or onto, a car closer than this
UTURN_SECONDS = 3.0  # a U-turn often fails: give it time before trying again


@dataclass(frozen=True)
class Skill:
    name: str
    pace: float  # throttle on average...
    wobble: float  # ...give or take this much
    reaction: float  # seconds after green, about
    shot_seconds: float  # between shots
    blind_shots: float  # chance to shoot with nobody in its sights
    lane_seconds: float  # between lane changes it wants to make
    alertness: float  # chance to notice a mine in its lane


SKILLS = {
    "easy": Skill("Easy", 0.62, 0.10, 0.9, 2.2, 0.35, 3.5, 0.3),
    "medium": Skill("Medium", 0.80, 0.07, 0.5, 1.2, 0.12, 2.0, 0.65),
    "hard": Skill("Hard", 0.97, 0.03, 0.25, 0.7, 0.0, 1.0, 0.95),
}


@dataclass
class View:
    """What a bot can see: no more than a person watching the track and the dashboard."""

    now: float
    since_go: float  # seconds since the green light
    me: Spot | None  # None: no map, or the hub lost the car
    others: list[Spot] = field(default_factory=list)
    lap_mm: float = 0.0
    blocked: set[int] = field(default_factory=set)  # lanes with a dead car in them
    battle: Battle | None = None  # None: no weapons (any more)
    done: bool = False  # finished, or out


@dataclass
class Moves:
    throttle: float = 0.0
    lane: int = 0  # -1 = the car's own left, 1 = right
    uturn: bool = False
    weapon: str | None = None


class BotDriver:
    def __init__(self, car_id: str, skill: Skill, rng: random.Random | None = None):
        self.car_id = car_id
        self.skill = skill
        self.rng = rng or random.Random()
        self.reaction = skill.reaction * self.rng.uniform(0.7, 1.4)
        self._pace, self._pace_until = skill.pace, 0.0
        self._lane_at = self._shot_at = self._blind_at = self._special_at = self._uturn_at = 0.0  # not before then
        self._wander_at: float | None = None
        self._mines: dict[int, bool] = {}  # mine id -> did it notice?

    def decide(self, v: View) -> Moves:
        if v.since_go < self.reaction:
            return Moves()
        if v.now >= self._pace_until:
            self._pace_until = v.now + self.rng.uniform(1.0, 3.0)
            self._pace = max(0.2, min(1.0, self.skill.pace + self.rng.uniform(-1, 1) * self.skill.wobble))
        moves = Moves(throttle=CRUISE if v.done else self._pace)
        if v.me is None:
            return moves
        if not v.me.forward:
            if v.now >= self._uturn_at:
                moves.uturn = self._uturn_at > 0  # seen backwards twice, seconds apart: it's no misread
                self._uturn_at = v.now + UTURN_SECONDS
            return moves
        self._uturn_at = 0.0
        moves.lane = self._lane(v)
        if v.battle and not v.done:
            moves.weapon = self._weapon(v)
        return moves

    # -- lanes -------------------------------------------------------------------

    def _lane(self, v: View) -> int:
        """Which way to change lanes now (0 = stay), for the most pressing reason."""
        me, lanes = v.me, range(len(LANE_OFFSETS))
        if v.now < self._lane_at:
            return 0
        danger = self._danger(v)
        ways = [d for d in (-1, 1) if me.lane + d in lanes and self._clear(v, me.lane + d)
                and me.lane + d not in danger]
        self.rng.shuffle(ways)
        way = 0
        if ways:
            if me.lane in danger or self._stuck_behind(v):
                way = ways[0]
            else:
                goal = self._goal(v)
                if goal is not None and goal != me.lane:
                    way = 1 if goal > me.lane else -1
                    way = way if way in ways else 0
        if way:
            self._lane_at = v.now + (0.8 if me.lane in danger else self.skill.lane_seconds)
        return way

    def _danger(self, v: View) -> set[int]:
        """Lanes with a mine coming up that it noticed, or a dead car."""
        reach = 250.0 + v.me.speed  # about a second away
        lanes = set(v.blocked)
        for m in v.battle.mines if v.battle else ():
            if (m.mm - v.me.mm) % v.lap_mm <= reach:
                if m.id not in self._mines:
                    self._mines[m.id] = self.rng.random() < self.skill.alertness
                if self._mines[m.id]:
                    lanes.add(m.lane)
        return lanes

    def _clear(self, v: View, lane: int) -> bool:
        for o in v.others:
            if o.lane == lane:
                gap = ahead_mm(v.me, o, v.lap_mm)
                if min(gap, v.lap_mm - gap) < CLEAR_MM:
                    return False
        return lane not in v.blocked

    def _stuck_behind(self, v: View) -> bool:
        return any(o.lane == v.me.lane and ahead_mm(v.me, o, v.lap_mm) < 450 and o.speed < v.me.speed + 40
                   for o in v.others)

    def _goal(self, v: View) -> int | None:
        """A lane worth being in: a power zone when it's low, else behind somebody to shoot at."""
        if v.battle and not v.done:
            f = v.battle.fighters.get(self.car_id)
            if f and (f.energy < 50 or f.hp < 60):
                near = [(d, z.lane) for z in v.battle.zones if z.active
                        and 300 < (d := (z.mm - v.me.mm) % v.lap_mm) < 1500]
                if near:
                    return min(near)[1]
            prey = [(d, o.lane) for o in v.others if (d := ahead_mm(v.me, o, v.lap_mm)) < 1300]
            if prey:
                lane = min(prey)[1]
                return lane if abs(lane - v.me.lane) > 1 else None  # a blaster reaches one lane over
        if self._wander_at is None or v.now >= self._wander_at:
            first, self._wander_at = self._wander_at is None, v.now + self.rng.uniform(6.0, 14.0)
            return None if first else self.rng.randrange(len(LANE_OFFSETS))
        return None

    # -- weapons -----------------------------------------------------------------

    def _weapon(self, v: View) -> str | None:
        """The blaster whenever there's somebody to hit; now and then something special."""
        f = v.battle.fighters.get(self.car_id)
        if f is None or not f.fighting:
            return None
        weapon = None
        if v.now >= self._special_at:
            self._special_at = v.now + 3 * self.skill.shot_seconds * self.rng.uniform(0.6, 1.5)
            weapon = self._special(v, f)
        if weapon is None and v.now >= self._shot_at:
            if v.battle.in_sights(self.car_id, v.now):
                weapon = "blaster"
            elif v.now >= self._blind_at:
                self._blind_at = v.now + self.skill.shot_seconds
                weapon = "blaster" if self.rng.random() < self.skill.blind_shots else None
        if weapon is None or f.energy < WEAPONS[weapon]["energy"]:
            return None
        self._shot_at = v.now + self.skill.shot_seconds * self.rng.uniform(0.6, 1.5)
        return weapon

    def _special(self, v: View, f) -> str | None:
        chance = self.rng.random()
        gaps = [(ahead_mm(v.me, o, v.lap_mm), o) for o in v.others]
        near = [o for gap, o in gaps if min(gap, v.lap_mm - gap) < v.battle.settings.emp_range * 0.8]
        behind = [o for gap, o in gaps if v.lap_mm - gap < 1000]
        if v.now < f.hit_until and f.hp < 60 and chance < 0.5:
            return "shield"
        if f.energy >= 80 and near and chance < 0.25:
            return "emp"
        if f.energy >= 60 and any(o.lane == v.me.lane for o in behind) and chance < 0.5:
            return "mine"
        if f.energy >= 90 and chance < 0.3:
            return "boost"
        return None
