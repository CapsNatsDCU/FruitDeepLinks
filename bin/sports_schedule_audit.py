#!/usr/bin/env python3
"""External schedule coverage audit for selected major sports.

External schedules are reference data only.  They are stored separately from
``canonical_events`` and can never create a lane, select a playable, or grant
scheduling eligibility.  The audit answers a narrower operator question:
which expected events are missing from Fruit's observed provider pipeline?
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

import requests
from sports_metadata import _context_from_text, normalize_sport


ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
PREFERENCE_KEY = "sports_schedule_audit_leagues"
DEFAULT_DUE_HOURS = 72
DEFAULT_DAYS = 14


@dataclass(frozen=True)
class LeagueSpec:
    key: str
    name: str
    sport: str
    source: str
    espn_sport: str | None = None
    espn_league: str | None = None
    aliases: tuple[str, ...] = ()


# This is an operator-editable priority registry, not scheduling authority.
# Public ESPN feeds require no API key.
LEAGUES: tuple[LeagueSpec, ...] = (
    LeagueSpec("nfl", "NFL", "American football", "espn", espn_sport="football", espn_league="nfl",
               aliases=("National Football League",)),
    LeagueSpec("nhl", "NHL", "Ice hockey", "espn", espn_sport="hockey", espn_league="nhl",
               aliases=("National Hockey League",)),
    LeagueSpec("mlb", "MLB", "Baseball", "espn", espn_sport="baseball", espn_league="mlb",
               aliases=("Major League Baseball",)),
    LeagueSpec("nba", "NBA", "Basketball", "espn", espn_sport="basketball", espn_league="nba",
               aliases=("National Basketball Association",)),
    LeagueSpec("wnba", "WNBA", "Basketball", "espn", espn_sport="basketball", espn_league="wnba",
               aliases=("Women's National Basketball Association",)),
    LeagueSpec("mls", "MLS", "Soccer", "espn", espn_sport="soccer", espn_league="usa.1",
               aliases=("Major League Soccer",)),
    LeagueSpec("uefa-champions-league", "UEFA Champions League", "Soccer", "espn", espn_sport="soccer", espn_league="uefa.champions",
               aliases=("Champions League", "UCL")),
    LeagueSpec("english-premier-league", "English Premier League", "Soccer", "espn", espn_sport="soccer", espn_league="eng.1",
               aliases=("Premier League", "EPL")),
    LeagueSpec("laliga", "Spanish LALIGA", "Soccer", "espn", espn_sport="soccer", espn_league="esp.1",
               aliases=("La Liga", "LaLiga")),
    LeagueSpec("laliga-2", "Spanish LALIGA 2", "Soccer", "espn", espn_sport="soccer", espn_league="esp.2",
               aliases=("LaLiga 2", "Segunda División")),
    LeagueSpec("formula-1", "Formula 1", "Motorsport", "espn", espn_sport="racing", espn_league="f1",
               aliases=("F1",)),
    LeagueSpec("nascar-cup", "NASCAR Cup Series", "Motorsport", "espn", espn_sport="racing", espn_league="nascar-premier",
               aliases=("NASCAR", "NASCAR Cup")),
    LeagueSpec("indycar", "IndyCar Series", "Motorsport", "espn", espn_sport="racing", espn_league="irl",
               aliases=("IndyCar", "IRL")),
    LeagueSpec("ncaa-fbs", "NCAA FBS", "American football", "espn", espn_sport="football", espn_league="college-football",
               aliases=("NCAA Division I Football Bowl Subdivision", "College Football", "NCAAF")),
    LeagueSpec("ncaa-mbb", "NCAA Men's Basketball", "Basketball", "espn", espn_sport="basketball",
               espn_league="mens-college-basketball", aliases=("NCAAM",)),
    LeagueSpec("ncaa-wbb", "NCAA Women's Basketball", "Basketball", "espn", espn_sport="basketball",
               espn_league="womens-college-basketball", aliases=("NCAAW",)),
    LeagueSpec("ufl", "UFL", "American football", "espn", espn_sport="football", espn_league="ufl",
               aliases=("United Football League",)),
)
LEAGUE_BY_KEY = {league.key: league for league in LEAGUES}
DEFAULT_ENABLED_KEYS = tuple(league.key for league in LEAGUES)


def utc_now(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _normalize(value: Any) -> str:
    return " ".join("".join(ch.casefold() if ch.isalnum() else " " for ch in str(value or "")).split())


def _safe_error(prefix: str, error: BaseException | None = None) -> str:
    # Transport exceptions may contain URLs with the private API key.  Store
    # only their class, never the exception string or request URL.
    return f"{prefix}:{type(error).__name__}" if error else prefix


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sports_schedule_reference_events (
      source TEXT NOT NULL,
      league_key TEXT NOT NULL,
      source_event_id TEXT NOT NULL,
      title TEXT NOT NULL,
      start_utc TEXT NOT NULL,
      end_utc TEXT,
      participants_json TEXT NOT NULL DEFAULT '[]',
      event_status TEXT,
      source_metadata_json TEXT NOT NULL DEFAULT '{}',
      active INTEGER NOT NULL DEFAULT 1,
      first_seen_utc TEXT NOT NULL,
      last_seen_utc TEXT NOT NULL,
      PRIMARY KEY(source, league_key, source_event_id)
    );
    CREATE INDEX IF NOT EXISTS idx_schedule_reference_window
      ON sports_schedule_reference_events(active, start_utc, league_key);
    CREATE TABLE IF NOT EXISTS sports_schedule_league_state (
      league_key TEXT PRIMARY KEY,
      source TEXT NOT NULL,
      status TEXT NOT NULL,
      event_count INTEGER NOT NULL DEFAULT 0,
      last_attempt_utc TEXT,
      last_success_utc TEXT,
      error TEXT
    );
    CREATE TABLE IF NOT EXISTS sports_schedule_audit_runs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      started_utc TEXT NOT NULL,
      finished_utc TEXT,
      status TEXT NOT NULL,
      requested_leagues INTEGER NOT NULL DEFAULT 0,
      checked_leagues INTEGER NOT NULL DEFAULT 0,
      event_count INTEGER NOT NULL DEFAULT 0,
      detail_json TEXT NOT NULL DEFAULT '{}'
    );
    """)
    conn.commit()


def enabled_keys(conn: sqlite3.Connection) -> list[str]:
    try:
        row = conn.execute(
            "SELECT value FROM user_preferences WHERE key IN (?,?) "
            "ORDER BY CASE key WHEN ? THEN 0 ELSE 1 END LIMIT 1",
            (f"setting:{PREFERENCE_KEY}", PREFERENCE_KEY, f"setting:{PREFERENCE_KEY}"),
        ).fetchone()
    except sqlite3.DatabaseError:
        return list(DEFAULT_ENABLED_KEYS)
    if not row:
        return list(DEFAULT_ENABLED_KEYS)
    try:
        values = json.loads(row[0])
    except (TypeError, ValueError):
        return list(DEFAULT_ENABLED_KEYS)
    if not isinstance(values, list):
        return list(DEFAULT_ENABLED_KEYS)
    return [key for key in DEFAULT_ENABLED_KEYS if key in {str(value) for value in values}]


def save_enabled_keys(conn: sqlite3.Connection, keys: Iterable[str]) -> list[str]:
    requested = {str(key) for key in keys}
    unknown = sorted(requested - set(LEAGUE_BY_KEY))
    if unknown:
        raise ValueError(f"unsupported league keys: {', '.join(unknown)}")
    selected = [key for key in DEFAULT_ENABLED_KEYS if key in requested]
    conn.execute("""
      CREATE TABLE IF NOT EXISTS user_preferences (
        key TEXT PRIMARY KEY, value TEXT, updated_utc TEXT
      )
    """)
    conn.execute(
        "INSERT INTO user_preferences(key,value,updated_utc) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_utc=excluded.updated_utc",
        (f"setting:{PREFERENCE_KEY}", json.dumps(selected), utc_now()),
    )
    conn.commit()
    return selected


def registry(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    selected = set(enabled_keys(conn))
    states: dict[str, Mapping[str, Any]] = {}
    try:
        states = {str(row["league_key"]): dict(row) for row in conn.execute(
            "SELECT league_key,source,status,event_count,last_attempt_utc,last_success_utc,error "
            "FROM sports_schedule_league_state"
        )}
    except sqlite3.DatabaseError:
        pass
    result = []
    for spec in LEAGUES:
        item = asdict(spec)
        item["aliases"] = list(spec.aliases)
        item["enabled"] = spec.key in selected
        state = states.get(spec.key)
        item["state"] = dict(state) if state and state["source"] == spec.source else {"status": "never_checked", "event_count": 0}
        result.append(item)
    return result


def _stable_event_id(league_key: str, event: Mapping[str, Any]) -> str:
    explicit = event.get("kgmid") or event.get("id") or event.get("uid")
    if explicit:
        return str(explicit)
    material = "|".join((league_key, str(event.get("start_utc") or ""), str(event.get("title") or "")))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def parse_espn_events(spec: LeagueSpec, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for event in payload.get("events") or []:
        start = _parse_utc(event.get("date"))
        if not start:
            continue
        competition = (event.get("competitions") or [{}])[0] or {}
        participants = []
        for competitor in competition.get("competitors") or []:
            team = competitor.get("team") or {}
            name = team.get("displayName") or team.get("shortDisplayName") or competitor.get("displayName")
            if name:
                participants.append(str(name))
        end = _parse_utc(event.get("endDate") or competition.get("endDate"))
        status = ((event.get("status") or {}).get("type") or {})
        row = {
            "id": event.get("id") or event.get("uid"),
            "title": str(event.get("name") or event.get("shortName") or spec.name),
            "start_utc": utc_now(start),
            "end_utc": utc_now(end) if end else None,
            "participants": participants,
            "status": status.get("state") or status.get("name"),
            "metadata": {"season": (event.get("season") or {}).get("year")},
        }
        row["id"] = _stable_event_id(spec.key, row)
        events.append(row)
    return events


def _upsert_events(conn: sqlite3.Connection, spec: LeagueSpec, events: Iterable[Mapping[str, Any]], now_text: str) -> int:
    conn.execute("UPDATE sports_schedule_reference_events SET active=0 WHERE league_key=?", (spec.key,))
    count = 0
    for event in events:
        conn.execute("""
          INSERT INTO sports_schedule_reference_events(
            source,league_key,source_event_id,title,start_utc,end_utc,participants_json,event_status,
            source_metadata_json,active,first_seen_utc,last_seen_utc
          ) VALUES(?,?,?,?,?,?,?,?,?,1,?,?)
          ON CONFLICT(source,league_key,source_event_id) DO UPDATE SET
            title=excluded.title,start_utc=excluded.start_utc,end_utc=excluded.end_utc,
            participants_json=excluded.participants_json,event_status=excluded.event_status,
            source_metadata_json=excluded.source_metadata_json,active=1,last_seen_utc=excluded.last_seen_utc
        """, (spec.source, spec.key, str(event["id"]), str(event["title"]), str(event["start_utc"]),
              event.get("end_utc"), json.dumps(event.get("participants") or []), event.get("status"),
              json.dumps(event.get("metadata") or {}, sort_keys=True), now_text, now_text))
        count += 1
    return count


def _set_league_state(conn: sqlite3.Connection, spec: LeagueSpec, *, status: str, now_text: str,
                      event_count: int = 0, error: str | None = None, success: bool = False) -> None:
    conn.execute("""
      INSERT INTO sports_schedule_league_state(
        league_key,source,status,event_count,last_attempt_utc,last_success_utc,error
      ) VALUES(?,?,?,?,?,?,?)
      ON CONFLICT(league_key) DO UPDATE SET
        source=excluded.source,status=excluded.status,event_count=excluded.event_count,
        last_attempt_utc=excluded.last_attempt_utc,
        last_success_utc=COALESCE(excluded.last_success_utc,sports_schedule_league_state.last_success_utc),
        error=excluded.error
    """, (spec.key, spec.source, status, event_count, now_text, now_text if success else None, error))


def _get_json(getter: Callable[..., Any], url: str, *, params: Mapping[str, Any], timeout: float,
              user_agent: str = "FruitDeepLinks-schedule-audit/1.0") -> tuple[int, Mapping[str, Any]]:
    response = getter(url, params=dict(params), timeout=timeout,
                      headers={"Accept": "application/json", "User-Agent": user_agent})
    status = int(getattr(response, "status_code", 200))
    if status >= 400:
        return status, {}
    payload = response.json()
    return status, payload if isinstance(payload, Mapping) else {}


def _last_finished(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT finished_utc FROM sports_schedule_audit_runs WHERE finished_utc IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return _parse_utc(row[0]) if row else None


def refresh(conn: sqlite3.Connection, *, days: int = DEFAULT_DAYS,
            due_hours: int = DEFAULT_DUE_HOURS, force: bool = False,
            now: datetime | None = None, getter: Callable[..., Any] = requests.get,
            timeout: float = 20.0) -> dict[str, Any]:
    """Refresh materialized audit references without touching canonical events."""
    ensure_schema(conn)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    keys = enabled_keys(conn)
    sources = {str(row["league_key"]): str(row["source"]) for row in conn.execute(
        "SELECT league_key,source FROM sports_schedule_league_state")}
    source_changed = any(key in sources and sources[key] != LEAGUE_BY_KEY[key].source for key in keys)
    last = _last_finished(conn)
    if not force and not source_changed and last and current - last < timedelta(hours=max(1, due_hours)):
        return {"status": "not_due", "last_finished_utc": utc_now(last), "checked_leagues": 0,
                "event_count": 0}

    specs = [LEAGUE_BY_KEY[key] for key in keys]
    started = utc_now(current)
    cursor = conn.execute(
        "INSERT INTO sports_schedule_audit_runs(started_utc,status,requested_leagues) VALUES(?,?,?)",
        (started, "running", len(specs)),
    )
    run_id = int(cursor.lastrowid)
    conn.commit()
    checked = event_count = 0
    details: dict[str, Any] = {}
    window_start = current - timedelta(days=1)
    window_end = current + timedelta(days=max(1, min(int(days), 31)))

    for spec in specs:
        now_text = utc_now(current)
        try:
            url = ESPN_SCOREBOARD_URL.format(sport=spec.espn_sport, league=spec.espn_league)
            # Team feeds support YYYYMM. Year-wide NHL/NBA responses can
            # hit the 1000-event cap before reaching today's games, while
            # date-range requests currently return 400. Fetch each month
            # in our bounded window and merge only after every request succeeds.
            college = spec.key in {"ncaa-fbs", "ncaa-mbb", "ncaa-wbb"}
            if college:
                eastern = ZoneInfo("America/New_York")
                first = window_start.astimezone(eastern).date()
                last_day = window_end.astimezone(eastern).date()
                dates = [(first + timedelta(days=i)).strftime("%Y%m%d")
                         for i in range((last_day - first).days + 1)]
            elif spec.key in {"formula-1", "nascar-cup", "indycar", "ufl"}:
                dates = [str(year) for year in range(window_start.year, window_end.year + 1)]
            else:
                month = window_start.replace(day=1)
                dates = []
                while (month.year, month.month) <= (window_end.year, window_end.month):
                    dates.append(month.strftime("%Y%m"))
                    month = month.replace(year=month.year + 1, month=1) if month.month == 12 else month.replace(month=month.month + 1)
            collected = {}
            error = None
            for date in dates:
                params = {"dates": date, "limit": 1000}
                if college:
                    params.update(groups=80 if spec.key == "ncaa-fbs" else 50,
                                  limit=100 if spec.key == "ncaa-fbs" else 200)
                status_code, payload = _get_json(getter, url, params=params, timeout=timeout,
                                                user_agent="curl/8.7.1")
                rows = payload.get("events")
                if status_code >= 400:
                    error = f"http_{status_code}"
                elif not isinstance(rows, list):
                    error = "invalid_response"
                elif len(rows) >= params["limit"]:
                    error = "response_limit_reached"
                if error:
                    break
                parsed = parse_espn_events(spec, payload)
                if college and len(parsed) != len(rows):
                    error = "invalid_response"
                    break
                for event in parsed:
                    collected[event["id"]] = event
            if error:
                _set_league_state(conn, spec, status="failed", now_text=now_text, error=error)
                details[spec.key] = error
                continue
            events = list(collected.values())
            count = _upsert_events(conn, spec, events, now_text)
            _set_league_state(conn, spec, status="ok", now_text=now_text, event_count=count, success=True)
            details[spec.key] = {"status": "ok", "events": count}
            event_count += count
            checked += 1
            conn.commit()
        except Exception as exc:
            conn.rollback()
            ensure_schema(conn)
            error = _safe_error("transport_error", exc)
            _set_league_state(conn, spec, status="failed", now_text=now_text, error=error)
            conn.commit()
            details[spec.key] = error

    finished = utc_now(current)
    status = "complete" if checked == len(specs) else ("partial" if checked else "unavailable")
    conn.execute("""
      UPDATE sports_schedule_audit_runs SET finished_utc=?,status=?,checked_leagues=?,
        event_count=?,detail_json=? WHERE id=?
    """, (finished, status, checked, event_count, json.dumps(details, sort_keys=True), run_id))
    conn.commit()
    return {"status": status, "run_id": run_id, "requested_leagues": len(specs),
            "checked_leagues": checked, "event_count": event_count,
            "details": details, "finished_utc": finished}


def _league_aliases(spec: LeagueSpec) -> set[str]:
    return {_normalize(spec.name), *(_normalize(alias) for alias in spec.aliases)}


def _participant_match(reference: list[str], canonical: list[str]) -> bool:
    if not reference:
        return True
    ref = {_normalize(value) for value in reference if _normalize(value)}
    can = {_normalize(value) for value in canonical if _normalize(value)}
    matches = 0
    for expected in ref:
        if any(expected == observed or expected in observed or observed in expected for observed in can):
            matches += 1
    return matches >= min(2, len(ref))


def _nhl_short_participant_match(reference: list[str], canonical: list[str]) -> bool:
    """Corroborate NHL imports that state hockey and two distinctive team nicknames.

    This is audit-only.  It cannot assign a league to the canonical event or
    make it eligible for scheduling.
    """
    if len(reference) != 2 or len(canonical) != 2:
        return False
    markers = []
    for name in reference:
        words = [word for word in _normalize(name).split()
                 if len(word) >= 4 and word not in _GENERIC_TEAM_WORDS]
        if not words:
            return False
        markers.append(words[-1])
    if len(set(markers)) != 2:
        return False
    observed = [f" {_normalize(name)} " for name in canonical]
    return (all(f" {marker} " in name for marker, name in zip(markers, observed))
            or all(f" {marker} " in name for marker, name in zip(reversed(markers), observed)))


def _scope_conflicts(title: str, category: str, spec: LeagueSpec) -> bool:
    for field in (title, category):
        observed_sport, observed_league = _context_from_text(field)
        if observed_league and _normalize(observed_league) not in _league_aliases(spec):
            return True
        if observed_sport and normalize_sport(observed_sport) != normalize_sport(spec.sport):
            return True
    return False


def _raw_title_match(reference_title: str, reference_participants: list[str],
                     title: str, spec: LeagueSpec, category: str = "") -> bool:
    """Recognize only full, distinct team names in an imported stream title.

    Short provider names need reviewed league-scoped aliases.  This fallback
    deliberately cannot infer those aliases or grant scheduling eligibility.
    """
    if _scope_conflicts(title, category, spec):
        return False
    observed = f" {_normalize(title)} "
    if spec.sport == "Motorsport":
        expected = _normalize(reference_title)
        return bool(expected and f" {expected} " in observed)
    if re.search(r"\b(?:pregame|postgame|replay|highlights?|wrap.?up|preview|recap)\b", title, re.IGNORECASE):
        return False
    if not re.search(r"\s(?:vs\.?|v\.?|at|@)\s", title, re.IGNORECASE):
        return False
    names = [_normalize(name) for name in reference_participants]
    return len(names) >= 2 and len(set(names)) >= 2 and all(f" {name} " in observed for name in names[:2])


_GENERIC_TEAM_WORDS = frozenset({"afc", "cf", "city", "club", "fc", "football", "new",
                                 "real", "saint", "san", "sc", "st", "united", "york"})


def _possible_import(reference_participants: list[str], title: str, category: str,
                     spec: LeagueSpec) -> bool:
    """Offer a review hint, never a match or scheduling decision."""
    if len(reference_participants) < 2 or not re.search(
            r"\s(?:vs\.?|v\.?|at|@)\s", title, re.IGNORECASE):
        return False
    if re.search(r"\b(?:pregame|postgame|replay|highlights?|wrap.?up|preview|recap)\b", title, re.IGNORECASE):
        return False
    if _scope_conflicts(title, category, spec):
        return False
    markers = []
    for participant in reference_participants[:2]:
        words = [word for word in _normalize(participant).split()
                 if len(word) >= 4 and word not in _GENERIC_TEAM_WORDS]
        if not words:
            return False
        markers.append(words[-1])
    observed = f" {_normalize(title)} "
    return len(set(markers)) == 2 and all(f" {marker} " in observed for marker in markers)


def snapshot(conn: sqlite3.Connection, *, days: int = DEFAULT_DAYS, now: datetime | None = None) -> dict[str, Any]:
    """Read-only external-vs-canonical coverage snapshot for the UI/API."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    leagues = registry(conn)
    last_run = None
    if "sports_schedule_audit_runs" in tables:
        row = conn.execute("SELECT * FROM sports_schedule_audit_runs ORDER BY id DESC LIMIT 1").fetchone()
        last_run = dict(row) if row else None
    if "sports_schedule_reference_events" not in tables:
        return {"leagues": leagues, "events": [], "summary": {"expected": 0, "scheduled": 0,
                "playable_found": 0, "no_playable": 0, "missing_from_ingestion": 0},
                "last_run": last_run}

    end = current + timedelta(days=max(1, min(int(days), 90)))
    references = [dict(row) for row in conn.execute("""
      SELECT * FROM sports_schedule_reference_events
      WHERE active=1 AND datetime(start_utc) BETWEEN datetime(?) AND datetime(?)
      ORDER BY start_utc,league_key,title
    """, (utc_now(current - timedelta(days=1)), utc_now(end)))]
    canonical: list[dict[str, Any]] = []
    if "canonical_events" in tables:
        canonical = [dict(row) for row in conn.execute("""
          SELECT ce.id,ce.title,ce.start_utc,ce.league_id,ce.metadata_json,l.name AS league_name,
                 s.name AS sport_name
          FROM canonical_events ce LEFT JOIN leagues l ON l.id=ce.league_id
          LEFT JOIN sports s ON s.id=ce.sport_id
          WHERE COALESCE(ce.status,'')!='superseded'
            AND datetime(ce.start_utc) BETWEEN datetime(?) AND datetime(?)
        """, (utc_now(current - timedelta(days=1)), utc_now(end)))]
    participants: dict[str, list[str]] = {}
    canonical_metadata: dict[str, dict[str, Any]] = {}
    for event in canonical:
        try:
            metadata = json.loads(event.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            metadata = {}
        canonical_metadata[str(event["id"])] = metadata if isinstance(metadata, dict) else {}
    decisions: dict[str, dict[str, Any]] = {}
    if canonical and "scheduling_decisions" in tables:
        ids = [row["id"] for row in canonical]
        marks = ",".join("?" for _ in ids)
        for row in conn.execute(
            f"SELECT canonical_event_id,decision,generation_utc FROM scheduling_decisions "
            f"WHERE canonical_event_id IN ({marks}) ORDER BY generation_utc DESC", ids,
        ):
            decisions.setdefault(str(row[0]), {"decision": row[1], "generation_utc": row[2]})
    if canonical and "canonical_event_participants" in tables:
        ids = [row["id"] for row in canonical]
        marks = ",".join("?" for _ in ids)
        for row in conn.execute(
            f"SELECT event_id,display_name FROM canonical_event_participants WHERE event_id IN ({marks})", ids
        ):
            participants.setdefault(str(row[0]), []).append(str(row[1]))
    playable_counts: dict[str, int] = {}
    lane_ids: dict[str, int] = {}
    if canonical and "source_event_records" in tables and "playables" in tables:
        ids = [row["id"] for row in canonical]
        marks = ",".join("?" for _ in ids)
        for row in conn.execute(
            f"SELECT ser.canonical_event_id,COUNT(p.playable_id) FROM source_event_records ser "
            f"JOIN playables p ON p.event_id=ser.source_event_id WHERE ser.canonical_event_id IN ({marks}) "
            "GROUP BY ser.canonical_event_id", ids,
        ):
            playable_counts[str(row[0])] = int(row[1])
    if canonical and "source_event_records" in tables and "lane_events" in tables:
        ids = [row["id"] for row in canonical]
        marks = ",".join("?" for _ in ids)
        for row in conn.execute(
            f"SELECT ser.canonical_event_id,MIN(le.lane_id) FROM source_event_records ser "
            f"JOIN lane_events le ON le.event_id=ser.source_event_id "
            f"WHERE ser.canonical_event_id IN ({marks}) AND COALESCE(le.is_placeholder,0)=0 "
            "GROUP BY ser.canonical_event_id", ids,
        ):
            lane_ids[str(row[0])] = int(row[1])

    # Final lanes can contain a legacy provider event whose canonical record
    # was rejected or whose source mapping points to a different duplicate.
    # Inspect those source rows directly before calling a reference missing.
    imported: list[dict[str, Any]] = []
    source_playable_counts: dict[str, int] = {}
    source_lane_ids: dict[str, int] = {}
    source_canonical_ids: dict[str, str] = {}
    window_start = utc_now(current - timedelta(days=1, hours=2))
    window_end = utc_now(end + timedelta(hours=2))
    if "events" in tables:
        event_columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        category_select = "channel_name" if "channel_name" in event_columns else "NULL AS channel_name"
        imported = [dict(row) for row in conn.execute(
            f"SELECT id,title,start_utc,{category_select} FROM events WHERE start_utc IS NOT NULL "
            "AND datetime(start_utc) BETWEEN datetime(?) AND datetime(?)",
            (window_start, window_end),
        )]
        if "playables" in tables:
            for row in conn.execute(
                "SELECT p.event_id,COUNT(p.playable_id) FROM playables p JOIN events e ON e.id=p.event_id "
                "WHERE datetime(e.start_utc) BETWEEN datetime(?) AND datetime(?) GROUP BY p.event_id",
                (window_start, window_end),
            ):
                source_playable_counts[str(row[0])] = int(row[1])
        if "lane_events" in tables:
            for row in conn.execute(
                "SELECT le.event_id,MIN(le.lane_id) FROM lane_events le JOIN events e ON e.id=le.event_id "
                "WHERE datetime(e.start_utc) BETWEEN datetime(?) AND datetime(?) "
                "AND COALESCE(le.is_placeholder,0)=0 GROUP BY le.event_id",
                (window_start, window_end),
            ):
                source_lane_ids[str(row[0])] = int(row[1])
        if "source_event_records" in tables:
            for row in conn.execute(
                "SELECT ser.source_event_id,ser.canonical_event_id FROM source_event_records ser "
                "JOIN events e ON e.id=ser.source_event_id "
                "WHERE datetime(e.start_utc) BETWEEN datetime(?) AND datetime(?)",
                (window_start, window_end),
            ):
                source_canonical_ids[str(row[0])] = str(row[1])
    imported_by_start = sorted(((start, event) for event in imported
                                if (start := _parse_utc(event.get("start_utc"))) is not None),
                               key=lambda item: item[0])
    imported_starts = [start for start, _ in imported_by_start]
    canonical_by_start = sorted(((start, event) for event in canonical
                                 if (start := _parse_utc(event.get("start_utc"))) is not None),
                                key=lambda item: item[0])
    canonical_starts = [start for start, _ in canonical_by_start]
    import_horizons: dict[str, dict[str, Any]] = {}
    for start, event in imported_by_start:
        if start < current or start > end:
            continue
        category = str(event.get("channel_name") or "").strip()
        if not category:
            continue
        horizon = import_horizons.setdefault(category, {
            "category": category, "events": 0, "with_playable": 0,
            "next_48h": 0, "days_3_to_7": 0, "later": 0, "latest_start_utc": None,
        })
        horizon["events"] += 1
        horizon["with_playable"] += int(source_playable_counts.get(str(event["id"]), 0) > 0)
        offset = start - current
        bucket = ("next_48h" if offset < timedelta(hours=48) else
                  "days_3_to_7" if offset < timedelta(days=7) else "later")
        horizon[bucket] += 1
        latest = horizon["latest_start_utc"]
        if latest is None or start > _parse_utc(latest):
            horizon["latest_start_utc"] = utc_now(start)

    items = []
    for reference in references:
        spec = LEAGUE_BY_KEY.get(reference["league_key"])
        if not spec:
            continue
        reference_start = _parse_utc(reference["start_utc"])
        reference_participants = json.loads(reference.get("participants_json") or "[]")
        candidates = []
        first = bisect.bisect_left(canonical_starts, reference_start - timedelta(hours=2)) if reference_start else 0
        last = bisect.bisect_right(canonical_starts, reference_start + timedelta(hours=2)) if reference_start else 0
        for canonical_start, event in canonical_by_start[first:last]:
            if event.get("sport_name") and normalize_sport(event["sport_name"]) != normalize_sport(spec.sport):
                continue
            league_matches = _normalize(event.get("league_name")) in _league_aliases(spec)
            nickname_match = (spec.key == "nhl" and not event.get("league_name")
                              and normalize_sport(event.get("sport_name")) == "ice_hockey"
                              and _nhl_short_participant_match(
                                  reference_participants, participants.get(event["id"], [])))
            if not league_matches and not nickname_match:
                continue
            if spec.sport == "Motorsport":
                expected = _normalize(reference.get("title"))
                observed = _normalize(event.get("title"))
                if expected and observed and expected not in observed and observed not in expected:
                    continue
            elif not _participant_match(reference_participants, participants.get(event["id"], [])):
                continue
            canonical_id = str(event["id"])
            candidates.append((canonical_id, None, "canonical", lane_ids.get(canonical_id),
                               playable_counts.get(canonical_id, 0),
                               abs((canonical_start - reference_start).total_seconds()), None))
        if reference_start:
            first = bisect.bisect_left(imported_starts, reference_start - timedelta(hours=2))
            last = bisect.bisect_right(imported_starts, reference_start + timedelta(hours=2))
        else:
            first = last = 0
        corroborated_ids = {item[0] for item in candidates}
        for source_start, event in imported_by_start[first:last]:
            if not _raw_title_match(reference["title"], reference_participants,
                                    event.get("title") or "", spec,
                                    event.get("channel_name") or ""):
                continue
            source_id = str(event["id"])
            mapped_id = source_canonical_ids.get(source_id)
            # A source record can point at a stale/unrelated unresolved event.
            # Only show its canonical inspector link if that record independently
            # matched this reference's league, participants, and time.
            if mapped_id not in corroborated_ids:
                mapped_id = None
            candidates.append((mapped_id, source_id, "import_title",
                               source_lane_ids.get(source_id), source_playable_counts.get(source_id, 0),
                               abs((source_start - reference_start).total_seconds()), event.get("channel_name")))
        # Prefer observed scheduling, then a real playable, then the closest
        # match.  Database row order must never decide a reference's status.
        candidates.sort(key=lambda item: (
            item[3] is not None, item[4] > 0,
            canonical_metadata.get(str(item[0]), {}).get("scheduling_eligible") is True,
            item[2] == "canonical", -item[5]), reverse=True)
        match = candidates[0] if candidates else None
        canonical_id, source_id, match_kind, lane_id, playable_count, _, category = (
            match if match else (None, None, None, None, 0, 0, None))
        matched_metadata = canonical_metadata.get(str(canonical_id), {})
        decision = decisions.get(str(canonical_id), {})
        if not match:
            state = "missing_from_ingestion"
        elif lane_id is not None:
            state = "scheduled"
        elif playable_count:
            state = "playable_found"
        else:
            state = "no_playable"
        possible_imports = []
        if state == "missing_from_ingestion" and reference_start:
            for source_start, event in imported_by_start[first:last]:
                if not _possible_import(reference_participants, event.get("title") or "",
                                        event.get("channel_name") or "", spec):
                    continue
                source_id = str(event["id"])
                possible_imports.append({
                    "event_id": source_id, "title": event.get("title") or "",
                    "category": event.get("channel_name"),
                    "start_utc": event.get("start_utc"),
                    "playable_count": source_playable_counts.get(source_id, 0),
                    "lane_id": source_lane_ids.get(source_id),
                })
            possible_imports.sort(key=lambda item: abs((_parse_utc(item["start_utc"]) - reference_start).total_seconds()))
            possible_imports = possible_imports[:3]
        items.append({
            "source": reference["source"], "league_key": spec.key, "league": spec.name,
            "source_event_id": reference["source_event_id"], "title": reference["title"],
            "start_utc": reference["start_utc"], "participants": reference_participants,
            "canonical_event_id": canonical_id, "coverage_state": state,
            "matched_event_id": source_id, "match_kind": match_kind,
            "matched_category": category,
            "playable_count": playable_count, "lane_id": lane_id,
            "scheduling_eligible": matched_metadata.get("scheduling_eligible"),
            "validation_reason": matched_metadata.get("validation_reason"),
            "last_scheduler_decision": decision.get("decision"),
            "last_scheduler_decision_at": decision.get("generation_utc"),
            "possible_imports": possible_imports,
        })
    summary = {"expected": len(items), "scheduled": 0, "playable_found": 0,
               "no_playable": 0, "missing_from_ingestion": 0}
    by_window = {key: {"expected": 0, "scheduled": 0, "playable_found": 0,
                       "no_playable": 0, "missing_from_ingestion": 0}
                 for key in ("recent_24h", "next_48h", "days_3_to_7", "later")}
    by_league: dict[str, dict[str, int]] = {}
    for item in items:
        state = item["coverage_state"]
        summary[state] += 1
        start = _parse_utc(item["start_utc"])
        offset = start - current if start else timedelta(days=90)
        window = ("recent_24h" if offset < timedelta(0) else
                  "next_48h" if offset < timedelta(hours=48) else
                  "days_3_to_7" if offset < timedelta(days=7) else "later")
        by_window[window]["expected"] += 1
        by_window[window][state] += 1
        league_summary = by_league.setdefault(item["league_key"], {
            "expected": 0, "scheduled": 0, "playable_found": 0,
            "no_playable": 0, "missing_from_ingestion": 0})
        league_summary["expected"] += 1
        league_summary[state] += 1
    return {"leagues": leagues, "events": items, "summary": summary,
            "possible_import_count": sum(bool(item["possible_imports"]) for item in items),
            "by_window": by_window, "by_league": by_league,
            "import_horizons": sorted(import_horizons.values(), key=lambda item: (-item["events"], item["category"].casefold())),
            "last_run": last_run}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh advisory external sports schedule coverage")
    parser.add_argument("--db", required=True)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--due-hours", type=int, default=DEFAULT_DUE_HOURS)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    with connect(args.db) as conn:
        result = refresh(conn, days=args.days,
                         due_hours=args.due_hours, force=args.force)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
