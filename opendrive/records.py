"""Drivers' profiles, best laps and car handicaps, kept between runs.

One small JSON file. Lap records belong to a track layout: change the track
and a new table starts, change it back and the old one returns. Drivers are
recognised by the random id their phone keeps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

from .track import TrackMap

log = logging.getLogger(__name__)

HANDICAPS = (100, 90, 80, 70)  # percent of full speed


def track_key(track: TrackMap | None) -> str | None:
    if track is None or track.stale:
        return None
    return hashlib.sha1(repr(track.signature()).encode()).hexdigest()[:12]


class Records:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.drivers: dict[str, dict] = {}
        self.tracks: dict[str, dict] = {}
        self.handicaps: dict[str, int] = {}
        if path and path.exists():
            try:
                data = json.loads(path.read_text())
                self.drivers = dict(data.get("drivers", {}))
                self.tracks = dict(data.get("tracks", {}))
                self.handicaps = {k: v for k, v in data.get("handicaps", {}).items() if v in HANDICAPS}
            except (OSError, ValueError, AttributeError) as e:
                log.warning("Could not read %s, keeping it as %s.bad: %s", path, path.name, e)
                try:
                    path.rename(path.with_name(path.name + ".bad"))
                except OSError:
                    pass

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"drivers": self.drivers, "tracks": self.tracks, "handicaps": self.handicaps}, indent=1))
            tmp.replace(self.path)
        except OSError as e:
            log.warning("Could not save records to %s: %s", self.path, e)

    def driver(self, player_id: str, name: str) -> dict:
        d = self.drivers.setdefault(player_id, {"races": 0, "wins": 0, "takedowns": 0, "laps": 0, "best": {}})
        d["name"] = name
        return d

    def lap(self, player_id: str, name: str, car: str, key: str | None, seconds: float) -> str | None:
        """Count a lap. Returns "track" or "personal" if it's a record, else None."""
        d = self.driver(player_id, name)
        d["laps"] += 1
        result = None
        if key is not None:
            seconds = round(seconds, 2)
            mine = d["best"].get(key)
            if mine is None or seconds < mine:
                d["best"][key] = seconds
                result = "personal" if mine is not None else None
            top = self.tracks.get(key)
            if top is None or seconds < top["time"]:
                self.tracks[key] = {"time": seconds, "driver": name, "car": car, "date": time.strftime("%Y-%m-%d")}
                result = "track" if top is not None else result
        self.save()
        return result

    def race(self, player_id: str, name: str, won: bool, takedowns: int) -> None:
        d = self.driver(player_id, name)
        d["races"] += 1
        d["wins"] += won
        d["takedowns"] += takedowns
        self.save()

    def set_handicap(self, car_id: str, percent: int) -> None:
        if percent not in HANDICAPS:
            return
        self.handicaps[car_id] = percent
        self.save()

    def profile(self, player_id: str, key: str | None) -> dict | None:
        d = self.drivers.get(player_id)
        if d is None:
            return None
        return {"races": d["races"], "wins": d["wins"], "takedowns": d["takedowns"], "laps": d["laps"],
                "best": d["best"].get(key) if key else None}

    def table(self, key: str | None, limit: int = 5) -> list[dict]:
        """The fastest drivers on this track."""
        if key is None:
            return []
        rows = [{"driver": d["name"], "time": d["best"][key]} for d in self.drivers.values() if key in d["best"]]
        return sorted(rows, key=lambda r: r["time"])[:limit]
