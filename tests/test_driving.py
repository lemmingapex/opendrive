"""Speed assists: curves and traffic."""

import unittest

from opendrive.driving import Spot, ahead_mm, curve_limit, curve_speed, track_lane, traffic_limit
from opendrive.track import CarTracker, TrackMap

# Straight, straight, then left curves: a stadium.
TRACK = TrackMap.from_pieces([(33, 0), (36, 0), (17, -1), (18, -1), (39, 0), (34, 0), (18, -1), (17, -1)])


class DrivingTests(unittest.TestCase):
    def limit(self, mm, lane=1, forward=True, speed=0):
        return curve_limit(TRACK, Spot(mm, lane, forward, speed), 1000, 1750)

    def test_inside_lanes_are_slower(self):
        speeds = [curve_speed(-1, lane, 1000) for lane in range(4)]
        self.assertEqual(speeds, sorted(speeds))
        self.assertLess(speeds[0], 900)
        self.assertGreater(speeds[3], 1100)
        self.assertAlmostEqual(curve_speed(1, 3, 1000), speeds[0])

    def test_brakes_in_time_for_the_curve(self):
        curve = TRACK.pieces[2]
        v = curve_speed(-1, 1, 1000)
        self.assertAlmostEqual(self.limit(curve.start + 10), v)
        self.assertAlmostEqual(self.limit(curve.start - 1), v, delta=5)
        far, near = self.limit(curve.start - 600), self.limit(curve.start - 200)
        self.assertGreater(far, near)
        self.assertGreater(near, v)
        self.assertGreater(far, 1400)
        # Faster cars must start earlier: radio delay counts as distance.
        self.assertLess(self.limit(curve.start - 300, speed=1500), self.limit(curve.start - 300, speed=500))

    def test_curves_are_seen_when_driving_backwards_and_over_the_line(self):
        self.assertAlmostEqual(self.limit(5, forward=False), curve_speed(-1, 1, 1000), delta=10)
        finish = TRACK.pieces[5]
        self.assertAlmostEqual(self.limit(finish.end - 1), curve_speed(-1, 1, 1000), delta=5)
        self.assertGreater(self.limit(10), 1400)

    def test_does_not_ram_a_slower_car_ahead(self):
        me = Spot(1000, 1, True, 1000)
        lap = TRACK.lap_mm
        self.assertEqual(traffic_limit(me, [Spot(1300, 2, True, 300)], lap), float("inf"))  # other lane
        self.assertEqual(traffic_limit(me, [Spot(900, 1, True, 300)], lap), float("inf"))  # behind
        self.assertEqual(traffic_limit(me, [Spot(1150, 1, True, 300)], lap), 300)
        self.assertEqual(traffic_limit(me, [Spot(1250, 1, True, 300)], lap), 700)
        self.assertEqual(traffic_limit(me, [Spot(1250, 1, True, 1200)], lap), float("inf"))  # pulling away
        self.assertEqual(traffic_limit(me, [Spot(1150, 1, False, 900)], lap), 0)  # head-on

    def test_distances_wrap_and_follow_the_driving_direction(self):
        a, b = Spot(5900, 1, True, 0), Spot(100, 1, True, 0)
        self.assertEqual(ahead_mm(a, b, 6000), 200)
        self.assertEqual(ahead_mm(b, a, 6000), 5800)
        self.assertEqual(ahead_mm(Spot(100, 1, False, 0), a, 6000), 200)
        self.assertEqual(track_lane(0, True), 3)

    def test_a_car_that_stops_on_a_piece_stays_there(self):
        tracker = CarTracker(TRACK)
        tracker.on_position(36, False, 10.0)
        self.assertAlmostEqual(tracker.mm(10.2, 1000), TRACK.pieces[1].start + 200)
        self.assertAlmostEqual(tracker.mm(15.0, 0), TRACK.pieces[1].start + 200)
        self.assertAlmostEqual(tracker.mm(15.1, 500), TRACK.pieces[1].start + 250)


if __name__ == "__main__":
    unittest.main()
