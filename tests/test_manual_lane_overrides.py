import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from fruit_build_lanes import (build_lanes_with_placeholders, create_lanes,
                               ensure_lane_schema, load_future_events,
                               published_lane_assignments, reset_lanes)
from fruit_import_appletv import ensure_events_schema
from fruit_export_lanes import build_lanes_xmltv
from manual_lane_overrides import ensure_schema
from server.app import create_app
from sports_metadata import ensure_schema as ensure_sports_schema


class ManualLaneOverrideTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "fruit.db"
        self.conn = sqlite3.connect(self.path)
        ensure_events_schema(self.conn)
        ensure_sports_schema(self.conn)
        ensure_lane_schema(self.conn)
        create_lanes(self.conn, 1)
        self.start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
        self._add("published", "Already scheduled", pvid="published")
        self._add("missed", "Unrecognized game", pvid=None)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _add(self, event_id, title, *, pvid):
        self.conn.execute(
            "INSERT INTO events(id,pvid,title,start_utc,end_utc,raw_attributes_json,genres_json,classification_json) VALUES(?,?,?,?,?,?,?,?)",
            (event_id, pvid, title, self.start.isoformat(),
             (self.start + timedelta(hours=2)).isoformat(), "{}", "[]", "[]"),
        )
        self.conn.execute(
            "INSERT INTO playables(event_id,playable_id,provider,logical_service,deeplink_play,priority) VALUES(?,?,?,?,?,?)",
            (event_id, f"{event_id}-playable", "espn", "espn", "espn://example", 1),
        )

    def _candidates(self):
        with patch("sports_metadata.sync_legacy_events", return_value={}):
            return load_future_events(self.conn, 2)

    def test_force_adds_unrecognized_event_and_takes_lane_on_rebuild(self):
        original = self._candidates()
        self.assertEqual(["published"], [event.event_id for event in original])
        build_lanes_with_placeholders(self.conn, original, 1)
        previous = published_lane_assignments(self.conn, 1)
        ensure_schema(self.conn)
        self.conn.execute("INSERT INTO manual_lane_overrides(event_id) VALUES('missed')")
        self.conn.commit()
        reset_lanes(self.conn)
        create_lanes(self.conn, 1)
        candidates = self._candidates()
        self.assertTrue(next(event for event in candidates if event.event_id == "missed").manual_force)
        build_lanes_with_placeholders(self.conn, candidates, 1, previous)
        placed = self.conn.execute("SELECT event_id,chosen_playable_id FROM lane_events WHERE is_placeholder=0").fetchall()
        self.assertEqual([("missed", "missed-playable")], placed)
        xml_path = Path(self.temp.name) / "lanes.xml"
        self.conn.row_factory = sqlite3.Row
        build_lanes_xmltv(self.conn, str(xml_path))
        self.assertIn("Unrecognized game", xml_path.read_text())

    def test_force_bypasses_rejected_sports_interpretation(self):
        self._add("ambiguous", "Washington @ New York", pvid="ambiguous")
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT INTO canonical_events(id,fingerprint,sport_id,start_utc,metadata_json,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?)",
            ("canonical-ambiguous", "ambiguous-fingerprint", "hockey", self.start.isoformat(),
             '{"scheduling_eligible":false}', now, now),
        )
        self.conn.execute(
            "INSERT INTO source_event_records(source,source_event_id,canonical_event_id,confidence,resolution_kind,last_seen_utc) VALUES(?,?,?,?,?,?)",
            ("xtream", "ambiguous", "canonical-ambiguous", 1.0, "test", now),
        )
        self.conn.commit()
        self.assertNotIn("ambiguous", {event.event_id for event in self._candidates()})
        ensure_schema(self.conn)
        self.conn.execute("INSERT INTO manual_lane_overrides(event_id) VALUES('ambiguous')")
        self.conn.commit()
        forced = next(event for event in self._candidates() if event.event_id == "ambiguous")
        self.assertTrue(forced.manual_force)
        self.assertEqual("MANUAL_FORCE", forced.sports_rule)

    def test_inspector_action_validates_source_and_saves_reversible_choice(self):
        app = create_app()
        app.testing = True
        with patch.dict(os.environ, {"FRUIT_DB_PATH": str(self.path)}), \
             patch("server.refresh.start_apply_filters_thread") as rebuild, \
             patch("update_protocol.installation_active", return_value=False):
            client = app.test_client()
            response = client.post("/api/manual-lane-overrides/missed")
            self.assertEqual(202, response.status_code)
            self.assertTrue(client.get("/api/events/missed").get_json()["manual_force"])
            self.assertEqual(1, rebuild.call_count)
            response = client.delete("/api/manual-lane-overrides/missed")
            self.assertEqual(202, response.status_code)
            self.assertFalse(client.get("/api/events/missed").get_json()["manual_force"])
            self.assertEqual(2, rebuild.call_count)
            self.conn.execute("DELETE FROM playables WHERE event_id='missed'")
            self.conn.commit()
            response = client.post("/api/manual-lane-overrides/missed")
            self.assertEqual(400, response.status_code)
            self.assertEqual(2, rebuild.call_count)


if __name__ == "__main__":
    unittest.main()
