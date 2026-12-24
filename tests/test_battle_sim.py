"""Battles, dropped cars and slow lane changes with the real server and simulated cars."""

import asyncio
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from opendrive import protocol
from opendrive.battle import BattleSettings
from opendrive.hub import Settings
from opendrive.racing import RaceSettings
from opendrive.server import HUB, make_app
from opendrive.sim import SIM_LAYOUT
from opendrive.track import TrackMap
from tests.test_race_sim import Driver, FakeCar


class HubCase(unittest.IsolatedAsyncioTestCase):
    cars = 2

    async def asyncSetUp(self):
        race = RaceSettings(grid_speed=700, grid_timeout=20, beat_seconds=0.2, finish_timeout=5, gone_seconds=1, off_track_seconds=1,
                            battle=BattleSettings(blaster_range=4000, blaster_damage=50, knockout_seconds=0.5, safe_seconds=0.1))
        self.app = make_app(Settings(sim_cars=self.cars, max_speed=900, race=race), "http://test/")
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hub = self.app[HUB]
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        self.drivers = []

    async def asyncTearDown(self):
        for d in self.drivers:
            d.close()
        await self.client.close()

    async def join(self, i):
        ws = await self.client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "role": "controller", "playerId": f"p{i}", "name": f"Player {i}"})
        await ws.send_json({"type": "claim", "carId": f"sim-{i}"})
        d = Driver(ws)
        self.drivers.append(d)
        return d

    async def until(self, check, timeout, what):
        deadline = time.monotonic() + timeout
        while not check():
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {what}")
            await asyncio.sleep(0.02)

    def events(self, driver, kind):
        return [e for e in driver.events if e["type"] == "event" and e["kind"] == kind]


class BattleSimTests(HubCase):
    async def test_last_car_standing_from_grid_to_results(self):
        a, b = await self.join(0), await self.join(1)
        await a.ws.send_json({"type": "raceStart", "mode": "last"})
        await self.until(lambda: self.hub.race.phase == "racing", 25, "the start")
        a.throttle = b.throttle = 0.6
        await asyncio.sleep(0.5)
        slowed = False
        while self.hub.race.phase == "racing":
            await a.ws.send_json({"type": "fire", "weapon": "blaster"})
            await asyncio.sleep(0.1)
            f = self.hub.race.battle.fighters["sim-1"]
            slowed |= f.is_down and 0 < self.hub.cars["sim-1"].target_speed <= 320
            if time.monotonic() - self.hub.race.go_at > 25:
                self.fail("nobody won")
        self.assertTrue(slowed)  # a knocked-out car really crawls, and never stops
        first, second = self.hub.race.results
        self.assertEqual((first["carId"], first["place"], first["takedowns"]), ("sim-0", 1, 3))
        self.assertEqual((second["status"], second["place"], second["lives"]), ("out", 2, 0))
        await self.until(lambda: self.events(b, "takedown") and self.events(b, "out"), 2, "the phones to hear about it")
        self.assertEqual(self.hub.records.profile("p0", None)["wins"], 1)
        battle_states = [e for e in a.events if e["type"] == "state" and e["race"]["battle"]]
        self.assertIn("energy", battle_states[-1]["race"]["entries"]["sim-0"]["battle"])

    async def test_a_car_left_off_the_track_is_out(self):
        a, b = await self.join(0), await self.join(1)
        await a.ws.send_json({"type": "raceStart", "mode": "last"})
        await self.until(lambda: self.hub.race.phase == "racing", 25, "the start")
        a.throttle = b.throttle = 0.5
        await asyncio.sleep(0.5)
        car = self.hub.cars["sim-1"]
        car._report_position = lambda: None
        car.handle_message(protocol.encode_delocalized())
        await self.until(lambda: self.hub.race.phase == "results", 8, "the car to be ruled out")
        self.assertEqual([r["carId"] for r in self.hub.race.results], ["sim-0", "sim-1"])

    async def test_battle_race_counts_laps_and_a_lost_car_is_out_of_the_way(self):
        a, b = await self.join(0), await self.join(1)
        await a.ws.send_json({"type": "raceStart", "mode": "battle", "laps": 1})
        await self.until(lambda: self.hub.race.phase == "racing", 25, "the start")
        a.throttle, b.throttle = 1.0, 0.3
        await asyncio.sleep(1)
        car = self.hub.cars["sim-1"]
        lane = car.lane
        car.link_lost()
        await asyncio.sleep(0.2)
        self.assertEqual(self.hub.blocked_lanes(), {lane})
        self.assertEqual(self.events(a, "lost")[0]["lane"], lane + 1)
        await self.until(lambda: self.hub.race.phase == "results", 25, "the results")
        self.assertEqual([(r["carId"], r["status"]) for r in self.hub.race.results], [("sim-0", "finished"), ("sim-1", "dnf")])

    async def test_battles_need_a_map_and_enough_drivers(self):
        a = await self.join(0)
        await a.ws.send_json({"type": "raceStart", "mode": "last"})
        await asyncio.sleep(0.3)
        self.assertEqual(self.hub.race.phase, "idle")
        self.hub.track.stale = True
        await a.ws.send_json({"type": "raceStart", "mode": "battle"})
        await asyncio.sleep(0.3)
        self.assertEqual(self.hub.race.phase, "idle")
        texts = [e["text"] for e in self.events(a, "info")]
        self.assertTrue(any("two drivers" in t for t in texts) and any("track map" in t for t in texts), texts)


class LineUpSimTests(HubCase):
    async def test_mashing_buttons_cannot_hold_up_the_line_up(self):
        a = await self.join(0)
        await a.ws.send_str("{not json")
        await a.ws.send_json({"type": "raceStart", "laps": 1})
        await self.until(lambda: self.hub.race.phase == "grid", 3, "the line-up")
        deadline = time.monotonic() + 18
        while self.hub.race.phase in ("grid", "countdown"):
            await a.ws.send_json({"type": "lane", "dir": -1 if time.monotonic() % 1 < 0.5 else 1})
            await a.ws.send_json({"type": "uturn"})
            await asyncio.sleep(0.1)
            self.assertLess(time.monotonic(), deadline, "still lining up")
        self.assertEqual(self.hub.race.phase, "racing")
        self.assertFalse(self.hub.trackers["sim-0"].backwards)

    async def test_a_double_click_starts_one_race(self):
        a = await self.join(0)
        await self.until(lambda: self.hub._driver_of("sim-0"), 2, "the driver")
        await asyncio.gather(self.hub.start_race(1), self.hub.start_race(1))
        await asyncio.sleep(0.3)
        self.assertEqual(sum(t.get_name() == "race" and not t.done() for t in asyncio.all_tasks()), 1)
        self.assertIn("A race is already running", [e["text"] for e in self.events(a, "info")])

    async def test_leaving_during_the_line_up_does_not_strand_the_car(self):
        a, b = await self.join(0), await self.join(1)
        await a.ws.send_json({"type": "raceStart", "laps": 1})
        await self.until(lambda: self.hub.race.phase == "grid", 3, "the line-up")
        await b.ws.send_json({"type": "release"})
        await asyncio.sleep(0.3)
        self.assertGreater(self.hub.cars["sim-1"].target_speed, 0)
        await self.until(lambda: self.hub.race.phase == "countdown", 18, "the countdown")
        self.assertTrue(self.hub.race.entries["sim-1"].gridded)
        self.assertEqual(self.events(a, "badlap"), [])


class DrivingSimTests(HubCase):
    async def test_a_slow_or_stopped_car_still_changes_lanes(self):
        d, car = await self.join(0), self.hub.cars["sim-0"]
        d.throttle = 0.03  # the very bottom of the slider
        await self.until(lambda: car.in_lane and car.calibrated, 8, "the car to settle in a lane")
        await asyncio.sleep(1.6)
        self.assertLess(car.target_speed, 330)
        lane = car.lane
        to = lane + 1 if lane < 3 else lane - 1
        await d.ws.send_json({"type": "lane", "dir": to - lane})
        await self.until(lambda: car.lane == to and car.in_lane, 2.5, "the slow lane change")
        await self.until(lambda: car._speed_now() < 330, 2, "the driver's own speed again")

        d.throttle = 0.0
        await self.until(lambda: car._v == 0, 3, "a stop")
        await d.ws.send_json({"type": "lane", "dir": lane - to})
        await asyncio.sleep(0.3)
        self.assertEqual(car.target_speed, 0)  # it doesn't move by itself
        d.throttle = 0.03
        await self.until(lambda: car.lane == lane and car.in_lane, 3, "the lane picked while standing")

    async def test_lane_changes_hop_over_a_blocked_lane(self):
        d, car = await self.join(0), self.hub.cars["sim-0"]
        d.throttle = 0.5
        await self.until(lambda: car.lane is not None, 5, "a lane")
        await car.go_to_lane(0)
        self.hub.obstacles["ghost"] = {"carId": "ghost", "car": "Ghost", "lane": 1}
        await d.ws.send_json({"type": "lane", "dir": 1})
        await self.until(lambda: car.lane == 2, 2, "the hop to lane 3")
        await d.ws.send_json({"type": "clearObstacle", "carId": "ghost"})
        await d.ws.send_json({"type": "lane", "dir": -1})
        await self.until(lambda: car.lane == 1, 2, "the cleared lane")

    async def test_a_car_moves_out_of_the_lane_of_a_dead_car(self):
        d, car, other = await self.join(0), self.hub.cars["sim-0"], self.hub.cars["sim-1"]
        d.throttle = 0.5
        await self.until(lambda: car.lane is not None, 5, "a lane")
        await car.go_to_lane(2)
        other.lane = 2
        other.link_lost()
        await self.until(lambda: car.lane in (1, 3), 1, "the dodge")
        await other.connect()
        self.assertEqual(self.hub.obstacles, {})

    async def test_no_car_runs_without_a_driver(self):
        d, car = await self.join(0), self.hub.cars["sim-0"]
        for message in ({"type": "claim", "carId": "sim-0"},
                        {"type": "hello", "role": "controller", "playerId": "p0", "name": "Again"}):
            d.throttle = 0.5
            await self.until(lambda: car.target_speed > 0, 3, "the car to drive")
            d._tasks[0].cancel()  # the phone's throttle messages stop...
            await d.ws.send_json(message)  # ...but it isn't gone
            await self.until(lambda: car.target_speed == 0, 0.5, f"a stop after {message['type']}")
            d._tasks[0] = asyncio.create_task(d._send())
        self.hub.cars["sim-1"].set_speed(700)  # nobody's car, moving for whatever reason
        await self.until(lambda: self.hub.cars["sim-1"].target_speed == 0, 0.5, "the safety net")

    async def test_speed_level_and_handicap(self):
        d, car = await self.join(0), self.hub.cars["sim-0"]
        await d.ws.send_json({"type": "speedLevel", "level": "insane"})

        async def drive(seconds):
            top = 0
            for _ in range(round(seconds / 0.03)):
                await asyncio.sleep(0.03)
                top = max(top, car.target_speed)
            return top

        d.throttle = 0.75
        self.assertGreater(await drive(6), 1150)  # faster than the curves allow, on the straights
        self.assertEqual(self.events(d, "offtrack"), [])
        await d.ws.send_json({"type": "handicap", "carId": "sim-0", "percent": 70})
        await asyncio.sleep(0.2)
        self.assertLessEqual(await drive(3), 300 + 0.75 * (1260 - 300) + 1)
        self.assertEqual(self.events(d, "offtrack"), [])
        await d.ws.send_json({"type": "handicap", "carId": "sim-0", "percent": 100})
        d.throttle = 1.0  # flat out through the bends: asking for it
        await self.until(lambda: self.events(d, "offtrack"), 20, "a crash")


class ParkedCarTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_car_that_comes_back_is_told_to_stop(self):
        class Dropped(FakeCar):
            async def _open(self): pass
            async def _close(self): pass

        car = Dropped()
        car.set_speed(900)
        car.link_lost()
        self.assertEqual(car.target_speed, 0)
        car.sent.clear()
        await car.connect()
        self.assertEqual(car.sent[:2], [protocol.sdk_mode(True), protocol.set_speed(0, 2500)])
        await car.disconnect()

    async def test_a_parked_car_is_not_off_the_track(self):
        # Real cars standing on the track report on_track = False until they've driven for ~0.5 s.
        car = FakeCar()
        car.handle_message(protocol.encode_status(on_track=False))
        self.assertFalse(car.off_track)
        car.set_speed(350)
        self.assertFalse(car.off_track)
        car.driving_since -= 3
        car._off_since -= 3
        self.assertTrue(car.off_track)
        car.handle_message(protocol.encode_status(on_track=True))
        self.assertFalse(car.off_track)

    async def test_the_blip_after_a_u_turn_is_not_off_the_track(self):
        # A real Skull said "not on track" for a second after turning round.
        car = FakeCar()
        car.set_speed(350)
        car.driving_since -= 60
        car.handle_message(protocol.encode_status(on_track=False))
        self.assertFalse(car.off_track)
        car._off_since -= 3  # still nothing after 3 seconds: it's gone
        self.assertTrue(car.off_track)
        await car.report(51, 5 * 3)  # reads a code again
        self.assertFalse(car.off_track)
        car.handle_message(protocol.encode_delocalized())
        self.assertFalse(car.off_track)
        car.set_speed(0)
        self.assertTrue(car.off_track)  # stopped, and its last word was that it's lost


if __name__ == "__main__":
    unittest.main()
