"""End-to-end race with simulated cars: grid, countdown, jump start, finish, results."""

import asyncio
import itertools
import time
import unittest
from unittest.mock import PropertyMock, patch

from aiohttp.test_utils import TestClient, TestServer

from opendrive import protocol
from opendrive.cars import LANE_HOLD_ACCEL, LANE_HOLD_SPEED, LANE_OFFSETS, MODEL_COLORS, OTHER_COLORS, Car, assign_lanes, looks_alike, pick_color
from opendrive.hub import Settings
from opendrive.racing import Entry, Race, RaceSettings
from opendrive.server import HUB, make_app
from opendrive.sim import SIM_LAYOUT, SimCar
from opendrive.track import TrackMap

FAST_RACE = RaceSettings(grid_speed=700, grid_timeout=20, beat_seconds=0.4, jump_start_penalty=2.0, finish_timeout=8)


class Driver:
    """A fake phone that keeps sending its throttle, like the real controller."""

    def __init__(self, ws):
        self.ws = ws
        self.throttle = 0.0
        self.events = []
        self._tasks = [asyncio.create_task(self._send()), asyncio.create_task(self._recv())]

    async def _send(self):
        while True:
            await self.ws.send_json({"type": "input", "throttle": self.throttle})
            await asyncio.sleep(0.1)

    async def _recv(self):
        async for msg in self.ws:
            data = msg.json()
            self.events.append(data)
            if data["type"] == "you" and data.get("stopped"):
                self.throttle = 0.0  # what the real phone does

    def close(self):
        for t in self._tasks:
            t.cancel()


class RaceSimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = make_app(Settings(sim_cars=3, max_speed=1100, race=FAST_RACE), "http://test/")
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hub = self.app[HUB]

    async def asyncTearDown(self):
        await self.client.close()

    async def join(self, pid, name, car_index):
        ws = await self.client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "role": "controller", "playerId": pid, "name": name})
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), 5)
            if msg["type"] == "state" and len(msg["cars"]) == 3:
                car_id = msg["cars"][car_index]["id"]
                break
        await ws.send_json({"type": "claim", "carId": car_id})
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), 5)
            if msg["type"] == "you" and msg["carId"] == car_id:
                return ws, car_id

    async def wait_event(self, dash, kind, timeout):
        deadline = time.monotonic() + timeout
        while True:
            msg = await asyncio.wait_for(dash.receive_json(), deadline - time.monotonic())
            if msg["type"] == "event" and msg["kind"] == kind:
                return msg

    async def test_full_race_with_jump_start(self):
        ws_a, car_a = await self.join("pa", "Ana", 0)
        ws_b, car_b = await self.join("pb", "Ben", 1)
        ana, ben = Driver(ws_a), Driver(ws_b)
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})

        try:
            await dash.send_json({"type": "raceStart", "laps": 1})
            await self.wait_event(dash, "race", 5)  # grid

            # A spectator can't grab the free car while a race is on.
            ws_c = await self.client.ws_connect("/ws")
            await ws_c.send_json({"type": "hello", "role": "controller", "playerId": "pc", "name": "Cy"})
            await ws_c.send_json({"type": "claim", "carId": "sim-2"})
            while (msg := await asyncio.wait_for(ws_c.receive_json(), 5))["type"] != "error":
                pass
            self.assertIn("Race in progress", msg["message"])
            await ws_c.close()

            # Throttle during the grid is ignored: the race is driving the cars.
            ana.throttle = 1.0
            await asyncio.sleep(0.3)
            self.assertLessEqual(self.hub.cars[car_a].target_speed, FAST_RACE.grid_speed)

            await self.wait_event(dash, "countdown", 25)
            self.assertTrue(all(e.gridded for e in self.hub.race.entries.values()))
            self.assertEqual(self.hub.cars[car_a]._piece_idx, 0)  # on the line, just onto piece 33
            self.assertLess(self.hub.cars[car_a]._dist, 40)
            self.assertLess(self.hub.cars[car_b]._dist, 40)
            self.assertTrue(self.hub.cars[car_a].in_lane and self.hub.cars[car_b].in_lane)
            await asyncio.sleep(0.6)  # after the hub's forced throttle reset...
            ben.throttle = 0.6  # ...Ben jumps the start
            await self.wait_event(dash, "go", 5)
            ana.throttle = 1.0
            ben.throttle = 1.0
            await asyncio.sleep(0.5)
            self.assertEqual(self.hub.cars[car_b].target_speed, 0)  # serving his penalty
            self.assertGreater(self.hub.cars[car_a].target_speed, 0)

            results = (await self.wait_event(dash, "results", 30))["results"]
        finally:
            ana.close()
            ben.close()

        self.assertTrue(any(e.get("kind") == "jumpstart" for e in ben.events if e["type"] == "event"))
        by_car = {r["carId"]: r for r in results}
        self.assertEqual(by_car[car_a]["place"], 1)
        self.assertEqual(by_car[car_a]["status"], "finished")
        self.assertIsNotNone(by_car[car_a]["reaction"])
        self.assertLess(by_car[car_a]["reaction"], 1.0)
        self.assertTrue(by_car[car_b]["jumpStart"])
        self.assertIsNone(by_car[car_b]["reaction"])
        self.assertIn(by_car[car_b]["status"], ("finished", "dnf"))
        self.assertEqual(self.hub.race.phase, "results")

        await dash.send_json({"type": "raceEnd"})
        await asyncio.sleep(0.2)
        self.assertEqual(self.hub.race.phase, "idle")
        await dash.close()

    async def test_a_stuck_car_is_pushed_and_then_left_out(self):
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        race, cars = self.hub.race, list(self.hub.cars.values())
        race.settings = RaceSettings(grid_speed=700, stuck_seconds=2.0, give_up_seconds=5.0)
        while not all(c.connected for c in cars):
            await asyncio.sleep(0.05)
        stuck, sent = cars[0], []

        async def nothing_happens(data):
            sent.append(data)

        stuck.send = nothing_happens
        self.hub.line_up()
        began = time.monotonic()
        while race.phase != "idle":
            self.assertLess(time.monotonic() - began, 15)
            await asyncio.sleep(0.05)
        self.assertEqual(set(race._parked), {c.id for c in cars[1:]})
        self.assertGreaterEqual(sent.count(protocol.set_speed(700, 800)), 2)  # set off, then a push

    async def test_a_race_ends_when_every_car_has_crashed(self):
        ws, _ = await self.join("pa", "Ana", 0)
        self.hub.race.settings = RaceSettings(grid_speed=700, beat_seconds=0.2, all_gone_seconds=1.0)
        await self.hub.start_race(5)
        while self.hub.race.phase != "racing":
            await asyncio.sleep(0.05)
        with patch.object(SimCar, "off_track", new_callable=PropertyMock, return_value=True):
            await asyncio.sleep(0.6)
            self.assertEqual(self.hub.race.phase, "racing")  # time to put it back
            await asyncio.sleep(1.0)
        self.assertEqual(self.hub.race.phase, "results")
        await ws.close()

    async def test_the_first_over_the_line_wins_even_if_it_is_heard_from_last(self):
        self.assertEqual(await self.wait_connected(), 3)
        race, (a, b, _) = self.hub.race, list(self.hub.cars.values())
        race.total_laps, race.go_at = 1, 100.0
        race.entries = {c.id: Entry(c, c.name) for c in (a, b)}
        for e in race.entries.values():
            e.laps.start_at(100.0, None)
        race._on_line(race.entries[b.id], 110.5, 0)
        race._on_line(race.entries[a.id], 110.2, 3)
        self.assertEqual([race.entries[c.id].place for c in (a, b)], [1, 2])

    async def wait_connected(self):
        while not all(c.connected for c in self.hub.cars.values()) or not self.hub.cars:
            await asyncio.sleep(0.05)
        return len(self.hub.cars)

    async def test_line_up_brings_every_car_and_a_race_then_starts_right_away(self):
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        ws, car_a = await self.join("pa", "Ana", 0)
        ana = Driver(ws)
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        cars = list(self.hub.cars.values())
        try:
            await dash.send_json({"type": "lineUp"})
            await self.wait_event(dash, "gridded", 20)
            while self.hub.race.phase != "idle":
                await asyncio.sleep(0.05)
            self.assertEqual(len(self.hub.race._parked), 3)  # the ones without a driver too
            self.assertEqual(len({c.lane for c in cars}), 3)
            self.assertEqual([c.target_speed for c in cars], [0, 0, 0])
            await asyncio.sleep(0.5)

            began = time.monotonic()
            await dash.send_json({"type": "raceStart", "laps": 1})
            await self.wait_event(dash, "go", 5)
            self.assertLess(time.monotonic() - began, 2.5)  # just the lights: nobody goes round again
            await self.hub.stop_all()

            # One car moved: it has to go round, keeping clear of the parked ones.
            await asyncio.sleep(0.6)  # until the phone has let go of the throttle
            ana.throttle = 0.5
            await asyncio.sleep(1)
            ana.throttle = 0.0
            await asyncio.sleep(0.5)
            self.assertEqual(set(self.hub.race._parked_lanes()), {c.id for c in cars} - {car_a})
            await dash.send_json({"type": "raceStart", "laps": 1})
            await self.wait_event(dash, "go", 20)
            self.assertNotIn(self.hub.cars[car_a].lane, [c.lane for c in cars if c.id != car_a])
        finally:
            ana.close()
            await dash.close()

    async def test_race_on_a_mapped_track_has_gaps_and_checked_laps(self):
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        ws_a, car_a = await self.join("pa", "Ana", 0)
        ws_b, car_b = await self.join("pb", "Ben", 1)
        ana, ben = Driver(ws_a), Driver(ws_b)
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        gaps = []
        try:
            await dash.send_json({"type": "raceStart", "laps": 2})
            await self.wait_event(dash, "go", 30)
            ana.throttle = 1.0
            ben.throttle = 0.5
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                msg = await asyncio.wait_for(dash.receive_json(), 5)
                if msg["type"] == "state" and msg["race"]["phase"] == "racing":
                    gap = msg["race"]["entries"][car_b]["gap"]
                    if gap is not None:
                        gaps.append(gap)
                if msg["type"] == "event" and msg["kind"] == "results":
                    results = msg["results"]
                    break
            else:
                self.fail("race did not finish")
        finally:
            ana.close()
            ben.close()

        by_car = {r["carId"]: r for r in results}
        self.assertEqual(by_car[car_a]["place"], 1)
        self.assertEqual(by_car[car_a]["laps"], 2)
        self.assertTrue(gaps)
        self.assertGreater(max(gaps), 0.5)  # Ben at half throttle falls behind
        self.assertGreaterEqual(gaps[-1], gaps[0])
        await dash.close()

    async def test_a_car_facing_backwards_lines_up_though_its_u_turns_keep_failing(self):
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        ws, car_id = await self.join("pa", "Ana", 0)
        car = self.hub.cars[car_id]
        car._dir = -1
        car.bad_uturns = 5  # one try a lap would take longer than the grid waits
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 1})
        await self.wait_event(dash, "countdown", 25)
        self.assertEqual(car.bad_uturns, 0)
        self.assertEqual(car._dir, 1)
        self.assertEqual(car._piece_idx, 0)  # on the line
        self.assertLess(car._dist, 40)
        await dash.send_json({"type": "stopAll"})
        for w in (ws, dash):
            await w.close()

    async def test_a_car_that_never_reads_the_last_piece_still_stops_on_the_line(self):
        self.hub._install_map(TrackMap.from_pieces(SIM_LAYOUT), "test")
        ws, car_id = await self.join("pa", "Ana", 0)
        car = self.hub.cars[car_id]
        report = car._report_position
        car._report_position = lambda: SIM_LAYOUT[car._piece_idx][0] != protocol.PIECE_FINISH and report()
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 1})
        await self.wait_event(dash, "countdown", 25)
        self.assertEqual(car._piece_idx, 0)
        self.assertLess(car._dist, 40)
        await dash.send_json({"type": "stopAll"})
        for w in (ws, dash):
            await w.close()

    async def test_a_car_that_stalls_just_before_the_line_gets_a_push(self):
        ws, car_id = await self.join("pa", "Ana", 0)
        car = self.hub.cars[car_id]
        send = car.send

        async def stalls(data):
            if data[1] == protocol.Msg.STOP_ON_TRANSITION:
                car._v = car._v_target = 0  # stuck on the carpet
            else:
                await send(data)

        car.send = stalls
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 1})
        await self.wait_event(dash, "countdown", 25)
        self.assertEqual(car._piece_idx, 0)
        self.assertLess(car._dist, 250)
        await dash.send_json({"type": "stopAll"})
        for w in (ws, dash):
            await w.close()

    async def test_a_car_that_braked_a_joint_too_early_drives_on_to_the_line(self):
        car = FakeCar(offset=LANE_OFFSETS[1])
        car.lane, car.true_offset = 1, LANE_OFFSETS[1]
        race = Race(lambda e: None, RaceSettings(line_ask_mm=10))
        race.phase = "grid"
        entry = race.entries[car.id] = Entry(car, "Ana", lane=1, lane_sent_at=1.0, stopping_since=9.0)
        race.map_piece = lambda c: protocol.PIECE_FINISH  # only now on the last piece
        race.on_joint(car, 10.0)
        self.assertFalse(entry.gridded)
        self.assertIsNone(entry.stopping_since)
        await asyncio.sleep(0.1)
        self.assertIn(protocol.set_speed(race.settings.grid_speed, 800), car.sent)
        self.assertIsNotNone(entry.stopping_since)  # asked again, for the right joint
        race.map_piece = lambda c: protocol.PIECE_START
        race.on_joint(car, 11.0)
        self.assertTrue(entry.gridded)
        self.assertEqual(car.target_speed, 0)

    async def test_one_misread_code_does_not_turn_a_car_that_is_lining_up(self):
        car = FakeCar()
        turns = []
        race = Race(lambda e: None)
        car.u_turn = lambda: turns.append(1) or asyncio.sleep(0)
        entry = Entry(car, "Ana")
        for wrong, now in ((True, 10.0), (False, 10.5), (True, 11.0), (True, 11.5)):
            self.assertEqual(turns, [])
            race.driving_backwards = lambda c: wrong
            race._on_grid_position(entry, 36, now)
            await asyncio.sleep(0)
        self.assertEqual(turns, [1])  # only the second read in a row counts

    async def test_a_car_off_the_track_sits_out_and_the_rest_race(self):
        ws_a, car_a = await self.join("pa", "Ana", 0)
        ws_b, car_b = await self.join("pb", "Ben", 1)
        # Lying next to the track: the wheels spin, but no road codes ever come in.
        car = self.hub.cars[car_b]
        car._report_position = lambda: None
        car.handle_message(protocol.encode_status(on_track=False))
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 1})
        info = None
        while info is None or "isn't on the track" not in info["text"]:
            info = await self.wait_event(dash, "info", 5)
        await self.wait_event(dash, "countdown", 25)  # without waiting out the grid timeout for Ben
        self.assertTrue(self.hub.race.entries[car_b].dns)
        self.assertTrue(self.hub.race.entries[car_a].gridded)
        await dash.send_json({"type": "stopAll"})
        for ws in (ws_a, ws_b, dash):
            await ws.close()

    async def test_race_needs_a_driver(self):
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 3})
        info = await self.wait_event(dash, "info", 5)
        self.assertIn("at least one player", info["text"])
        self.assertEqual(self.hub.race.phase, "idle")
        await dash.close()

    async def test_stop_all_aborts_race(self):
        ws_a, car_a = await self.join("pa", "Ana", 0)
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await dash.send_json({"type": "raceStart", "laps": 3})
        await self.wait_event(dash, "race", 5)
        await asyncio.sleep(0.5)
        self.assertGreater(self.hub.cars[car_a].target_speed, 0)  # driving to the grid
        await dash.send_json({"type": "stopAll"})
        await asyncio.sleep(0.3)
        self.assertEqual(self.hub.race.phase, "idle")
        self.assertEqual(self.hub.cars[car_a].target_speed, 0)
        await ws_a.close()
        await dash.close()


class FakeCar(Car):
    """A connected car that records what it's sent."""

    def __init__(self, name="x", offset=None):
        super().__init__(name, 8, "#ff0000", lambda c, m: None)
        self.status = "connected"
        self.offset = offset
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def report(self, piece, location, flags=0):
        self.handle_message(protocol.encode_position_update(location, piece, self.offset or 0.0, 400, flags))
        await asyncio.sleep(0)


class ColorTests(unittest.TestCase):
    def test_every_car_gets_its_own_color_in_any_order(self):
        for models in ((8, 9, 11, 12), (12, 11, 9, 8), (14, 10, 12, 11), (15, None, 20, 9)):
            used = {}
            for m in models:
                used[m] = pick_color(m, set(used.values()))
            self.assertEqual(len(set(used.values())), 4)
            for m in models:
                self.assertEqual(used[m], MODEL_COLORS.get(m, used[m]))

    def test_a_second_car_of_the_same_model_looks_different(self):
        first = pick_color(11, set())
        self.assertNotIn(pick_color(11, {first}), MODEL_COLORS.values())

    def test_there_is_a_color_for_any_number_of_cars(self):
        used = set()
        for _ in range(12):
            used.add(pick_color(None, used))
        self.assertEqual(len(used), 12)

    def test_every_model_has_a_name_and_its_own_color(self):
        self.assertEqual(set(MODEL_COLORS), set(protocol.MODEL_NAMES))
        self.assertEqual(len(set(MODEL_COLORS.values()) | set(OTHER_COLORS)), len(MODEL_COLORS) + len(OTHER_COLORS))

    def test_no_four_cars_look_alike(self):
        for models in itertools.combinations(MODEL_COLORS, 4):  # in the order they're found
            used = []
            for m in models:
                used.append(pick_color(m, set(used)))
            for a, b in itertools.combinations(used, 2):
                self.assertFalse(looks_alike(a, b), (models, used))


class LaneTests(unittest.IsolatedAsyncioTestCase):
    def lanes(self, offsets):
        cars = [FakeCar(str(i), o) for i, o in enumerate(offsets)]
        lanes = assign_lanes(cars)
        return [lanes[c.id] for c in cars]

    async def test_lanes_are_a_car_width_apart(self):
        gaps = [b - a for a, b in zip(LANE_OFFSETS, LANE_OFFSETS[1:])]
        self.assertEqual(gaps, [45.0] * 3)

    async def test_assigned_lanes_keep_the_cars_left_to_right_order(self):
        self.assertEqual(self.lanes([49.5, -67.5, -4.5, -13.5]), [3, 0, 2, 1])
        self.assertEqual(self.lanes([60, 20]), [3, 2])

    async def test_a_car_out_of_its_lane_is_steered_back_after_two_reports(self):
        car = FakeCar()
        car.lane, car.calibrated, car.offset = 1, True, -22.5
        car.set_speed(600)
        car.driving_since -= 1  # up to speed
        steer = protocol.change_lane(LANE_OFFSETS[1], LANE_HOLD_SPEED, LANE_HOLD_ACCEL)
        await car.report(51, 5 * 3)  # fine lane 5 = -22.5 mm: in lane
        self.assertTrue(car.in_lane)
        self.assertEqual(car.sent, [])
        await car.report(51, 7 * 3)  # drifted 18 mm right
        self.assertFalse(car.in_lane)
        self.assertNotIn(steer, car.sent)  # could be a misread
        await car.report(51, 7 * 3 + 1)
        self.assertEqual(car.sent[-2:], [protocol.set_offset_from_road_center(-4.5), steer])

    async def test_picking_a_car_up_forgets_its_lane(self):
        car = FakeCar()
        car.lane = 2
        car.handle_message(protocol.encode_status(on_track=False))
        self.assertIsNone(car.lane)


if __name__ == "__main__":
    unittest.main()
