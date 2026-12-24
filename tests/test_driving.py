"""Speed assists: curves and traffic."""

import unittest

from opendrive.driving import Spot, ahead_mm, curve_plan, curve_speed, lane_change_accel, track_lane, traffic_limit
from opendrive.sim import SimCar
from opendrive.track import CarTracker, TrackMap

# Straight, straight, then left curves: a stadium.
TRACK = TrackMap.from_pieces([(33, 0), (36, 0), (17, -1), (18, -1), (39, 0), (34, 0), (18, -1), (17, -1)])


class DrivingTests(unittest.TestCase):
    def plan(self, mm, lane=1, forward=True, speed=0, want=1800, track=TRACK):
        return curve_plan(track, Spot(mm, lane, forward, speed), want, 1000, 1500, 1500)

    def test_inside_lanes_are_slower(self):
        speeds = [curve_speed(-1, lane, 1000) for lane in range(4)]
        self.assertEqual(speeds, sorted(speeds))
        self.assertLess(speeds[0], 900)
        self.assertGreater(speeds[3], 1100)
        self.assertAlmostEqual(curve_speed(1, 3, 1000), speeds[0])

    def test_one_top_speed_then_one_braking_point(self):
        curve, v = TRACK.pieces[2], curve_speed(-1, 1, 1000)
        speeds = [round(self.plan(mm)[0]) for mm in range(5, int(curve.start), 5)]
        changes = [(a, b) for a, b in zip(speeds, speeds[1:]) if a != b]
        self.assertEqual(changes, [(max(speeds), round(v))])  # down once, never up and down
        self.assertGreater(max(speeds), 1300)
        # From the braking point there's just enough room to slow down gently.
        room = curve.start - 5 * (1 + speeds.index(round(v)))
        self.assertAlmostEqual(room, (max(speeds) ** 2 - v**2) / 3000, delta=6)

    def test_fast_cars_are_told_earlier_because_the_radio_is_slow(self):
        curve, v = TRACK.pieces[2], curve_speed(-1, 1, 1000)
        points = [next(mm for mm in range(5, 2000, 5) if self.plan(mm, speed=speed)[0] < v + 1) for speed in (0, 1400)]
        self.assertAlmostEqual(points[0] - points[1], 1400 * 0.12, delta=6)
        self.assertGreater(self.plan(curve.start - 200, speed=1700)[1], 2500)  # way too fast: brake hard

    def test_steady_through_an_s_bend(self):
        s_bend = TrackMap.from_pieces([(33, 0), (17, -1), (18, 1), (17, -1), (18, -1), (17, -1), (18, -1), (34, 0)])
        start, end = s_bend.pieces[1].start, s_bend.pieces[6].end
        for lane in range(4):
            speeds = {round(self.plan(mm, lane=lane, track=s_bend)[0]) for mm in range(int(start) + 1, int(end), 20)}
            self.assertEqual(speeds, {round(min(curve_speed(t, lane, 1000) for t in (1, -1)))})

    def test_speeds_up_only_after_the_bend(self):
        end = TRACK.pieces[3].end
        v = curve_speed(-1, 1, 1000)
        self.assertAlmostEqual(self.plan(end - 5, speed=1000)[0], v)
        self.assertGreater(self.plan(end + 5, speed=1000)[0], 1300)

    def test_a_slow_driver_gets_what_they_ask_for(self):
        self.assertEqual({self.plan(mm, want=600)[0] for mm in range(0, int(TRACK.lap_mm), 50)}, {600})

    def test_works_driving_backwards_and_on_a_track_without_curves(self):
        self.assertAlmostEqual(self.plan(20, forward=False)[0], curve_speed(-1, 1, 1000))
        self.assertGreater(self.plan(TRACK.pieces[2].start - 20, forward=False)[0], 1300)
        straight = TrackMap.from_pieces([(33, 0), (36, 0), (34, 0)])
        self.assertEqual(self.plan(100, track=straight)[0], 1800)

    def test_swerves_gently_at_speed_and_most_gently_in_curves(self):
        curve = TRACK.pieces[2].start + 50
        self.assertEqual(lane_change_accel(TRACK, curve, 450, 6000), 6000)  # slow cars need the push
        self.assertLess(lane_change_accel(TRACK, 50, 1200, 6000), 3000)
        self.assertLess(lane_change_accel(TRACK, curve, 900, 6000), lane_change_accel(TRACK, 50, 900, 6000))
        self.assertLess(lane_change_accel(None, None, 900, 6000), 3000)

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

    def test_an_outside_lane_takes_longer_round_a_curve(self):
        there = {}
        for offset in (-67.5, 0.0, 67.5):
            tracker = CarTracker(TRACK)
            tracker.lane_offset = offset
            tracker.index, tracker._moved_at = 2, 10.0
            there[offset] = tracker.mm(10.2, 1000) - TRACK.pieces[2].start
        self.assertAlmostEqual(there[0.0], 200)
        self.assertAlmostEqual(there[67.5], 200 * 280 / 347.5)  # a left curve: right is outside
        self.assertAlmostEqual(there[-67.5], 200 * 280 / 212.5)

    def test_speed_between_reports_follows_what_the_car_was_told(self):
        car = SimCar(0, 0, "#ffffff", lambda car, event: None)
        car._speed_guess, car._speed_guess_at = 1300.0, 10.0
        car.set_speed(900, 2000)
        self.assertAlmostEqual(car.speed_now(10.1), 1100)
        self.assertAlmostEqual(car.speed_now(10.5), 900)
        car.set_speed(0, 2000)
        self.assertEqual(car.speed_now(10.6), 0)

    def test_a_car_that_stops_on_a_piece_stays_there(self):
        tracker = CarTracker(TRACK)
        tracker.on_position(36, False, 10.0)
        self.assertAlmostEqual(tracker.mm(10.2, 1000), TRACK.pieces[1].start + 200)
        self.assertAlmostEqual(tracker.mm(15.0, 0), TRACK.pieces[1].start + 200)
        self.assertAlmostEqual(tracker.mm(15.1, 500), TRACK.pieces[1].start + 250)


if __name__ == "__main__":
    unittest.main()
