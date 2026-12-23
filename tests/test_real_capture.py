"""Replay notifications captured from a real Groundshock through the decoder."""

import unittest
from pathlib import Path

from opendrive import protocol
from opendrive.cars import Car
from opendrive.race import LapCounter

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "groundshock_probe.txt"
LANES_FIXTURE = FIXTURES / "groundshock_lanes_uturn.txt"


def load(path=FIXTURE):
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        t, phase, hex_msg = line.split()
        yield float(t), phase, bytes.fromhex(hex_msg)


class RealCaptureTests(unittest.TestCase):
    def test_every_message_decodes_except_one_unknown_handshake_message(self):
        unknown = {protocol.decode(raw).get("id") for _, _, raw in load() if protocol.decode(raw)["type"] == "unknown"}
        self.assertEqual(unknown, {0x86})

    def test_laps_count_on_real_track(self):
        laps = LapCounter()
        events = []
        for t, _, raw in load():
            msg = protocol.decode(raw)
            if msg["type"] == "position":
                event = laps.update(msg["piece"], t)
                if event:
                    events.append(event)
        self.assertEqual(events[0], {"kind": "start"})
        self.assertEqual(events[1]["kind"], "lap")
        self.assertAlmostEqual(events[1]["time"], 6.9, delta=0.2)

    def test_car_state_tracks_lane_changes_and_low_battery(self):
        car = Car("real", 8, "#ff0000", lambda c, m: None)
        offsets = {}
        for _, phase, raw in load():
            car.handle_message(raw)
            offsets[phase] = car.offset
        self.assertEqual(car.name, "Groundshock")
        self.assertLess(offsets["lane-0"], -50)  # moved toward the -67.5 lane
        self.assertGreater(offsets["lane-3"], 50)  # then across to +67.5
        self.assertTrue(car.low_battery)
        self.assertEqual(car.battery_mv, 3372)

    def test_location_ids_map_to_physical_fine_lanes(self):
        # (piece, location) -> fine lane, observed on real Groundshock and Skull runs.
        observed = [
            ((51, 18), 6), ((51, 20), 6), ((34, 12), 6), ((34, 13), 6), ((33, 6), 6),
            ((51, 6), 2), ((51, 8), 2),
            ((51, 37), 12), ((51, 38), 12), ((51, 36), 12),
            ((51, 12), 4), ((51, 14), 4), ((34, 8), 4), ((34, 9), 4), ((33, 4), 4),
        ]
        for (piece, location), lane in observed:
            self.assertEqual(protocol.fine_lane_from_location(piece, location), lane, (piece, location))
        # Curves: 2 rows per lane for lanes 0-9, 3 for the longer outer lanes.
        self.assertEqual(protocol.fine_lane_from_location(18, 12), 6)
        self.assertEqual(protocol.fine_lane_from_location(17, 22), 10)
        self.assertEqual(protocol.fine_lane_from_location(18, 34), 14)
        self.assertIsNone(protocol.fine_lane_from_location(99, 12))  # unknown piece
        # Read backwards, the lanes are mirrored.
        self.assertEqual(protocol.fine_lane_from_location(51, 18, reading_backwards=True), 9)
        self.assertEqual(protocol.fine_lane_offset(0), -67.5)
        self.assertEqual(protocol.fine_lane_offset(4), -31.5)
        self.assertEqual(protocol.fine_lane_offset(15), 67.5)


    def test_calibrated_lane_sweep_lands_in_each_painted_lane(self):
        lanes_by_phase = {}
        for _, phase, raw in load(LANES_FIXTURE):
            msg = protocol.decode(raw)
            if msg["type"] == "position":
                lane = protocol.fine_lane_from_location(msg["piece"], msg["location"])
                if lane is not None:
                    lanes_by_phase.setdefault(phase, set()).add(lane)
        self.assertEqual(lanes_by_phase["calibrate"], {4})
        # Each painted lane is 4 fine lanes wide: 0-3, 4-7, 8-11, 12-15.
        for i in range(4):
            self.assertTrue({lane // 4 for lane in lanes_by_phase[f"lane{i}"]} == {i}, (i, lanes_by_phase[f"lane{i}"]))

    def test_on_a_track_laid_all_one_way_the_flag_means_driving_backwards(self):
        by_phase = {}
        for _, phase, raw in load(LANES_FIXTURE):
            msg = protocol.decode(raw)
            if msg["type"] == "position":
                by_phase.setdefault(phase, set()).add(bool(msg["flags"] & protocol.PARSEFLAG_REVERSE_PARSING))
        self.assertEqual(by_phase.pop("uturn"), {True})
        self.assertTrue(all(flags == {False} for flags in by_phase.values()), by_phase)


class BigTrackTests(unittest.TestCase):
    """Four cars at once on a 13-piece track with 4 pieces laid backwards."""

    LANES = {"groundshock": 13, "guardian": 6, "nuke": 0, "skull": 7}

    def test_each_car_reads_one_lane_everywhere_including_flipped_pieces_and_curves(self):
        for name, lane in self.LANES.items():
            seen, flagged_pieces = set(), set()
            for _, phase, raw in load(FIXTURES / "big_track" / f"{name}.txt"):
                msg = protocol.decode(raw)
                if msg["type"] == "position" and phase == "drive":
                    backwards = bool(msg["flags"] & protocol.PARSEFLAG_REVERSE_PARSING)
                    seen.add(protocol.fine_lane_from_location(msg["piece"], msg["location"], backwards))
                    if backwards:
                        flagged_pieces.add(msg["piece"])
            self.assertEqual(seen, {lane}, name)
            # Every car drove forwards, yet reads these pieces backwards: they're laid that way.
            self.assertEqual(flagged_pieces, {48, 39, 23, 51}, name)


if __name__ == "__main__":
    unittest.main()
