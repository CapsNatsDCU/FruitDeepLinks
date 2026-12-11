import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from event_naming import build_normalized_name, ensure_normalized_name_column, programming_name
from xmltv_helpers import build_enhanced_title


class EventNamingTest(unittest.TestCase):
    def test_numbered_provider_listings_keep_programme_and_feed_details(self):
        examples = (
            ("US (ESPN+ 337) | NCAA Men`s Basketball: Boston College vs. Georgia (Boston College vs. Georgia)",
             "[NCAA Men's Basketball] Boston College vs. Georgia (ESPN+)"),
            ("US (Peacock 019) | Chelsea v. Crystal Palace", "Chelsea vs. Crystal Palace (Peacock)"),
            ("US (ESPN+ 494) | Volleyball: Trinity (TX) vs. Calvin (Trinity (TX) vs. Calvin)",
             "[Volleyball] Trinity (TX) vs. Calvin (ESPN+)"),
            ("(FLSP 563) | track: PSU Winter Classic (PSU Winter Classic)",
             "track: PSU Winter Classic (FloSports)"),
            ("US (ESPN+ 459) | Hockey: Wild vs. Ducks (Wild Broadcast)",
             "Hockey: Wild vs. Ducks (Wild Broadcast) (ESPN+)"),
            ("US (ESPN+ 468) | NCAA Basketball: A vs. B • C vs. D (A vs. B)",
             "NCAA Basketball: A vs. B • C vs. D (A vs. B) (ESPN+)"),
        )
        for listing, expected in examples:
            with self.subTest(listing=listing):
                event = {"title": listing + " (2026-12-01 17:00:10)"}
                self.assertEqual(expected, programming_name(event))
                self.assertEqual(expected, build_enhanced_title(event))

    def test_numbered_flohockey_guide_uses_service_and_omits_slot_id(self):
        event = {"title": "(FLSP 281) | FloHockey: Boston Hockey Acad vs Comets (Boston Hockey Acad vs Comets) [409163] (2026-12-11 13:15:00)",
                 "raw_attributes_json": json.dumps({"broadcast_name": "US| FLO ⱽᴵᴾ PPV"})}
        self.assertEqual("[FloHockey] Boston Hockey Acad vs. Comets (FloSports)", build_enhanced_title(event))

    def test_explicit_home_away_roles_use_conventional_road_at_home_order(self):
        event = {
            "title": "Noisy provider title",
            "classification_json": json.dumps([{"type": "league", "value": "NHL"}]),
            "raw_attributes_json": json.dumps({
                "competitors": [
                    {"name": "Montreal Canadiens", "home": True},
                    {"name": "Toronto Maple Leafs", "home": False},
                ]
            }),
        }
        self.assertEqual("[NHL] Toronto Maple Leafs @ Montreal Canadiens", build_normalized_name(event))

    def test_btn_guide_keeps_rank_and_division_and_cleans_slot_and_time(self):
        event = {"title": "(US) (BTN+ 008) | Ice Hockey (W): #10 UM_Duluth at #2 Wisconsin (2026-12-11 17:50:00)",
                 "raw_attributes_json": json.dumps({"broadcast_name": "US| BTN+ PPV"})}
        expected = "[NCAA Women's Ice Hockey] #10 UM Duluth @ #2 Wisconsin (BTN+)"
        self.assertEqual(expected, programming_name(event))
        self.assertEqual(expected, build_enhanced_title(event))

    def test_untyped_title_order_is_preserved_and_pipe_labels_are_supported(self):
        event = {"title": "NHL | Capitals @ Lightning | 2026-09-04 7:00 PM"}
        self.assertEqual("[NHL] Capitals @ Lightning", build_normalized_name(event))
        event["title"] = "NHL | 05 - 8/28 6pm Capitals at Lightning"
        self.assertEqual("[NHL] Capitals @ Lightning", build_normalized_name(event))

    def test_generated_matchup_takes_priority_over_saved_name(self):
        event = {"title": "NHL | Capitals @ Lightning", "normalized_name": "[NHL] Washington @ Tampa Bay"}
        self.assertEqual("[NHL] Capitals @ Lightning", programming_name(event))
        self.assertEqual("[NHL] Capitals @ Lightning", build_enhanced_title(event))
        event["normalized_name"] = "  "
        self.assertEqual("[NHL] Capitals @ Lightning", programming_name(event))

    def test_automatic_name_includes_broadcast_label(self):
        event = {
            "title": "NHL | Capitals @ Lightning",
            "classification_json": json.dumps([
                {"type": "league", "value": "NHL"},
            ]),
            "broadcast_name": "ESPN+",
        }
        self.assertEqual(
            "[NHL] Capitals @ Lightning (ESPN+)",
            programming_name(event),
        )

    def test_nba_pass_home_first_wrapper_renders_road_at_home(self):
        event = {
            "title": ("NEXT | UTA - JAZZ VS POR - TRAIL BLAZERS | Sat 31 Oct 14:00 EDT (US) "
                      "| 8K EXCLUSIVE | US: NBA PASS PPV 1"),
            "channel_name": "US| NBA PASS PPV ⁸ᴷ",
        }
        self.assertEqual("[NBA] TRAIL BLAZERS @ JAZZ (US| NBA PASS PPV ⁸ᴷ)",
                         programming_name(event))
        self.assertEqual("[NBA] TRAIL BLAZERS @ JAZZ (US| NBA PASS PPV ⁸ᴷ)",
                         build_enhanced_title(event))
        event["title"] = event["title"].replace("NBA PASS PPV", "SOCCER PPV")
        self.assertNotIn("[NBA] TRAIL BLAZERS @ JAZZ", programming_name(event))

    def test_next_slot_keeps_matchup_and_uses_actual_service_label(self):
        title = "NEXT | RIGHETTI VS. PASO ROBLES | Mon 30 Nov 10:00 EST (US) | 8K EXCLUSIVE | US: NFHS PPV 28"
        self.assertEqual("RIGHETTI vs. PASO ROBLES (NFHS)", programming_name({"title": title}))

    def test_saved_name_is_fallback_and_does_not_get_broadcast_suffix(self):
        event = {
            "normalized_name": "Game title chosen by operator",
            "title": "NHL Hockey",
            "broadcast_name": "ESPN+",
        }
        self.assertEqual("Game title chosen by operator", programming_name(event))
        self.assertEqual("Game title chosen by operator", build_enhanced_title(event))
        event["normalized_name"] = "  "
        self.assertEqual("NHL Hockey (ESPN+)", programming_name(event))

    def test_migration_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, title TEXT)")
        self.assertTrue(ensure_normalized_name_column(conn))
        self.assertFalse(ensure_normalized_name_column(conn))
        self.assertIn("normalized_name", {row[1] for row in conn.execute("PRAGMA table_info(events)")})


if __name__ == "__main__":
    unittest.main()
