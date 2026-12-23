import tempfile
import unittest
from pathlib import Path

from opendrive.records import Records, track_key
from opendrive.track import TrackMap

OVAL = TrackMap.from_pieces([(33, 0), (17, -1), (18, -1), (36, 0), (18, -1), (17, -1), (34, 0)])


class RecordsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sub" / "records.json"

    def test_records_survive_a_restart(self):
        r, key = Records(self.path), track_key(OVAL)
        self.assertIsNone(r.lap("a", "Ana", "Skull", key, 9.0))  # the first lap ever is no news
        self.assertEqual(r.lap("a", "Ana", "Skull", key, 8.0), "track")
        self.assertIsNone(r.lap("b", "Ben", "Nuke", key, 9.5))
        self.assertEqual(r.lap("b", "Ben", "Nuke", key, 9.2), "personal")
        self.assertIsNone(r.lap("b", "Ben", "Nuke", None, 1.0))  # no map, no records
        r.race("a", "Anna", True, 3)
        r.set_handicap("car", 80)
        r.set_handicap("car", 55)  # not a choice

        r = Records(self.path)
        self.assertEqual(r.tracks[key]["driver"], "Ana")
        self.assertEqual(r.table(key), [{"driver": "Anna", "time": 8.0}, {"driver": "Ben", "time": 9.2}])
        self.assertEqual(r.profile("a", key), {"races": 1, "wins": 1, "takedowns": 3, "laps": 2, "best": 8.0})
        self.assertEqual(r.handicaps, {"car": 80})

    def test_a_different_track_has_its_own_records(self):
        other = TrackMap.from_pieces([(33, 0), (17, -1), (18, -1), (36, 0), (36, 0), (18, -1), (17, -1), (34, 0)])
        self.assertNotEqual(track_key(OVAL), track_key(other))
        other.stale = True
        self.assertIsNone(track_key(other))

    def test_a_damaged_file_is_set_aside(self):
        self.path.parent.mkdir()
        self.path.write_text("{oops")
        self.assertEqual(Records(self.path).drivers, {})
        self.assertTrue(self.path.with_name("records.json.bad").exists())


if __name__ == "__main__":
    unittest.main()
