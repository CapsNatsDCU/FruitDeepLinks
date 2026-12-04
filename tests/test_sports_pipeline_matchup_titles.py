import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from fruit_build_lanes import (build_lanes_with_placeholders, create_lanes,
                               ensure_lane_schema, load_future_events)
from fruit_export_lanes import build_lanes_xmltv
from fruit_import_appletv import ensure_events_schema
from sports_metadata import sync_legacy_events


class MatchupTitlePipelineTests(unittest.TestCase):
    def test_dated_pipe_title_reaches_lane_and_xmltv(self):
        with TemporaryDirectory() as directory:
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            try:
                ensure_events_schema(conn)
                ensure_lane_schema(conn)
                create_lanes(conn, 1)
                start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
                title = f"NHL | {start.month}/{start.day} {start.hour:02d}:{start.minute:02d} Capitals at Rangers"
                conn.execute(
                    "INSERT INTO events(id,pvid,title,channel_name,start_utc,end_utc,raw_attributes_json,genres_json,classification_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    ("xtream:matchup", "xtream:matchup", title, "NHL PPV", start.isoformat(),
                     (start + timedelta(hours=2)).isoformat(),
                     json.dumps({"provider": "xtream", "category_name": "NHL PPV"}), "[]", "[]"),
                )
                conn.execute(
                    "INSERT INTO playables(event_id,playable_id,provider,logical_service,deeplink_play,priority) "
                    "VALUES(?,?,?,?,?,?)",
                    ("xtream:matchup", "matchup-playable", "espn", "espn", "espn://example", 1),
                )
                conn.commit()
                # A previous resolver version cached this source as
                # unrecognized. The next lane rebuild must reconsider it.
                with patch("sports_metadata._source_input_fingerprint", return_value="cached-before-parser-fix"), \
                     patch("sports_metadata._title_participants", return_value=[]):
                    sync_legacy_events(conn, ai_mode="disabled")
                self.assertEqual(0, conn.execute(
                    "SELECT json_extract(ce.metadata_json,'$.scheduling_eligible') "
                    "FROM source_event_records ser JOIN canonical_events ce ON ce.id=ser.canonical_event_id "
                    "WHERE ser.source_event_id='xtream:matchup'"
                ).fetchone()[0])
                candidates = load_future_events(conn, 2)
                self.assertEqual(["xtream:matchup"], [event.event_id for event in candidates])
                self.assertEqual("NHL", conn.execute(
                    "SELECT l.name FROM source_event_records ser "
                    "JOIN canonical_events ce ON ce.id=ser.canonical_event_id "
                    "JOIN leagues l ON l.id=ce.league_id WHERE ser.source_event_id='xtream:matchup'"
                ).fetchone()[0])
                build_lanes_with_placeholders(conn, candidates, 1)
                self.assertEqual((1, "matchup-playable"), tuple(conn.execute(
                    "SELECT lane_id,chosen_playable_id FROM lane_events "
                    "WHERE event_id='xtream:matchup' AND is_placeholder=0"
                ).fetchone()))
                xml_path = Path(directory) / "lanes.xml"
                build_lanes_xmltv(conn, str(xml_path))
                self.assertIn("Capitals", xml_path.read_text())
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
