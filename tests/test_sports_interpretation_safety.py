import json
import sqlite3
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from sports_metadata import _title_participants, ensure_schema, resolve_source_event, sync_legacy_events
from local_ai_event_parser import LocalAIConfig
from sports_catalog import apply_catalog_records
from catalog_workbench import delete_classification_mapping, save_classification_mapping


START = "2026-10-11T17:00:00Z"
AI_CONFIG = LocalAIConfig(True, "http://127.0.0.1:11434/v1", "test-model", 1, .8, 20, "deterministic_first")


class SportsInterpretationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        ensure_schema(self.conn)

    def tearDown(self):
        self.conn.close()

    def confirm_category(self, label, sport, league):
        apply_catalog_records(self.conn, [
            {"entity_type": "league", "name": league, "sport": sport, "source": "manual"},
        ], dry_run=False)
        league_id = self.conn.execute("SELECT id FROM leagues WHERE name=?", (league,)).fetchone()[0]
        save_classification_mapping(self.conn, source="xtream:category", label=f"{label} | {label}",
                                    target_type="league", canonical_id=league_id)

    def resolve(self, source_id, title, category="", **data):
        return resolve_source_event(self.conn, source="xtream", source_event_id=source_id, data={
            "title": title, "start_utc": START,
            "raw_attributes_json": json.dumps({"provider": "xtream", "category_id": category,
                                                "category_name": category}),
            **data,
        }, ai_mode="disabled")

    def event_row(self, result):
        return self.conn.execute("""SELECT ce.*,s.name sport,l.name league FROM canonical_events ce
                                LEFT JOIN sports s ON s.id=ce.sport_id LEFT JOIN leagues l ON l.id=ce.league_id
                                WHERE ce.id=?""", (result["canonical_event_id"],)).fetchone()

    def members(self, result):
        return {(row["display_name"], row["role"]) for row in self.conn.execute(
            "SELECT display_name,role FROM canonical_event_participants WHERE event_id=?", (result["canonical_event_id"],))}

    def test_permanent_team_feeds_keep_association_but_are_not_events(self):
        self.confirm_category("US| MLB TEAM PPV", "Baseball", "MLB")
        self.confirm_category("US| NHL TEAM PPV", "Ice hockey", "NHL")
        nationals = self.resolve("nationals", "US: MLB WASHINGTON NATIONALS RAW", "US| MLB TEAM PPV")
        caps = self.resolve("caps", "US: WASHINGTON CAPITALS", "US| NHL TEAM PPV")
        self.assertFalse(nationals["scheduling_eligible"])
        self.assertEqual("single-team permanent feed", nationals["validation_reason"])
        self.assertEqual({("Washington Nationals", "participant")}, self.members(nationals))
        self.assertEqual(("baseball", "MLB", "no_event"), tuple(self.event_row(nationals)[key] for key in ("sport", "league", "event_type")))
        self.assertFalse(caps["scheduling_eligible"])
        self.assertEqual({("Washington Capitals", "participant")}, self.members(caps))
        self.assertEqual(("ice_hockey", "NHL", "no_event"), tuple(self.event_row(caps)[key] for key in ("sport", "league", "event_type")))

    def test_ambiguous_matchup_requires_verified_category_context(self):
        vague = self.resolve("vague", "WASHINGTON @ NEW YORK", "US| PPV EVENT")
        self.assertFalse(vague["scheduling_eligible"])
        self.assertEqual("ambiguous participants without league context", vague["validation_reason"])

        unverified = self.resolve("nhl-unverified", "WSH @ PHI", "US| NHL PPV")
        self.assertFalse(unverified["scheduling_eligible"])
        self.assertIsNone(self.event_row(unverified)["league"])
        self.assertEqual(0, self.conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0])
        self.confirm_category("US| NHL PPV", "Ice hockey", "NHL")
        self.confirm_category("US| MLB PPV", "Baseball", "MLB")
        nhl = self.resolve("nhl", "WSH @ PHI", "US| NHL PPV")
        mlb = self.resolve("mlb", "WSH @ PHI", "US| MLB PPV")
        self.assertTrue(nhl["scheduling_eligible"])
        self.assertEqual({("Washington Capitals", "away"), ("Philadelphia Flyers", "home")}, self.members(nhl))
        self.assertEqual(("ice_hockey", "NHL", "Washington Capitals at Philadelphia Flyers"), tuple(self.event_row(nhl)[key] for key in ("sport", "league", "title")))
        self.assertTrue(mlb["scheduling_eligible"])
        self.assertEqual({("Washington Nationals", "away"), ("Philadelphia Phillies", "home")}, self.members(mlb))
        self.assertEqual(("baseball", "MLB"), tuple(self.event_row(mlb)[key] for key in ("sport", "league")))

    def test_pipe_titles_with_dates_and_feed_suffixes_resolve_the_fixture(self):
        examples = (
            ("nhl-date", "NHL | 8/29 7pm Capitals at Rangers", "NHL",
             {("Capitals", "away"), ("Rangers", "home")}),
            ("nfl-slot", "NFL | 05 - 8/28 6pm Commanders at Ravens", "NFL",
             {("Commanders", "away"), ("Ravens", "home")}),
            ("nhl-clock", "NHL | Capitals @ Lightning | 7:00 PM", "NHL",
             {("Capitals", "away"), ("Lightning", "home")}),
            ("nhl-timestamp", "NHL | Capitals @ Lightning | 2026-09-01 7:00 PM", "NHL",
             {("Capitals", "away"), ("Lightning", "home")}),
        )
        for source_id, title, league, expected in examples:
            with self.subTest(title=title):
                self.assertEqual(expected, {(p["name"], p["role"]) for p in _title_participants(title)})
                result = self.resolve(source_id, title)
                self.assertTrue(result["scheduling_eligible"])
                self.assertEqual(league, self.event_row(result)["league"])
        for title in (
            "NHL | Capitals @ Lightning | Rangers @ Bruins",
            "NHL | 7pm @ 9pm",
        ):
            with self.subTest(title=title):
                self.assertEqual([], _title_participants(title))
                self.assertFalse(self.resolve(title, title)["scheduling_eligible"])

    def test_numbered_espn_listing_needs_one_explicit_sports_fixture(self):
        def listing(programme):
            return f"US (ESPN+ 337) | {programme} (2026-12-01 17:00:10)"

        result = self.resolve("college", listing(
            "NCAA Men`s Basketball: Boston College vs. Georgia (Boston College vs. Georgia)"))
        self.assertTrue(result["scheduling_eligible"])
        self.assertEqual({("Boston College", "participant"), ("Georgia", "participant")}, self.members(result))
        self.assertEqual("NCAA Men's Basketball", self.event_row(result)["league"])
        for programme in (
            "Hockey: Sharks at Devils (Sharks at Devils) Pregame",
            "Hockey: Sharks vs. Devils • Wild vs. Ducks (Sharks vs. Devils)",
            "Hockey: Sharks vs. Devils (Wild vs. Ducks)",
            "Hockey: Sharks vs. TBD (Sharks vs. TBD)",
            "ESPN+: Boston College vs. Georgia (Boston College vs. Georgia)",
        ):
            with self.subTest(programme=programme):
                self.assertFalse(self.resolve(programme, listing(programme))["scheduling_eligible"])

    def test_btn_fixtures_keep_sport_division_roles_and_rematches(self):
        def listing(label, programme):
            return f"(US) (BTN+ 008) | {label}: {programme} (2026-12-11 17:50:00)"

        canonical_ids = set()
        for label, sport, league in (
            ("Basketball (W)", "basketball", "NCAA Women's Basketball"),
            ("Basketball (M)", "basketball", "NCAA Men's Basketball"),
            ("Ice Hockey (W)", "ice_hockey", "NCAA Women's Ice Hockey"),
            ("Ice Hockey (M)", "ice_hockey", "NCAA Men's Ice Hockey"),
            ("Wrestling", "wrestling", "NCAA Wrestling"),
        ):
            for day in (11, 12):
                title = listing(label, "#10 UM_Duluth at #2 Wisconsin").replace("12-11", f"12-{day}")
                result = self.resolve(f"{label}-{day}", title, start_utc=f"2026-12-{day}T22:50:00Z")
                self.assertTrue(result["scheduling_eligible"])
                self.assertEqual({("UM Duluth", "away"), ("Wisconsin", "home")}, self.members(result))
                row = self.event_row(result)
                self.assertEqual((sport, league), (row["sport"], row["league"]))
                canonical_ids.add(result["canonical_event_id"])
        self.assertEqual(10, len(canonical_ids))
        for label, programme in (
            ("Basketball (M)", "MPSF Men's Volleyball Media Day"),
            ("Basketball (W)", "Media Day at Northwestern"),
            ("Ice Hockey (M)", "TBD at Wisconsin"),
            ("Ice Hockey (W)", "Ohio State at Minnesota at Wisconsin"),
            ("Gymnastics (W)", "Maryland Exhibition: Red vs. Black"),
            ("Studio", "Illinois at Wisconsin"),
        ):
            with self.subTest(programme=programme):
                title = listing(label, programme)
                self.assertEqual([], _title_participants(title))
                self.assertFalse(self.resolve(programme, title)["scheduling_eligible"])

    def test_flosports_repeated_fixture_with_numeric_listing_id(self):
        for label, sport in (("FloHockey", "ice_hockey"), ("FloRugby", "rugby")):
            body = "North_Shore vs South (North_Shore vs South) [409156]"
            title = f"(FLSP 365) | {label}: {body} (2026-12-11 18:30:00)"
            result = self.resolve(label, title)
            self.assertTrue(result["scheduling_eligible"])
            self.assertEqual({("North Shore", "participant"), ("South", "participant")}, self.members(result))
            self.assertEqual(sport, self.event_row(result)["sport"])
            self.assertIsNone(self.event_row(result)["league"])
            mismatch = title.replace("(North_Shore vs South)", "(North_Shore vs East)")
            self.assertFalse(self.resolve(label + "-conflict", mismatch)["scheduling_eligible"])

    def test_college_ppv_dated_matchups_keep_division_and_neutral_roles(self):
        for prefix, league in (("NCAAM", "NCAA Men's Basketball"), ("NCAAW", "NCAA Women's Basketball")):
            title = f"{prefix}: Boston University vs Maine @ Dec 12 1:00 PM :NCAAB  01"
            result = self.resolve(prefix, title)
            self.assertTrue(result["scheduling_eligible"])
            self.assertEqual(league, self.event_row(result)["league"])
            self.assertEqual({("Boston University", "participant"), ("Maine", "participant")}, self.members(result))
            self.assertFalse(self.resolve(prefix + "-studio", title.replace("Boston University vs Maine", "Countdown to Tip Off"))["scheduling_eligible"])

    def test_dazn_requires_a_scoped_competition_and_one_matchup(self):
        for programme, competition, sport, members in (
            ("Surrey 89ers v Leicester Riders", "Super League Basketball", "basketball", {"Surrey 89ers", "Leicester Riders"}),
            ("Bayern Munich vs. Nürnberg", "Frauen Bundesliga", "soccer", {"Bayern Munich", "Nürnberg"}),
        ):
            title = f"Next | {programme} | {competition} | 2026-12-11 | 19:30 (GMT) | 8K EXCLUSIVE | US: DAZN PPV 33"
            result = self.resolve(competition, title)
            self.assertTrue(result["scheduling_eligible"])
            self.assertEqual({(name, "participant") for name in members}, self.members(result))
            row = self.event_row(result)
            self.assertEqual((sport, competition), (row["sport"], row["league"]))
        for body in ("Alpha vs. Beta | Premier League", "Alpha vs. TBD | Frauen Bundesliga",
                     "Alpha vs. Beta vs. Gamma | Frauen Bundesliga", "Alpha vs. Beta: Weigh-In | Frauen Bundesliga",
                     "Alpha vs. Beta | Episode 2 | Frauen Bundesliga", "Chris Vernon Show | NBA"):
            with self.subTest(body=body):
                title = f"Next | {body} | 2026-12-11 | 19:30 (GMT) | 8K EXCLUSIVE | US: DAZN PPV 33"
                self.assertFalse(self.resolve(body, title)["scheduling_eligible"])
        weigh_in = "Next | Soro vs. Liddard: Weigh-In | Matchroom Boxing | 2026-12-11 | 16:00 (GMT) | 8K EXCLUSIVE | US: DAZN PPV 26"
        result = self.resolve("weigh-in", weigh_in, sport_name="Boxing", league_name="Matchroom Boxing",
                              competitors=[{"name": "Soro"}, {"name": "Liddard"}])
        self.assertFalse(result["scheduling_eligible"])

    def test_sparse_mirror_retains_verified_matchup_only_for_same_game(self):
        self.conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,title TEXT,start_utc TEXT,end_utc TEXT,raw_attributes_json TEXT,classification_json TEXT)")
        rich_ids = {}
        for source_id, mirror_title, mirror_start, program_type in (
            ("xtream:same", "NHL PPV", START, None),
            ("xtream:non-game", "- NO EVENT STREAMING -", START, None),
            ("xtream:postgame", "NHL PPV", START, "postgame"),
            ("xtream:reused", "NHL PPV", "2026-10-12T17:00:00Z", None),
        ):
            rich = resolve_source_event(self.conn, source="xtream", source_event_id=source_id, data={
                "title": "Capitals at Rangers", "sport_name": "Hockey", "league_name": "NHL",
                "start_utc": START,
                "competitors": [{"name": "Washington Capitals", "homeAway": "away"},
                                {"name": "New York Rangers", "homeAway": "home"}],
            }, ai_mode="disabled")
            self.assertTrue(rich["scheduling_eligible"])
            rich_ids[source_id] = rich["canonical_event_id"]
            self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
                source_id, mirror_title, mirror_start, "2026-10-12T21:00:00Z",
                json.dumps({"provider": "xtream", "program_type": program_type}), "[]",
            ))
        sync_legacy_events(self.conn, ai_mode="disabled")
        mappings = {row["source_event_id"]: row["canonical_event_id"] for row in self.conn.execute(
            "SELECT source_event_id,canonical_event_id FROM source_event_records"
        )}
        self.assertEqual(rich_ids["xtream:same"], mappings["xtream:same"])
        for source_id in ("xtream:non-game", "xtream:postgame", "xtream:reused"):
            self.assertNotEqual(rich_ids[source_id], mappings[source_id])
            metadata = json.loads(self.conn.execute(
                "SELECT ce.metadata_json FROM canonical_events ce JOIN source_event_records ser "
                "ON ser.canonical_event_id=ce.id WHERE ser.source_event_id=?", (source_id,)
            ).fetchone()[0])
            self.assertFalse(metadata["scheduling_eligible"])

    def test_explicit_football_listing_with_provider_wrappers(self):
        title = "(FLSP 733) | football: Bridgewater College (VA) vs Roanoke (Bridgewater (VA) vs Roanoke) (2026-10-31 14:00:55)"
        participants = _title_participants(title)
        self.assertEqual([("Bridgewater College (VA)", "away"), ("Roanoke", "home")],
                         [(item["name"], item["role"]) for item in participants])
        game = self.resolve("flo-football", title, "US| FLO VIP PPV", competitors=participants)
        self.assertTrue(game["scheduling_eligible"])
        self.assertEqual("validated two-team american_football matchup", game["validation_reason"])
        ncaa = "US (ESPN+ 500) | NCAA Football: Villanova vs. Lafayette (Villanova vs. Lafayette) (2026-10-31 12:30:00)"
        college = self.resolve("espn-football", ncaa, "US| ESPN+ PPV",
                               competitors=_title_participants(ncaa))
        self.assertTrue(college["scheduling_eligible"])
        composite = "US (ESPN+ 483) | NCAA Football: BC vs. DUKE • CAL vs. NCSU (BC vs. DUKE ) (2026-10-31 12:01:55)"
        self.assertEqual([], _title_participants(composite))
        # The wrapper cannot make a mixed-category or stale generic title
        # into an independently identified football event.
        generic = "US (ESPN+ 490) | ESPN+: Old Dominion vs. Louisiana Tech (Old Dominion vs. Louisiana Tech) (2026-10-31 12:02:30)"
        self.assertEqual([], _title_participants(generic))
        self.assertFalse(self.resolve("generic", generic, "US| ESPN+ PPV")["scheduling_eligible"])
        self.assertEqual([], _title_participants("Soccer: Radford vs. Old Dominion"))

    def test_mls_fixture_titles_keep_teams_without_provider_clock(self):
        titles = (
            "Charlotte FC vs Orlando City @ Oct 31 1:00 PM :MLS  01",
            "(Apple) (MLS) 001 |  Charlotte vs. Orlando  (2026-10-31 12:55:00)",
            "(Apple) (MLS) 002 |  Charlotte vs. Orlando (Spanish) (2026-10-31 12:55:05)",
        )
        for index, title in enumerate(titles):
            with self.subTest(title=title):
                participants = _title_participants(title)
                self.assertEqual(["away", "home"], [item["role"] for item in participants])
                result = self.resolve(f"mls-fixture-{index}", title, "US| MLS PPV")
                self.assertTrue(result["scheduling_eligible"])
                self.assertEqual("validated two-team MLS matchup", result["validation_reason"])
        self.assertEqual([], _title_participants(
            "(Apple) (MLS) 032 | MLS Wrap_Up  (2026-11-02 00:10:00)"))
        self.assertFalse(self.resolve("unscoped", "WASHINGTON @ NEW YORK")["scheduling_eligible"])

    def test_mls_title_parser_change_reprocesses_existing_source(self):
        self.conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,title TEXT,start_utc TEXT,end_utc TEXT,raw_attributes_json TEXT,classification_json TEXT)")
        title = "Charlotte FC vs Orlando City @ Oct 31 1:00 PM :MLS  01"
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
            "xtream:mls-existing", title, "2026-10-31T17:00:00Z", "2026-10-31T21:00:00Z",
            json.dumps({"provider": "xtream", "category_name": "US| MLS PPV"}), "[]"))
        with patch("sports_metadata._title_participants", return_value=[]):
            sync_legacy_events(self.conn, ai_mode="disabled")
        before = self.conn.execute("SELECT metadata_json FROM canonical_events").fetchone()[0]
        self.assertFalse(json.loads(before)["scheduling_eligible"])

        result = sync_legacy_events(self.conn, ai_mode="disabled")
        self.assertEqual(1, result["resolved"])
        current = self.conn.execute(
            "SELECT ce.metadata_json FROM source_event_records ser JOIN canonical_events ce "
            "ON ce.id=ser.canonical_event_id WHERE ser.source_event_id='xtream:mls-existing'"
        ).fetchone()[0]
        self.assertTrue(json.loads(current)["scheduling_eligible"])

    def test_nba_los_angeles_alias_resolves_and_merges_provider_feeds(self):
        short = self.resolve("nba-short", "San Antonio Spurs vs LA Clippers @ Dec 13 7:00 PM :NBA  05")
        full = self.resolve("nba-full", "San Antonio Spurs vs Los Angeles Clippers @ Dec 13 7:00 PM :NBA  05")
        self.assertTrue(short["scheduling_eligible"])
        self.assertEqual(short["canonical_event_id"], full["canonical_event_id"])
        self.assertIn(("Los Angeles Clippers", "home"), self.members(short))

    def test_numbered_nba_and_sportsnet_nhl_fixtures(self):
        cases = (
            ("Boston Celtics vs Chicago Bulls @ Oct 30 7:30 PM :NBA  02", "NBA"),
            ("NHL: Winnipeg vs Florida @ Oct 30 7:00 PM :Sportsnet+  11", "NHL"),
        )
        for index, (title, league) in enumerate(cases):
            with self.subTest(title=title):
                self.assertEqual(2, len(_title_participants(title)))
                result = self.resolve(f"numbered-{index}", title)
                self.assertTrue(result["scheduling_eligible"])
                self.assertEqual(f"validated two-team {league} matchup", result["validation_reason"])

    def test_peacock_wrapper_preserves_fixture_names_without_granting_context(self):
        peacock = "US (Peacock 018) | Aston Villa v. Fulham (2026-10-31 15:30:05)"
        self.assertEqual(["Aston Villa", "Fulham"],
                         [item["name"] for item in _title_participants(peacock)])
        result = self.resolve("peacock-epl", peacock, "US| PEACOCK PPV")
        self.assertFalse(result["scheduling_eligible"])
        self.assertEqual("ambiguous participants without league context", result["validation_reason"])

        self.assertEqual([], _title_participants("US (Peacock 018) | Aston Villa v. Fulham Pregame (2026-10-31 15:30:05)"))

    def test_peacock_fixture_reprocesses_away_from_unrelated_unknown_event(self):
        self.conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,title TEXT,start_utc TEXT,end_utc TEXT,raw_attributes_json TEXT,classification_json TEXT)")
        start = "2026-10-31T19:30:05Z"
        self.conn.executemany("INSERT INTO events VALUES(?,?,?,?,?,?)", (
            (source_id, title, start, "2026-10-31T23:30:05Z",
             json.dumps({"provider": "xtream", "category_name": category}), "[]")
            for source_id, title, category in (
                ("xtream:other", "College Sports Channel", "US| FLO PPV"),
                ("xtream:peacock", "US (Peacock 018) | Aston Villa v. Fulham (2026-10-31 15:30:05)",
                 "US| PEACOCK PPV"),
            )
        ))
        with patch("sports_metadata._title_participants", return_value=[]):
            sync_legacy_events(self.conn, ai_mode="disabled")
        def canonical_id(source_id):
            return self.conn.execute(
                "SELECT canonical_event_id FROM source_event_records WHERE source_event_id=?", (source_id,)
            ).fetchone()[0]
        self.assertEqual(canonical_id("xtream:other"), canonical_id("xtream:peacock"))

        sync_legacy_events(self.conn, ai_mode="disabled")
        self.assertNotEqual(canonical_id("xtream:other"), canonical_id("xtream:peacock"))
        metadata = json.loads(self.conn.execute(
            "SELECT metadata_json FROM canonical_events WHERE id=?", (canonical_id("xtream:peacock"),)
        ).fetchone()[0])
        self.assertFalse(metadata["scheduling_eligible"])

    def test_espn_hockey_broadcast_fixture_is_eligible_but_pregame_is_not(self):
        self.conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,title TEXT,start_utc TEXT,end_utc TEXT,raw_attributes_json TEXT,classification_json TEXT)")
        fixture = "US (ESPN+ 337) | Hockey: Blackhawks vs. Bruins (Blackhawks Broadcast) (2026-10-31 12:30:20)"
        pregame = "US (ESPN+ 338) | Hockey: Blackhawks vs. Bruins Pregame (Bruins Broadcast) (2026-10-31 12:30:25)"
        self.assertEqual(["Blackhawks", "Bruins"], [p["name"] for p in _title_participants(fixture)])
        self.assertEqual([], _title_participants(pregame))
        for source_id, title in (("xtream:hockey-fixture", fixture), ("xtream:hockey-pregame", pregame)):
            self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
                source_id, title, "2026-10-31T16:30:20Z", "2026-10-31T20:30:20Z",
                json.dumps({"provider": "xtream", "category_name": "US| ESPN+ PPV"}), "[]"))
        sync_legacy_events(self.conn, ai_mode="disabled")
        eligibility = {}
        for source_id in ("xtream:hockey-fixture", "xtream:hockey-pregame"):
            metadata = self.conn.execute(
                "SELECT ce.metadata_json FROM source_event_records ser JOIN canonical_events ce "
                "ON ce.id=ser.canonical_event_id WHERE ser.source_event_id=?", (source_id,),
            ).fetchone()[0]
            eligibility[source_id] = json.loads(metadata)["scheduling_eligible"]
        self.assertTrue(eligibility["xtream:hockey-fixture"])
        self.assertFalse(eligibility["xtream:hockey-pregame"])

    def test_nba_pass_pipe_fixture_keeps_teams_and_is_eligible(self):
        title = ("NEXT | UTA - JAZZ VS POR - TRAIL BLAZERS | Sat 31 Oct 14:00 EDT (US) "
                 "| 8K EXCLUSIVE | US: NBA PASS PPV 1")
        self.assertEqual(["TRAIL BLAZERS", "JAZZ"],
                         [p["name"] for p in _title_participants(title)])
        result = self.resolve("nba-pass", title, "US| NBA PASS PPV ⁸ᴷ")
        self.assertTrue(result["resolved"])
        self.assertTrue(result["scheduling_eligible"])
        self.assertEqual({("TRAIL BLAZERS", "away"), ("JAZZ", "home")},
                         self.members(result))
        self.assertEqual([], _title_participants(title.replace("NBA PASS PPV", "SOCCER PPV")))

    def test_nba_pass_parser_update_reconsiders_cached_wrong_roles(self):
        title = ("NEXT | UTA - JAZZ VS POR - TRAIL BLAZERS | Sat 31 Oct 14:00 EDT (US) "
                 "| 8K EXCLUSIVE | US: NBA PASS PPV 1")
        with (patch("sports_metadata._source_input_fingerprint", return_value="old-parser"),
              patch("sports_metadata._title_participants", return_value=[
                  {"name": "JAZZ", "role": "away"},
                  {"name": "TRAIL BLAZERS", "role": "home"}])):
            old = self.resolve("nba-pass-reused", title, "US| NBA PASS PPV ⁸ᴷ")
        self.assertEqual({("JAZZ", "away"), ("TRAIL BLAZERS", "home")}, self.members(old))
        updated = self.resolve("nba-pass-reused", title, "US| NBA PASS PPV ⁸ᴷ")
        self.assertEqual({("TRAIL BLAZERS", "away"), ("JAZZ", "home")}, self.members(updated))
        self.assertEqual("TRAIL BLAZERS at JAZZ", self.event_row(updated)["title"])

    def test_legacy_refresh_promotes_wrapped_football_fixture(self):
        self.conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,title TEXT,start_utc TEXT,end_utc TEXT,raw_attributes_json TEXT,classification_json TEXT)")
        title = "US (ESPN+ 500) | NCAA Football: Villanova vs. Lafayette (Villanova vs. Lafayette) (2026-10-31 12:30:00)"
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (
            "xtream:fixture", title, "2026-10-31T16:30:00Z", "2026-10-31T20:30:00Z",
            json.dumps({"provider": "xtream", "category_name": "US| ESPN+ PPV"}), "[]"))
        sync_legacy_events(self.conn, ai_mode="disabled")
        metadata = json.loads(self.conn.execute("SELECT metadata_json FROM canonical_events").fetchone()[0])
        self.assertTrue(metadata["scheduling_eligible"])
        self.assertEqual(2, metadata["provenance"]["independent_participant_count"])

    def test_global_category_mapping_does_not_promote_and_title_conflict_wins(self):
        apply_catalog_records(self.conn, [
            {"entity_type": "league", "name": "NHL", "sport": "Ice hockey", "source": "manual"},
        ], dry_run=False)
        league_id = self.conn.execute("SELECT id FROM leagues WHERE name='NHL'").fetchone()[0]
        save_classification_mapping(self.conn, source="*", label="Mixed PPV",
                                    target_type="league", canonical_id=league_id)
        global_only = self.resolve("global-category", "WSH @ PHI", "Mixed PPV")
        self.assertFalse(global_only["scheduling_eligible"])
        self.assertIsNone(self.event_row(global_only)["league"])
        self.confirm_category("Mixed PPV", "Ice hockey", "NHL")
        conflict = self.resolve("conflicting-category", "MLB: Nationals at Phillies", "Mixed PPV")
        metadata = json.loads(self.event_row(conflict)["metadata_json"])
        self.assertEqual("MLB", self.event_row(conflict)["league"])
        self.assertTrue(metadata["provenance"]["category_mapping_conflict"])

    def test_same_category_name_with_different_id_does_not_inherit_mapping(self):
        self.confirm_category("US| NHL PPV", "Ice hockey", "NHL")
        result = self.resolve("different-category-id", "WSH @ PHI", "US| NHL PPV",
                              raw_attributes_json=json.dumps({
                                  "provider": "xtream", "category_id": "other",
                                  "category_name": "US| NHL PPV",
                              }))
        self.assertFalse(result["scheduling_eligible"])

    def test_category_name_change_does_not_inherit_mapping(self):
        self.confirm_category("NHL-PPV", "Ice hockey", "NHL")
        result = self.resolve("renamed-category", "WSH @ PHI", "NHL PPV",
                              raw_attributes_json=json.dumps({
                                  "provider": "xtream", "category_id": "NHL-PPV",
                                  "category_name": "NHL PPV",
                              }))
        self.assertFalse(result["scheduling_eligible"])

    def test_opaque_provider_sport_and_league_ids_are_not_classification(self):
        data = {"sport_name": "123", "league_name": "Q456",
                "competitors": [{"name": "Washington Capitals", "homeAway": "away"},
                                {"name": "New York Rangers", "homeAway": "home"}]}
        unverified = self.resolve("opaque-classification", "Capitals at Rangers", "Mixed PPV", **data)
        row = self.event_row(unverified)
        self.assertFalse(unverified["scheduling_eligible"])
        self.assertIsNone(row["sport"])
        self.assertIsNone(row["league"])
        self.assertFalse(json.loads(row["metadata_json"])["provenance"]["independent_context"])
        self.confirm_category("Mixed PPV", "Ice hockey", "NHL")
        verified = self.resolve("mapped-classification", "Capitals at Rangers", "Mixed PPV", **data)
        self.assertTrue(verified["scheduling_eligible"])
        self.assertEqual("NHL", self.event_row(verified)["league"])

    def test_revoked_category_mapping_rechecks_prior_resolution(self):
        self.confirm_category("US| NHL PPV", "Ice hockey", "NHL")
        first = self.resolve("revoked", "WSH @ PHI", "US| NHL PPV")
        self.assertTrue(first["scheduling_eligible"])
        delete_classification_mapping(self.conn, source="xtream:category",
                                      label="US| NHL PPV | US| NHL PPV")
        second = self.resolve("revoked", "WSH @ PHI", "US| NHL PPV")
        self.assertFalse(second["scheduling_eligible"])
        self.assertNotEqual(first["canonical_event_id"], second["canonical_event_id"])
        old = self.event_row(first)
        self.assertEqual("superseded", old["status"])
        self.assertFalse(json.loads(old["metadata_json"])["scheduling_eligible"])

    def test_changed_category_mapping_rechecks_prior_scope(self):
        self.confirm_category("Mixed PPV", "Ice hockey", "NHL")
        first = self.resolve("remapped", "WSH @ PHI", "Mixed PPV")
        self.assertEqual("NHL", self.event_row(first)["league"])
        self.confirm_category("Mixed PPV", "Baseball", "MLB")
        second = self.resolve("remapped", "WSH @ PHI", "Mixed PPV")
        self.assertEqual("MLB", self.event_row(second)["league"])
        self.assertNotEqual(first["canonical_event_id"], second["canonical_event_id"])
        self.assertEqual("superseded", self.event_row(first)["status"])

    def test_at_symbol_matchup_is_not_misclassified_by_live_description(self):
        result = self.resolve(
            "epg-live",
            "NFL | Commanders @ Ravens",
            raw_attributes_json=json.dumps({
                "provider": "xtream",
                "category_name": "US| NFL PPV",
                "epg_description": "NFL live coverage",
            }),
        )

        self.assertTrue(result["scheduling_eligible"])
        self.assertEqual("live_game", self.event_row(result)["event_type"])

    def test_normalized_display_names_and_non_game_programming(self):
        self.confirm_category("US| NFL PPV", "American football", "NFL")
        self.confirm_category("US| MLS PPV", "Soccer", "MLS")
        commanders = self.resolve("nfl", "Commanders at Eagles", "US| NFL PPV")
        mls = self.resolve("mls", "D.C. vs Atlanta", "US| MLS PPV")
        self.assertTrue(commanders["scheduling_eligible"])
        self.assertEqual(("american_football", "NFL", "Washington Commanders at Philadelphia Eagles"), tuple(self.event_row(commanders)[key] for key in ("sport", "league", "title")))
        self.assertEqual(("soccer", "MLS", "D.C. United at Atlanta United FC"), tuple(self.event_row(mls)[key] for key in ("sport", "league", "title")))
        for source_id, title, expected in (("pre", "Capitals Pregame Live", "pregame"), ("post", "Commanders Postgame Live", "postgame"), ("live", "NFL Live", "sports_talk"), ("none", "- NO EVENT STREAMING -", "no_event"), ("separator", "##### FORMULA 1 #####", "no_event")):
            result = self.resolve(source_id, title, "US| NHL PPV")
            self.assertFalse(result["scheduling_eligible"], title)
            self.assertEqual(expected, self.event_row(result)["event_type"])

    def test_motorsport_and_old_dominion_are_safe_without_fake_games(self):
        practice = self.resolve("practice", "Practice 1: Grand Prix of Laguna Seca IndyCar", "US| Apple TV F1 PPV")
        qualifying = self.resolve("qualifying", "Qualifying: Grand Prix of Laguna Seca IndyCar", "US| Apple TV F1 PPV")
        race = self.resolve("race", "Race: Grand Prix of Laguna Seca IndyCar", "US| Apple TV F1 PPV")
        self.assertEqual(("motorsport", "IndyCar", "practice"), tuple(self.event_row(practice)[key] for key in ("sport", "league", "event_type")))
        self.assertEqual(("motorsport", "IndyCar", "qualifying"), tuple(self.event_row(qualifying)[key] for key in ("sport", "league", "event_type")))
        self.assertTrue(race["scheduling_eligible"])
        self.assertEqual("live_race", self.event_row(race)["event_type"])
        odu = self.resolve("odu", "Soccer: Radford vs. Old Dominion", "US| NCAA PPV")
        self.assertEqual(set(), self.members(odu))
        self.assertEqual("soccer", self.event_row(odu)["sport"])
        self.assertFalse(odu["scheduling_eligible"])
        # An initialism by itself must not manufacture a sport or event.
        ambiguous_odu = self.resolve("odu-short", "ODU", "US| PPV EVENT")
        self.assertFalse(ambiguous_odu["scheduling_eligible"])
        self.assertIsNone(self.event_row(ambiguous_odu)["sport"])

    def test_deterministic_first_keeps_authoritative_results_and_uses_ai_for_gaps(self):
        for label, sport, league in (("US| MLB PPV", "Baseball", "MLB"),
                                     ("US| MLS PPV", "Soccer", "MLS"),
                                     ("US| NHL PPV", "Ice hockey", "NHL"),
                                     ("US| NFL PPV", "American football", "NFL")):
            self.confirm_category(label, sport, league)
        calls = []

        def requester(_config, _metadata):
            calls.append(True)
            return {"sport": "soccer", "league": "MLS", "program_type": "live_game",
                    "event_type": None, "competition": None, "event_name": None, "sports_related": True,
                    "participants": [{"name": "D.C. United", "role": "away"}, {"name": "Atlanta United FC", "role": "home"}],
                    "language": "en", "start_time_text": None, "network": None, "confidence": .99, "reason": "test"}

        for source_id, title, category in (
            ("angels", "Angels x Nationals", "US| MLB PPV"),
            ("dc", "D.C. vs Atlanta", "US| MLS PPV"),
            ("miami", "MIAMI VS. NASHVILLE", "US| MLS PPV"),
            ("pregame", "Capitals Pregame Live", "US| NHL PPV"),
            ("postgame", "Commanders Postgame Live", "US| NFL PPV"),
        ):
            result = resolve_source_event(self.conn, source="xtream", source_event_id=source_id, data={
                "title": title, "start_utc": START,
                "raw_attributes_json": json.dumps({"provider": "xtream", "category_id": category,
                                                    "category_name": category}),
            }, ai_config=AI_CONFIG, ai_requester=requester)
            self.assertNotEqual("unknown", self.event_row(result)["event_type"], title)
        self.assertEqual([], calls, "strong deterministic results must not spend AI budget")
        self.assertTrue(self.resolve("verify-angels", "Angels x Nationals", "US| MLB PPV")["scheduling_eligible"])

        unresolved = resolve_source_event(self.conn, source="xtream", source_event_id="odu-ai", data={
            "title": "Soccer: Radford vs. Old Dominion", "start_utc": START,
            "raw_attributes_json": json.dumps({"provider": "xtream", "category_name": "US| NCAA PPV"}),
        }, ai_config=AI_CONFIG, ai_requester=requester)
        self.assertEqual(1, len(calls), "unresolved college context remains an AI fallback candidate")
        self.assertFalse(unresolved["scheduling_eligible"])

    def test_ai_cannot_supply_its_own_validation_context(self):
        malicious = {
            "sport": "american_football", "league": "NFL", "program_type": "live_game",
            "event_type": None, "competition": None, "event_name": None, "sports_related": True,
            "participants": [{"name": "Washington Commanders", "role": "away"}, {"name": "New York Giants", "role": "home"}],
            "language": "en", "start_time_text": None, "network": None, "confidence": .99, "reason": "malicious assertion",
        }
        result = resolve_source_event(self.conn, source="xtream", source_event_id="adversarial", data={
            "title": "WASHINGTON @ NEW YORK", "start_utc": START,
            "raw_attributes_json": json.dumps({"provider": "xtream", "category_name": "US| PPV EVENT"}),
        }, ai_config=AI_CONFIG, ai_requester=lambda *_args: malicious)
        event = self.event_row(result)
        metadata = json.loads(event["metadata_json"])
        self.assertFalse(result["scheduling_eligible"])
        self.assertFalse(metadata["provenance"]["independent_context"])
        self.assertEqual("ambiguous participants without league context", result["validation_reason"])


if __name__ == "__main__":
    unittest.main()
