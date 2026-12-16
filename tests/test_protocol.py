import struct
import unittest

from opendrive import protocol
from opendrive.cars import LANE_OFFSETS, nearest_lane
from opendrive.race import LapCounter


class EncodeTests(unittest.TestCase):
    def test_sdk_mode(self):
        self.assertEqual(protocol.sdk_mode(), bytes([0x03, 0x90, 0x01, 0x01]))

    def test_set_speed(self):
        msg = protocol.set_speed(800, 1500)
        self.assertEqual(msg[0], len(msg) - 1)
        self.assertEqual(msg[1], 0x24)
        self.assertEqual(struct.unpack("<hhB", msg[2:]), (800, 1500, 0))

    def test_change_lane(self):
        msg = protocol.change_lane(-67.5, 600, 6000)
        self.assertEqual(msg[0], 11)
        self.assertEqual(msg[1], 0x25)
        h_speed, h_accel, offset, hop, tag = struct.unpack("<HHfBB", msg[2:])
        self.assertEqual((h_speed, h_accel, offset, hop), (600, 6000, -67.5, 0))

    def test_u_turn(self):
        self.assertEqual(protocol.u_turn(), bytes([0x03, 0x32, 0x03, 0x00]))

    def test_engine_color_is_17_byte_lights_pattern(self):
        msg = protocol.engine_color("#ff0000")
        self.assertEqual(msg[0], 17)
        self.assertEqual(msg[1], 0x33)
        self.assertEqual(msg[2], 3)  # three channels: red, green, blue
        self.assertEqual(msg[3:8], bytes([protocol.Light.RED, 0, 14, 14, 0]))
        self.assertEqual(msg[8:13], bytes([protocol.Light.GREEN, 0, 0, 0, 0]))


class DecodeTests(unittest.TestCase):
    def test_position_roundtrip(self):
        data = protocol.encode_position_update(location=12, piece=34, offset=22.5, speed=640, flags=0x20)
        self.assertEqual(
            protocol.decode(data),
            {"type": "position", "location": 12, "piece": 34, "offset": 22.5, "speed": 640, "flags": 0x20},
        )

    def test_battery(self):
        self.assertEqual(protocol.decode(protocol.encode_battery_response(3950)), {"type": "battery", "mv": 3950})

    def test_short_or_unknown_messages_do_not_raise(self):
        self.assertEqual(protocol.decode(b"\x01")["type"], "unknown")
        self.assertEqual(protocol.decode(bytes([0x02, 0x27, 0x05]))["type"], "unknown")  # truncated position
        self.assertEqual(protocol.decode(bytes([0x02, 0x77, 0x01]))["id"], 0x77)

    def test_model_from_advertisement(self):
        self.assertEqual(protocol.model_from_manufacturer_data({0xBEEF: bytes([0x00, 0x09, 1, 2, 3, 4])}), 9)
        self.assertIsNone(protocol.model_from_manufacturer_data({0x004C: b"\x02\x15"}))
        self.assertEqual(protocol.model_name(9), "Skull")
        self.assertEqual(protocol.model_name(99), "Car 99")


class LaneTests(unittest.TestCase):
    def test_nearest_lane(self):
        self.assertEqual(nearest_lane(-70), 0)
        self.assertEqual(nearest_lane(-20), 1)
        self.assertEqual(nearest_lane(30), 2)
        self.assertEqual(nearest_lane(500), len(LANE_OFFSETS) - 1)


class LapTests(unittest.TestCase):
    def test_first_crossing_starts_clock_then_laps_count(self):
        laps = LapCounter()
        self.assertIsNone(laps.update(36, 0.0))
        self.assertEqual(laps.update(34, 1.0), {"kind": "start"})
        self.assertIsNone(laps.update(34, 1.1))  # same piece re-reported
        laps.update(18, 3.0)
        event = laps.update(34, 9.0)
        self.assertEqual(event, {"kind": "lap", "lap": 1, "time": 8.0, "best": True})
        laps.update(18, 12.0)
        event = laps.update(34, 19.0)
        self.assertEqual((event["lap"], event["best"]), (2, False))
        self.assertEqual(laps.best_lap, 8.0)

    def test_ignores_implausibly_fast_laps(self):
        laps = LapCounter()
        laps.update(34, 0.0)
        laps.update(33, 0.5)
        self.assertIsNone(laps.update(34, 1.0))
        self.assertEqual(laps.laps, 0)


if __name__ == "__main__":
    unittest.main()
