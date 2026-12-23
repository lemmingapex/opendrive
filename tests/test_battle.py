"""Battle rules, on plain numbers: no cars, no clock."""

import random
import unittest

from opendrive.battle import ENERGY, HP, Battle, BattleSettings
from opendrive.driving import Spot

LAP = 6000.0


class BattleTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.now = 100.0

    def battle(self, *names, lives=False, **settings):
        settings.setdefault("zones", 0)
        return Battle([(n, n.upper()) for n in names], self.events.append, lives=lives,
                      settings=BattleSettings(**settings), rng=random.Random(1))

    def tick(self, battle, /, dt=0.05, **spots):
        self.now += dt
        battle.tick(self.now, {k: v if isinstance(v, Spot) else Spot(v[0], v[1], True, 500) for k, v in spots.items()}, LAP)

    def kinds(self, kind):
        return [e for e in self.events if e["kind"] == kind]

    def test_blaster_hits_the_nearest_car_ahead_and_slows_it(self):
        b = self.battle("a", "near", "far", "behind", "wide")
        self.tick(b, a=(5800, 1), near=(200, 2), far=(500, 1), behind=(5700, 1), wide=(5900, 3))  # over the line
        self.assertTrue(b.action("a", "blaster", self.now))
        self.assertEqual([(e["carId"], e["damage"]) for e in self.kinds("hit")], [("near", 10)])
        self.assertEqual(b.fighters["near"].hp, HP - 10)
        self.assertEqual(b.speed_effect("near", self.now), (0.6, None))
        self.assertEqual(b.speed_effect("near", self.now + 1), (1.0, None))
        self.assertFalse(b.action("a", "blaster", self.now + 0.1))  # still cooling down

    def test_the_phone_knows_who_is_in_its_sights(self):
        b = self.battle("a", "b")
        aim = lambda: b.fighter_snapshot("a", self.now)["aim"]
        self.assertIsNone(aim())  # nobody located yet
        self.tick(b, a=(0, 1), b=(600, 2))
        self.assertEqual(aim(), "B")
        self.tick(b, a=(0, 1), b=(600, 3))
        self.assertIsNone(aim())  # two lanes over
        self.tick(b, a=(0, 1), b=(1500, 1))
        self.assertIsNone(aim())

    def test_blaster_out_of_range_misses_but_costs_energy(self):
        b = self.battle("a", "b")
        self.tick(b, a=(0, 1), b=(1500, 1))
        self.assertTrue(b.action("a", "blaster", self.now))
        self.assertIsNone(self.kinds("shot")[0]["target"])
        self.assertEqual(self.kinds("hit"), [])
        self.assertLess(b.fighters["a"].energy, ENERGY)

    def test_a_car_driving_the_other_way_shoots_the_other_way(self):
        b = self.battle("a", "b")
        self.tick(b, a=Spot(1000, 1, False, 500), b=(700, 1))
        b.action("a", "blaster", self.now)
        self.assertEqual(self.kinds("shot")[0]["target"], "b")

    def test_no_energy_no_shot(self):
        b = self.battle("a", "b")
        self.tick(b, a=(0, 1), b=(300, 1))
        b.fighters["a"].energy = 5
        self.assertFalse(b.action("a", "blaster", self.now))
        self.assertFalse(b.action("a", "nonsense", self.now))
        self.assertFalse(b.action("nobody", "blaster", self.now))

    def test_mine_goes_off_under_the_first_car_in_its_lane(self):
        b = self.battle("a", "b", "c")
        self.tick(b, a=(5990, 1), b=(5700, 2), c=(5500, 1))
        self.assertTrue(b.action("a", "mine", self.now))
        self.tick(b, a=(100, 1), b=(20, 2), c=(5800, 1))  # b passes it in the next lane
        self.assertEqual(self.kinds("hit"), [])
        self.tick(b, a=(300, 1), b=(200, 2), c=(10, 1))
        self.assertEqual([(e["carId"], e["weapon"], e["by"]) for e in self.kinds("hit")], [("c", "mine", "A")])
        self.assertEqual(b.speed_effect("c", self.now)[1], b.settings.crawl_speed)
        self.assertEqual(b.mines, [])

    def test_shield_takes_one_hit(self):
        b = self.battle("a", "b")
        self.tick(b, a=(0, 1), b=(300, 1))
        b.action("b", "shield", self.now)
        b.action("a", "blaster", self.now)
        self.assertEqual(b.fighters["b"].hp, HP)
        self.assertTrue(self.kinds("hit")[0]["shielded"])
        b.action("a", "blaster", self.now + 0.5)
        self.assertEqual(b.fighters["b"].hp, HP - 10)

    def test_emp_zaps_everyone_near_in_both_directions(self):
        b = self.battle("a", "front", "back", "far")
        self.tick(b, a=(100, 1), front=(600, 3), back=(5700, 0), far=(3000, 1))
        b.action("a", "emp", self.now)
        zapped = {c for c in b.fighters if b.fighters[c].emp_until > self.now}
        self.assertEqual(zapped, {"front", "back"})
        self.assertFalse(b.action("front", "blaster", self.now + 0.1))  # its throttle and weapons are dead

    def test_tractor_beam_holds_the_car_ahead_until_let_go_or_empty(self):
        b = self.battle("a", "b", energy_regen=0.0)
        self.tick(b, a=(0, 1), b=(600, 1))
        b.action("a", "tractor", self.now)
        self.assertEqual(b.speed_effect("b", self.now)[0], 0.7)
        self.assertGreater(b.speed_effect("a", self.now)[0], 1)
        self.tick(b, a=(20, 1), b=(620, 2))  # it changed lanes: free
        self.assertEqual(b.speed_effect("b", self.now)[0], 1.0)
        self.tick(b, a=(40, 1), b=(640, 1))
        b.action("a", "tractor", self.now, on=False)
        self.assertEqual(b.speed_effect("b", self.now)[0], 1.0)
        b.action("a", "tractor", self.now + 1)
        for _ in range(200):
            self.tick(b, a=(40, 1), b=(640, 1))
        self.assertFalse(b.fighters["a"].tractor_on)
        self.assertEqual(b.speed_effect("b", self.now)[0], 1.0)

    def test_knocked_out_cars_crawl_then_come_back_untouchable(self):
        b = self.battle("a", "b", blaster_damage=60)
        self.tick(b, a=(0, 1), b=(300, 1))
        b.fighters["a"].energy = 50
        b.action("a", "blaster", self.now)
        b.action("a", "blaster", self.now + 0.5)
        self.assertEqual(b.fighters["a"].takedowns, 1)
        self.assertEqual(b.fighters["a"].energy, ENERGY)  # the prize
        self.assertEqual(b.speed_effect("b", self.now + 0.6), (1.0, b.settings.crawl_speed))  # never parked
        self.now += 5
        self.tick(b, a=(0, 1), b=(300, 1))
        self.assertEqual(b.fighters["b"].hp, HP)
        b.action("a", "blaster", self.now)
        self.assertEqual(b.fighters["b"].hp, HP)

    def test_last_car_standing_runs_out_of_lives(self):
        b = self.battle("a", "b", "c", lives=True, blaster_damage=100, knockout_seconds=0.1, safe_seconds=0)
        for _ in range(3):
            self.now += 1
            self.tick(b, a=(0, 1), b=(300, 1), c=(3000, 1))
            b.action("a", "blaster", self.now)
        self.assertEqual([f.car_id for f in b.alive()], ["a", "c"])
        self.assertEqual([f.car_id for f in b.ranking()], ["a", "c", "b"])
        self.assertEqual(self.kinds("out")[0]["carId"], "b")
        self.assertEqual(b.speed_effect("b", self.now), (1.0, None))  # drives on, out of the way

    def test_sudden_death_makes_hits_hurt_more(self):
        b = self.battle("a", "b", lives=True)
        self.tick(b, a=(0, 1), b=(300, 1))
        b.action("a", "blaster", self.now)
        self.assertEqual(b.fighters["b"].hp, 90)
        self.tick(b, dt=61, a=(0, 1), b=(300, 1))
        self.tick(b, a=(0, 1), b=(300, 1))
        self.assertEqual(len(self.kinds("suddendeath")), 1)
        b.action("a", "blaster", self.now)
        self.assertEqual(b.fighters["b"].hp, 65)

    def test_in_sudden_death_blasters_reach_further_and_further(self):
        b = self.battle("a", "b", lives=True)
        far = {"a": (0, 1), "b": (3000, 1)}
        self.tick(b, **far)
        self.tick(b, dt=60, **far)  # sudden death begins
        b.action("a", "blaster", self.now)
        self.assertEqual(self.kinds("hit"), [])  # 0.9 m, as ever
        self.tick(b, dt=22, **far)
        b.action("a", "blaster", self.now)
        self.assertEqual([e["carId"] for e in self.kinds("hit")], ["b"])

    def test_finished_cars_are_out_of_the_fight(self):
        b = self.battle("a", "b")
        b.finish("b")
        self.tick(b, a=(0, 1), b=(300, 1))
        b.action("a", "blaster", self.now)
        self.assertIsNone(self.kinds("shot")[0]["target"])
        self.assertFalse(b.action("b", "blaster", self.now))

    def test_power_zone_recharges_and_moves(self):
        b = self.battle("a", zones=1)
        self.tick(b, a=(0, 0))
        z = b.zones[0]
        self.assertTrue(z.active)
        b.fighters["a"].energy = 10
        b.settings.energy_regen = 0
        self.tick(b, a=(z.mm - 50, z.lane))
        self.tick(b, a=(z.mm + 50, z.lane))
        self.assertEqual(b.fighters["a"].energy, 60)
        self.assertFalse(z.active)
        self.tick(b, dt=7, a=(z.mm + 60, z.lane))
        self.assertTrue(z.active)

    def test_a_position_correction_is_not_a_drive_over(self):
        b = self.battle("a", "b")
        self.tick(b, a=(1000, 1), b=(0, 1))
        b.action("a", "mine", self.now)
        self.tick(b, a=(1100, 1), b=(1700, 1))
        self.assertEqual(self.kinds("hit"), [])


if __name__ == "__main__":
    unittest.main()
