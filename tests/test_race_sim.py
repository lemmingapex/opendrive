"""End-to-end race with simulated cars: grid, countdown, jump start, finish, results."""

import asyncio
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from opendrive.hub import Settings
from opendrive.racing import RaceSettings
from opendrive.server import HUB, make_app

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
            self.assertEqual(self.hub.cars[car_a].piece, 34)  # parked on the finish piece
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


if __name__ == "__main__":
    unittest.main()
