"""Official Premier League fixtures used to corroborate existing Peacock streams."""
import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from provider_titles import numbered_listing


BASE_URL = "https://fantasy.premierleague.com/api/"
LEAGUE = "English Premier League"
LEAGUE_LABELS = {"premier league", "english premier league", "epl"}

# FPL's team directory uses some abbreviated display names. These are exact
# club aliases within this competition, never substring or city-only matches.
CLUB_NAMES = {
    "Leeds": "Leeds United", "Man City": "Manchester City", "Man Utd": "Manchester United",
    "Spurs": "Tottenham Hotspur", "Nott'm Forest": "Nottingham Forest",
    "Newcastle": "Newcastle United", "Brighton": "Brighton & Hove Albion",
    "Bournemouth": "AFC Bournemouth", "Wolves": "Wolverhampton Wanderers",
    "West Ham": "West Ham United",
}


def club_key(name):
    name = name.casefold().replace("`", "'").replace("’", "'").replace("&", " and ")
    return " ".join(re.findall(r"\w+", name))


_CLUB_ALIASES = {club_key(short): club_key(full) for short, full in CLUB_NAMES.items()}


def club_identity(name):
    key = club_key(name)
    return _CLUB_ALIASES.get(key, key)


class Fixture(NamedTuple):
    fixture_id: int
    kickoff_utc: str
    home: str
    away: str

    @property
    def guide_title(self):
        return f"[Premier League] {self.away} @ {self.home} (Peacock)"


def guide_event(row):
    """Present the fixture frozen with this lane assignment in the API and XMLTV."""
    event = dict(row)
    if event.get("premier_league_fixture_json"):
        fixture = Fixture(**json.loads(event["premier_league_fixture_json"]))
        event.update(guide_title=fixture.guide_title, kickoff_utc=fixture.kickoff_utc,
                     classification_json=json.dumps({"sport": "Soccer", "league": LEAGUE}))
    return event


def ensure_fixture_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS premier_league_fixtures (
        fixture_id INTEGER PRIMARY KEY, kickoff_utc TEXT NOT NULL,
        home TEXT NOT NULL, away TEXT NOT NULL, fetched_utc TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS premier_league_kickoff ON premier_league_fixtures(kickoff_utc)")


def _download(path):
    import requests
    response = requests.get(BASE_URL + path, timeout=15)
    response.raise_for_status()
    return response.json()


def refresh_fixtures(conn, download=_download):
    """Replace the cache only after validating both responses from the same refresh."""
    fetched = datetime.now(timezone.utc).isoformat()
    directory = download("bootstrap-static/")["teams"]
    teams = {}
    for team in directory:
        name = team["name"].strip()
        if not name or team["id"] in teams:
            raise ValueError("Invalid Premier League team directory")
        teams[team["id"]] = CLUB_NAMES.get(name, name)
    fixtures = []
    for row in download("fixtures/"):
        home, away = teams[row["team_h"]], teams[row["team_a"]]
        if home == away:
            raise ValueError("Invalid Premier League team pair")
        if row["kickoff_time"] is None or row.get("provisional_start_time"):
            continue
        kickoff = datetime.fromisoformat(row["kickoff_time"].replace("Z", "+00:00"))
        if kickoff.tzinfo is None:
            raise ValueError("Missing timezone in Premier League kickoff")
        fixtures.append(Fixture(row["id"], kickoff.astimezone(timezone.utc).isoformat(), home, away))
    if not fixtures:
        raise ValueError("No confirmed Premier League kickoffs in feed")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_fixture_schema(conn)
        latest = conn.execute("SELECT MAX(fetched_utc) FROM premier_league_fixtures").fetchone()[0]
        if latest and latest > fetched:
            return
        conn.execute("DELETE FROM premier_league_fixtures")
        conn.executemany("INSERT INTO premier_league_fixtures VALUES(?,?,?,?,?)",
                         [(*fixture, fetched) for fixture in fixtures])
    print(f"Cached {len(fixtures)} official Premier League fixtures")


def peacock_fixture(conn: sqlite3.Connection, title: str, start: datetime | None, event_id: str) -> Fixture | None:
    if not start or start.tzinfo is None or not title.lstrip().casefold().startswith("us"):
        return None
    start = start.astimezone(timezone.utc)
    listing = numbered_listing(title)
    if not listing or listing.broadcaster != "Peacock":
        return None
    if listing.label and listing.label.casefold() not in LEAGUE_LABELS:
        return None
    matchup = listing.matchup()
    if not matchup:
        return None
    left, separator, right = matchup
    clubs = {club_identity(left), club_identity(right)}
    matches = []
    for row in conn.execute(
        "SELECT fixture_id,kickoff_utc,home,away FROM premier_league_fixtures WHERE kickoff_utc BETWEEN ? AND ?",
        (start.replace(second=0, microsecond=0).isoformat(), (start + timedelta(minutes=30)).isoformat()),
    ):
        fixture = Fixture(*row)
        if clubs == {club_identity(fixture.home), club_identity(fixture.away)}:
            if separator not in {"at", "@"} or club_identity(right) == club_identity(fixture.home):
                matches.append(fixture)
    if len(matches) != 1:
        return None
    # Older databases may predate Xtream playables entirely.
    if "stream_id" not in {row[1] for row in conn.execute("PRAGMA table_info(playables)")}:
        return None
    playable = conn.execute(
        "SELECT 1 FROM playables WHERE event_id=? AND LOWER(provider)='xtream' "
        "AND NULLIF(TRIM(stream_id),'') IS NOT NULL LIMIT 1", (event_id,),
    ).fetchone()
    return matches[0] if playable else None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    with sqlite3.connect(args.db, timeout=30) as db:
        refresh_fixtures(db)
