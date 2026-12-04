import sqlite3
import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from fruit_export_lanes import build_lanes_xmltv
from sports_metadata import (applicable_rule, coverage, ensure_schema, resolve_source_event,
                             save_rule, sync_legacy_events, utc_instant, utc_text)
from team_identity import clean_team_name
from catalog_workbench import save_source_mapping


class SportsMetadataTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        ensure_schema(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_team_name_gate_cleans_rank_and_rejects_provider_title_fragments(self):
        self.assertEqual("TEX", clean_team_name("#1 TEX"))
        self.assertEqual("Brewers", clean_team_name("02 Brewers"))
        self.assertEqual("Miami (OH)", clean_team_name("Miami (OH)"))
        self.assertEqual("1. FC Saarbrücken", clean_team_name("1. FC Saarbrücken"))
        for title in (
            "#1 Wisconsin (2026-10-01 19:50:00)",
            "#12 UConn Oct 03 3:00PM ET",
            "#10 Pitt (Virginia Tech vs. #10 Pitt) (2026-10-09 19:04:50)",
            "#14 MIZ - DART vs. YALE (T&M vs. #14 MIZ ) (2026-10-10 12:02:10)",
            "01 : Dodgers",
            "ACCNX: GA Southern",
            "NHL Frozen Frenzy • BOS",
            "Blue Jackets (from 10/12/13)",
            "French Language Broadcast Nashville",
            "8/29 7pm Capitals",
            "7pm",
        ):
            self.assertIsNone(clean_team_name(title), title)

    def test_title_parser_does_not_materialize_composite_names(self):
        bad = resolve_source_event(self.conn, source="xtream", source_event_id="composite", data={
            "title": "#14 MIZ - DART vs. YALE (T&M vs. #14 MIZ ) (2026-10-10 12:02:10)",
            "sport_name": "American football", "league_name": "NCAA FBS",
            "start_utc": "2026-10-10T17:00:00Z",
        })
        self.assertFalse(bad["scheduling_eligible"])
        self.assertEqual(0, self.conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0])
        good = resolve_source_event(self.conn, source="xtream", source_event_id="ranked", data={
            "title": "#1 TEX vs. #2 LSU", "sport_name": "American football",
            "league_name": "NCAA FBS", "start_utc": "2026-10-10T20:00:00Z",
        })
        self.assertTrue(good["resolved"])
        self.assertEqual(["LSU", "TEX"], [row[0] for row in self.conn.execute(
            "SELECT name FROM teams ORDER BY name")])

    def event(self, source, source_id, *, team_a="Washington Capitals", team_b="New York Rangers", start="2026-09-13T20:25:00Z", league="NHL", sport="Hockey", event_type="regular"):
        return resolve_source_event(self.conn, source=source, source_event_id=source_id, data={
            "title": f"{team_a} at {team_b}", "sport_name": sport, "league_name": league,
            "start_utc": start, "event_type": event_type,
            "competitors": [{"name": team_a, "homeAway": "away", "id": "away"}, {"name": team_b, "homeAway": "home", "id": "home"}],
        })

    def test_structured_cross_source_association_and_false_positive_safety(self):
        apple = self.event("apple", "apple-1")
        espn = self.event("espn", "espn-42", start="2026-09-13T20:30:00Z")
        self.assertTrue(apple["resolved"])
        self.assertEqual(apple["canonical_event_id"], espn["canonical_event_id"])
        other = self.event("apple", "apple-2", team_a="Virden Oil Capitals", team_b="Yorkton Terriers")
        self.assertNotEqual(apple["canonical_event_id"], other["canonical_event_id"])
        dc_a = self.event("apple", "dc-a", team_a="D.C. United", team_b="FC Cincinnati", league="MLS", sport="Soccer")
        dc_b = self.event("espn", "dc-b", team_a="DC United", team_b="FC Cincinnati", league="MLS", sport="Soccer", start="2026-09-13T20:30:00Z")
        self.assertEqual(dc_a["canonical_event_id"], dc_b["canonical_event_id"])

    def test_provider_team_ids_remain_observations_and_manual_mapping_is_preserved(self):
        first = self.event("apple", "observed-team-id")
        team_id = self.conn.execute(
            "SELECT team_id FROM canonical_event_participants WHERE event_id=? AND source_identifier='away'",
            (first["canonical_event_id"],),
        ).fetchone()[0]
        self.assertEqual(0, self.conn.execute("SELECT COUNT(*) FROM source_entity_mappings").fetchone()[0])
        save_source_mapping(self.conn, entity_type="team", source="apple", source_id="away", canonical_id=team_id)
        self.event("apple", "conflicting-team-id", team_a="Virden Oil Capitals")
        self.assertEqual(team_id, self.conn.execute(
            "SELECT canonical_id FROM source_entity_mappings WHERE source='apple' AND source_id='away'"
        ).fetchone()[0])
        self.assertEqual(1, self.conn.execute(
            "SELECT COUNT(*) FROM catalog_identity_attention WHERE kind='provider_team_id_conflict' AND status='open'"
        ).fetchone()[0])

    def test_formula_one_has_no_forced_home_away(self):
        result = resolve_source_event(self.conn, source="apple", source_event_id="f1-race", data={
            "title": "Italian Grand Prix", "sport_name": "Motorsports", "league_name": "Formula 1",
            "event_type": "race", "start_utc": "2026-09-06T13:00:00Z", "competitors": [],
        })
        self.assertTrue(result["resolved"])
        participants = self.conn.execute("SELECT * FROM canonical_event_participants WHERE event_id=?", (result["canonical_event_id"],)).fetchall()
        self.assertEqual([], participants)

    def test_rules_are_specific_and_coverage_starts_from_canonical_events(self):
        result = self.event("apple", "wanted", start=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        event = self.conn.execute("SELECT * FROM canonical_events WHERE id=?", (result["canonical_event_id"],)).fetchone()
        team_id = self.conn.execute("SELECT team_id FROM canonical_event_participants WHERE event_id=? LIMIT 1", (event["id"],)).fetchone()[0]
        save_rule(self.conn, target_type="league", target_id=event["league_id"], policy="PRIORITIZE")
        save_rule(self.conn, target_type="team", target_id=team_id, policy="ALWAYS_SCHEDULE")
        rule = applicable_rule(self.conn, event["id"])
        self.assertEqual("ALWAYS_SCHEDULE", rule["policy"])
        self.assertEqual(10000, rule["priority"])
        self.assertEqual("awaiting_source", coverage(self.conn, days=90)[0]["coverage_state"])
        save_rule(self.conn, target_type="event", target_id=event["id"], policy="IGNORE")
        self.assertEqual("IGNORE", applicable_rule(self.conn, event["id"])["policy"])

    def test_utc_contract_handles_epoch_offsets_dst_and_rejects_naive(self):
        self.assertEqual("2026-09-13T20:25:00Z", utc_text("2026-09-13T20:25:00Z"))
        self.assertEqual("2026-09-13T20:25:00Z", utc_text("2026-09-13T16:25:00-04:00"))
        self.assertEqual("2026-03-08T07:30:00Z", utc_text("2026-03-08T03:30:00", source_timezone="America/New_York"))
        self.assertEqual("2026-11-01T05:30:00Z", utc_text("2026-11-01T01:30:00-04:00"))
        self.assertIsNone(utc_instant("2026-09-13T20:25:00"))
        instant = datetime(2026, 9, 13, 20, 25, tzinfo=timezone.utc)
        self.assertEqual(instant, utc_instant(int(instant.timestamp())))
        self.assertEqual(instant, utc_instant(int(instant.timestamp() * 1000)))

    def test_xmltv_round_trip_preserves_absolute_utc_instant(self):
        self.conn.executescript("""
          CREATE TABLE lanes (lane_id INTEGER PRIMARY KEY, name TEXT, logical_number INTEGER);
          CREATE TABLE lane_events (lane_id INTEGER, event_id TEXT, is_placeholder INTEGER, start_utc TEXT, end_utc TEXT, title TEXT);
          CREATE TABLE events (id TEXT PRIMARY KEY, title TEXT, synopsis TEXT, channel_name TEXT, genres_json TEXT, classification_json TEXT, pvid TEXT, hero_image_url TEXT);
          CREATE TABLE event_images (event_id TEXT, img_type TEXT, url TEXT);
        """)
        self.conn.execute("INSERT INTO lanes VALUES(1,'Fruit Lane 1',9000)")
        self.conn.execute("INSERT INTO events VALUES('e','Race','', '', '[]', '[]', '', '')")
        self.conn.execute("INSERT INTO lane_events VALUES(1,'e',0,'2026-11-01T05:30:00Z','2026-11-01T07:30:00Z','Race')")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "guide.xml"
            build_lanes_xmltv(self.conn, str(path))
            programme = ET.parse(path).find("programme")
            parsed = datetime.strptime(programme.attrib["start"], "%Y%m%d%H%M%S %z").astimezone(timezone.utc)
        self.assertEqual(datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc), parsed)

    def test_sync_accepts_production_default_tuple_rows(self):
        """The lane builder opens SQLite without sqlite3.Row (regression for ValueError)."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript("""
              CREATE TABLE events (
                id TEXT PRIMARY KEY, title TEXT, start_utc TEXT, end_utc TEXT,
                raw_attributes_json TEXT, classification_json TEXT,
                channel_provider_id TEXT
              );
              INSERT INTO events VALUES(
                'xtream:realistic-event-id-12345', 'Washington Capitals at Philadelphia Flyers',
                '2026-10-11T17:00:00Z', '2026-10-11T20:00:00Z',
                '{"provider":"xtream","sport_name":"Ice hockey","league_name":"NHL"}', '[]', 'xtream'
              );
            """)
            summary = sync_legacy_events(conn, ai_mode="disabled")
            self.assertEqual(1, summary["resolved"])
            self.assertEqual(1, conn.execute("SELECT COUNT(*) FROM canonical_events").fetchone()[0])
        finally:
            conn.close()

    def test_sync_tolerates_legacy_list_in_provider_metadata_column(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript("""
              CREATE TABLE events (
                id TEXT PRIMARY KEY, title TEXT, start_utc TEXT, end_utc TEXT,
                raw_attributes_json TEXT, classification_json TEXT,
                channel_provider_id TEXT
              );
              INSERT INTO events VALUES(
                'legacy-list-metadata', 'Unstructured sports feed',
                '2026-10-11T17:00:00Z', '2026-10-11T20:00:00Z', '[]', '[]', 'legacy'
              );
            """)
            self.assertEqual(1, sync_legacy_events(conn, ai_mode="disabled")["resolved"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
