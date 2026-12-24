"""End to end: real server + simulated cars, driven over a WebSocket like a phone."""

import asyncio
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from opendrive.hub import SPEED_LEVELS, Player, Settings
from opendrive.server import HUB, make_app


class HubSimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = make_app(Settings(sim_cars=2, max_speed=1100), "http://test/")
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hub = self.app[HUB]

    async def asyncTearDown(self):
        await self.client.close()

    async def join(self, player_id="p1", name="Tester"):
        ws = await self.client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "role": "controller", "playerId": player_id, "name": name})
        return ws

    async def wait_for(self, ws, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail("timed out waiting for message")
            msg = await asyncio.wait_for(ws.receive_json(), remaining)
            if predicate(msg):
                return msg

    async def test_pages_are_served(self):
        for path in ("/", "/dashboard", "/static/js/controller.js", "/static/css/app.css", "/qr.svg"):
            resp = await self.client.get(path)
            self.assertEqual(resp.status, 200, path)

    async def test_claim_drive_and_count_laps(self):
        ws = await self.join()
        state = await self.wait_for(ws, lambda m: m["type"] == "state" and len(m["cars"]) == 2)
        car_id = state["cars"][0]["id"]

        await ws.send_json({"type": "claim", "carId": car_id})
        you = await self.wait_for(ws, lambda m: m["type"] == "you" and m["carId"] == car_id)
        self.assertEqual(you["name"], "Tester")

        async def hold_throttle():
            while True:
                await ws.send_json({"type": "input", "throttle": 1.0})
                await asyncio.sleep(0.2)

        driver = asyncio.create_task(hold_throttle())
        try:
            lap = await self.wait_for(ws, lambda m: m["type"] == "event" and m["kind"] == "lap", timeout=20)
        finally:
            driver.cancel()
        self.assertEqual(lap["carId"], car_id)
        self.assertEqual(lap["driver"], "Tester")
        self.assertGreater(lap["time"], 2)

        state = await self.wait_for(ws, lambda m: m["type"] == "state")
        car = next(c for c in state["cars"] if c["id"] == car_id)
        self.assertEqual(car["laps"], 1)
        self.assertEqual(car["driver"], "Tester")
        await ws.close()

    async def test_lane_change_moves_car(self):
        ws = await self.join()
        state = await self.wait_for(ws, lambda m: m["type"] == "state" and m["cars"])
        car_id = state["cars"][0]["id"]
        await ws.send_json({"type": "claim", "carId": car_id})
        await self.wait_for(ws, lambda m: m["type"] == "you" and m["carId"] == car_id)
        for _ in range(4):
            await ws.send_json({"type": "input", "throttle": 0.5})
            await asyncio.sleep(0.2)
        await ws.send_json({"type": "lane", "dir": 1})
        await ws.send_json({"type": "lane", "dir": 1})
        for _ in range(5):
            await ws.send_json({"type": "input", "throttle": 0.5})
            await asyncio.sleep(0.2)
        car = self.hub.cars[car_id]
        self.assertTrue(car.calibrated)
        self.assertEqual(car.lane, 3)
        self.assertGreater(car.offset, 45)  # the right-most painted lane
        self.assertAlmostEqual(car._x, 67.5, delta=5)  # and physically there
        await ws.close()

    async def test_a_car_off_the_track_crawls_and_is_reported_once(self):
        car = next(iter(self.hub.cars.values()))
        player = Player("p", "Ana", car_id=car.id, throttle=1.0)
        self.assertGreater(self.hub._allowed_speed(player, car)[0], self.hub.settings.min_speed)
        said = []
        self.hub._emit = said.append
        car.driving_since = car._off_since = time.monotonic() - 10
        for _ in range(3):
            self.hub._on_car_event(car, {"type": "delocalized"})
        self.assertEqual([e["kind"] for e in said], ["offtrack"])
        self.assertEqual(self.hub._allowed_speed(player, car)[0], self.hub.settings.min_speed)

    async def test_only_insane_takes_bends_faster_than_the_tires_hold(self):
        car = next(iter(self.hub.cars.values()))
        player = Player("p", "Ana", car_id=car.id, throttle=1.0)
        in_bend = {}
        for level in ("fast", "insane"):
            self.hub.settings.max_speed = SPEED_LEVELS[level]
            in_bend[level] = self.hub._allowed_speed(player, car)[0]  # no map: any curve could be next
        self.assertAlmostEqual(in_bend["insane"] / in_bend["fast"], 1000 / 850, delta=0.01)

    async def test_insane_is_only_dangerous_near_full_throttle(self):
        hub, player = self.hub, Player("p", "Ana")
        hub.settings.max_speed = SPEED_LEVELS["fast"]
        self.assertEqual(hub._bend_speed(player, 1.0), 850)
        hub.settings.max_speed = SPEED_LEVELS["insane"]
        self.assertEqual(hub._bend_speed(player, 0.75), 1000)
        self.assertAlmostEqual(hub._bend_speed(player, 0.875), 1250)
        self.assertEqual(hub._bend_speed(player, 1.0), 1500)
        player.bot = object()
        self.assertEqual(hub._bend_speed(player, 1.0), 1000)

    async def test_silent_phone_stops_car(self):
        ws = await self.join()
        state = await self.wait_for(ws, lambda m: m["type"] == "state" and m["cars"])
        car_id = state["cars"][0]["id"]
        await ws.send_json({"type": "claim", "carId": car_id})
        await self.wait_for(ws, lambda m: m["type"] == "you" and m["carId"] == car_id)
        await ws.send_json({"type": "input", "throttle": 0.8})
        await asyncio.sleep(0.2)
        self.assertGreater(self.hub.cars[car_id].target_speed, 0)

        # ...then the phone goes quiet (locked screen, walked out of Wi-Fi).
        stopped = await self.wait_for(ws, lambda m: m["type"] == "you" and m.get("stopped"), timeout=3)
        self.assertIn("Signal lost", stopped["reason"])
        self.assertEqual(self.hub.cars[car_id].target_speed, 0)
        await ws.close()

    async def test_second_player_cannot_take_claimed_car(self):
        ws1 = await self.join("p1", "Ana")
        state = await self.wait_for(ws1, lambda m: m["type"] == "state" and m["cars"])
        car_id = state["cars"][0]["id"]
        await ws1.send_json({"type": "claim", "carId": car_id})
        await self.wait_for(ws1, lambda m: m["type"] == "you" and m["carId"] == car_id)

        ws2 = await self.join("p2", "Ben")
        await ws2.send_json({"type": "claim", "carId": car_id})
        err = await self.wait_for(ws2, lambda m: m["type"] == "error")
        self.assertIn("Ana", err["message"])
        await ws1.close()
        await ws2.close()

    async def test_reconnecting_phone_keeps_its_car(self):
        ws = await self.join("p1", "Ana")
        state = await self.wait_for(ws, lambda m: m["type"] == "state" and m["cars"])
        car_id = state["cars"][1]["id"]
        await ws.send_json({"type": "claim", "carId": car_id})
        await self.wait_for(ws, lambda m: m["type"] == "you" and m["carId"] == car_id)
        await ws.close()

        ws = await self.join("p1", "Ana")
        you = await self.wait_for(ws, lambda m: m["type"] == "you")
        self.assertEqual(you["carId"], car_id)
        await ws.close()


if __name__ == "__main__":
    unittest.main()
