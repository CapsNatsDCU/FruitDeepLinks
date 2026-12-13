"""Corroborate a real Xtream matchup and clock against a recent pro schedule."""
import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import requests

from provider_titles import numbered_listing


LEAGUES = {"NFL": ("football", "american_football"), "NHL": ("hockey", "ice_hockey"),
           "NBA": ("basketball", "basketball")}
_SLOT = re.compile(
    r"(?P<league>NFL|NHL)\s*\|\s*(?:\d{1,3}|4K)\s*-\s*(?:(?P<night>SNF|MNF|TNF)\s+)?"
    r"(?P<hour>1[0-2]|0?[1-9])(?::(?P<minute>[0-5]\d))?\s*(?P<am>am|pm)\s+"
    r"(?P<away>[^|]+?)\s+(?:at|@)\s+(?P<home>[^|]+)", re.I)


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS xtream_team_fixture_cache (
        league TEXT PRIMARY KEY, fetched_utc TEXT NOT NULL, fixtures_json TEXT NOT NULL)""")


def refresh(conn, now=None, getter=requests.get):
    now = now or datetime.now(timezone.utc)
    months = sorted({(now + timedelta(days=d)).strftime("%Y%m") for d in range(-7, 9)})
    ensure_schema(conn)
    failures = []
    for league, (sport, _) in LEAGUES.items():
        fixtures = {}
        try:
            for month in months:
                url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league.lower()}/scoreboard"
                response = getter(url, params={"dates": month, "limit": 1000}, timeout=15)
                response.raise_for_status()
                events = response.json()["events"]
                if not isinstance(events, list) or len(events) >= 1000:
                    raise ValueError("Incomplete scoreboard")
                for event in events:
                    status = event["status"]["type"]["name"]
                    if status not in {"STATUS_SCHEDULED", "STATUS_IN_PROGRESS", "STATUS_FINAL"}:
                        continue
                    start = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
                    if not start.tzinfo:
                        raise ValueError("Missing fixture timezone")
                    teams = {}
                    for item in event["competitions"][0]["competitors"]:
                        team = item["team"]
                        if item["homeAway"] in {"home", "away"} and team.get("name") and team.get("displayName"):
                            teams[item["homeAway"]] = [team["displayName"], team["name"]]
                    if set(teams) == {"home", "away"}:
                        fixtures[event["id"]] = dict(teams, start=start.isoformat(), id=event["id"])
            with conn:
                conn.execute("""INSERT INTO xtream_team_fixture_cache VALUES(?,?,?)
                    ON CONFLICT(league) DO UPDATE SET fetched_utc=excluded.fetched_utc,
                    fixtures_json=excluded.fixtures_json WHERE excluded.fetched_utc>=xtream_team_fixture_cache.fetched_utc""",
                             (league, now.isoformat(), json.dumps(list(fixtures.values()))))
        except (KeyError, ValueError, IndexError, TypeError, requests.RequestException) as exc:
            failures.append(f"{league} ({type(exc).__name__})")
    if failures:
        raise RuntimeError("Fixture refresh failed for " + ", ".join(failures))


def load(conn, now):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='xtream_team_fixture_cache'").fetchone():
        return {}
    return {league: json.loads(rows) for league, rows in conn.execute(
        "SELECT league,fixtures_json FROM xtream_team_fixture_cache WHERE fetched_utc BETWEEN ? AND ?",
        ((now - timedelta(hours=36)).isoformat(), now.isoformat()))}


def match(fixtures, title, category, listed_start, now, zone):
    """Only a unique pair with a provider clock can supply identity or a missing date."""
    slot = _SLOT.fullmatch(title)
    if slot:
        league = slot["league"].upper()
        if category.strip().upper() != f"US| {league} PPV":
            return None
        left, right = slot["away"], slot["home"]
        clock = (int(slot["hour"]) % 12 + (12 if slot["am"].lower() == "pm" else 0),
                 int(slot["minute"] or 0))
        leagues = (league,)
    else:
        listing = numbered_listing(title)
        if not listing or not listed_start:
            return None
        hockey = None
        if listing.broadcaster == "ESPN+" and listing.label.casefold() in {"nhl", "hockey"}:
            hockey = re.fullmatch(r"(.+?)\s+\(([A-Za-z .'-]+) Broadcast\)", listing.programme, re.I)
        if hockey:
            from provider_titles import NumberedListing
            pair = NumberedListing("ESPN+", "NHL", hockey[1], False).matchup()
            if not pair or hockey[2].casefold() not in {pair[0].casefold(), pair[2].casefold(), "national"}:
                return None
            leagues = ("NHL",)
        elif listing.broadcaster == "Peacock" and not listing.label:
            pair = listing.matchup()
            leagues = LEAGUES
        else:
            return None
        if not pair or pair[1] not in {"vs", "vs.", "v", "v."}:
            return None
        left, _, right = pair
    left, right = left.strip().casefold(), right.strip().casefold()
    matches = []
    for league in leagues:
        for game in fixtures.get(league, ()):
            away = {name.casefold() for name in game["away"]}
            home = {name.casefold() for name in game["home"]}
            if not ((left in away and right in home) or (not slot and left in home and right in away)):
                continue
            kickoff = datetime.fromisoformat(game["start"])
            if abs(kickoff - now) > timedelta(days=7):
                continue
            local = kickoff.astimezone(zone)
            if slot:
                if clock != (local.hour, local.minute):
                    continue
                night = (slot["night"] or "").upper()
                if night and local.weekday() != {"SNF": 6, "MNF": 0, "TNF": 3}[night]:
                    continue
                if listed_start and abs(kickoff - listed_start) > timedelta(minutes=5):
                    continue
            elif not -timedelta(minutes=5) <= kickoff - listed_start <= timedelta(minutes=90):
                continue
            matches.append((league, game, kickoff))
    if len(matches) == 1 and matches[0][2] >= now - timedelta(hours=5):
        return matches[0]
    return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    with sqlite3.connect(parser.parse_args().db, timeout=30) as db:
        refresh(db)
