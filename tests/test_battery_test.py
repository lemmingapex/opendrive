import unittest

from opendrive.battery_test import Result


class VerdictTests(unittest.TestCase):
    def verdict(self, low_at=None, dropped_at=None, duration=120):
        return Result(car=None, lane=0, low_at=low_at, dropped_at=dropped_at).verdict(duration)

    def test_verdicts(self):
        # Times observed on real worn cars on 2026-12-15: Skull/Nuke 4 s, Guardian 6 s, Groundshock 93 s.
        self.assertTrue(self.verdict(low_at=4).startswith("REPLACE"))
        self.assertTrue(self.verdict(low_at=93).startswith("WEAK"))
        self.assertTrue(self.verdict(dropped_at=20).startswith("REPLACE"))
        self.assertEqual(self.verdict(), "OK for this test")
        self.assertEqual(self.verdict(duration=30), "OK so far (short test)")


if __name__ == "__main__":
    unittest.main()
