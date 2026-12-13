import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from fruit_build_lanes import build_lanes_with_placeholders, create_lanes, ensure_lane_schema, load_future_events
from fruit_export_lanes import lanes_xmltv_tree
from premier_league import peacock_fixture, refresh_fixtures
from server.app import create_app
from xtream_ingest import ensure_schema


class PremierLeagueFixtureTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        ensure_schema(self.conn)
        ensure_lane_schema(self.conn)
        create_lanes(self.conn, 2)
        self.kickoff = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=3)
        self.start = self.kickoff - timedelta(minutes=30)
        self.title = f"US (Peacock 005) | Leeds United v. Ipswich Town ({self.start:%Y-%m-%d %H:%M:%S})"
        self.conn.execute(
            "INSERT INTO events(id,pvid,title,start_utc,end_utc,channel_name) VALUES(?,?,?,?,?,?)",
            ("xtream:5", "xtream:5", self.title, self.start.isoformat(),
             (self.kickoff + timedelta(hours=2)).isoformat(), "US| Peacock PPV"),
        )
        self.conn.execute("INSERT INTO playables(event_id,playable_id,provider,logical_service,stream_id) "
                          "VALUES('xtream:5','feed5','xtream','xtream','5')")
        self.conn.commit()
        self.teams = {"teams": [{"id": 1, "name": "Leeds"}, {"id": 2, "name": "Ipswich Town"}]}
        self.fixture = {"id": 8, "team_h": 1, "team_a": 2, "kickoff_time": self.kickoff.isoformat()}
        self.other = dict(self.fixture, id=9, kickoff_time=(self.kickoff + timedelta(days=7)).isoformat())

    def refresh(self, *fixtures):
        payload = {"bootstrap-static/": self.teams, "fixtures/": fixtures}
        refresh_fixtures(self.conn, download=payload.__getitem__)

    def mapping(self):
        return self.conn.execute(
            "SELECT ce.id,ce.start_utc,ce.title,ser.evidence_json FROM source_event_records ser "
            "JOIN canonical_events ce ON ce.id=ser.canonical_event_id WHERE ser.source_event_id='xtream:5'"
        ).fetchone()

    def test_cached_listing_reaches_guide_at_provider_time_and_rechecks_schedule_changes(self):
        self.assertEqual([], load_future_events(self.conn, 2))
        self.refresh(self.fixture, self.other)
        events = load_future_events(self.conn, 2)
        self.assertEqual(1, len(events))
        build_lanes_with_placeholders(self.conn, events, 2)
        mapping = self.mapping()
        self.assertEqual(self.kickoff, datetime.fromisoformat(mapping["start_utc"]))
        self.assertEqual("Ipswich Town at Leeds United", mapping["title"])
        self.assertEqual(8, json.loads(mapping["evidence_json"])["premier_league_fixture"]["fixture_id"])
        lane = self.conn.execute("SELECT * FROM lane_events WHERE is_placeholder=0").fetchone()
        self.assertEqual(self.start, datetime.fromisoformat(lane["start_utc"]))
        self.assertEqual("feed5", lane["chosen_playable_id"])
        expected = "[Premier League] Ipswich Town @ Leeds United (Peacock)"
        programme = next(p for p in lanes_xmltv_tree(self.conn).findall("programme") if p.findtext("title") == expected)
        self.assertEqual(self.start.strftime("%Y%m%d%H%M%S +0000"), programme.get("start"))
        self.assertIn("English Premier League", [tag.text for tag in programme.findall("category")])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "guide.db"
            with sqlite3.connect(path) as live:
                self.conn.backup(live)
            with patch.dict(os.environ, {"FRUIT_DB_PATH": str(path)}):
                guide = create_app().test_client().get("/api/guide", query_string={
                    "start": self.start.isoformat(), "end": self.kickoff.isoformat(),
                    "include_placeholders": "false",
                }).get_json()["programmes"]
        self.assertEqual([(expected, self.start.isoformat(), self.kickoff.isoformat(), "English Premier League")],
                         [(p["title"], p["start_utc"], p["kickoff_utc"], p["league"]) for p in guide])

        revised = self.kickoff - timedelta(minutes=5)
        self.refresh(dict(self.fixture, kickoff_time=revised.isoformat()), self.other)
        self.assertEqual(1, len(load_future_events(self.conn, 2)))
        self.assertEqual(mapping["id"], self.mapping()["id"])
        self.assertEqual(revised, datetime.fromisoformat(self.mapping()["start_utc"]))

        self.refresh(dict(self.fixture, kickoff_time=None), self.other)
        self.assertEqual([], load_future_events(self.conn, 2))
        self.assertNotIn("premier_league_fixture", json.loads(self.mapping()["evidence_json"]))

    def test_rejects_ambiguous_pairs_outside_window_and_missing_streams(self):
        self.refresh(self.fixture, self.other)
        self.assertIsNotNone(peacock_fixture(self.conn, self.title, self.kickoff + timedelta(seconds=5), "xtream:5"))
        for title, start in (
            (self.title, self.start - timedelta(seconds=1)),
            (self.title, self.kickoff + timedelta(minutes=1)),
            (self.title.replace("Ipswich Town", "Chelsea"), self.start),
            (self.title.replace("Peacock", "ESPN+"), self.start),
            (self.title.replace("Leeds United v.", "Replay: Leeds United v."), self.start),
        ):
            self.assertIsNone(peacock_fixture(self.conn, title, start, "xtream:5"))
        self.refresh(self.fixture, dict(self.fixture, id=10))
        self.assertIsNone(peacock_fixture(self.conn, self.title, self.start, "xtream:5"))
        self.refresh(self.fixture)
        self.conn.execute("UPDATE playables SET stream_id=NULL")
        self.assertEqual([], load_future_events(self.conn, 2))

    def test_refresh_failure_retains_last_good_snapshot(self):
        self.refresh(self.fixture)
        with self.assertRaises(KeyError):
            self.refresh(dict(self.fixture, team_a=999))
        with self.assertRaises(sqlite3.IntegrityError):
            self.refresh(self.fixture, self.fixture)
        self.assertIsNotNone(peacock_fixture(self.conn, self.title, self.start, "xtream:5"))
