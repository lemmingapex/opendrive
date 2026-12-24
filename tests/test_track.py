"""Track mapping and car tracking, from real recordings and the simulator."""

import asyncio
import math
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from opendrive import protocol
from opendrive.cars import Car
from opendrive.hub import Hub, Settings
from opendrive.server import HUB, make_app
from opendrive.sim import SIM_LAYOUT
from opendrive.track import CarTracker, TrackMap, load_map, map_from_laps, save_map

FIXTURES = Path(__file__).parent / "fixtures"
PROBE = FIXTURES / "groundshock_probe.txt"
LANES = FIXTURES / "groundshock_lanes_uturn.txt"
REAL_OVAL = ((33, 0, False), (23, -1, False), (18, -1, False), (51, 0, False), (18, -1, False), (17, -1, False), (34, 0, False))
# The bigger layout: 40, 48, 39 and 51 are straights, the flipped pieces are laid
# backwards, and the backwards 23 turns right.
BIG_TRACK = ((33, 0, False), (40, 0, False), (20, -1, False), (48, 0, True), (39, 0, True),
             (18, -1, False), (18, -1, False), (36, 0, False), (23, 1, True), (51, 0, True), (23, -1, False),
             (20, -1, False), (34, 0, False))
BIG_TRACK_CARS = ("groundshock", "guardian", "nuke", "skull")


def replay(path, tracker):
    """Feed a recording to a tracker. Returns [(phase, event)] for non-step events."""
    out = []
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        t, phase, raw = line.split()
        msg = protocol.decode(bytes.fromhex(raw))
        if msg["type"] == "position":
            events = tracker.on_position(msg["piece"], bool(msg["flags"] & protocol.PARSEFLAG_REVERSE_PARSING), float(t))
        elif msg["type"] == "transition":
            events = tracker.on_transition(float(t), msg["left_wheel_cm"], msg["right_wheel_cm"])
        else:
            continue
        out += [(phase, e) for e in events if e["kind"] != "step"]
    return out


class MappingTests(unittest.TestCase):
    def test_one_real_lap_maps_the_oval(self):
        tracker = CarTracker()
        replay(PROBE, tracker)
        laps = tracker.recorder.clean_laps()
        self.assertEqual(len(laps), 1)  # the second lap was cut short by the lane changes
        track = map_from_laps(laps)
        self.assertEqual(track.signature(), REAL_OVAL)
        self.assertTrue(track.closed)
        self.assertAlmostEqual(track.lap_mm, 560 * 2 + 4 * 280 * math.pi / 2)
        self.assertIn("4 left curves", track.describe())

    def test_laps_with_lane_changes_and_a_missed_piece_still_agree(self):
        tracker = CarTracker()
        replay(LANES, tracker)
        laps = tracker.recorder.clean_laps()
        # A missing report of piece 33 is filled in; the U-turn laps are skipped.
        self.assertEqual(len(laps), 3)
        self.assertEqual(map_from_laps(laps).signature(), REAL_OVAL)

    def test_every_car_maps_the_big_track_with_its_flipped_pieces(self):
        for name in BIG_TRACK_CARS:
            tracker = CarTracker()
            replay(FIXTURES / "big_track" / f"{name}.txt", tracker)
            track = map_from_laps(tracker.recorder.clean_laps())
            self.assertEqual(track.signature(), BIG_TRACK, name)
            self.assertTrue(track.closed, name)
            self.assertIn("5 left and 1 right curves", track.describe())
            self.assertIn("4 laid backwards", track.describe())

    def test_layout_goes_round_once_counter_clockwise(self):
        track = TrackMap.from_pieces(list(REAL_OVAL))
        first = track.pieces[0]
        self.assertEqual((first.x, first.y, first.heading), (0, 0, 0))
        x, y, h = track.pieces[-1].pose(track.pieces[-1].length)
        self.assertAlmostEqual(x, 0, places=6)
        self.assertAlmostEqual(y, 0, places=6)
        self.assertAlmostEqual(h, -2 * math.pi)  # four left turns
        # Left of the car is the inside of a left curve: offsets there are negative.
        curve = track.pieces[1]
        cx, cy = curve.x, curve.y - 280  # center of the first left turn
        inside = curve.pose(curve.length / 2, -54)
        outside = curve.pose(curve.length / 2, 54)
        self.assertLess(math.dist(inside[:2], (cx, cy)), math.dist(outside[:2], (cx, cy)))

    def test_map_survives_a_restart(self):
        track = TrackMap.from_pieces(list(REAL_OVAL))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "track.json"
            save_map(track, path)
            self.assertEqual(load_map(path).signature(), REAL_OVAL)
            path.write_text("not json")
            with self.assertLogs("opendrive.track", "WARNING"):
                self.assertIsNone(load_map(path))
        self.assertIsNone(load_map(None))


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.track = TrackMap.from_pieces(list(REAL_OVAL))

    def test_real_laps_count_and_the_uturn_shuttle_does_not(self):
        tracker = CarTracker(self.track)
        events = replay(LANES, tracker)
        # The recording stops just as the car rolls over the line: add its next report.
        events += [("uturn-back", e) for e in tracker.on_position(33, False, 43.8)]
        lines = [(phase, e["valid"]) for phase, e in events if e["kind"] == "line"]
        self.assertEqual(lines, [
            ("calibrate", None),  # first crossing: nothing to check yet
            ("lane1", True),  # piece 33 went unreported: confirmed on the piece after it
            ("lane2", True),
            ("lane3", True),
            # The car U-turned past the line, drove backwards, U-turned again
            # and crossed forwards: that's not a lap.
            ("uturn-back", False),
        ])

    def test_flipped_pieces_dont_look_like_driving_backwards(self):
        track = TrackMap.from_pieces(list(BIG_TRACK))
        for name in BIG_TRACK_CARS:
            tracker = CarTracker(track)
            events = replay(FIXTURES / "big_track" / f"{name}.txt", tracker)
            lines = [e["valid"] for _, e in events if e["kind"] == "line"]
            self.assertGreaterEqual(len(lines), 2, name)
            self.assertEqual(lines[1:], [True] * (len(lines) - 1), name)
            self.assertFalse(tracker.backwards, name)
            self.assertFalse([e for _, e in events if e["kind"] == "mismatch"], name)

    def test_uturn_turns_the_tracker_round(self):
        tracker = CarTracker(TrackMap.from_pieces(list(BIG_TRACK)))
        tracker.on_position(40, False, 0)
        self.assertEqual((tracker.index, tracker.backwards), (1, False))
        tracker.on_transition(0.5)
        tracker.on_position(20, False, 0.6)
        tracker.on_transition(0.9)
        tracker.on_position(48, True, 1.0)  # laid backwards: still driving forwards
        self.assertEqual((tracker.index, tracker.backwards), (3, False))
        tracker.on_uturn()
        tracker.on_transition(2.0)
        tracker.on_position(20, True, 2.1)  # now really backwards: 20 isn't flipped
        self.assertEqual((tracker.index, tracker.backwards), (2, True))

    def test_lap_time_from_real_lap(self):
        crossings = [e["at"] for _, e in replay(PROBE, CarTracker(self.track)) if e["kind"] == "line"]
        self.assertEqual(len(crossings), 2)
        self.assertAlmostEqual(crossings[1] - crossings[0], 6.9, delta=0.1)

    def test_duplicate_piece_ids_are_told_apart_by_the_piece_before(self):
        tracker = CarTracker(self.track)
        tracker.on_position(18, False, 0.0)
        self.assertIsNone(tracker.index)  # two 18s on this track: not sure yet
        tracker.on_transition(False, 0.5)
        tracker.on_position(51, False, 0.6)
        self.assertEqual(tracker.index, 3)
        tracker.on_transition(False, 1.0)
        tracker.on_position(18, False, 1.1)
        self.assertEqual(tracker.index, 4)  # the 18 after the straight, not the one after 23

        fresh = CarTracker(self.track)
        fresh.on_position(23, False, 0.0)
        fresh._last_seen = 23
        fresh.on_position(18, False, 0.5)  # no transition seen: located by "18 after 23"
        self.assertEqual(fresh.index, 2)

    def test_progress_moves_along_the_piece(self):
        tracker = CarTracker(self.track)
        tracker.on_position(51, False, 10.0)
        p = tracker.progress(10.2, 500)
        piece = self.track.pieces[3]
        self.assertEqual(p["i"], 3)
        self.assertEqual((p["lo"], p["hi"]), (round(piece.start), round(piece.end)))
        self.assertEqual(p["mm"], round(piece.start + 100))
        self.assertLess(tracker.progress(99, 500)["mm"], piece.end)  # never past the piece

    def test_without_a_map_the_finish_piece_counts_but_not_backwards(self):
        tracker = CarTracker()
        self.assertEqual(tracker.on_position(17, False, 0), [])
        self.assertEqual(tracker.on_position(34, False, 1), [])  # still before the line
        self.assertEqual(tracker.on_position(33, False, 2)[0]["valid"], None)
        tracker.on_position(23, True, 3)
        self.assertEqual(tracker.on_position(33, True, 4), [])  # backwards over the line
        self.assertEqual(tracker.on_position(34, True, 5), [])

    def test_a_missed_report_after_the_line_still_counts(self):
        tracker = CarTracker()
        tracker.on_position(34, False, 1)
        self.assertEqual(tracker.on_position(23, False, 2)[0]["kind"], "line")

    def test_a_fast_car_that_reads_nothing_for_a_while_keeps_its_lap(self):
        # Flat out at Insane, real cars often read their first code three pieces past the line.
        tracker = CarTracker(self.track)
        n = len(self.track)
        tracker.index, tracker.steps, tracker._last_seen = 0, 0, 33
        lines = []
        for k in range(1, 2 * n + 4):
            tracker.on_transition(float(k))
            if k % n == 3:
                lines += [e for e in tracker.on_position(self.track.pieces[3].id, False, k + 0.1) if e["kind"] == "line"]
        self.assertEqual([(e["at"], e["valid"], e["after"]) for e in lines], [(n, True, 3), (2 * n, True, 3)])

    def test_laps_driven_without_reading_any_code_all_count_later(self):
        # Groundshock, with bad grip after a bump: over two laps without a code, then one just before the line.
        n, last = len(self.track), self.track.pieces[-1].id
        tracker = CarTracker(self.track)
        tracker.index, tracker.steps, tracker._last_seen = 0, 0, 33
        for k in range(1, 3 * n):
            self.assertEqual([e["kind"] for e in tracker.on_transition(float(k))], ["step"])
        lines = [e for e in tracker.on_position(last, False, 3 * n - 0.5) if e["kind"] == "line"]
        self.assertEqual([(e["at"], e["valid"]) for e in lines], [(n, True), (2 * n, True)])
        self.assertEqual(tracker.steps, n - 1)

    def test_a_joint_too_many_before_the_line_is_not_a_crossing(self):
        tracker = CarTracker(self.track)
        n = len(self.track)
        tracker.index, tracker.steps, tracker._last_seen = 0, 0, 33
        for k in range(1, n + 1):
            tracker.on_transition(float(k))  # one of these was only a bump
        self.assertEqual(tracker.index, 0)
        events = tracker.on_position(self.track.pieces[-1].id, False, n + 0.1)
        self.assertEqual([e["kind"] for e in events], ["step"])
        tracker.on_transition(n + 0.5)
        events = tracker.on_position(33, False, n + 0.6)
        self.assertEqual([(e["at"], e["valid"]) for e in events if e["kind"] == "line"], [(n + 0.5, True)])

    def test_setting_off_from_the_line_is_not_a_crossing(self):
        for track in (None, self.track):
            tracker = CarTracker(track)
            tracker.on_position(17, False, 0)
            tracker.on_transition(1)
            tracker.on_position(34, False, 1.1)
            tracker.on_transition(2)  # stops on the line here
            tracker.mark_start()
            events = tracker.on_position(33, False, 6)
            self.assertEqual([e for e in events if e["kind"] == "line"], [], track)

    def test_maps_saved_from_the_old_start_are_rotated_to_the_line(self):
        old = TrackMap.from_pieces([REAL_OVAL[-1], *REAL_OVAL[:-1]])
        self.assertEqual(TrackMap.from_json(old.to_json()).signature(), REAL_OVAL)

    def test_unknown_piece_is_a_mismatch(self):
        tracker = CarTracker(self.track)
        self.assertEqual(tracker.on_position(40, False, 0), [{"kind": "mismatch", "piece": 40}])

    def test_a_misread_piece_does_not_lose_the_car_or_its_lap(self):
        # A real Guardian once read piece 40 as "80", which doesn't exist.
        for bad in range(len(self.track)):
            tracker = CarTracker(self.track)
            lines, now = [], 0.0
            for i in [*range(len(self.track))] * 3 + [0]:
                piece = self.track.pieces[i]
                now += 1
                events = tracker.on_transition(now)
                events += tracker.on_position(80 if i == bad else piece.id, piece.flipped, now + 0.1)
                events += tracker.on_position(piece.id, piece.flipped, now + 0.2)
                lines += [e["valid"] for e in events if e["kind"] == "line"]
            self.assertEqual(lines[-2:], [True, True], f"misread on piece {bad}: {lines}")


class HubLearningTests(unittest.TestCase):
    """Replay the real U-turn recording through a hub, as if a player drove it."""

    def replay_into_hub(self, hub):
        car = Car("real", 8, "#ff0000", hub._on_car_event)
        hub._add_car(car)
        for line in LANES.read_text().splitlines():
            if not line.startswith("#") and line.strip():
                car.handle_message(bytes.fromhex(line.split()[2]))
        # The recording stops just as the car rolls over the line: add its next report.
        car.handle_message(protocol.encode_position_update(1, 33, -64.5, 400))
        return [e for e in hub._events]

    def test_a_bump_that_looks_like_a_joint_does_not_cost_the_lap(self):
        # From a real race: hit from behind on piece 17, Skull felt two joints at
        # once and missed the codes. The next piece, 23, was then as near ahead
        # as behind, the hub lost the car, and its lap wasn't counted.
        layout = [(33, 0, False), (20, -1, False), (36, 0, False), (17, -1, False), (23, 1, True), (17, 1, True),
                  (23, -1, False), (20, -1, False), (34, 0, False)]
        t = CarTracker(TrackMap.from_pieces(layout))
        now, lines = 0.0, []
        for lap in range(3):
            for i, (piece, _, flipped) in enumerate(layout):
                now += 1
                lines += [e for e in t.on_transition(now) if e["kind"] == "line"]
                if lap == 1 and i == 3:
                    t.on_transition(now)  # the bump
                    continue
                lines += [e for e in t.on_position(piece, flipped, now) if e["kind"] == "line"]
                if lap == 1 and i == 4:
                    self.assertEqual((t.index, t.backwards), (4, False))
        self.assertEqual([e["valid"] for e in lines[1:]], [True, True])

    def test_a_car_the_hub_lost_gets_the_benefit_of_the_doubt(self):
        t = CarTracker(TrackMap.from_pieces(BIG_TRACK))
        t.on_position(33, False, 1.0)
        t.index = None
        t.steps = None  # what losing it does
        t.on_position(34, False, 2.0)
        t.on_transition(3.0)
        self.assertEqual([e["valid"] for e in t.on_position(33, False, 3.1) if e["kind"] == "line"], [None])

    def test_two_clean_laps_teach_the_hub_the_track(self):
        hub = Hub(Settings())
        events = self.replay_into_hub(hub)
        self.assertEqual(hub.track.signature(), REAL_OVAL)
        self.assertTrue(any("Track learned from Groundshock" in e.get("text", "") for e in events), events)
        # Once mapped, the U-turn shuttle over the line is called out.
        self.assertEqual([e["kind"] for e in events if e["kind"] == "badlap"], ["badlap"])
        self.assertIsNotNone(hub.snapshot()["track"]["map"])

    def test_a_changed_track_marks_the_map_stale(self):
        hub = Hub(Settings())
        hub._install_map(TrackMap.from_pieces([(34, 0), (33, 0), (40, 0), (20, -1), (20, -1), (40, 0), (20, -1), (20, -1)]), "test")
        events = self.replay_into_hub(hub)
        texts = [e.get("text", "") for e in events]
        self.assertTrue(any("Track changed?" in t for t in texts), texts)
        # ...and the laps driven afterwards re-map it.
        self.assertTrue(any("Track changed: re-mapped" in t for t in texts), texts)
        self.assertEqual(hub.track.signature(), REAL_OVAL)
        self.assertFalse(hub.track.stale)


    def test_scattered_misreads_do_not_mark_the_map_stale(self):
        hub = Hub(Settings())
        hub._install_map(TrackMap.from_pieces(REAL_OVAL), "test")
        car = Car("real", 8, "#ff0000", hub._on_car_event)
        hub._add_car(car)
        for piece in (80, 3, 97, 12):
            hub._on_map_mismatch(car, piece)
        self.assertFalse(hub.track.stale)
        hub._on_map_mismatch(car, 80)  # the same unknown piece again: it's really there
        self.assertTrue(hub.track.stale)


class SimMappingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.track_file = Path(self.tmp.name) / "track.json"
        self.app = make_app(Settings(sim_cars=2, map_speed=1000, track_file=self.track_file), "http://test/")
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hub = self.app[HUB]

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_map_track_drives_a_lap_and_draws_the_cars(self):
        dash = await self.client.ws_connect("/ws")
        await dash.send_json({"type": "hello", "role": "dashboard"})
        await asyncio.sleep(0.5)  # sim cars connecting
        await dash.send_json({"type": "mapTrack"})

        deadline = time.monotonic() + 20
        mapper = None
        while time.monotonic() < deadline:
            msg = await asyncio.wait_for(dash.receive_json(), 5)
            if msg["type"] != "state":
                continue
            mapping = msg["track"]["mapping"]
            if mapping and mapper is None:
                self.assertEqual(len(mapping["carIds"]), 2)  # every car moves, so none is in the way
                mapper = mapping["carIds"][0]
            if msg["track"]["map"] and not mapping:
                break
        else:
            self.fail("mapping did not finish")

        track = msg["track"]["map"]
        self.assertEqual([(p["id"], p["turn"], p["flipped"]) for p in track["pieces"]], SIM_LAYOUT)
        self.assertTrue(track["closed"])
        self.assertEqual(self.hub.cars[mapper].target_speed, 0)  # parked again
        self.assertEqual(load_map(self.track_file).signature(), tuple(SIM_LAYOUT))

        # The mapping car has a place on the map.
        await asyncio.sleep(0.3)
        state = self.hub.snapshot()
        progress = next(c["track"] for c in state["cars"] if c["id"] == mapper)
        self.assertIsNotNone(progress)
        self.assertLessEqual(progress["lo"], progress["mm"])
        self.assertLessEqual(progress["mm"], progress["hi"])
        await dash.close()

    async def test_a_saved_map_loads_and_stop_all_cancels_mapping(self):
        save_map(TrackMap.from_pieces(SIM_LAYOUT), self.track_file)
        hub = Hub(Settings(sim_cars=1, track_file=self.track_file))
        self.assertEqual(hub.snapshot()["track"]["version"], 1)
        self.assertEqual(hub.track.signature(), tuple(SIM_LAYOUT))

        await asyncio.sleep(0.5)
        await self.hub.map_track()
        await asyncio.sleep(0.5)
        car = self.hub.cars[self.hub.mapping["carIds"][0]]
        self.assertGreater(car.target_speed, 0)
        await self.hub.stop_all()
        self.assertIsNone(self.hub.mapping)
        self.assertEqual(car.target_speed, 0)


if __name__ == "__main__":
    unittest.main()
