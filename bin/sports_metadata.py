"""Metadata-first sports identity, rules, resolution, and coverage support.

This module deliberately sits beside the legacy ``events``/``playables``
tables.  Those tables keep their existing provider-facing contract, while this
module maintains Fruit-owned identities and mappings which can join multiple
providers without making a stream title the definition of an event.

All instants accepted here are converted exactly once to aware UTC datetimes.
SQLite stores ISO-8601 UTC strings ending in ``Z``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from team_identity import clean_team_name
from provider_titles import is_dazn_support_programme, numbered_listing
import premier_league


UTC = timezone.utc
LOG = logging.getLogger(__name__)
POLICIES = frozenset({"IGNORE", "NORMAL", "PRIORITIZE", "ALWAYS_SCHEDULE"})
_WORDS = re.compile(r"[^a-z0-9]+")


def row_to_dict(cursor: sqlite3.Cursor, row: Any) -> dict[str, Any] | None:
    """Normalize one SQLite result row into the canonical metadata row shape.

    The canonical resolver/rules API may be reached from the HTTP app (whose
    connection uses ``sqlite3.Row``) or from the lane-builder command (whose
    established connection returns ordinary tuples).  Public metadata helpers
    must therefore never infer a mapping from a tuple: ``dict(tuple)`` treats
    string values as key/value pairs and raises a misleading ``ValueError``.

    Query cursors are the source of truth for tuple column names.  Call this
    immediately after fetching from that cursor, before mapping-style access.
    """
    if row is None:
        return None
    if isinstance(row, Mapping):
        return dict(row)
    columns = [column[0] for column in (cursor.description or ())]
    if not columns:
        raise ValueError("SQLite cursor has no column description for row normalization")
    return dict(zip(columns, row))


def query_dicts(conn: sqlite3.Connection, sql: str, parameters: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """Execute a canonical read and return normalized mapping rows.

    This is the single row contract for canonical sports queries.  It keeps
    callers independent of whether their connection selected sqlite3.Row or
    SQLite's default tuple row factory.
    """
    cursor = conn.execute(sql, tuple(parameters))
    return [row_to_dict(cursor, row) for row in cursor.fetchall()]


def normalize_provider(value: Any) -> str:
    """Return the stable provider identity used by capacities and diagnostics.

    Provider strings come from several legacy importers.  A capacity must not
    be bypassed merely because one importer spells ``X-Tream`` differently
    from another; equally, an unknown provider remains unconstrained.
    """
    raw = _norm(value).replace(" ", "")
    aliases = {"xtreamcodes": "xtream", "xtreamcode": "xtream", "xtreamiptv": "xtream"}
    return aliases.get(raw, raw)


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_instant(value: Any, *, source_timezone: str | None = None) -> datetime | None:
    """Convert an epoch or ISO-8601 input to one absolute UTC instant.

    A naive value is intentionally rejected unless a source timezone was
    explicitly supplied: treating an unspecified wall clock as UTC is the
    common cause of hidden double-conversion bugs.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            if not source_timezone:
                return None
            from zoneinfo import ZoneInfo
            value = value.replace(tzinfo=ZoneInfo(source_timezone))
        return value.astimezone(UTC)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().lstrip("-").isdigit()):
        number = float(value)
        # Apple uses milliseconds.  Seconds and milliseconds are both epochs,
        # so neither receives a presentation-timezone conversion.
        if abs(number) > 100_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, UTC)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if not source_timezone:
            return None
        from zoneinfo import ZoneInfo
        parsed = parsed.replace(tzinfo=ZoneInfo(source_timezone))
    return parsed.astimezone(UTC)


def utc_text(value: Any, *, source_timezone: str | None = None) -> str | None:
    parsed = utc_instant(value, source_timezone=source_timezone)
    return parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z") if parsed else None


def _norm(value: Any) -> str:
    # Treat punctuation-only initialisms as their conventional compact alias:
    # D.C. United and DC United are the same identity, without adding
    # nickname-only matching for unrelated teams.
    text = re.sub(r"\b(?:[a-zA-Z]\.){2,}", lambda m: m.group(0).replace(".", ""), str(value or ""))
    return _WORDS.sub(" ", text.casefold()).strip()


def _key(prefix: str, *values: Any) -> str:
    material = "|".join(_norm(v) for v in values)
    return f"{prefix}_{hashlib.sha256(material.encode()).hexdigest()[:20]}"


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value or {}


# Canonical vocabulary belongs outside the local-AI prompt: providers and
# models are both inconsistent here, while the scheduler needs stable values.
_SPORT_ALIASES = {
    "hockey": "ice_hockey", "ice hockey": "ice_hockey", "ice_hockey": "ice_hockey",
    "football": "american_football", "american football": "american_football",
    "baseball": "baseball", "basketball": "basketball", "soccer": "soccer", "tennis": "tennis",
    "golf": "golf", "motorsport": "motorsport", "motorsports": "motorsport", "racing": "motorsport",
    "boxing": "boxing", "wrestling": "wrestling", "volleyball": "volleyball", "field hockey": "field_hockey",
    "lacrosse": "lacrosse", "cricket": "cricket", "rugby": "rugby", "swimming": "swimming",
    "water polo": "water_polo", "track and field": "track_and_field", "athletics": "track_and_field",
    "surfing": "surfing",
}
_LEAGUE_ALIASES = {
    "nfl": ("NFL", "american_football"), "nhl": ("NHL", "ice_hockey"),
    "mlb": ("MLB", "baseball"), "nba": ("NBA", "basketball"), "wnba": ("WNBA", "basketball"),
    "mls": ("MLS", "soccer"), "formula 1": ("Formula 1", "motorsport"), "f1": ("Formula 1", "motorsport"),
    "nascar": ("NASCAR", "motorsport"), "indycar": ("IndyCar", "motorsport"), "imsa": ("IMSA", "motorsport"),
    "ncaa football": ("NCAA Football", "american_football"), "ncaaf": ("NCAA Football", "american_football"),
    "ncaa men s basketball": ("NCAA Men's Basketball", "basketball"),
    "ncaa women s basketball": ("NCAA Women's Basketball", "basketball"),
}
_PROGRAM_TYPES = frozenset({"live_game", "live_race", "practice", "qualifying", "pregame", "postgame",
                            "replay", "highlights", "sports_talk", "studio_show", "documentary",
                            "sports_other", "non_sports", "no_event", "unknown"})
_NON_EVENT_MARKERS = ("no event", "no events", "form ula", "#####", "separator")
RESOLUTION_POLICY_VERSION = 2
_OPAQUE_CLASSIFICATION_ID = re.compile(
    r"(?:\d+|q\d+|(?:sport|league)[_:#-]?\d+|[0-9a-f]{8}-[0-9a-f-]{27,})",
    re.IGNORECASE,
)


def _unverified_classification_id(value: Any) -> bool:
    """Reject opaque provider values unless a reviewed label mapping exists."""
    return bool(_OPAQUE_CLASSIFICATION_ID.fullmatch(str(value or "").strip()))


def normalize_sport(value: Any, *, league: Any = None) -> str | None:
    """Return a stable scheduler vocabulary; unknown provider labels remain readable."""
    raw = _norm(value)
    league_hint = _LEAGUE_ALIASES.get(_norm(league))
    if raw == "football" and league_hint and league_hint[1] == "american_football":
        return "american_football"
    return _SPORT_ALIASES.get(raw, raw.replace(" ", "_") if raw else (league_hint[1] if league_hint else None))


def normalize_league(value: Any, *, sport: Any = None) -> tuple[str | None, str | None]:
    """Return canonical league and inferred sport without promoting conferences to leagues."""
    raw = _norm(value)
    if raw in _LEAGUE_ALIASES:
        return _LEAGUE_ALIASES[raw]
    # ACC/SEC/Big Ten are useful context but not a league identity.
    if raw in {"acc", "sec", "big ten", "big 10", "big twelve", "big 12", "pac 12"}:
        return ("NCAA Football" if normalize_sport(sport) == "american_football" else None, normalize_sport(sport))
    return (" ".join(str(value or "").split()) or None, normalize_sport(sport))


def _metadata_text(data: Mapping[str, Any], raw: Mapping[str, Any]) -> tuple[str, str, str]:
    title = str(data.get("title") or raw.get("epg_title") or raw.get("title") or raw.get("original_stream_name") or "")
    description = str(data.get("description") or raw.get("description") or raw.get("epg_description") or "")
    category = str(raw.get("category_name") or raw.get("category") or data.get("category") or "")
    return title, description, category


def _context_from_text(text: str) -> tuple[str | None, str | None]:
    # _norm separates words with single spaces. Padding also matches aliases
    # at the start and end without a regex search per alias and listing.
    normalized = f" {_norm(text)} "
    for alias, (league, sport) in _LEAGUE_ALIASES.items():
        if f" {alias} " in normalized:
            return sport, league
    for alias, sport in _SPORT_ALIASES.items():
        if alias and f" {alias} " in normalized:
            return sport, None
    return None, None


def _canonical_builtin_participant(name: Any, *, league: str | None) -> str:
    """Resolve only conservative, league-scoped aliases shipped with Fruit.

    Short aliases are intentionally not global: WSH means different things in
    different leagues, and ODU alone supplies no sport identity.
    """
    normalized = _norm(name)
    aliases = {
        "NHL": {"wsh": "Washington Capitals", "washington capitals": "Washington Capitals", "phi": "Philadelphia Flyers", "philadelphia flyers": "Philadelphia Flyers"},
        "MLB": {"wsh": "Washington Nationals", "washington nationals": "Washington Nationals", "phi": "Philadelphia Phillies", "philadelphia phillies": "Philadelphia Phillies", "angels": "Los Angeles Angels", "los angeles angels": "Los Angeles Angels"},
        "NFL": {"commanders": "Washington Commanders", "washington commanders": "Washington Commanders", "eagles": "Philadelphia Eagles", "philadelphia eagles": "Philadelphia Eagles"},
        "NBA": {"la clippers": "Los Angeles Clippers", "la lakers": "Los Angeles Lakers"},
        "MLS": {"dc": "D.C. United", "d c": "D.C. United", "dc united": "D.C. United", "d c united": "D.C. United", "atlanta": "Atlanta United FC", "atlanta united": "Atlanta United FC", "atlanta united fc": "Atlanta United FC"},
    }
    if league in aliases and normalized in aliases[league]:
        return aliases[league][normalized]
    # Full Old Dominion wording is safe across its sports; ODU is only safe
    # once an NCAA/sport context was established by provider metadata.
    if normalized in {"old dominion", "old dominion monarchs", "monarchs"}:
        return "Old Dominion Monarchs"
    if normalized == "odu" and league and league.startswith("NCAA"):
        return "Old Dominion Monarchs"
    return " ".join(str(name or "").split())


def _associated_provider_team(title: str, *, league: str | None) -> list[dict[str, Any]]:
    """Keep a known team association on a permanent feed without inventing a game."""
    text = _norm(title)
    candidates = {
        "NHL": ("Washington Capitals", "Philadelphia Flyers"),
        "MLB": ("Washington Nationals", "Philadelphia Phillies", "Los Angeles Angels"),
        "NFL": ("Washington Commanders", "Philadelphia Eagles"),
        "MLS": ("D.C. United", "Atlanta United FC"),
    }.get(league, ())
    if league and league.startswith("NCAA") and "old dominion" in text:
        candidates = ("Old Dominion Monarchs",)
    found = [name for name in candidates if _norm(name) in text]
    return [{"name": name, "role": "participant"} for name in found[:1]]


def is_sports_discovery_candidate(*, title: str, description: str = "", category: str = "") -> bool:
    """Cheap global prefilter for optional AI work, independent of category.

    Categories are tiered hints only: provider event pools are useful, but a
    mislabeled stream can still qualify through its own name.  This function
    is deliberately local and cheap enough to run before cache/model access.
    """
    text = _norm(" ".join((title, description)))
    category_text = _norm(category)
    if re.search(r"\b(?:vs|v|at|@|x)\b", text):
        return True
    if re.search(r"\b(?:race|qualifying|practice|game|match|grand prix|next|live|sports)\b", text):
        return True
    if any(token in text for token in ("nationals", "capitals", "commanders", "eagles", "old dominion", "odu", "formula 1", "indycar")):
        return True
    return bool(re.search(r"\b(?:ppv|espn|peacock|flo(?:sports|college|racing)?|b r max|apple tv|ncaaf)\b", category_text))


def _infer_program_type(title: str, description: str, claimed: Any, *, sport: str | None) -> tuple[str, str]:
    raw_text = " ".join((title, description))
    text = _norm(raw_text)
    has_matchup = bool(re.search(r"(?:@|\b(?:at|vs\.?|v\.?|x)\b)", raw_text, re.IGNORECASE))
    if any(marker in text for marker in _NON_EVENT_MARKERS) or title.count("#") >= 4 or not text:
        return "no_event", "deterministic_rule"
    if is_dazn_support_programme(title):
        return "sports_other", "deterministic_rule"
    if re.search(r"\b(pre ?game)\b", text): return "pregame", "deterministic_rule"
    if re.search(r"\b(post ?game|press conference)\b", text): return "postgame", "deterministic_rule"
    if "qualifying" in text: return "qualifying", "deterministic_rule"
    if re.search(r"\bpractice\b", text): return "practice", "deterministic_rule"
    if re.search(r"\b(highlights?|replay)\b", text): return ("highlights" if "highlight" in text else "replay"), "deterministic_rule"
    if re.search(r"\b(live|studio|network)\b", text) and not has_matchup:
        return "sports_talk", "deterministic_rule"
    claimed = _norm(claimed).replace(" ", "_")
    if sport == "motorsport" and re.search(r"\b(race|sprint|grand prix|r\d+)\b", text): return "live_race", "deterministic_rule"
    if claimed in _PROGRAM_TYPES: return claimed, "ai" if claimed else "deterministic_rule"
    if claimed in {"game", "event", "match"}: return "live_game", "ai"
    if claimed == "race": return "live_race", "ai"
    return "unknown", "deterministic_rule"


def _team_feed(title: str, category: str, participants: list[dict[str, Any]]) -> bool:
    if re.search(r"\bteam (?:ppv|feed)\b", _norm(category)):
        return True
    # A single named team stream (RAW is just a transport label) is a feed,
    # never evidence of a fixture.
    return len(participants) == 1 and not _title_participants(title)


def validate_interpretation(*, title: str, description: str, category: str, sport: str | None,
                            league: str | None, participants: list[dict[str, Any]], claimed_type: Any,
                            explicit_event: bool = False, independent_context: bool = True,
                            independent_participant_count: int | None = None,
                            independent_sport: bool | None = None,
                            independent_league: bool | None = None) -> dict[str, Any]:
    """Deterministically gate untrusted interpretations before scheduling.

    Associations survive rejection for discovery/favorites, but only accepted
    live events get ``scheduling_eligible``.  AI confidence is deliberately
    absent from this decision.
    """
    program_type, type_source = _infer_program_type(title, description, claimed_type, sport=sport)
    if (program_type == "no_event" and _norm(claimed_type) in {"event", "game", "match"}
            and len({_norm(item.get("name")) for item in participants if _norm(item.get("name"))}) >= 2):
        # Structured providers can supply competitors before an EPG title.
        # Those two-sided records are valid evidence, unlike an empty feed.
        program_type, type_source = "live_game", "deterministic_rule"
    feed = _team_feed(title, category, participants)
    if feed:
        return {"program_type": "no_event", "scheduling_eligible": False, "validation": "downgraded",
                "validation_reason": "single-team permanent feed", "program_type_source": "validation_override"}
    if program_type in {"no_event", "unknown", "non_sports", "sports_other", "sports_talk", "studio_show", "pregame", "postgame", "replay", "highlights", "documentary", "practice", "qualifying"}:
        return {"program_type": program_type, "scheduling_eligible": False, "validation": "rejected",
                "validation_reason": "non-live program type", "program_type_source": type_source}
    if program_type == "live_race":
        accepted = bool(independent_context and sport == "motorsport" and
                        (league or explicit_event or re.search(r"\b(race|sprint|grand prix|r\d+)\b", _norm(title))))
        return {"program_type": program_type if accepted else "unknown", "scheduling_eligible": accepted,
                "validation": "accepted" if accepted else "rejected", "validation_reason": "validated motorsport race" if accepted else "insufficient motorsport evidence",
                "program_type_source": type_source}
    names = {_norm(item.get("name")) for item in participants if _norm(item.get("name"))}
    roles = {str(item.get("role") or "participant") for item in participants}
    # An AI-discovered league cannot turn a source-supplied sport plus two
    # vague names into a game.  When callers omit provenance flags, retain the
    # legacy behavior for direct validator users.
    enough_context = (bool(league or (sport and explicit_event)) if independent_sport is None
                      else bool(independent_league or (independent_sport and explicit_event)))
    independent_count = len(names) if independent_participant_count is None else independent_participant_count
    accepted = (independent_context and independent_count >= 2 and len(names) >= 2 and enough_context
                and ("away" in roles and "home" in roles or explicit_event))
    return {"program_type": "live_game" if accepted else "unknown", "scheduling_eligible": accepted,
            "validation": "accepted" if accepted else "rejected",
            "validation_reason": "validated two-team %s matchup" % (league or sport) if accepted else "ambiguous participants without league context",
            "program_type_source": type_source}


def canonical_display_name(participants: list[dict[str, Any]], fallback: Any) -> str | None:
    away = next((p["name"] for p in participants if p.get("role") == "away"), None)
    home = next((p["name"] for p in participants if p.get("role") == "home"), None)
    if away and home: return f"{away} at {home}"
    names = [p["name"] for p in participants if p.get("name")]
    return " vs ".join(names) if len(names) == 2 else (" ".join(str(fallback or "").split()) or None)


def _official_fixture(conn, source, event_id, data, raw):
    title = str(data.get("title") or "")
    if source != "xtream" or "peacock" not in title.casefold():
        return None
    _, description, category = _metadata_text(data, raw)
    claim = (data.get("program_type") or data.get("event_type") or raw.get("program_type")
             or raw.get("event_type") or raw.get("eventType") or "event")
    kind, _ = _infer_program_type(title, description, claim, sport="soccer")
    if kind != "live_game" or _team_feed(title, category, []):
        return None
    start = utc_instant(data.get("start_utc") or data.get("start_ms") or data.get("start_time") or raw.get("start_utc"),
                        source_timezone=data.get("source_timezone"))
    return premier_league.peacock_fixture(conn, title, start, event_id)


def _source_input_fingerprint(data: Mapping[str, Any], raw: Mapping[str, Any], fixture=None) -> str:
    """Fingerprint resolution-relevant source data to avoid stale mappings.

    A manual mapping remains authoritative, but an automatically inferred
    source ID must be reconsidered when its title/timing/structured identity
    changes (common for re-used IPTV stream identifiers).
    """
    material = {
        "title": data.get("title"), "sport": data.get("sport") or data.get("sport_name"),
        "league": data.get("league") or data.get("league_name"),
        "participants": data.get("participants") or data.get("competitors"),
        "start": data.get("start_utc") or data.get("start_ms") or data.get("start_time"),
        "end": data.get("end_utc") or data.get("end_ms") or data.get("end_time"),
        "description": data.get("description"), "category": data.get("category"),
        "source_timezone": data.get("source_timezone"),
        "program_type": data.get("program_type") or data.get("event_type"),
        "competition": data.get("competition"), "season": data.get("season"),
        "stage": data.get("stage"), "round": data.get("round"),
        "venue": data.get("venue"), "status": data.get("status"),
        "raw": raw,
    }
    if fixture:
        material["premier_league_fixture"] = fixture
    title = str(data.get("title") or "")
    if re.search(r"\bL\.?\s*A\.?\s+(?:Clippers|Lakers)\b", title, re.IGNORECASE):
        # Revisit cached provider records after adding these NBA-scoped aliases.
        material["nba_los_angeles_alias_version"] = 1
    listing = numbered_listing(title)
    if listing and listing.sports_fixture():
        material["numbered_fixture_version"] = 1
    elif is_dazn_support_programme(title):
        material["dazn_support_programme_version"] = 1
    if (title.lstrip().upper().startswith("NEXT |") and
            re.search(r"\|\s*US:\s*NBA PASS PPV\s+\d{1,3}\s*$", title, re.IGNORECASE)):
        # Re-resolve prior NBA Pass observations after correcting the
        # provider's home-first matchup order, even from cached event rows.
        material["title_parser_version"] = "nba-pass-home-first-v2"
    if (("|" in title and re.search(r"\s(?:at|vs\.?|v\.?|x|@)\s", title, re.IGNORECASE))
            or re.search(r"\b\d{1,2}/\d{1,2}\b|\b\d{1,2}\s*(?:am|pm)\b", title, re.IGNORECASE)):
        # Revisit cached source rows affected by pipe-segment selection and
        # date/clock cleanup without re-resolving the entire historical DB.
        material["matchup_title_parser_version"] = "pipe-date-v1"
    encoded = json.dumps(material, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create idempotent canonical tables without altering legacy records."""
    # This function is a refresh/migration boundary.  It is deliberately not
    # called by read routes: changing journal mode can acquire a write lock.
    # WAL lets independently opened read connections keep serving a materialized
    # catalog while the importer owns short write transactions.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    except sqlite3.DatabaseError:
        # In-memory and read-only compatibility databases may not support WAL;
        # the additive schema below remains useful there.
        pass
    premier_league.ensure_fixture_schema(conn)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sports (
      id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
      normalized_name TEXT NOT NULL UNIQUE, created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS leagues (
      id TEXT PRIMARY KEY, sport_id TEXT REFERENCES sports(id), name TEXT NOT NULL,
      normalized_name TEXT NOT NULL, created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL,
      UNIQUE(sport_id, normalized_name));
    CREATE TABLE IF NOT EXISTS teams (
      id TEXT PRIMARY KEY, sport_id TEXT REFERENCES sports(id), league_id TEXT REFERENCES leagues(id),
      name TEXT NOT NULL, normalized_name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]',
      created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL,
      UNIQUE(league_id, normalized_name));
    CREATE TABLE IF NOT EXISTS canonical_events (
      id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, sport_id TEXT REFERENCES sports(id),
      league_id TEXT REFERENCES leagues(id), season TEXT, competition TEXT, stage TEXT, round TEXT,
      recurring_event_id TEXT,
      event_type TEXT, start_utc TEXT NOT NULL, end_utc TEXT, venue TEXT, status TEXT NOT NULL DEFAULT 'discovered',
      title TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS canonical_event_participants (
      event_id TEXT NOT NULL REFERENCES canonical_events(id) ON DELETE CASCADE,
      team_id TEXT REFERENCES teams(id), display_name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'participant',
      source_identifier TEXT, PRIMARY KEY(event_id, display_name, role));
    CREATE TABLE IF NOT EXISTS source_entity_mappings (
      source TEXT NOT NULL, entity_type TEXT NOT NULL, source_id TEXT NOT NULL,
      canonical_id TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1, manual INTEGER NOT NULL DEFAULT 0,
      evidence_json TEXT NOT NULL DEFAULT '{}', last_seen_utc TEXT NOT NULL,
      PRIMARY KEY(source, entity_type, source_id));
    CREATE TABLE IF NOT EXISTS source_event_records (
      source TEXT NOT NULL, source_event_id TEXT NOT NULL, canonical_event_id TEXT NOT NULL REFERENCES canonical_events(id),
      confidence REAL NOT NULL, resolution_kind TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}',
      raw_json TEXT NOT NULL DEFAULT '{}', last_seen_utc TEXT NOT NULL,
      PRIMARY KEY(source, source_event_id));
    CREATE TABLE IF NOT EXISTS sports_rules (
      id INTEGER PRIMARY KEY AUTOINCREMENT, target_type TEXT NOT NULL CHECK(target_type IN ('event','team','league','sport','competition')),
      target_id TEXT NOT NULL, event_type TEXT, policy TEXT NOT NULL CHECK(policy IN ('IGNORE','NORMAL','PRIORITIZE','ALWAYS_SCHEDULE')),
      broadcast_preferences_json TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1,
      created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL,
      UNIQUE(target_type, target_id, event_type));
    CREATE TABLE IF NOT EXISTS scheduling_decisions (
      canonical_event_id TEXT NOT NULL, generation_utc TEXT NOT NULL, decision TEXT NOT NULL,
      priority INTEGER NOT NULL DEFAULT 0, reason_json TEXT NOT NULL DEFAULT '{}', lane_id INTEGER,
      PRIMARY KEY(canonical_event_id, generation_utc));
    CREATE TABLE IF NOT EXISTS provider_capacities (
      provider TEXT PRIMARY KEY COLLATE NOCASE, max_concurrent INTEGER NOT NULL CHECK(max_concurrent > 0),
      updated_utc TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sports_metadata_state (
      key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_utc TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sports_event_processing_state (
      source TEXT NOT NULL, source_event_id TEXT NOT NULL, pass_name TEXT NOT NULL,
      input_fingerprint TEXT NOT NULL, context_fingerprint TEXT NOT NULL,
      canonical_event_id TEXT NOT NULL, updated_utc TEXT NOT NULL,
      PRIMARY KEY(source, source_event_id, pass_name));
    CREATE TABLE IF NOT EXISTS xtream_catalog_categories (
      category_id TEXT PRIMARY KEY, name TEXT NOT NULL, normalized_name TEXT NOT NULL,
      enabled INTEGER NOT NULL DEFAULT 0, ignored INTEGER NOT NULL DEFAULT 0, stream_count INTEGER,
      samples_json TEXT NOT NULL DEFAULT '[]', first_seen_utc TEXT NOT NULL, last_seen_utc TEXT NOT NULL,
      disappeared_utc TEXT);
    CREATE INDEX IF NOT EXISTS idx_source_event_canonical ON source_event_records(canonical_event_id);
    CREATE INDEX IF NOT EXISTS idx_source_event_lookup ON source_event_records(source_event_id,confidence DESC,last_seen_utc DESC);
    CREATE INDEX IF NOT EXISTS idx_rules_target ON sports_rules(target_type, target_id, enabled);
    CREATE INDEX IF NOT EXISTS idx_canonical_events_time ON canonical_events(start_utc);
    CREATE INDEX IF NOT EXISTS idx_canonical_scope_time ON canonical_events(sport_id,league_id,start_utc);
    """)
    # Existing Fruit databases already have canonical_events.  Keep the racing
    # catalog link additive and idempotent rather than asking operators to
    # rebuild their schedule history.
    canonical_columns = {row[1] for row in conn.execute("PRAGMA table_info(canonical_events)")}
    if "recurring_event_id" not in canonical_columns:
        conn.execute("ALTER TABLE canonical_events ADD COLUMN recurring_event_id TEXT")
    # The knowledge catalog is additive and local-only at runtime.  Installing
    # its indexes here keeps every existing importer on the same schema without
    # making event resolution depend on a network refresh.
    from sports_catalog import ensure_schema as ensure_catalog_schema
    ensure_catalog_schema(conn)
    # Local AI is an optional parser/cache only.  Keeping its table here makes
    # the migration idempotent without coupling callers to an AI runtime.
    from local_ai_event_parser import ensure_schema as ensure_local_ai_schema
    ensure_local_ai_schema(conn)
    # Existing databases predate the normalized, NOCASE declaration above.
    # Coalesce aliases transactionally so ``Xtream`` and ``xtream-codes`` do
    # not become independent capacity buckets.  The smaller limit is the only
    # safe deterministic choice when old duplicate rows disagree.
    capacity_rows = conn.execute("SELECT provider,max_concurrent,updated_utc FROM provider_capacities").fetchall()
    normalized_capacities: dict[str, tuple[int, str]] = {}
    for provider, maximum, updated in capacity_rows:
        key = normalize_provider(provider)
        if not key:
            continue
        prior = normalized_capacities.get(key)
        normalized_capacities[key] = (min(int(maximum), prior[0]) if prior else int(maximum),
                                      max(str(updated or ""), prior[1]) if prior else str(updated or utc_now()))
    if normalized_capacities and any(str(provider) != normalize_provider(provider) for provider, _, _ in capacity_rows):
        # Keep the destructive rewrite atomic.  A malformed legacy row or a
        # process interruption must not leave the production database with no
        # capacity configuration at all.
        conn.execute("SAVEPOINT normalize_provider_capacities")
        try:
            conn.execute("DELETE FROM provider_capacities")
            conn.executemany("INSERT INTO provider_capacities(provider,max_concurrent,updated_utc) VALUES(?,?,?)",
                             [(provider, maximum, updated) for provider, (maximum, updated) in normalized_capacities.items()])
        except Exception:
            conn.execute("ROLLBACK TO normalize_provider_capacities")
            conn.execute("RELEASE normalize_provider_capacities")
            raise
        conn.execute("RELEASE normalize_provider_capacities")
    conn.commit()


def _upsert_named(conn: sqlite3.Connection, table: str, name: str, *, sport_id: str | None = None,
                  league_id: str | None = None, aliases: Iterable[str] = ()) -> str | None:
    name = " ".join(str(name or "").split())
    if not name:
        return None
    normalized = _norm(name)
    def merged_target(entity_type: str, identifier: str) -> str:
        """Keep later imports on the survivor without renaming it to a source label."""
        seen = set()
        current = identifier
        while current not in seen:
            seen.add(current)
            try:
                state = conn.execute(
                    "SELECT merged_into_id FROM catalog_entity_state WHERE entity_type=? AND fruit_id=?",
                    (entity_type, current),
                ).fetchone()
            except sqlite3.DatabaseError:
                return current  # pre-migration catalogs have no merge state
            target = str(state[0]) if state and state[0] else None
            if not target:
                return current
            if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (target,)).fetchone():
                raise ValueError("merged catalog target is missing")
            current = target
        raise ValueError("catalog merge redirect cycle")

    def operator_owns_name(entity_type: str, identifier: str) -> bool:
        try:
            row = conn.execute("SELECT operator_fields_json FROM catalog_entity_state WHERE entity_type=? AND fruit_id=?", (entity_type, identifier)).fetchone()
            return bool(row and "name" in _json(row[0]))
        except sqlite3.DatabaseError:
            return False

    if table == "sports":
        row = conn.execute("SELECT id FROM sports WHERE normalized_name=?", (normalized,)).fetchone()
        if not row:
            row = conn.execute("SELECT s.id FROM catalog_aliases a JOIN sports s ON s.id=a.fruit_id WHERE a.entity_type='sport' AND a.normalized_alias=?", (normalized,)).fetchone()
        identifier = row[0] if row else _key("sport", normalized)
        target = merged_target("sport", identifier)
        if target != identifier:
            return target
        if row:
            if not operator_owns_name("sport", identifier): conn.execute("UPDATE sports SET name=?,updated_utc=? WHERE id=?", (name, utc_now(), identifier))
        else:
            conn.execute("INSERT INTO sports(id,name,normalized_name,created_utc,updated_utc) VALUES(?,?,?,?,?)", (identifier, name, normalized, utc_now(), utc_now()))
    elif table == "leagues":
        row = conn.execute("SELECT id FROM leagues WHERE sport_id IS ? AND normalized_name=?", (sport_id, normalized)).fetchone()
        if not row:
            row = conn.execute("SELECT l.id FROM catalog_aliases a JOIN leagues l ON l.id=a.fruit_id WHERE a.entity_type='league' AND a.normalized_alias=? AND l.sport_id IS ?", (normalized, sport_id)).fetchone()
        identifier = row[0] if row else _key("league", sport_id, normalized)
        target = merged_target("league", identifier)
        if target != identifier:
            return target
        if row:
            if not operator_owns_name("league", identifier): conn.execute("UPDATE leagues SET name=?,updated_utc=? WHERE id=?", (name, utc_now(), identifier))
        else:
            conn.execute("INSERT INTO leagues(id,sport_id,name,normalized_name,created_utc,updated_utc) VALUES(?,?,?,?,?,?)",
                         (identifier, sport_id, name, normalized, utc_now(), utc_now()))
    else:
        row = conn.execute("SELECT id FROM teams WHERE league_id IS ? AND normalized_name=?", (league_id, normalized)).fetchone()
        if not row:
            row = conn.execute("SELECT t.id FROM catalog_aliases a JOIN teams t ON t.id=a.fruit_id WHERE a.entity_type='team' AND a.operator_confirmed=1 AND a.normalized_alias=? AND t.league_id IS ?", (normalized, league_id)).fetchone()
        identifier = row[0] if row else _key("team", league_id, normalized)
        target = merged_target("team", identifier)
        if target != identifier:
            return target
        prior = conn.execute("SELECT aliases_json FROM teams WHERE id=?", (identifier,)).fetchone()
        merged = sorted({_norm(x): x for x in [*(_json(prior[0]) if prior else []), *aliases] if _norm(x)}.values(), key=str.casefold)
        if row:
            if operator_owns_name("team", identifier):
                conn.execute("UPDATE teams SET aliases_json=?,updated_utc=? WHERE id=?", (json.dumps(merged), utc_now(), identifier))
            else:
                conn.execute("UPDATE teams SET name=?,aliases_json=?,updated_utc=? WHERE id=?", (name, json.dumps(merged), utc_now(), identifier))
        else:
            conn.execute("INSERT INTO teams(id,sport_id,league_id,name,normalized_name,aliases_json,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?,?)",
                         (identifier, sport_id, league_id, name, normalized, json.dumps(merged), utc_now(), utc_now()))
    return identifier


def _participants(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("participants") or data.get("competitors") or []
    result = []
    for value in raw:
        if isinstance(value, str):
            result.append({"name": value, "role": "participant"})
        elif isinstance(value, Mapping):
            name = value.get("name") or value.get("displayName") or value.get("teamName") or value.get("shortName")
            if name:
                role = str(value.get("homeAway") or value.get("role") or "participant").lower()
                if role in ("host",): role = "home"
                if role in ("visitor", "road"): role = "away"
                result.append({"name": str(name), "role": role if role in ("home", "away") else "participant",
                               "source_id": value.get("id") or value.get("teamId"), "aliases": value.get("abbreviations") or []})
    return result


def _clean_participants(participants: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    cleaned = []
    seen = set()
    for participant in participants:
        if not isinstance(participant, Mapping):
            continue
        name = clean_team_name(participant.get("name"))
        marker = _norm(name)
        if name and marker not in seen:
            seen.add(marker)
            cleaned.append({**participant, "name": name})
    return cleaned


def _title_participants(title: Any) -> list[dict[str, Any]]:
    """Conservative fallback for provider names that omit competitor objects."""
    text = str(title or "").strip()
    listing = numbered_listing(text)
    matchup = listing.sports_fixture() if listing else None
    if matchup:
        left, separator, right = matchup
        roles = ("away", "home") if separator in {"at", "@"} else ("participant", "participant")
        return [{"name": clean_team_name(name), "role": role}
                for name, role in zip((left, right), roles)]
    if listing and listing.broadcaster == "BTN+":
        return []
    peacock_fixture = bool(re.match(r"^US\s*\(Peacock\s+\d{1,3}\)\s*\|", text, re.IGNORECASE))
    espn_hockey_fixture = bool(re.match(
        r"^US\s*\(ESPN\+\s+\d{1,3}\)\s*\|\s*Hockey\s*:", text, re.IGNORECASE))
    # Event streams arrive with the fixture followed by a provider clock and
    # slot number.  Remove only these observed, league-labelled wrappers;
    # clean_team_name must still reject an arbitrary time or channel label.
    text = re.sub(
        r"\s+@\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}"
        r"\s+\d{1,2}:\d{2}\s*[AP]M\s*:(?:MLS|NBA)\s+\d{1,3}\s*$",
        "", text, flags=re.IGNORECASE,
    )
    if re.match(r"^NHL\s*:", text, re.IGNORECASE):
        text = re.sub(
            r"\s+@\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}"
            r"\s+\d{1,2}:\d{2}\s*[AP]M\s*:Sportsnet\+\s+\d{1,3}\s*$",
            "", text, flags=re.IGNORECASE,
        )
    if re.match(r"^\(Apple\)\s+\(MLS\)\s+\d{1,3}\s*\|", text, re.IGNORECASE):
        text = re.sub(r"\s+\(20\d{2}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}\)\s*$", "", text)
        text = re.sub(r"\s+\((?:Spanish|French)\)\s*$", "", text, flags=re.IGNORECASE)
    nba_pass_fixture = listing is not None and listing.broadcaster.casefold() == "nba pass"
    if "|" in text and text.partition("|")[0].strip().casefold() == "next" and not nba_pass_fixture:
        # The known NBA PASS wrapper reverses home/away. An unrecognized
        # NEXT wrapper cannot inherit that provider-specific interpretation.
        return []
    # Provider titles may append a clock or feed label after the fixture.
    # Accept only one matchup-bearing pipe segment; multiple fixtures in one
    # title are ambiguous and must not become a single scheduled game.
    if nba_pass_fixture:
        text = listing.programme
    elif "|" in text:
        matchup_segments = [segment.strip() for segment in text.split("|")
                            if re.search(r"\s(?:at|vs\.?|v\.?|x|@)\s", segment, re.IGNORECASE)]
        if len(matchup_segments) != 1:
            return []
        text = matchup_segments[0]
    # Strip only observed leading date/slot wrappers, never an arbitrary
    # number or an unrecognized suffix that could belong to another event.
    text = re.sub(
        r"^(?:\d{1,2}\s*-\s*)?(?:\d{1,2}/\d{1,2}(?:/\d{2,4})?|20\d{2}-\d{2}-\d{2})"
        r"\s+\d{1,2}(?::\d{2})?\s*(?:AM|PM)?\s+", "", text, flags=re.IGNORECASE,
    )
    if peacock_fixture or espn_hockey_fixture:
        text = re.sub(r"\s+\(20\d{2}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}\)\s*$", "", text)
    if espn_hockey_fixture:
        text = re.sub(r"\s+\([A-Za-z .'-]+ Broadcast\)\s*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"^Hockey\s*:\s*", "", text, flags=re.IGNORECASE)
    # Football fixtures carry a sport label, a repeated short matchup,
    # and a timestamp.  Remove only those exact wrappers before applying the
    # normal team-name gate; arbitrary colon labels remain untrusted.
    if re.match(r"^(?:NCAA\s+)?football\s*:", text, re.IGNORECASE):
        text = re.sub(r"^(?:NCAA\s+)?football\s*:\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+\(20\d{2}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}\)$", "", text)
        if text.endswith(")"):
            depth = 0
            opening = None
            for index in range(len(text) - 1, -1, -1):
                if text[index] == ")":
                    depth += 1
                elif text[index] == "(":
                    depth -= 1
                    if depth == 0:
                        opening = index
                        break
            if opening is not None and re.search(r"\s(?:vs\.?|v\.?|at|@)\s", text[opening + 1:-1], re.IGNORECASE):
                text = text[:opening].rstrip()
    match = re.search(r"(?P<away>.+?)\s+(?:at|vs\.?|v\.?|x|@)\s+(?P<home>.+)$", text, re.IGNORECASE)
    if not match:
        return []
    away, home = (" ".join(match.group(key).split(" - ")[-1].split()) for key in ("away", "home"))
    # IPTV titles commonly put the league immediately before a fixture.  It is
    # event context, not part of the away team ("MLB: Nationals" / "MLS DC").
    away = re.sub(r"^(?:NFL|NHL|MLB|MLS|NBA|WNBA|NCAAF|NCAA(?: FOOTBALL)?|F1|FORMULA 1)\s*[:|-]?\s*",
                  "", away, flags=re.IGNORECASE)
    away, home = clean_team_name(away), clean_team_name(home)
    if not away or not home or _norm(away) == _norm(home):
        return []
    if nba_pass_fixture:
        # This provider writes the home team first: its observed
        # "JAZZ VS TRAIL BLAZERS" is Trail Blazers at Jazz.
        away, home = home, away
    return [{"name": away, "role": "away"}, {"name": home, "role": "home"}]


def event_fingerprint(*, sport: str | None, league: str | None, participants: Iterable[Mapping[str, Any]],
                      event_type: str | None, start_utc: str) -> str:
    # Roles are material when authoritative; non-team events simply have an
    # ordered participant list or no participants at all.
    members = sorted(f"{_norm(p.get('role'))}:{_norm(p.get('name'))}" for p in participants)
    return _key("event", sport, league, event_type, start_utc, *members)


def _event_candidates(conn: sqlite3.Connection, *, sport_id: str | None, league_id: str | None,
                      start: datetime, participants: list[dict[str, Any]], event_type: str | None) -> tuple[str | None, float, dict]:
    """Match structured event identity without merging concurrent fixtures.

    League/time are a candidate *scope*, never enough evidence to merge.  An
    exact participant set (and, where supplied, home/away roles) wins even
    during an NFL Sunday slate.  Incomplete or mascot-only input stays
    unresolved rather than risking a false merge.
    """
    # SQLite compares ISO text; use UTC ISO bounds rather than epoch integers.
    lower = datetime.fromtimestamp(start.timestamp() - 600, UTC).isoformat().replace("+00:00", "Z")
    upper = datetime.fromtimestamp(start.timestamp() + 600, UTC).isoformat().replace("+00:00", "Z")
    scope = "WHERE ce.sport_id IS ? AND ce.league_id IS ? AND ce.start_utc BETWEEN ? AND ?"
    params = (sport_id, league_id, lower, upper)
    wanted = {_norm(p["name"]) for p in participants if _norm(p.get("name"))}
    if not wanted:
        # Time and scope alone cannot reach the confidence threshold. Retain
        # the candidate count for diagnostics without loading their rosters.
        count = conn.execute(f"SELECT COUNT(*) FROM canonical_events ce {scope}", params).fetchone()[0]
        return None, 0.0, {"candidate_count": count, "reason": "ambiguous_or_insufficient_evidence"}
    wanted_roles = {(_norm(p["name"]), _norm(p.get("role"))) for p in participants if _norm(p.get("name")) and p.get("role") in {"home", "away"}}
    scored = []
    rosters = {}
    for event_id, candidate_type, name, role in conn.execute(
        "SELECT ce.id,ce.event_type,p.display_name,p.role FROM canonical_events ce "
        f"LEFT JOIN canonical_event_participants p ON p.event_id=ce.id {scope}", params
    ):
        roster = rosters.setdefault((event_id, candidate_type), [])
        if name is not None:
            roster.append((_norm(name), role))
    for (event_id, candidate_type), roster in rosters.items():
        names = {name for name, _ in roster}
        roles = {(name, role) for name, role in roster if role in {"home", "away"}}
        overlap = len(wanted & names)
        exact_set = bool(wanted) and wanted == names
        role_match = bool(wanted_roles) and wanted_roles == roles
        # A full two-team identity is strong enough to distinguish concurrent
        # league fixtures.  One shared token is deliberately not.
        score = 0.35 + 0.25 * min(overlap, 2)
        if exact_set:
            score += 0.35
        if role_match:
            score += 0.05
        if _norm(candidate_type) == _norm(event_type):
            score += 0.03
        score = min(score, 1.0)
        scored.append((score, event_id, {"participant_overlap": overlap, "exact_participant_set": exact_set,
                                       "home_away_match": role_match, "time_tolerance_minutes": 10}))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if scored and scored[0][0] >= .9 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], scored[0][0], scored[0][2]
    return None, 0.0, {"candidate_count": len(scored), "reason": "ambiguous_or_insufficient_evidence"}


def _existing_canonical_match(conn: sqlite3.Connection, *, sport: Any, league: Any,
                              participants: list[dict[str, Any]], event_type: Any,
                              start_text: str) -> tuple[str | None, float, dict]:
    """Use the existing catalog matcher without creating a canonical event."""
    sport_id = _upsert_named(conn, "sports", str(sport)) if sport else None
    league_id = _upsert_named(conn, "leagues", str(league), sport_id=sport_id) if league else None
    # Catalog aliases are only accepted where their full normalized text maps
    # to one team inside this exact sport/league.  This retains the resolver's
    # false-negative preference for ambiguous mascot names.
    from sports_catalog import canonicalize_participants
    participants = canonicalize_participants(conn, participants, sport_id=sport_id, league_id=league_id)
    canonical_id, confidence, evidence = _event_candidates(
        conn, sport_id=sport_id, league_id=league_id, start=utc_instant(start_text),
        participants=participants, event_type=str(event_type),
    )
    if canonical_id:
        return canonical_id, confidence, evidence
    fingerprint = event_fingerprint(sport=sport, league=league, participants=participants,
                                    event_type=str(event_type), start_utc=start_text)
    known = conn.execute("SELECT id FROM canonical_events WHERE fingerprint=?", (fingerprint,)).fetchone()
    return ((known[0], 1.0, {"fingerprint_match": True}) if known else (None, 0.0, evidence))


def _canonical_candidate_hints(conn: sqlite3.Connection, *, start: datetime, limit: int = 8) -> list[dict[str, Any]]:
    """Provide at most eight same-time catalog candidates to AI-first mode."""
    lower = datetime.fromtimestamp(start.timestamp() - 600, UTC).isoformat().replace("+00:00", "Z")
    upper = datetime.fromtimestamp(start.timestamp() + 600, UTC).isoformat().replace("+00:00", "Z")
    rows = conn.execute(
        "SELECT ce.id,s.name,l.name FROM canonical_events ce LEFT JOIN sports s ON s.id=ce.sport_id "
        "LEFT JOIN leagues l ON l.id=ce.league_id WHERE ce.start_utc BETWEEN ? AND ? ORDER BY ce.start_utc,ce.id LIMIT ?",
        (lower, upper, max(1, min(limit, 8))),
    ).fetchall()
    return [{"sport": row[1], "league": row[2], "participants": [participant[0] for participant in conn.execute(
        "SELECT display_name FROM canonical_event_participants WHERE event_id=? ORDER BY role,display_name", (row[0],)
    ).fetchall()]} for row in rows]


def resolve_source_event(conn: sqlite3.Connection, *, source: str, source_event_id: str,
                         data: Mapping[str, Any], commit: bool = True,
                         schema_ready: bool = False, ai_config=None,
                         ai_requester=None, ai_budget: list[int] | None = None,
                         ai_mode: str = "bounded",
                         commit_before_ai_retry: bool = False,
                         resolution_context_fingerprint: str | None = None) -> dict[str, Any]:
    """Resolve one structured source record to Fruit-owned canonical identity."""
    if not schema_ready:
        ensure_schema(conn)
    source = _norm(source) or "unknown"
    prior = conn.execute("SELECT canonical_event_id,resolution_kind,evidence_json FROM source_event_records WHERE source=? AND source_event_id=?", (source, str(source_event_id))).fetchone()
    raw = _json(data.get("raw_attributes_json"))
    # Legacy databases occasionally contain a JSON list (or other valid JSON)
    # in a field intended for a provider metadata object.  It is not resolver
    # evidence; normalize it to an empty mapping rather than letting `.get()`
    # abort a refresh-time canonical sync.
    if not isinstance(raw, Mapping):
        raw = {}
    fixture = _official_fixture(conn, source, source_event_id, data, raw)
    source_fingerprint = _source_input_fingerprint(data, raw, fixture)
    prior_evidence = _json(prior[2]) if prior else {}
    context_fingerprint = resolution_context_fingerprint or _resolution_context_fingerprint(conn, "direct")
    prior_is_current = bool(prior and (prior[1] == "manual_override" or (
        prior_evidence.get("resolution_policy_version") == RESOLUTION_POLICY_VERSION and
        prior_evidence.get("resolution_context_fingerprint") == context_fingerprint and
        prior_evidence.get("source_input_fingerprint") == source_fingerprint)))
    title_text, description_text, category_text = _metadata_text(data, raw)
    # A provider's field name is not authoritative: several providers put a
    # league such as NFL or MLB in ``sport``.  Operator-managed Catalog Workbench
    # mappings get the first say over those raw labels, before the built-in
    # vocabulary and title/category heuristics run.
    raw_sport = data.get("sport") or data.get("sport_name") or raw.get("sport_name") or raw.get("sport")
    raw_league = data.get("league") or data.get("league_name") or raw.get("league_name") or raw.get("league")
    sport, league = raw_sport, raw_league
    try:
        from catalog_workbench import classification_mapping_for_label
        classification_lookup = classification_mapping_for_label
        league_mapping = classification_mapping_for_label(conn, source=source, label=raw_league)
        sport_mapping = classification_mapping_for_label(conn, source=source, label=raw_sport)
    except Exception:
        # A pre-migration database should remain compatible until its normal
        # refresh/write boundary installs the Settings mapping table.
        league_mapping = sport_mapping = classification_lookup = None
    applied_classification_mappings = []
    if league_mapping:
        if league_mapping["target_type"] == "league":
            league, sport = league_mapping.get("league"), league_mapping.get("sport") or sport
        else:
            sport = league_mapping.get("sport") or sport
        applied_classification_mappings.append(league_mapping)
    if sport_mapping:
        if sport_mapping["target_type"] == "league":
            # An explicit provider league field remains more specific if it
            # differs.  This prevents one stale raw label from overwriting a
            # contradictory structured identity.
            if not league:
                league = sport_mapping.get("league")
            sport = sport_mapping.get("sport") or sport
        else:
            sport = sport_mapping.get("sport") or sport
        applied_classification_mappings.append(sport_mapping)
    if (_unverified_classification_id(raw_sport) and
            not any(mapping and mapping.get("sport") for mapping in (sport_mapping, league_mapping))):
        sport = None
    if (_unverified_classification_id(raw_league) and
            not any(mapping and mapping.get("league") for mapping in (league_mapping, sport_mapping))):
        league = None
    listing = numbered_listing(title_text)
    numbered_fixture = listing.sports_fixture() if listing else None
    if numbered_fixture and listing.sport:
        title_sport = listing.sport
        title_league = None if listing.broadcaster == "FloSports" else listing.label
    elif numbered_fixture and listing.broadcaster == "BTN+":
        title_sport, _ = _context_from_text(listing.label)
        title_league = listing.label
    else:
        title_sport, title_league = _context_from_text(f"{title_text} {description_text}")
    category_sport, category_league = _context_from_text(category_text)
    # A category is a discovery hint until an operator has checked and mapped
    # this exact provider label. A global label override is too broad here:
    # different providers can use the same category name for mixed content.
    category_mapping_source = f"{source}:category"
    category_id = str(raw.get("category_id") or "").strip()
    category_mapping_label = f"{category_id} | {category_text}" if category_id and category_text else None
    category_mapping = (classification_lookup(conn, source=category_mapping_source, label=category_mapping_label)
                        if classification_lookup and category_mapping_label else None)
    if category_mapping and (category_mapping["source"] != category_mapping_source or
                             category_mapping["label"] != category_mapping_label):
        category_mapping = None
    mapped_category_sport = category_mapping.get("sport") if category_mapping else None
    mapped_category_league = category_mapping.get("league") if category_mapping else None
    category_conflicts = bool(
        (mapped_category_sport and (sport or title_sport) and
         normalize_sport(mapped_category_sport) != normalize_sport(sport or title_sport)) or
        (mapped_category_league and (league or title_league) and
         normalize_league(mapped_category_league)[0] != normalize_league(league or title_league)[0])
    )
    if category_conflicts:
        category_mapping = None
        mapped_category_sport = mapped_category_league = None
    prior_context_invalidated = False
    if prior and prior[1] != "manual_override":
        old_row = conn.execute(
            "SELECT ce.metadata_json,s.name,l.name FROM canonical_events ce "
            "LEFT JOIN sports s ON s.id=ce.sport_id LEFT JOIN leagues l ON l.id=ce.league_id WHERE ce.id=?",
            (prior[0],),
        ).fetchone()
        old_metadata = _json(old_row[0]) if old_row else {}
        old_provenance = old_metadata.get("provenance", {}) if isinstance(old_metadata, Mapping) else {}
        category_sourced = any(old_provenance.get(key) in {"category", "verified_category_mapping"}
                                for key in ("sport_source", "league_source"))
        mapping_changed = bool(old_row and category_mapping and (
            (mapped_category_sport and normalize_sport(old_row[1]) != normalize_sport(mapped_category_sport)) or
            (mapped_category_league and _norm(old_row[2]) != _norm(mapped_category_league))
        ))
        old_opaque_scope = bool(old_row and (
            (_unverified_classification_id(old_row[1]) and
             not any(mapping and mapping.get("sport") for mapping in (sport_mapping, league_mapping))) or
            (_unverified_classification_id(old_row[2]) and
             not any(mapping and mapping.get("league") for mapping in (league_mapping, sport_mapping)))
        ))
        prior_context_invalidated = (category_sourced and (not category_mapping or mapping_changed)) or old_opaque_scope
        if prior_context_invalidated:
            prior_is_current = False
    sport = sport or title_sport or mapped_category_sport
    league = league or title_league or mapped_category_league
    league, league_sport = normalize_league(league, sport=sport)
    sport = normalize_sport(sport, league=league) or league_sport
    structured_participants = _clean_participants(_participants(data)) or _clean_participants(_participants(raw))
    if fixture:
        observed = {premier_league.club_identity(p["name"]) for p in structured_participants}
        official = {premier_league.club_identity(name) for name in (fixture.home, fixture.away)}
        if ((prior and prior[1] == "manual_override") or category_conflicts
                or any(value and value != "soccer" for value in (sport, mapped_category_sport))
                or any(value and value.casefold() not in premier_league.LEAGUE_LABELS
                       for value in (league, mapped_category_league))
                or (observed and observed != official)):
            fixture = None
        else:
            sport, league = "soccer", premier_league.LEAGUE
            structured_participants = [{"name": fixture.away, "role": "away"},
                                       {"name": fixture.home, "role": "home"}]
    # A title match is useful deterministic input, but is not authoritative
    # provider metadata.  A valid local-AI interpretation may clarify a
    # provider-prefixed title before the normal resolver sees it.
    participants = structured_participants or _title_participants(title_text)
    if not participants:
        participants = _clean_participants(_associated_provider_team(title_text, league=league))
    prior_event_type = None
    prior_validated_identity = False
    prior_independent_sport = False
    prior_independent_league = False
    ai_sport_hint, ai_league_hint = sport or category_sport, league or category_league
    safe_prior_mirror = False
    if (prior and not participants and not structured_participants and not prior_context_invalidated
            and not prior_evidence.get("premier_league_fixture")):
        # A sparse legacy events row can follow a richer provider observation
        # for the same source ID. Keep its verified matchup only when the
        # fixture time is unchanged and this row supplies no contrary identity
        # or explicit non-game program type. Reused IPTV IDs with new start
        # times must be resolved afresh.
        old = conn.execute(
            "SELECT ce.start_utc,ce.event_type,ce.metadata_json,s.name,l.name,ce.status "
            "FROM canonical_events ce LEFT JOIN sports s ON s.id=ce.sport_id "
            "LEFT JOIN leagues l ON l.id=ce.league_id WHERE ce.id=?", (prior[0],)
        ).fetchone()
        current_start = utc_instant(data.get("start_utc") or data.get("start_ms") or
                                    data.get("start_time") or raw.get("start_utc"),
                                    source_timezone=data.get("source_timezone"))
        old_metadata = _json(old[2]) if old else {}
        prior_participant_count = (conn.execute(
            "SELECT COUNT(DISTINCT display_name) FROM canonical_event_participants WHERE event_id=?",
            (prior[0],)
        ).fetchone()[0] if old else 0)
        observed_claim = (data.get("program_type") or data.get("event_type") or
                          raw.get("program_type") or raw.get("event_type") or raw.get("eventType") or "event")
        observed_type, _ = _infer_program_type(title_text, description_text, observed_claim, sport=sport)
        safe_prior_mirror = bool(
            old and current_start and utc_instant(old[0]) == current_start and
            old[1] == "live_game" and old[5] != "superseded" and
            isinstance(old_metadata, Mapping) and old_metadata.get("scheduling_eligible") is True and
            prior_participant_count >= 2 and observed_type == "live_game" and
            (not sport or normalize_sport(old[3]) == normalize_sport(sport)) and
            (not league or normalize_league(old[4])[0] == league)
        )
        if safe_prior_mirror:
            prior_is_current = True
    # A legacy lane row is often deliberately sparse after its richer
    # provider observation has already materialized a validated event.  Do
    # not let that lossy mirror erase trusted canonical identity on the next
    # incremental sync; a changed rich source fingerprint still re-resolves.
    if prior_is_current and (not (sport or league) or safe_prior_mirror):
        prior_identity = conn.execute(
            "SELECT ce.event_type,s.name,l.name,ce.metadata_json FROM canonical_events ce "
            "LEFT JOIN sports s ON s.id=ce.sport_id LEFT JOIN leagues l ON l.id=ce.league_id WHERE ce.id=?",
            (prior[0],),
        ).fetchone()
        if prior_identity:
            prior_event_type, sport, league = prior_identity[0], prior_identity[1], prior_identity[2]
            prior_metadata = _json(prior_identity[3])
            prior_provenance = prior_metadata.get("provenance", {}) if isinstance(prior_metadata, Mapping) else {}
            prior_independent_sport = bool(prior_provenance.get("independent_sport"))
            prior_independent_league = bool(prior_provenance.get("independent_league"))
            participants = _clean_participants({"name": row[0], "role": row[1]} for row in conn.execute(
                "SELECT display_name,role FROM canonical_event_participants WHERE event_id=?", (prior[0],)
            ).fetchall())
            prior_validated_identity = True
    start_value = data.get("start_utc") or data.get("start_ms") or data.get("start_time") or raw.get("start_utc")
    start = utc_instant(start_value, source_timezone=data.get("source_timezone"))
    if not start:
        return {"resolved": False, "reason": "invalid_or_naive_start_timestamp"}
    # Canonical identity follows official kickoff. Lane intervals continue
    # to come from the provider event, including any pre-match coverage.
    start_text = utc_text(fixture.kickoff_utc) if fixture else utc_text(start)
    end_text = utc_text(data.get("end_utc") or data.get("end_ms") or data.get("end_time"), source_timezone=data.get("source_timezone"))
    event_type = data.get("program_type") or data.get("event_type") or raw.get("program_type") or raw.get("event_type") or raw.get("eventType") or prior_event_type or "event"
    competition = data.get("competition") or raw.get("competition")
    # Capture provider/title/category evidence before an optional AI response
    # is merged.  AI may clarify this record, but it cannot supply the same
    # sport, league, or participant evidence that later authorizes it.
    independent_participants = [dict(participant) for participant in participants]
    independent_sport = bool(fixture or (raw_sport and not _unverified_classification_id(raw_sport)) or sport_mapping or
                             (league_mapping and league_mapping.get("sport")) or title_sport or
                             mapped_category_sport or prior_independent_sport)
    independent_league = bool(fixture or (raw_league and not _unverified_classification_id(raw_league)) or
                              (league_mapping and league_mapping.get("league")) or
                              (sport_mapping and sport_mapping.get("league")) or title_league or
                              mapped_category_league or prior_independent_league)
    independent_context = independent_sport or independent_league
    explicit_event = bool(len(structured_participants) >= 2 or prior_validated_identity or
                          numbered_fixture)
    deterministic_validation = validate_interpretation(
        title=title_text, description=description_text, category=category_text,
        sport=sport, league=league, participants=independent_participants, claimed_type=event_type,
        explicit_event=explicit_event,
        independent_context=independent_context,
        independent_participant_count=len({_norm(item.get("name")) for item in independent_participants if _norm(item.get("name"))}),
        independent_sport=independent_sport,
        independent_league=independent_league,
    )
    # A deterministic accept is authoritative. So are explicit non-live
    # markers such as pregame/no-event; neither needs a model request.
    deterministic_authoritative = bool(
        deterministic_validation["scheduling_eligible"] or
        (deterministic_validation["program_type"] != "unknown" and
         deterministic_validation["program_type_source"] != "ai")
    )
    ai_result = {"status": "not_needed", "interpretation": None}
    if ai_mode not in {"disabled", "bounded", "unlimited"}:
        raise ValueError("ai_mode must be disabled, bounded, or unlimited")
    try:
        from local_ai_event_parser import load_config
        active_ai_config = ai_config or load_config(conn)
    except Exception:
        active_ai_config = ai_config
    if ai_mode == "disabled" and active_ai_config is not None:
        # Keep deterministic parsing/catalog resolution intact while making a
        # refresh context incapable of opening a model connection.
        active_ai_config = replace(active_ai_config, enabled=False)
    # Never let an AI reinterpret complete structured metadata or an explicit
    # manual mapping.  It is only an optional parser for incomplete/weak text.
    strong_structured_identity = bool(sport and league and len(structured_participants) >= 2)
    potential_sports_record = bool(sport or league or participants) or is_sports_discovery_candidate(
        title=title_text, description=description_text, category=category_text)
    # Check the existing catalog before AI, even for legacy AI First settings. A model is
    # useful only when provider data, deterministic parsing, and catalog
    # matching have not supplied a complete answer.
    pre_match = (None, 0.0, {})
    if not prior_is_current:
        pre_match = _existing_canonical_match(conn, sport=sport, league=league, participants=participants,
                                               event_type=event_type, start_text=start_text)
    should_ask_ai = (potential_sports_record and not strong_structured_identity
                     and not deterministic_authoritative
                     and not (prior and prior[1] == "manual_override")
                     and not pre_match[0])
    if should_ask_ai:
        try:
            from local_ai_event_parser import enrich, request_openai_compatible
            kwargs = {
                # Use Fruit's normalized source label, never a provider-supplied
                # transport/configuration field, as the parser/cache provider.
                "provider": source,
                "source_event_id": str(source_event_id),
                "title": title_text,
                "description": description_text,
                "category": category_text,
                "sport_hint": ai_sport_hint,
                "league_hint": ai_league_hint,
                "start_time": start_text,
                "canonical_candidates": _canonical_candidate_hints(conn, start=start),
                "config": active_ai_config,
                "budget": ai_budget,
                "commit_before_retry": commit_before_ai_retry,
            }
            if ai_requester is not None:
                kwargs["requester"] = ai_requester
            ai_result = enrich(conn, **kwargs)
            interpretation = ai_result.get("interpretation")
            if interpretation:
                # Explicit structured fields always win.  Title-derived names
                # are weak parsing and may be replaced by a validated parser
                # candidate, which still must pass _event_candidates below.
                ai_sport = interpretation.get("sport")
                ai_league = interpretation.get("league")
                # AI may describe a weak observation, but cannot materialize
                # scope from an unverified category or its own inference.
                if independent_context:
                    sport = sport or normalize_sport(ai_sport, league=ai_league)
                ai_league, ai_league_sport = normalize_league(ai_league, sport=ai_sport)
                if independent_context:
                    league = league or ai_league
                    sport = sport or ai_league_sport
                event_type = data.get("program_type") or data.get("event_type") or raw.get("program_type") or raw.get("event_type") or raw.get("eventType") or interpretation.get("program_type") or interpretation.get("event_type") or event_type
                competition = competition or interpretation.get("competition")
                if not structured_participants and interpretation.get("participants"):
                    participants = _clean_participants(interpretation["participants"])
        except Exception as exc:
            # This boundary is deliberately fail-open: the optional parser may
            # not delay or remove a legacy event.  Do not log raw provider text.
            LOG.warning("Optional local AI event parser failed (%s); using deterministic metadata", type(exc).__name__)
            ai_result = {"status": "parser_error", "interpretation": None, "error": type(exc).__name__}
    league, league_sport = normalize_league(league, sport=sport)
    sport = normalize_sport(sport, league=league) or league_sport
    sport_id = _upsert_named(conn, "sports", str(sport)) if sport else None
    league_id = _upsert_named(conn, "leagues", str(league), sport_id=sport_id) if league else None
    from sports_catalog import canonicalize_participants
    participants = [{**participant, "name": _canonical_builtin_participant(participant.get("name"), league=league)}
                    for participant in participants if _canonical_builtin_participant(participant.get("name"), league=league)]
    participants = _clean_participants(canonicalize_participants(
        conn, participants, sport_id=sport_id, league_id=league_id))
    # Structured provider competitors are explicit event evidence.  A title
    # must still have a two-sided fixture plus league/sport context; a single
    # associated team is useful catalog data but never schedule authority.
    validation = (deterministic_validation if deterministic_authoritative else validate_interpretation(
        title=title_text, description=description_text, category=category_text,
        sport=sport, league=league, participants=participants, claimed_type=event_type,
        explicit_event=explicit_event,
        independent_context=independent_context,
        independent_participant_count=len({_norm(item.get("name")) for item in independent_participants if _norm(item.get("name"))}),
        independent_sport=independent_sport,
        independent_league=independent_league,
    ))
    event_type = validation["program_type"]
    # Racing fixtures need not have home/away participants.  A local recurring
    # event match gives their common title/venue forms stable catalog identity
    # without turning the catalog into a date-specific schedule.
    recurring_event = None
    if not participants:
        from sports_catalog import recurring_event_aliases
        recurring_event = recurring_event_aliases(conn, data.get("title") or raw.get("title"), league_id=league_id)
        if recurring_event:
            competition = competition or recurring_event["name"]
    team_rows = []
    for participant in participants:
        # A guessed or missing parent scope cannot create a stable team ID.
        # Keep the participant name on the event for later review instead.
        team_id = (_upsert_named(conn, "teams", participant["name"], sport_id=sport_id, league_id=league_id,
                                 aliases=participant.get("aliases") or [])
                   if sport_id and league_id and independent_league else None)
        team_rows.append((participant, team_id))
        if participant.get("source_id") and team_id:
            # Keep the observed ID on canonical_event_participants below. It
            # is not a verified identity mapping, even when structured.
            mapped = conn.execute(
                "SELECT canonical_id FROM source_entity_mappings WHERE source=? AND entity_type='team' AND source_id=?",
                (source, str(participant["source_id"])),
            ).fetchone()
            if mapped and mapped[0] != team_id:
                from catalog_workbench import record_attention
                record_attention(conn, entity_type="team", fruit_id=team_id,
                                 kind="provider_team_id_conflict",
                                 evidence={"source": source,
                                           "source_id_hash": hashlib.sha256(str(participant["source_id"]).encode()).hexdigest()[:16],
                                           "mapped_team_id": mapped[0], "observed_team_id": team_id})
    if prior_is_current:
        canonical_id, confidence = prior[0], 1.0
        if prior[1] == "manual_override":
            kind, evidence = "manual_override", {"operator_confirmed": True}
        else:
            kind, evidence = "source_mapping", {"source_mapping": True}
    elif pre_match[0]:
        canonical_id, confidence, evidence = pre_match
        kind = "fingerprint_match" if evidence.get("fingerprint_match") else "confidence_match"
    else:
        canonical_id, confidence, evidence = _existing_canonical_match(
            conn, sport=sport, league=league, participants=participants,
            event_type=event_type, start_text=start_text,
        )
        kind = "confidence_match" if canonical_id else "new_fingerprint"
        if not canonical_id:
            fingerprint = event_fingerprint(sport=sport, league=league, participants=participants, event_type=str(event_type), start_utc=start_text)
            known = conn.execute("SELECT id FROM canonical_events WHERE fingerprint=?", (fingerprint,)).fetchone()
            canonical_id = known[0] if known else _key("ce", fingerprint)
            confidence = 1.0 if known else .9
    mapped_sport = any(mapping and mapping.get("sport") for mapping in (sport_mapping, league_mapping))
    mapped_league = any(mapping and mapping.get("league") for mapping in (league_mapping, sport_mapping))
    sport_source = ("operator_mapping" if mapped_sport else
                    "provider_metadata" if raw_sport and not _unverified_classification_id(raw_sport) else
                    "epg_title" if title_sport else
                    "verified_category_mapping" if mapped_category_sport else "unverified")
    league_source = ("operator_mapping" if mapped_league else
                     "provider_metadata" if raw_league and not _unverified_classification_id(raw_league) else
                     "epg_title" if title_league else
                     "verified_category_mapping" if mapped_category_league else "unverified")
    metadata = {"title": data.get("title"), "source": source, "raw_start": start_value,
                "canonical_start_utc": start_text, "time_contract": "absolute_utc",
                "provenance": {"sport_source": sport_source, "league_source": league_source,
                               "participant_source": "provider_metadata" if structured_participants else ("stream_name" if _title_participants(title_text) else "ai"),
                               "program_type_source": validation["program_type_source"],
                               "independent_context": independent_context,
                               "independent_sport": independent_sport,
                               "independent_league": independent_league,
                               "classification_mappings": applied_classification_mappings + ([category_mapping] if category_mapping else []),
                               "category_mapping_conflict": category_conflicts,
                               "independent_participant_count": len({_norm(item.get("name")) for item in independent_participants if _norm(item.get("name"))})},
                "validation": validation["validation"], "validation_reason": validation["validation_reason"],
                "scheduling_eligible": validation["scheduling_eligible"]}
    if recurring_event:
        metadata["recurring_event"] = recurring_event
    if fixture:
        metadata["provenance"].update(sport_source="premier_league_fixture", league_source="premier_league_fixture",
                                      participant_source="premier_league_fixture")
    if ai_result.get("status") not in {"not_needed", "disabled"}:
        metadata["local_ai"] = {"status": ai_result.get("status"), "model": getattr(active_ai_config, "model", None),
                                "used": bool(ai_result.get("interpretation"))}
    fingerprint = event_fingerprint(sport=sport, league=league, participants=participants, event_type=str(event_type), start_utc=start_text)
    if fixture and validation["scheduling_eligible"]:
        # The ordinary matcher allows ten minutes of drift. When kickoff
        # moves, retain an existing identity (and its rules) while recording
        # the exact official time. Reuse an exact identity if it already exists.
        exact = conn.execute("SELECT id FROM canonical_events WHERE fingerprint=?", (fingerprint,)).fetchone()
        if exact:
            canonical_id = exact[0]
        else:
            conn.execute("UPDATE canonical_events SET start_utc=?, fingerprint=? WHERE id=?",
                         (start_text, fingerprint, canonical_id))
    conn.execute("INSERT INTO canonical_events(id,fingerprint,sport_id,league_id,season,competition,stage,round,recurring_event_id,event_type,start_utc,end_utc,venue,status,title,metadata_json,created_utc,updated_utc) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET end_utc=COALESCE(excluded.end_utc,canonical_events.end_utc), status=excluded.status,title=COALESCE(excluded.title,canonical_events.title),recurring_event_id=COALESCE(excluded.recurring_event_id,canonical_events.recurring_event_id),metadata_json=excluded.metadata_json,updated_utc=excluded.updated_utc",
                 (canonical_id, fingerprint, sport_id, league_id, data.get("season") or raw.get("season"), competition, data.get("stage") or raw.get("stage"), data.get("round") or raw.get("round"), recurring_event["id"] if recurring_event else None, str(event_type), start_text, end_text, data.get("venue") or raw.get("venue"), data.get("status") or raw.get("status") or "discovered", canonical_display_name(participants, data.get("title")) if validation["scheduling_eligible"] else data.get("title"), json.dumps(metadata), utc_now(), utc_now()))
    conn.execute("DELETE FROM canonical_event_participants WHERE event_id=?", (canonical_id,))
    for participant, team_id in team_rows:
        conn.execute("INSERT INTO canonical_event_participants(event_id,team_id,display_name,role,source_identifier) VALUES(?,?,?,?,?)",
                     (canonical_id, team_id, participant["name"], participant["role"], str(participant.get("source_id") or "") or None))
    evidence = {**evidence, "source_input_fingerprint": source_fingerprint,
                "resolution_policy_version": RESOLUTION_POLICY_VERSION,
                "resolution_context_fingerprint": context_fingerprint,
                "validation": validation["validation"],
                "validation_reason": validation["validation_reason"], "scheduling_eligible": validation["scheduling_eligible"]}
    if fixture and validation["scheduling_eligible"]:
        evidence["premier_league_fixture"] = fixture._asdict()
    conn.execute("INSERT INTO source_event_records(source,source_event_id,canonical_event_id,confidence,resolution_kind,evidence_json,raw_json,last_seen_utc) VALUES(?,?,?,?,?,?,?,?) "
                 "ON CONFLICT(source,source_event_id) DO UPDATE SET canonical_event_id=excluded.canonical_event_id,confidence=excluded.confidence,resolution_kind=excluded.resolution_kind,evidence_json=excluded.evidence_json,raw_json=excluded.raw_json,last_seen_utc=excluded.last_seen_utc",
                 (source, str(source_event_id), canonical_id, confidence, kind, json.dumps(evidence), json.dumps(raw), utc_now()))
    if prior and prior[0] != canonical_id and not conn.execute(
            "SELECT 1 FROM source_event_records WHERE canonical_event_id=? LIMIT 1", (prior[0],)).fetchone():
        # Retain the old row for audit/history, but remove eligibility based
        # on an inferred mapping that no longer has an active source.
        previous = conn.execute("SELECT metadata_json FROM canonical_events WHERE id=?", (prior[0],)).fetchone()
        prior_metadata = _json(previous[0]) if previous else {}
        if isinstance(prior_metadata, Mapping):
            prior_metadata = dict(prior_metadata)
            prior_metadata.update(scheduling_eligible=False, validation="rejected",
                                  validation_reason="source event remapped after verification")
            conn.execute("UPDATE canonical_events SET status='superseded',metadata_json=?,updated_utc=? WHERE id=?",
                         (json.dumps(prior_metadata), utc_now(), prior[0]))
    if commit:
        conn.commit()
    return {"resolved": True, "canonical_event_id": canonical_id, "confidence": confidence, "resolution_kind": kind, "start_utc": start_text,
            "scheduling_eligible": validation["scheduling_eligible"], "validation_reason": validation["validation_reason"],
            "local_ai": {"status": ai_result.get("status"), "used": bool(ai_result.get("interpretation")),
                         "failure_kind": ai_result.get("failure_kind"),
                         "attempts": int(ai_result.get("attempts") or 0)}}


def _resolution_context_fingerprint(conn: sqlite3.Connection, ai_state: str) -> str:
    """Track catalog edits and parser settings that can change event resolution.

    Observation timestamps are excluded: importer sightings and resolver writes
    must not invalidate unchanged source records on the next refresh.
    """
    digest = hashlib.sha256(f"event-resolution-v2|{ai_state}".encode("utf-8"))
    tables = {
        "catalog_entity_state": "entity_type,fruit_id,archived,merged_into_id,operator_fields_json,visibility_override",
        "catalog_classification_mappings": "source,normalized_label,target_type,canonical_id",
        "catalog_aliases": "source,entity_type,fruit_id,alias,normalized_alias,confidence,operator_confirmed",
        "catalog_recurring_events": "id,sport_id,league_id,name,normalized_name,venue_aliases_json,session_vocabulary_json",
        "source_entity_mappings": "source,entity_type,source_id,canonical_id,confidence,manual",
    }
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, columns in tables.items():
        if table not in present:
            continue
        available = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        selected = [column for column in columns.split(",") if column in available]
        if not selected:
            continue
        digest.update(table.encode("utf-8"))
        manual_only = " WHERE manual=1" if table == "source_entity_mappings" else ""
        for row in conn.execute(f"SELECT {','.join(selected)} FROM {table}{manual_only} ORDER BY {','.join(selected)}"):
            digest.update(json.dumps(tuple(row), default=str, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def _legacy_event_source(data: Mapping[str, Any], raw: Mapping[str, Any]) -> str:
    return ("apple" if str(data.get("id", "")).startswith("appletv-")
            else "xtream" if raw.get("provider") == "xtream" or str(data.get("id", "")).startswith("xtream:")
            else str(data.get("channel_provider_id") or "legacy"))


def retry_failed_local_ai(conn: sqlite3.Connection, *, progress_callback=None) -> dict[str, Any]:
    """Retry only currently logged local-AI failures using the normal cap.

    This deliberately does not run a deterministic pass or rebuild lanes.  It
    only re-materializes failed optional interpretations; a later normal
    refresh remains responsible for lane/export publication.
    """
    ensure_schema(conn)
    from local_ai_event_parser import clear_cache, load_config, retryable_failure_targets
    targets = retryable_failure_targets(conn)
    if not targets:
        return {"status": "complete", "pass_name": "ai", "retry_targets": 0,
                "requests": 0, "failures": 0, "detail": "No logged AI failures to retry"}
    config = load_config(conn)
    if not config.usable:
        return {"status": "disabled", "pass_name": "ai", "retry_targets": len(targets),
                "requests": 0, "failures": len(targets),
                "detail": "Local AI is not configured or enabled"}
    # Invalid responses are normally cached to avoid repeatedly spending model
    # time.  An explicit operator retry is the safe boundary that clears them.
    for provider, source_event_id in targets:
        clear_cache(conn, provider=provider, source_event_id=source_event_id)
    conn.commit()
    result = sync_legacy_events(conn, ai_mode="bounded", progress_callback=progress_callback,
                                _pass="ai", retry_targets=targets)
    result["retry_targets"] = len(targets)
    return result


def sync_legacy_events(conn: sqlite3.Connection, *, ai_mode: str = "bounded",
                       progress_callback=None, _pass: str | None = None,
                       retry_targets: set[tuple[str, str]] | None = None,
                       event_ids: set[str] | None = None,
                       ai_budget_override: list[int] | None = None,
                       commit_each: bool = False,
                       schema_ready: bool = False) -> dict[str, Any]:
    """Incrementally materialize canonical records during refresh/import only.

    ``unlimited`` is represented by a ``None`` budget, never a fabricated
    giant integer. Normal scheduled and manual refreshes use the configured
    bounded budget; export/apply-only jobs disable model requests.
    """
    if ai_mode not in {"disabled", "bounded", "unlimited"}:
        raise ValueError("ai_mode must be disabled, bounded, or unlimited")
    # Keep the deterministic catalog/validation work observable and complete
    # before an optional model is allowed to see the unresolved remainder.
    # The second pass repeats deterministic guards by design; AI never becomes
    # scheduling authority and it receives only records that still need help.
    if _pass is None:
        deterministic = sync_legacy_events(
            conn, ai_mode="disabled", progress_callback=progress_callback,
            _pass="deterministic", event_ids=event_ids,
            commit_each=commit_each, schema_ready=schema_ready,
        )
        if ai_mode == "disabled":
            ai_pass = {"requests": 0, "cache_hits": 0, "ai_interpretations_used": 0}
            if progress_callback:
                progress_callback(pass_name="ai", status="disabled", **ai_pass)
            return {**deterministic, "deterministic_pass": deterministic, "ai_pass": ai_pass}
        ai_pass = sync_legacy_events(
            conn, ai_mode=ai_mode, progress_callback=progress_callback, _pass="ai",
            event_ids=event_ids, ai_budget_override=ai_budget_override,
            commit_each=commit_each, schema_ready=schema_ready,
        )
        return {**ai_pass, "deterministic_pass": deterministic, "ai_pass": ai_pass}
    if not schema_ready:
        ensure_schema(conn)
    if progress_callback:
        progress_callback(pass_name=_pass, status="running", ai_mode=ai_mode)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if not {"id", "start_utc"}.issubset(columns):
        result = {"resolved": 0, "skipped": 0, "records": 0, "completed": 0,
                  "status": "complete", "pass_name": _pass}
        if progress_callback:
            progress_callback(**result)
        return result
    try:
        from local_ai_event_parser import PARSER_VERSION, load_config
        ai_config = load_config(conn)
        ai_state = f"{PARSER_VERSION}:{ai_config.usable}:{ai_config.model}:{ai_config.minimum_confidence}:{ai_config.interpretation_strategy}"
    except Exception:
        ai_config = None
        ai_state = "local-ai-unavailable"
    context_fingerprint = _resolution_context_fingerprint(conn, ai_state)
    selected_ids = sorted(event_ids) if event_ids is not None else None
    processed = {}
    processed_id_batches = ([None] if selected_ids is None else
                            [selected_ids[offset:offset + 400]
                             for offset in range(0, len(selected_ids), 400)])
    for event_id_batch in processed_id_batches:
        query = (
            "SELECT p.source,p.source_event_id,p.input_fingerprint,p.context_fingerprint,p.canonical_event_id "
            "FROM sports_event_processing_state p JOIN source_event_records s "
            "ON s.source=p.source AND s.source_event_id=p.source_event_id "
            "JOIN canonical_events c ON c.id=s.canonical_event_id "
            "WHERE p.pass_name=? AND p.canonical_event_id=s.canonical_event_id"
        )
        if event_id_batch is not None:
            query += " AND p.source_event_id IN (" + ",".join("?" for _ in event_id_batch) + ")"
        for row in conn.execute(query, (_pass, *(event_id_batch or ()))):
            processed[(row[0], row[1])] = (row[2], row[3], row[4])
    if event_ids is None:
        cursor = conn.execute("SELECT * FROM events WHERE start_utc IS NOT NULL")
        rows = cursor.fetchall()
    else:
        rows = []
        for offset in range(0, len(selected_ids), 400):
            event_id_batch = selected_ids[offset:offset + 400]
            cursor = conn.execute(
                "SELECT * FROM events WHERE start_utc IS NOT NULL AND id IN ("
                + ",".join("?" for _ in event_id_batch) + ")", event_id_batch,
            )
            rows.extend(cursor.fetchall())
        if not event_ids:
            cursor = conn.execute("SELECT * FROM events WHERE 0")
    if retry_targets is not None:
        filtered_rows = []
        for row in rows:
            row_data = row_to_dict(cursor, row) or {}
            row_raw = _json(row_data.get("raw_attributes_json"))
            if not isinstance(row_raw, Mapping):
                row_raw = {}
            if (_legacy_event_source(row_data, row_raw), str(row_data.get("id", ""))) in retry_targets:
                filtered_rows.append(row)
        rows = filtered_rows
    if progress_callback:
        progress_callback(pass_name=_pass, status="running", ai_mode=ai_mode,
                          records=len(rows), completed=0)
    # One bounded budget covers this incremental sync.  Cache hits are free,
    # while a large provider catalog cannot cause an unbounded model walk.
    ai_budget = (ai_budget_override if ai_mode == "bounded" and ai_budget_override is not None else
                 None if ai_mode == "unlimited" else
                 [ai_config.max_requests_per_refresh if ai_mode == "bounded" and ai_config else 0])
    resolved = skipped = pending_ai = reused_existing = 0
    summary = {"eligible": 0, "cache_hits": 0, "requests": 0, "valid": 0,
               "low_confidence": 0, "failures": 0, "timeouts": 0,
               "transport_failures": 0, "validation_failures": 0,
               "budget_exhausted": 0, "resolved_without_ai": 0,
               "ai_interpretations_used": 0}
    started = time.monotonic()
    last_progress_at = started
    for completed, row in enumerate(rows, start=1):
        # The production lane builder uses the default tuple row factory.
        # Normalize through the SELECT cursor rather than ever calling
        # dict(tuple), which would interpret event-id text as mapping pairs.
        data = row_to_dict(cursor, row)
        raw = _json(data.get("raw_attributes_json"))
        if not isinstance(raw, Mapping):
            raw = {}
        classifications = _json(data.get("classification_json"))
        classified = {str(item.get("type")): item.get("value") for item in classifications if isinstance(item, Mapping)} if isinstance(classifications, list) else {}
        sport = raw.get("sport_name") or raw.get("sport") or classified.get("sport")
        league = raw.get("league_name") or raw.get("league") or raw.get("series") or classified.get("league")
        competitors = raw.get("competitors") or raw.get("participants") or _title_participants(data.get("title") or raw.get("original_stream_name"))
        data.update({"sport_name": sport, "league_name": league, "competitors": competitors})
        source = _legacy_event_source(data, raw)
        source_event_id = str(data["id"])
        fixture = _official_fixture(conn, source, source_event_id, data, raw)
        input_fingerprint = _source_input_fingerprint(data, raw, fixture)
        prior_processing = processed.get((source, source_event_id))
        if (retry_targets is None and prior_processing
                and prior_processing[:2] == (input_fingerprint, context_fingerprint)):
            reused_existing += 1
            if progress_callback:
                now = time.monotonic()
                if completed == 1 or completed == len(rows) or now - last_progress_at >= 1:
                    progress_callback(pass_name=_pass, status="running", ai_mode=ai_mode,
                                      records=len(rows), completed=completed, resolved=resolved,
                                      skipped=skipped, reused_existing=reused_existing,
                                      pending_local_ai=pending_ai, duration=round(now - started, 3), **summary)
                    last_progress_at = now
            continue
        result = resolve_source_event(conn, source=source, source_event_id=source_event_id, data=data, commit=False, schema_ready=True,
                                      ai_budget=ai_budget, ai_mode=ai_mode,
                                      commit_before_ai_retry=commit_each,
                                      resolution_context_fingerprint=context_fingerprint)
        was_resolved = bool(result.get("resolved"))
        resolved += int(was_resolved); skipped += int(not was_resolved)
        status = result.get("local_ai", {}).get("status")
        ai_used = bool(result.get("local_ai", {}).get("used"))
        summary["ai_interpretations_used"] += int(ai_used)
        summary["resolved_without_ai"] += int(was_resolved and not ai_used)
        if status not in {"not_needed", "disabled", "missing_title"}:
            summary["eligible"] += 1
        summary["cache_hits"] += int(status == "cache_hit")
        summary["requests"] += int(result.get("local_ai", {}).get("attempts") or 0)
        summary["valid"] += int(status in {"fresh", "cache_hit"} and bool(result.get("local_ai", {}).get("used")))
        summary["low_confidence"] += int(status == "low_confidence")
        summary["timeouts"] += int(result.get("local_ai", {}).get("failure_kind") == "timeout")
        summary["transport_failures"] += int(status == "transport_failure")
        summary["validation_failures"] += int(status in {"invalid_schema", "invalid_confidence", "invalid_participants"})
        summary["failures"] += int(status in {"transport_failure", "parser_error", "invalid_schema", "invalid_confidence", "invalid_participants"})
        summary["budget_exhausted"] += int(status == "budget_exhausted")
        pending_ai += int(status == "budget_exhausted")
        if was_resolved and status not in {"budget_exhausted", "transport_failure", "parser_error",
                                           "invalid_schema", "invalid_confidence", "invalid_participants"}:
            conn.execute(
                "INSERT INTO sports_event_processing_state(source,source_event_id,pass_name,input_fingerprint,context_fingerprint,canonical_event_id,updated_utc) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(source,source_event_id,pass_name) DO UPDATE SET "
                "input_fingerprint=excluded.input_fingerprint,context_fingerprint=excluded.context_fingerprint,"
                "canonical_event_id=excluded.canonical_event_id,updated_utc=excluded.updated_utc",
                (source, source_event_id, _pass, input_fingerprint, context_fingerprint,
                 result["canonical_event_id"], utc_now()),
            )
        if commit_each:
            # Release the SQLite write lock before the next optional model
            # request so category imports can continue on their connection.
            conn.commit()
        if progress_callback:
            now = time.monotonic()
            # Publish slow model work as it finishes without flooding progress
            # output when deterministic checks or cache hits finish quickly.
            if completed == 1 or completed == len(rows) or now - last_progress_at >= 1:
                progress_callback(pass_name=_pass, status="running", ai_mode=ai_mode,
                                  records=len(rows), completed=completed,
                                  resolved=resolved, skipped=skipped, reused_existing=reused_existing,
                                  pending_local_ai=pending_ai,
                                  duration=round(now - started, 3), **summary)
                last_progress_at = now
    conn.commit()
    summary["duration"] = round(time.monotonic() - started, 3)
    LOG.info("Canonical local-AI summary mode=%s eligible=%d cache_hits=%d requests=%d valid=%d low_confidence=%d failures=%d duration=%.3fs timeouts=%d transport_failures=%d validation_failures=%d budget_exhausted=%d",
             ai_mode, summary["eligible"], summary["cache_hits"], summary["requests"], summary["valid"],
             summary["low_confidence"], summary["failures"], summary["duration"], summary["timeouts"],
             summary["transport_failures"], summary["validation_failures"], summary["budget_exhausted"])
    result = {"resolved": resolved, "skipped": skipped, "reused_existing": reused_existing,
              "pending_local_ai": pending_ai,
              "records": len(rows), "completed": len(rows), "ai_mode": ai_mode,
              "unchanged": int(bool(rows) and reused_existing == len(rows)),
              "status": "complete", "pass_name": _pass, **summary}
    if progress_callback:
        progress_callback(**result)
    return result


def save_rule(conn: sqlite3.Connection, *, target_type: str, target_id: str, policy: str,
              event_type: str | None = None, broadcasts: Iterable[str] = ()) -> int:
    ensure_schema(conn)
    if target_type not in {"event", "team", "league", "sport", "competition"}: raise ValueError("invalid target type")
    policy = policy.upper()
    if policy not in POLICIES: raise ValueError("invalid policy")
    now = utc_now()
    conn.execute("INSERT INTO sports_rules(target_type,target_id,event_type,policy,broadcast_preferences_json,enabled,created_utc,updated_utc) VALUES(?,?,?,?,?,?,?,?) "
                 "ON CONFLICT(target_type,target_id,event_type) DO UPDATE SET policy=excluded.policy,broadcast_preferences_json=excluded.broadcast_preferences_json,enabled=1,updated_utc=excluded.updated_utc",
                 (target_type, target_id, event_type or "", policy, json.dumps(list(broadcasts)), 1, now, now))
    conn.commit()
    row = conn.execute("SELECT id FROM sports_rules WHERE target_type=? AND target_id=? AND event_type=?", (target_type, target_id, event_type or "")).fetchone()
    return int(row[0])


def applicable_rule(conn: sqlite3.Connection, canonical_event_id: str) -> dict[str, Any]:
    """Return the most-specific rule; event-type-specific beats generic."""
    event_cursor = conn.execute("SELECT * FROM canonical_events WHERE id=?", (canonical_event_id,))
    event = row_to_dict(event_cursor, event_cursor.fetchone())
    if not event: return {"policy": "NORMAL", "priority": 0, "reason": "no_canonical_event"}
    team_ids = [r[0] for r in conn.execute("SELECT team_id FROM canonical_event_participants WHERE event_id=? AND team_id IS NOT NULL", (canonical_event_id,))]
    candidates = [("event", canonical_event_id, 5), *[("team", t, 4) for t in team_ids],
                  ("league", event.get("league_id") or "", 3), ("competition", event.get("recurring_event_id") or "", 2),
                  ("sport", event.get("sport_id") or "", 1)]
    for target_type, target_id, specificity in candidates:
        if not target_id: continue
        rule_cursor = conn.execute("SELECT * FROM sports_rules WHERE enabled=1 AND target_type=? AND target_id=? AND (event_type='' OR event_type=?) ORDER BY CASE WHEN event_type='' THEN 0 ELSE 1 END DESC, id DESC LIMIT 1", (target_type, target_id, event.get("event_type") or ""))
        row = row_to_dict(rule_cursor, rule_cursor.fetchone())
        if row:
            row.update({"priority": {"IGNORE": -10000, "NORMAL": 0, "PRIORITIZE": 1000, "ALWAYS_SCHEDULE": 10000}[row["policy"]], "specificity": specificity})
            return row
    return {"policy": "NORMAL", "priority": 0, "reason": "default"}


def coverage(conn: sqlite3.Connection, *, days: int = 14) -> list[dict[str, Any]]:
    """Starts with wanted canonical events, then reports source/lane coverage."""
    # Coverage is used by GET endpoints.  Its tables are materialized by the
    # refresh/migration path, so this function must remain strictly read-only.
    events = query_dicts(conn, "SELECT ce.* FROM canonical_events ce WHERE COALESCE(ce.status,'')!='superseded' AND datetime(ce.start_utc) BETWEEN datetime('now','-1 day') AND datetime('now', ?)", (f"+{max(1, min(days, 90))} days",))
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not events:
        return []

    # This endpoint backs both the dashboard and discovery recommendations.
    # Fetch all dependent state in bounded batches instead of issuing several
    # queries per canonical event; refreshes with hundreds of events should
    # still leave an inexpensive, snapshot-only UI read.
    event_ids = [event["id"] for event in events]
    marks = ",".join("?" for _ in event_ids)
    participants_by_event: dict[str, list[dict[str, Any]]] = {event_id: [] for event_id in event_ids}
    for item in query_dicts(conn,
        f"SELECT event_id,team_id,display_name,role FROM canonical_event_participants WHERE event_id IN ({marks})",
        event_ids,
    ):
        participants_by_event[item["event_id"]].append(item)

    # Rules are normally a tiny materialized set.  Fetching active rules once
    # also preserves the existing precedence: event, team, league,
    # competition, sport; event-type-specific rules beat generic ones.
    rules_by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in query_dicts(conn, "SELECT * FROM sports_rules WHERE enabled=1"):
        rules_by_target.setdefault((item["target_type"], str(item["target_id"])), []).append(item)

    def batched_rule(event: dict[str, Any]) -> dict[str, Any]:
        candidates = [("event", event["id"], 5)]
        candidates.extend(("team", str(participant["team_id"]), 4)
                          for participant in participants_by_event[event["id"]]
                          if participant.get("team_id"))
        candidates.extend((("league", str(event.get("league_id") or ""), 3),
                           ("competition", str(event.get("recurring_event_id") or ""), 2),
                           ("sport", str(event.get("sport_id") or ""), 1)))
        for target_type, target_id, specificity in candidates:
            if not target_id:
                continue
            matching = [rule for rule in rules_by_target.get((target_type, target_id), [])
                        if (rule.get("event_type") or "") in {"", event.get("event_type") or ""}]
            if matching:
                selected = max(matching, key=lambda rule: ((rule.get("event_type") or "") == (event.get("event_type") or ""), rule["id"]))
                selected = dict(selected)
                selected.update({"priority": {"IGNORE": -10000, "NORMAL": 0, "PRIORITIZE": 1000, "ALWAYS_SCHEDULE": 10000}[selected["policy"]],
                                 "specificity": specificity})
                return selected
        return {"policy": "NORMAL", "priority": 0, "reason": "default"}

    source_by_event: dict[str, list[dict[str, Any]]] = {event_id: [] for event_id in event_ids}
    for item in query_dicts(conn,
        f"SELECT source,source_event_id,confidence,canonical_event_id FROM source_event_records WHERE canonical_event_id IN ({marks})",
        event_ids,
    ):
        source_by_event[item["canonical_event_id"]].append(item)

    source_ids = sorted({str(source["source_event_id"])
                         for sources in source_by_event.values() for source in sources})
    events_by_source_id: dict[str, set[str]] = {}
    for event_id, sources in source_by_event.items():
        for source in sources:
            events_by_source_id.setdefault(str(source["source_event_id"]), set()).add(event_id)

    playable_counts = {event_id: 0 for event_id in event_ids}
    lane_by_event: dict[str, Any] = {}
    if source_ids and "playables" in tables:
        source_marks = ",".join("?" for _ in source_ids)
        for row in conn.execute(f"SELECT event_id FROM playables WHERE event_id IN ({source_marks})", source_ids):
            for event_id in events_by_source_id.get(str(row[0]), set()):
                playable_counts[event_id] += 1
    if source_ids and "lane_events" in tables:
        source_marks = ",".join("?" for _ in source_ids)
        for row in conn.execute(
            f"SELECT lane_id,event_id,start_utc FROM lane_events WHERE event_id IN ({source_marks}) "
            "AND COALESCE(is_placeholder,0)=0 ORDER BY start_utc,lane_id",
            source_ids,
        ):
            for event_id in events_by_source_id.get(str(row[1]), set()):
                lane_by_event.setdefault(event_id, row[0])

    decisions_by_event: dict[str, dict[str, Any]] = {}
    for item in query_dicts(conn,
        f"SELECT canonical_event_id,decision,reason_json,generation_utc FROM scheduling_decisions "
        f"WHERE canonical_event_id IN ({marks}) ORDER BY generation_utc DESC",
        event_ids,
    ):
        decisions_by_event.setdefault(item["canonical_event_id"], item)

    from catalog_workbench import effective_visibility
    visibility_cache: dict[tuple[str, str], dict[str, str]] = {}
    def event_visibility(event: dict[str, Any]) -> dict[str, str]:
        entity_type = "league" if event.get("league_id") else "sport"
        entity_id = str(event.get("league_id") or event.get("sport_id") or "")
        if not entity_id:
            return {"visibility": "normal", "source": "default"}
        return visibility_cache.setdefault((entity_type, entity_id), effective_visibility(conn, entity_type, entity_id))

    result = []
    for event in events:
        rule = batched_rule(event)
        if rule["policy"] not in {"ALWAYS_SCHEDULE", "PRIORITIZE"}: continue
        visibility = event_visibility(event)
        # Quiet events may still be scheduled, but neither Quiet nor Hidden
        # identities produce status/attention work in the default dashboard.
        if visibility["visibility"] in {"quiet", "hidden", "archived"}: continue
        playable_count = playable_counts[event["id"]]
        lane_id = lane_by_event.get(event["id"])
        decision = decisions_by_event.get(event["id"])
        status = "scheduled" if lane_id is not None else ("playable_found" if playable_count else "awaiting_source")
        if decision and decision["decision"] == "provider_capacity_conflict":
            status = "provider_capacity_conflict"
        elif decision and decision["decision"] == "lane_capacity_conflict":
            status = "lane_capacity_conflict"
        participants = [{"display_name": item["display_name"], "role": item["role"]}
                        for item in participants_by_event[event["id"]]]
        result.append({"canonical_event_id": event["id"], "title": event.get("title"), "start_utc": event["start_utc"], "participants": participants, "rule": rule["policy"], "coverage_state": status, "playable_count": playable_count, "lane_id": lane_id, "decision": decision["decision"] if decision else None, "visibility": visibility["visibility"]})
    return result
