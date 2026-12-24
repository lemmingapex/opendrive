"""Computer drivers: their decisions on plain numbers, then whole races in the simulator."""

import asyncio
import random
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from opendrive.battle import Battle, BattleSettings, Mine
from opendrive.bots import CRUISE, SKILLS, BotDriver, Skill, View
from opendrive.driving import Spot
from opendrive.hub import Settings
from opendrive.racing import RaceSettings
from opendrive.server import HUB, make_app
from opendrive.sim import SIM_LAYOUT
from opendrive.track import TrackMap

LAP = 6000.0
SHARP = Skill("Sharp", 0.8, 0.0, 0.2, 0.1, 0.0, 0.5, 1.0)  # never misses a thing


class BotDecisionTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.bot = BotDriver("me", SHARP, random.Random(3))
        self.battle = Battle([("me", "Bolt"), ("you", "Ana")], lambda e: None, settings=BattleSettings(zones=0))

    def view(self, lane=1, others=(), battle=None, **kw):
        me = Spot(0.0, lane, kw.pop("forward", True), 800)
        others = [Spot(mm, n, True, speed) for mm, n, speed in others]
        if battle:
            battle.tick(self.now, {"me": me, **({"you": others[0]} if others else {})}, LAP)
        return View(now=self.now, since_go=kw.pop("since_go", 10.0), me=me, others=others, lap_mm=LAP, battle=battle, **kw)

    def lanes_over(self, seconds=5, **kw):
        out = []
        for _ in range(seconds * 20):
            self.now += 0.05
            out.append(self.bot.decide(self.view(**kw)).lane)
        return [n for n in out if n]

    def test_waits_for_green_and_its_reaction_time(self):
        self.assertEqual(self.bot.decide(self.view(since_go=0.0)).throttle, 0)
        self.assertEqual(self.bot.decide(self.view(since_go=2.0)).throttle, SHARP.pace)
        self.assertEqual(self.bot.decide(self.view(done=True)).throttle, CRUISE)

    def test_moves_out_of_the_way_of_a_mine_but_not_onto_another_car(self):
        self.battle.mines.append(Mine(1, "you", 700.0, 1, 0.0, 1e9))
        moves = self.lanes_over(1, others=[(100, 0, 800)], battle=self.battle)
        self.assertEqual(set(moves), {1})  # lane 0 is taken

    def test_overtakes_a_slower_car_and_keeps_out_of_blocked_lanes(self):
        self.assertEqual(set(self.lanes_over(1, others=[(350, 1, 400)], blocked={2})), {-1})

    def test_stays_put_when_boxed_in_or_at_the_edge(self):
        self.assertEqual(self.lanes_over(1, others=[(350, 1, 400), (50, 0, 800), (50, 2, 800)]), [])
        self.assertEqual(set(self.lanes_over(1, lane=0, others=[(350, 0, 400)])), {1})

    def test_moves_over_for_a_shot_and_fires_when_it_would_hit(self):
        far_lane = [(500, 3, 800)]
        self.assertEqual(set(self.lanes_over(1, others=far_lane, battle=self.battle)), {1})
        self.now += 1
        self.assertNotEqual(self.bot.decide(self.view(others=far_lane, battle=self.battle)).weapon, "blaster")
        self.now += 1
        for f in self.battle.fighters.values():
            f.energy = 50.0
        self.assertEqual(self.bot.decide(self.view(lane=2, others=far_lane, battle=self.battle)).weapon, "blaster")

    def test_turns_round_only_when_it_keeps_going_backwards(self):
        self.assertFalse(self.bot.decide(self.view(forward=False)).uturn)
        self.assertFalse(self.bot.decide(self.view(forward=False)).uturn)
        self.now += 3.1
        self.assertTrue(self.bot.decide(self.view(forward=False)).uturn)
        self.assertFalse(self.bot.decide(self.view(forward=False)).uturn)

    def test_drives_without_a_map(self):
        v = View(now=self.now, since_go=5.0, me=None)
        self.assertEqual(self.bot.decide(v).throttle, SHARP.pace)

    def test_better_bots_are_faster_and_quicker(self):
        easy, medium, hard = (SKILLS[k] for k in ("easy", "medium", "hard"))
        self.assertLess(easy.pace, medium.pace)
        self.assertLess(medium.pace, hard.pace)
        self.assertGreater(easy.reaction, medium.reaction)
        self.assertGreater(medium.reaction, hard.reaction)


class BotSimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        race = RaceSettings(grid_speed=700, beat_seconds=0.2, finish_timeout=8, battle=BattleSettings(sudden_death_seconds=5))
        self.app = make_app(Settings(sim_cars=4, race=race), "http://test/")
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hub = self.app[HUB]
        await asyncio.sleep(0.5)
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")

    async def asyncTearDown(self):
        await self.client.close()

    async def person(self, car_id, throttle=0.0):
        """A phone in car_id. Returns (websocket, a list to change the throttle in)."""
        ws = await self.client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "role": "controller", "playerId": "ana", "name": "Ana"})
        await ws.send_json({"type": "claim", "carId": car_id})
        hold = [throttle]

        async def send():
            while not ws.closed:
                await ws.send_json({"type": "input", "throttle": hold[0]})
                await asyncio.sleep(0.1)

        async def drain():
            async for _ in ws:
                pass

        for coro in (send(), drain()):
            self.addAsyncCleanup(asyncio.wait, {t := asyncio.create_task(coro)}, timeout=1)
            self.addCleanup(t.cancel)
        await asyncio.sleep(0.3)
        return ws, hold

    async def until(self, check, seconds, what):
        deadline = time.monotonic() + seconds
        while not check():
            if time.monotonic() > deadline:
                self.fail(f"timed out: {what}")
            await asyncio.sleep(0.02)

    async def test_bots_fill_the_grid_race_and_give_the_cars_back(self):
        ws, hold = await self.person("sim-1")
        await ws.send_json({"type": "raceStart", "laps": 2, "mode": "battle", "bots": 2, "skill": "hard"})
        await self.until(lambda: self.hub.race.phase == "racing", 25, "race start")
        self.assertEqual(sorted(e.driver for e in self.hub.race.entries.values()), ["Ana", "Bolt", "Ziggy"])
        self.assertEqual(sum(c["bot"] for c in self.hub.snapshot()["cars"]), 2)
        hold[0] = 0.8
        await self.until(lambda: self.hub.race.phase == "results", 40, "race end")
        by_name = {r["driver"]: r for r in self.hub.race.results}
        for bot in ("Bolt", "Ziggy"):
            self.assertEqual(by_name[bot]["status"], "finished")
            self.assertFalse(by_name[bot]["jumpStart"])
        self.assertEqual([d["name"] for d in self.hub.records.drivers.values()], ["Ana"])
        # Ana wants a bot's car after the race: she gets it.
        car = next(p.car_id for p in self.hub._bots())
        await ws.send_json({"type": "claim", "carId": car})
        await self.until(lambda: self.hub._driver_of(car) and self.hub._driver_of(car).name == "Ana", 2, "taking over")
        hold[0] = 0.0
        await ws.send_json({"type": "raceEnd"})
        await self.until(lambda: not self.hub._bots(), 2, "bots leaving")
        await self.until(lambda: not any(c.target_speed for c in self.hub.cars.values()), 2, "cars stopping")

    async def test_last_car_standing_against_bots_and_stop_all(self):
        await self.hub.start_race(5, "last", bots=9, skill="nonsense")  # nobody playing: a show
        await self.until(lambda: self.hub.race.phase == "racing", 25, "race start")
        self.assertEqual(len(self.hub._bots()), 3)
        await self.until(lambda: any(c.target_speed > 400 for c in self.hub.cars.values()), 5, "bots driving")
        await self.hub.stop_all()
        await self.until(lambda: not self.hub._bots(), 1, "bots leaving")
        await asyncio.sleep(0.6)
        self.assertFalse(any(c.target_speed for c in self.hub.cars.values()))

    async def test_a_bot_never_takes_a_car_somebody_picked(self):
        await self.person("sim-0")
        await self.hub.start_race(5, "race", bots=3)
        self.assertEqual({p.car_id for p in self.hub._bots()}, {"sim-1", "sim-2", "sim-3"})
        await self.hub.start_race(5, "race", bots="junk")  # already running: nothing changes
        self.assertEqual(len(self.hub._bots()), 3)


if __name__ == "__main__":
    unittest.main()
