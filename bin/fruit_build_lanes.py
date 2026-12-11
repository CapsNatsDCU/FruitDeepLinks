#!/usr/bin/env python3
"""fruit_build_lanes.py - Build FruitDeepLinks virtual lanes from events"""
import os, argparse, json, sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Optional filter integration (service preferences + playables)
FILTERING_AVAILABLE = False
try:
    from filter_integration import (load_user_preferences, get_best_playable_for_event,
                                    get_filtered_playables, should_include_event)
    from team_preferences import match_favorite_teams

    FILTERING_AVAILABLE = True
except ImportError:
    FILTERING_AVAILABLE = False

try:
    from db.preferences import get_setting
except ImportError:
    def get_setting(conn, key, fallback=None):
        return fallback

from xtream_mode import is_xtream_only
from sports_scheduler import peak_concurrency
from manual_lane_overrides import forced_event_ids
from provider_titles import is_dazn_support_programme, numbered_listing


def _get_int_env(names, default):
    """Try a list of env var names and return the first int value found."""
    for name in names:
        value = os.getenv(name)
        if value is not None:
            try:
                return int(value)
            except ValueError:
                pass
    return int(default)


PADDING_MINUTES = _get_int_env(["FRUIT_PADDING_MINUTES", "PEACOCK_PADDING_MINUTES"], 45)
PLACEHOLDER_BLOCK_MINUTES = max(1, _get_int_env(
    ["FRUIT_PLACEHOLDER_BLOCK_MINUTES", "PEACOCK_PLACEHOLDER_BLOCK_MINUTES"], 60
))
PLACEHOLDER_EXTRA_DAYS = _get_int_env(
    ["FRUIT_PLACEHOLDER_EXTRA_DAYS", "PEACOCK_PLACEHOLDER_EXTRA_DAYS"], 5
)
LANE_START_CH_DEFAULT = _get_int_env(
    ["FRUIT_LANE_START_CH", "PEACOCK_LANE_START_CH"], 9000
)
LANE_COUNT_DEFAULT = _get_int_env(["FRUIT_LANES", "PEACOCK_LANES"], 10)
MAX_LANE_COUNT = 750


def lane_count_arg(value):
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("lane count must be an integer") from None
    if not 1 <= count <= MAX_LANE_COUNT:
        raise argparse.ArgumentTypeError(f"lane count must be between 1 and {MAX_LANE_COUNT}")
    return count


FAKE_CHANNELS = {"NBC Sports NOW", "NFL Channel", "Telemundo Deportes Ahora"}
PROGRESS_PREFIX = "__FDL_PROGRESS__"


def emit_progress(event: str, **fields: Any) -> None:
    """Send concise, credential-free refresh updates to the dashboard."""
    if os.getenv("FDL_REFRESH_PROGRESS") != "1":
        return
    print(f"{PROGRESS_PREFIX}{json.dumps({'event': event, **fields}, separators=(',', ':'))}", flush=True)


@dataclass
class Event:
    event_id: str
    pvid: Optional[str]
    slug: Optional[str]
    title: str
    channel_name: Optional[str]
    start: datetime
    end_padded: datetime
    canonical_event_id: Optional[str] = None
    sports_priority: int = 0
    sports_rule: str = "NORMAL"
    legacy_event_ids: Tuple[str, ...] = ()
    manual_force: bool = False
    confirmed_fixtures: Dict[str, str] = field(default_factory=dict)


def ms_to_dt(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)


def derive_times_from_attrs(
    attrs: Dict[str, Any]
) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    start_ms, end_ms, runtime_secs = (
        attrs.get("displayStartTime"),
        attrs.get("displayEndTime"),
        attrs.get("runtime"),
    )
    runtime_seconds: Optional[int] = None
    if isinstance(runtime_secs, (int, float)):
        runtime_seconds = int(runtime_secs)
    elif isinstance(runtime_secs, str):
        try:
            parts = runtime_secs.split(":")
            if len(parts) == 3:
                h, m, s = map(int, parts)
                runtime_seconds = h * 3600 + m * 60 + s
        except Exception:
            pass

    if start_ms and not end_ms and runtime_seconds:
        end_ms = start_ms + runtime_seconds * 1000

    formats = attrs.get("formats") or {}
    if isinstance(formats, dict):
        for fmt_data in formats.values():
            avail = (fmt_data or {}).get("availability") or {}
            if not start_ms:
                start_ms = avail.get("offerStartTs")
            if not end_ms and not runtime_seconds:
                end_ms = avail.get("offerEndTs")

    return start_ms, end_ms, runtime_seconds


def load_future_events(conn: sqlite3.Connection, days_ahead: int, *, canonical_ai_mode: str = "disabled",
                       ai_budget_remaining: int | None = None) -> List[Event]:
    """Load future events with optional sports/league filtering."""
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(days=days_ahead)

    # Metadata backfill is deliberately independent of lane storage.  It
    # makes existing Apple/Xtream events available to Sports Rules without
    # changing their provider IDs or creating another event scheduler.
    try:
        from sports_metadata import applicable_rule, sync_legacy_events
        emit_progress("event_resolution_start", ai_mode=canonical_ai_mode,
                      started_at=datetime.now(timezone.utc).isoformat())
        resolution = sync_legacy_events(
            conn, ai_mode=canonical_ai_mode,
            ai_budget_override=([ai_budget_remaining] if ai_budget_remaining is not None else None),
            progress_callback=lambda **payload: emit_progress("event_resolution_pass", **payload),
        )
        emit_progress("event_resolution_done", **{**resolution, "ai_mode": canonical_ai_mode,
                      "status": "complete", "finished_at": datetime.now(timezone.utc).isoformat()})
    except Exception as exc:
        # Canonical enrichment must never silently alter legacy availability.
        # Continue with the existing rows, but leave an actionable diagnostic.
        print(f"Warning: canonical sports sync failed; using legacy fallback ({type(exc).__name__}: {exc})")
        emit_progress("event_resolution_done", ai_mode=canonical_ai_mode, status="failed",
                      finished_at=datetime.now(timezone.utc).isoformat(),
                      detail="Canonical event resolution failed; using existing event data")
        applicable_rule = None
    
    # Load user preferences if filtering is available
    prefs = {}
    disabled_sports = []
    disabled_leagues = []

    if FILTERING_AVAILABLE:
        try:
            prefs = load_user_preferences(conn)
            disabled_sports = prefs.get("disabled_sports", [])
            disabled_leagues = prefs.get("disabled_leagues", [])
        except Exception:
            pass

    max_event_minutes = int(get_setting(conn, "max_event_minutes", 0) or 0)
    
    cur = conn.cursor()
    forced_ids = forced_event_ids(conn)
    
    # CRITICAL FIX: Include genres_json and classification_json for filtering
    xtream_only = is_xtream_only(conn)
    event_source_sql = ""
    if xtream_only:
        # An event is eligible only if a playable Xtream stream identity exists.
        # This prevents stale non-Xtream rows from entering a lane after mode
        # activation and guarantees a real lane slot can tune by stream_id.
        event_source_sql = """
          AND EXISTS (
              SELECT 1 FROM playables p
              WHERE p.event_id = events.id
                AND LOWER(COALESCE(p.provider, '')) = 'xtream'
                AND COALESCE(TRIM(p.stream_id), '') != ''
          )
        """
    cur.execute(
        f"""
        SELECT id, pvid, slug, title, channel_name, start_utc, end_utc, 
               raw_attributes_json, genres_json, classification_json
        FROM events 
        WHERE (pvid IS NOT NULL OR id IN (SELECT event_id FROM manual_lane_overrides))
          AND start_utc IS NOT NULL
          AND end_utc IS NOT NULL
          {event_source_sql}
        """
    )

    events: List[Event] = []
    filtered_count = 0
    
    for row in cur.fetchall():
        (event_id, pvid, slug, title, channel_name, start_utc, end_utc, 
         raw_json, genres_json, classification_json) = row
        manual_force = event_id in forced_ids
        
        if channel_name in FAKE_CHANNELS and not manual_force:
            continue

        # Preserve raw legacy filters only until a canonical identity can make
        # the durable visibility decision below.  Provider strings alone are
        # not sufficient to override an explicit canonical Normal setting.
        legacy_filtered = False
        if FILTERING_AVAILABLE and (disabled_sports or disabled_leagues):
            event_dict = {
                "genres_json": genres_json,
                "classification_json": classification_json
            }
            legacy_filtered = not should_include_event(event_dict, prefs)

        # Use the database columns directly (works for both Peacock and Apple TV)
        try:
            from sports_metadata import utc_instant
            start_dt = utc_instant(start_utc)
            end_dt = utc_instant(end_utc)
            if not start_dt or not end_dt:
                raise ValueError("event columns contain a naive or invalid timestamp")
        except Exception:
            # Fallback: try to parse from raw_attributes_json (Peacock-style)
            try:
                attrs = json.loads(raw_json) if raw_json else {}
            except Exception:
                continue

            start_ms, end_ms, runtime_secs = derive_times_from_attrs(attrs)
            if not start_ms:
                continue
            start_dt = ms_to_dt(start_ms)

            if end_ms:
                end_dt = ms_to_dt(end_ms)
            else:
                end_dt = start_dt + timedelta(
                    seconds=runtime_secs if runtime_secs else 7200
                )

        # Filter by time window - include events that are currently playing
        if end_dt < now or start_dt > cutoff:
            continue

        # Cap runaway event lengths (e.g. bad upstream end_utc showing an
        # MLB game as 8+ hours) to the user's configured maximum. Applied
        # after the liveness filter above so capping a still-live event's
        # end into the past truncates it rather than dropping it entirely.
        if max_event_minutes > 0:
            max_end_by_user = start_dt + timedelta(minutes=max_event_minutes)
            if end_dt > max_end_by_user:
                end_dt = max_end_by_user

        # Cap end_dt to cutoff + 1 day to prevent events with bad/far-future
        # end_utc from causing a massive placeholder loop across many lanes
        max_end_dt = cutoff + timedelta(days=1)
        if end_dt > max_end_dt:
            end_dt = max_end_dt

        canonical_event_id = None
        sports_priority = 0
        sports_rule = "NORMAL"
        confirmed_fixtures = {}
        if applicable_rule:
            mappings = conn.execute(
                "SELECT ser.canonical_event_id,ce.metadata_json,ce.sport_id,ce.league_id,"
                "(SELECT COUNT(*) FROM canonical_event_participants cep WHERE cep.event_id=ce.id) AS participant_count, "
                "CASE WHEN json_valid(ser.evidence_json) THEN json_extract(ser.evidence_json,'$.premier_league_fixture') END "
                "FROM source_event_records ser "
                "JOIN canonical_events ce ON ce.id=ser.canonical_event_id "
                "WHERE ser.source_event_id=? ORDER BY ser.confidence DESC,ser.last_seen_utc DESC",
                (event_id,),
            ).fetchall()
            if mappings:
                mapping = None
                canonical_metadata = {}
                for candidate in mappings:
                    try:
                        candidate_metadata = json.loads(candidate[1] or "{}")
                    except (TypeError, ValueError):
                        candidate_metadata = {}
                    # Compatibility boundary: legacy sources with no detected
                    # sport, league, or participant identity retain their
                    # historic lane behavior.  Once metadata identifies a
                    # sports interpretation, only a validated event passes.
                    no_interpretation = (not candidate[2] and not candidate[3] and not candidate[4]
                                         and not is_dazn_support_programme(title or ""))
                    if candidate_metadata.get("scheduling_eligible", False) or no_interpretation:
                        mapping, canonical_metadata = candidate, candidate_metadata
                        break
                if mapping is None and not manual_force:
                    filtered_count += 1
                    continue
                if mapping is not None:
                    canonical_event_id = mapping[0]
                    if mapping[5] and canonical_metadata.get("scheduling_eligible"):
                        confirmed_fixtures[event_id] = mapping[5]
                # Raw providers and local AI may associate a sport/team with a
                # source, but lanes only receive a deterministic accepted
                # canonical event.  This is intentionally before rules: an
                # ALWAYS_SCHEDULE rule cannot authorize unsafe interpretation.
                rule = applicable_rule(conn, canonical_event_id) if canonical_event_id else {}
                sports_priority = int(rule.get("priority", 0))
                sports_rule = rule.get("policy", "NORMAL")
                if sports_rule == "IGNORE" and not manual_force:
                    filtered_count += 1
                    continue
                try:
                    from catalog_workbench import effective_visibility, entity_state
                    visibility_type = "league" if mapping and mapping[3] else "sport"
                    visibility_id = str((mapping[3] or mapping[2]) if mapping else "")
                    visibility = effective_visibility(conn, visibility_type, visibility_id) if visibility_id else {"visibility": "normal", "source": "default"}
                    if visibility["visibility"] in {"hidden", "archived"} and not manual_force:
                        filtered_count += 1
                        continue
                    # An explicit canonical preference wins over old raw-name
                    # filters. Until migration, unmatched/default identities
                    # retain the legacy exclusion for compatibility.
                    if legacy_filtered and visibility["source"] == "default" and not manual_force:
                        filtered_count += 1
                        continue
                except Exception:
                    # A pre-migration/read-only database retains its historic
                    # raw filter behavior rather than risking unexpected lanes.
                    if legacy_filtered and not manual_force:
                        filtered_count += 1
                        continue
        elif legacy_filtered and not manual_force:
            filtered_count += 1
            continue

        end_padded = end_dt + timedelta(minutes=PADDING_MINUTES)
        if manual_force:
            sports_priority = max(sports_priority, 1000000000)
            sports_rule = "MANUAL_FORCE"
        events.append(
            Event(event_id, pvid, slug, title, channel_name, start_dt, end_padded,
                  canonical_event_id, sports_priority, sports_rule, manual_force=manual_force,
                  confirmed_fixtures=confirmed_fixtures)
        )

    # A canonical event is one scheduling candidate even when Apple, Xtream,
    # or another source supplied several legacy event rows.  Keep legacy rows
    # untouched: they remain the source of playable alternatives and exports.
    grouped: Dict[str, List[Event]] = {}
    ungrouped: List[Event] = []
    for event in events:
        (grouped.setdefault(event.canonical_event_id, []).append(event)
         if event.canonical_event_id else ungrouped.append(event))
    canonical_events: List[Event] = []
    language = prefs.get("language_preference", "en")
    for canonical_id, rows in grouped.items():
        rows.sort(key=lambda item: (not item.manual_force, item.start, item.event_id))
        if len(rows) > 1 and language in {"en", "es"}:
            spanish_feeds = {item.event_id for item in rows
                             if (listing := numbered_listing(item.title or "")) and listing.spanish_audio}
            if spanish_feeds:
                # Keep chronological order within the preferred audio group.
                rows.sort(key=lambda item: (not item.manual_force,
                                            (item.event_id in spanish_feeds) != (language == "es")))
        representative = rows[0]
        canonical_events.append(Event(
            representative.event_id, representative.pvid, representative.slug,
            representative.title, representative.channel_name,
            min(item.start for item in rows), max(item.end_padded for item in rows),
            canonical_id, representative.sports_priority, representative.sports_rule,
            tuple(item.event_id for item in rows), any(item.manual_force for item in rows),
            {source: fixture for item in rows for source, fixture in item.confirmed_fixtures.items()},
        ))
    for event in ungrouped:
        canonical_events.append(Event(
            event.event_id, event.pvid, event.slug, event.title, event.channel_name,
            event.start, event.end_padded, None, event.sports_priority, event.sports_rule,
            (event.event_id,), event.manual_force,
        ))
    # Chronology is inviolable.  Priority is used only between overlapping
    # candidates by the allocator below, never to move next week's game ahead
    # of a non-overlapping game today.
    events = sorted(canonical_events, key=lambda e: (e.start, e.event_id))
    
    if filtered_count > 0:
        print(f"Sports/League filters: removed {filtered_count} events")
    
    return events


def ensure_lane_schema(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS lanes (
        lane_id INTEGER PRIMARY KEY,
        name TEXT,
        logical_number INTEGER)"""
    )
    # lane_events now includes provider/deeplink metadata columns
    cur.execute(
        """CREATE TABLE IF NOT EXISTS lane_events (
        lane_id INTEGER,
        event_id TEXT,
        is_placeholder INTEGER,
        start_utc TEXT,
        end_utc TEXT,
        title TEXT,
        chosen_playable_id TEXT,
        chosen_provider TEXT,
        chosen_logical_service TEXT,
        chosen_deeplink TEXT,
        PRIMARY KEY (lane_id, event_id, start_utc))"""
    )
    if "premier_league_fixture_json" not in {row[1] for row in cur.execute("PRAGMA table_info(lane_events)")}:
        cur.execute("ALTER TABLE lane_events ADD COLUMN premier_league_fixture_json TEXT")
    conn.commit()


def reset_lanes(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute("DELETE FROM lane_events")
    cur.execute("DELETE FROM lanes")
    conn.commit()


def published_lane_assignments(conn: sqlite3.Connection, lane_count: int) -> Dict[str, int]:
    """Remember unexpired real programmes before a refresh rebuilds the lanes."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_events'").fetchone():
        return {}
    rows = conn.execute(
        """SELECT event_id, lane_id FROM lane_events
           WHERE COALESCE(is_placeholder, 0) = 0
             AND lane_id BETWEEN 1 AND ?
             AND datetime(end_utc) > datetime('now')
           ORDER BY datetime(start_utc), event_id""",
        (lane_count,),
    )
    return {str(event_id): int(lane_id) for event_id, lane_id in rows}


def create_lanes(conn: sqlite3.Connection, lane_count: int):
    cur = conn.cursor()
    # DB setting wins, then env var, then default (get_setting handles the fallback chain).
    # `is None` (not truthy-`or`) so an explicit setting of 0 isn't discarded.
    lane_start_ch = get_setting(conn, "lane_start_ch")
    if lane_start_ch is None:
        lane_start_ch = LANE_START_CH_DEFAULT
    for lane_id in range(1, lane_count + 1):
        logical_number = lane_start_ch + (lane_id - 1)
        cur.execute(
            "INSERT INTO lanes VALUES (?, ?, ?)",
            (lane_id, f"Fruit Lane {lane_id}", logical_number),
        )
    conn.commit()


def build_lanes_with_placeholders(
    conn: sqlite3.Connection, events: List[Event], lane_count: int,
    previous_assignments: Optional[Dict[str, int]] = None,
):
    cur = conn.cursor()
    # Public callers (including the dry-run) share the exact production
    # allocator.  Normalize input order here as a final guard, not only in
    # load_future_events, so deterministic tie-breaking cannot depend on a
    # caller's database/query order.
    events = sorted(events, key=lambda event: (event.start, event.event_id))
    if not events:
        print("No future events")
        return

    # Load enabled services (if filter integration is available)
    enabled_services: List[str] = []
    language_preference: str = 'en'
    priority_map: Dict[str, int] = {}
    amazon_penalty: bool = True
    prefer_favorite_team_broadcaster: bool = False
    favorite_teams: List[Dict[str, Any]] = []
    if FILTERING_AVAILABLE:
        try:
            prefs = load_user_preferences(conn)
            raw_enabled = prefs.get("enabled_services", [])
            if isinstance(raw_enabled, list):
                enabled_services = raw_enabled
            language_preference = prefs.get("language_preference", "en")
            # service_priorities/amazon_penalty were previously not threaded through
            # here, so the Filters page's drag-to-reorder priority list had no
            # effect on multisource lanes -- only on the direct export, which
            # already passes these (see fruit_export_hybrid.py).
            priority_map = prefs.get("service_priorities", {})
            amazon_penalty = prefs.get("amazon_penalty", True)
            prefer_favorite_team_broadcaster = prefs.get(
                "prefer_favorite_team_broadcaster", False
            )
            favorite_teams = prefs.get("favorite_teams", [])
        except Exception:
            enabled_services = []
            language_preference = 'en'
            priority_map = {}
            amazon_penalty = True
            prefer_favorite_team_broadcaster = False
            favorite_teams = []

    xtream_only = is_xtream_only(conn)
    # Precompute best playables per event. Xtream-only bypasses preferences and
    # deterministically selects an Xtream playable with a stream_id.
    # Candidate key -> ranked, eligible playables.  Ranking is still supplied
    # by filter_integration; capacity merely chooses the first currently viable
    # member of that existing fallback order.
    playable_cache: Dict[str, List[Dict[str, Any]]] = {}
    if xtream_only:
        for ev in events:
            playable_cursor = conn.execute(
                """
                SELECT playable_id, provider, logical_service, deeplink_play,
                       deeplink_open, playable_url
                FROM playables
                WHERE event_id = ?
                  AND LOWER(COALESCE(provider, '')) = 'xtream'
                  AND COALESCE(TRIM(stream_id), '') != ''
                ORDER BY COALESCE(priority, 0) ASC, playable_id ASC
                LIMIT 1
                """,
                (ev.event_id,),
            )
            row = playable_cursor.fetchone()
            # This command deliberately retains SQLite's default tuple rows
            # for its positional event query above.  Normalize this mapping
            # consumer from the cursor description so Xtream-only scheduling
            # has the same row contract as the canonical rules pipeline.
            if row:
                from sports_metadata import row_to_dict
                playable_cache[ev.event_id] = [row_to_dict(playable_cursor, row)]
            else:
                playable_cache[ev.event_id] = []
        events = [ev for ev in events if playable_cache.get(ev.event_id)]
    elif FILTERING_AVAILABLE:
        for ev in events:
            ranked: List[Dict[str, Any]] = []
            seen_playables = set()
            for legacy_id in ev.legacy_event_ids or (ev.event_id,):
                try:
                    choices = get_filtered_playables(
                        conn, legacy_id, [] if ev.manual_force else enabled_services,
                        priority_map=priority_map, amazon_penalty=amazon_penalty,
                        language_preference="both" if ev.manual_force else language_preference,
                        prefer_favorite_team_broadcaster=prefer_favorite_team_broadcaster,
                        favorite_teams=favorite_teams,
                    )
                except Exception as exc:
                    print(f"Warning: playable ranking failed for {legacy_id}: {type(exc).__name__}")
                    choices = []
                for choice in choices:
                    marker = (choice.get("event_id"), choice.get("playable_id"))
                    if marker not in seen_playables:
                        seen_playables.add(marker)
                        ranked.append(choice)
            playable_cache[ev.event_id] = ranked

        # Apply provider filtering: if user has explicitly enabled services and
        # this event has no playable in that set, drop it from lane planning.
        filtered_events: List[Event] = []
        filtered_out = 0
        for ev in events:
            best = playable_cache.get(ev.event_id, [])
            if (enabled_services or ev.confirmed_fixtures) and not best and not ev.manual_force:
                filtered_out += 1
                continue
            filtered_events.append(ev)
        events = filtered_events

        if filtered_out:
            print(
                f"Provider filters: skipped {filtered_out} events with no allowed playables"
            )

    if not events:
        print("No future events after applying provider filters")
        return

    # Do not globally sort by a sports/favorite rule here.  A greedy interval
    # allocator must encounter time in chronological order; conflict priority
    # is applied only when candidates actually overlap below.

    now = datetime.now(timezone.utc)
    earliest_start = min(e.start for e in events)
    latest_end = max(e.end_padded for e in events)

    print(f"[DEBUG] {len(events)} events to place across {lane_count} lanes")
    print(f"[DEBUG] earliest_start={earliest_start.isoformat()}")
    print(f"[DEBUG] latest_end={latest_end.isoformat()}")
    top_end = sorted(events, key=lambda e: e.end_padded, reverse=True)[:5]
    for te in top_end:
        print(f"[DEBUG]   far-end event: {te.event_id} end_padded={te.end_padded.isoformat()} title={te.title!r}")

    now_floored = now.replace(minute=0, second=0, microsecond=0)
    placeholder_start_global = now_floored - timedelta(hours=1)
    earliest_floored = earliest_start.replace(minute=0, second=0, microsecond=0)
    if earliest_floored < placeholder_start_global:
        placeholder_start_global = earliest_floored - timedelta(hours=1)

    placeholder_end_global = (latest_end + timedelta(days=PLACEHOLDER_EXTRA_DAYS)).replace(
        minute=0, second=0, microsecond=0
    )
    print(f"[DEBUG] placeholder_start={placeholder_start_global.isoformat()}")
    print(f"[DEBUG] placeholder_end={placeholder_end_global.isoformat()}")
    span_hours = (placeholder_end_global - placeholder_start_global).total_seconds() / 3600
    blocks_per_hour = 60 / PLACEHOLDER_BLOCK_MINUTES
    estimated_placeholders = int(span_hours * blocks_per_hour) * lane_count
    print(f"[DEBUG] span={span_hours:.1f}h block={PLACEHOLDER_BLOCK_MINUTES}min, estimated max placeholders={estimated_placeholders:,}")


    lane_events: List[List[Event]] = [[] for _ in range(lane_count)]
    dropped: List[Event] = []
    table_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    provider_capacities = {}
    if "provider_capacities" in table_names:
        from sports_metadata import normalize_provider
        provider_capacities = {normalize_provider(row[0]): int(row[1]) for row in conn.execute(
            "SELECT provider,max_concurrent FROM provider_capacities"
        ) if normalize_provider(row[0]) != "xtream"}
    decision_rows: List[Tuple[str, str, int, str, Optional[int]]] = []
    # Xtream lanes are guide choices, not open connections. The shared account
    # pool enforces the real connection limit when a viewer/recorder tunes in.
    # Reserving capacity here hides otherwise valid games from the guide.
    scheduled: List[Tuple[Event, int, Dict[str, Any]]] = []
    selected_playables: Dict[str, Dict[str, Any]] = {}
    pinned_lanes: Dict[str, int] = {}

    def _provider(playable: Dict[str, Any]) -> str:
        try:
            from sports_metadata import normalize_provider
            return normalize_provider(playable.get("provider"))
        except ImportError:
            return str(playable.get("provider") or "").strip().casefold()

    def _priority(event: Event) -> Tuple[int, int, str]:
        favorite = 0
        if favorite_teams:
            favorite = int(bool(match_favorite_teams(
                {"title": event.title, "channel_name": event.channel_name}, favorite_teams
            )))
        # Event/team/league/sport policies already map to sports_priority.
        # Retain legacy favorite affinity only as a secondary conflict tie-break.
        return (event.sports_priority, favorite, event.event_id)

    def _has_provider_capacity(event: Event, playable: Dict[str, Any], ignored: Optional[Event] = None) -> bool:
        provider = _provider(playable)
        limit = provider_capacities.get(provider)
        if not provider or limit is None:
            return True
        if limit < 1:
            return False
        # Count simultaneous programmes during this candidate, not every
        # programme that intersects it at some point. Two published games
        # that run back to back consume only one provider slot at a time.
        peak = peak_concurrency((max(entry.start, event.start), min(entry.end_padded, event.end_padded))
                                for entry, _, selected in scheduled
                                if entry is not ignored and _provider(selected) == provider)
        return peak < limit

    def _select_playable(event: Event, ignored: Optional[Event] = None) -> Optional[Dict[str, Any]]:
        for playable in playable_cache.get(event.event_id, []):
            if _has_provider_capacity(event, playable, ignored):
                return playable
        return None

    def _lane_is_free(lane: int, event: Event, ignored: Optional[Event] = None) -> bool:
        return all(other is ignored or other.end_padded <= event.start or other.start >= event.end_padded
                   for other in lane_events[lane])

    # Reserve published slots first. A newly discovered earlier programme must
    # not take a channel already advertised for a later game. Keep only current
    # candidates and valid lanes; provider filtering and playable ranking still
    # decide whether the game can be scheduled and which feed it uses.
    previous_assignments = previous_assignments or {}
    failed_manual_forces = set()
    for ev in sorted((item for item in events if item.manual_force),
                     key=lambda item: (item.start, item.event_id)):
        preferred = next((previous_assignments[source_id]
                          for source_id in (ev.event_id, *ev.legacy_event_ids)
                          if source_id in previous_assignments), None)
        choices = ([preferred - 1] if preferred and 1 <= preferred <= lane_count else []) + list(range(lane_count))
        lane = next((index for index in choices if _lane_is_free(index, ev)), None)
        best = _select_playable(ev)
        if lane is None or not best:
            failed_manual_forces.add(ev.event_id)
            continue
        lane_events[lane].append(ev)
        scheduled.append((ev, lane, best))
        selected_playables[ev.event_id] = best
        pinned_lanes[ev.event_id] = lane + 1

    for ev in events:
        if ev.manual_force:
            continue
        previous_lane = next((previous_assignments[source_id]
                              for source_id in (ev.event_id, *ev.legacy_event_ids)
                              if source_id in previous_assignments), None)
        if previous_lane is None or not 1 <= previous_lane <= lane_count:
            continue
        lane = previous_lane - 1
        if not _lane_is_free(lane, ev):
            continue
        best = _select_playable(ev)
        if not best and playable_cache.get(ev.event_id):
            continue
        lane_events[lane].append(ev)
        scheduled.append((ev, lane, best or {}))
        selected_playables[ev.event_id] = best or {}
        pinned_lanes[ev.event_id] = previous_lane

    for ev in events:
        if ev.event_id in failed_manual_forces:
            dropped.append(ev)
            continue
        if ev.event_id in pinned_lanes:
            if ev.canonical_event_id:
                best = selected_playables[ev.event_id]
                decision_rows.append((ev.canonical_event_id, "scheduled", ev.sports_priority,
                                      json.dumps({"rule": ev.sports_rule, "provider": _provider(best),
                                                  "published_lane_preserved": True}),
                                      pinned_lanes[ev.event_id]))
            continue
        best = _select_playable(ev)
        if not best and playable_cache.get(ev.event_id):
            dropped.append(ev)
            if ev.canonical_event_id:
                attempted = sorted({_provider(choice) for choice in playable_cache[ev.event_id] if _provider(choice)})
                decision_rows.append((ev.canonical_event_id, "provider_capacity_conflict", ev.sports_priority,
                                      json.dumps({"providers": attempted,
                                                  "limits": {name: provider_capacities.get(name) for name in attempted}}), None))
            continue

        free_lane = next((index for index in range(lane_count) if _lane_is_free(index, ev)), None)
        if free_lane is None:
            active = [(entry, lane, selected) for entry, lane, selected in scheduled
                      if entry.event_id not in pinned_lanes
                      and entry.start < ev.end_padded and entry.end_padded > ev.start
                      and _lane_is_free(lane, ev, ignored=entry)]
            # All entries were added chronologically, so active entries are the
            # only real competitors.  Replace exactly one lower-priority event;
            # later non-overlapping events are never considered or displaced.
            victim = min(active, key=lambda item: (_priority(item[0])[0], _priority(item[0])[1], item[0].event_id), default=None)
            if victim and _priority(ev)[:2] > _priority(victim[0])[:2]:
                replacement = _select_playable(ev, ignored=victim[0])
                # Legacy scheduling intentionally permits a candidate with no
                # playable rows when service filtering is not enabled.  That
                # same candidate must still be able to win a lane conflict;
                # only a non-empty ranked list with every provider at capacity
                # is a failed replacement.
                if replacement or not playable_cache.get(ev.event_id):
                    old_event, free_lane, old_playable = victim
                    lane_events[free_lane].remove(old_event)
                    scheduled.remove(victim)
                    selected_playables.pop(old_event.event_id, None)
                    dropped.append(old_event)
                    if old_event.canonical_event_id:
                        decision_rows.append((old_event.canonical_event_id, "lane_capacity_conflict", old_event.sports_priority,
                                              json.dumps({"displaced_by": ev.canonical_event_id or ev.event_id}), None))
                    best = replacement
                else:
                    free_lane = None
            else:
                free_lane = None
        if free_lane is None:
            dropped.append(ev)
            if ev.canonical_event_id:
                decision_rows.append((ev.canonical_event_id, "lane_capacity_conflict", ev.sports_priority,
                                      json.dumps({"rule": ev.sports_rule}), None))
            continue

        lane_events[free_lane].append(ev)
        lane_events[free_lane].sort(key=lambda item: (item.start, item.event_id))
        scheduled.append((ev, free_lane, best or {}))
        selected_playables[ev.event_id] = best or {}
        if ev.canonical_event_id:
            decision_rows.append((ev.canonical_event_id, "scheduled", ev.sports_priority,
                                  json.dumps({"rule": ev.sports_rule, "provider": _provider(best or {})}), free_lane + 1))

    if decision_rows and "scheduling_decisions" in table_names:
        generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        for canonical_id, decision, priority, reason, lane_id in decision_rows:
            conn.execute("INSERT OR REPLACE INTO scheduling_decisions(canonical_event_id,generation_utc,decision,priority,reason_json,lane_id) VALUES(?,?,?,?,?,?)",
                         (canonical_id, generated, decision, priority, reason, lane_id))

    def add_placeholder(lane_id: int, start: datetime, end: datetime):
        cur.execute(
            """
            INSERT OR REPLACE INTO lane_events (
                lane_id,
                event_id,
                is_placeholder,
                start_utc,
                end_utc,
                title
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                lane_id,
                f"placeholder-{lane_id}-{start.isoformat()}",
                1,
                start.isoformat(timespec="seconds"),
                end.isoformat(timespec="seconds"),
                "Nothing Scheduled",
            ),
        )

    placeholder_count = 0
    empty_lanes = sum(1 for le in lane_events if not le)
    print(f"[DEBUG] Lane distribution: {lane_count - empty_lanes} lanes have events, {empty_lanes} empty (full fill needed)")
    print(f"[DEBUG] Starting lane fill loop ({lane_count} lanes)")
    for lane_id in range(1, lane_count + 1):
        if lane_id % 50 == 1:
            print(f"[DEBUG] Filling lane {lane_id}/{lane_count}, placeholders so far={placeholder_count:,}")
        blocks = lane_events[lane_id - 1]
        current = placeholder_start_global
        for ev in blocks:
            if current < ev.start:
                gap_start = current
                while gap_start < ev.start:
                    gap_end = min(
                        gap_start + timedelta(minutes=PLACEHOLDER_BLOCK_MINUTES),
                        ev.start,
                    )
                    if gap_end > gap_start:
                        add_placeholder(lane_id, gap_start, gap_end)
                        placeholder_count += 1
                    gap_start = gap_end

            # Compute chosen_* for this event (if filter integration is available)
            chosen_playable_id: Optional[str] = None
            chosen_provider: Optional[str] = None
            chosen_logical_service: Optional[str] = None
            chosen_deeplink: Optional[str] = None

            best = selected_playables.get(ev.event_id)

            if best:
                chosen_playable_id = best.get("playable_id")
                chosen_provider = best.get("provider")
                chosen_logical_service = best.get("logical_service")
                chosen_deeplink = (
                    best.get("deeplink_play")
                    or best.get("deeplink_open")
                    or best.get("playable_url")
                )

            cur.execute(
                """
                INSERT OR REPLACE INTO lane_events (
                    lane_id,
                    event_id,
                    is_placeholder,
                    start_utc,
                    end_utc,
                    title,
                    chosen_playable_id,
                    chosen_provider,
                    chosen_logical_service,
                    chosen_deeplink,
                    premier_league_fixture_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lane_id,
                    ev.event_id,
                    0,
                    ev.start.isoformat(timespec="seconds"),
                    ev.end_padded.isoformat(timespec="seconds"),
                    ev.title,
                    chosen_playable_id,
                    chosen_provider,
                    chosen_logical_service,
                    chosen_deeplink,
                    ev.confirmed_fixtures.get((best or {}).get("event_id") or ev.event_id),
                ),
            )
            current = ev.end_padded

        while current < placeholder_end_global:
            gap_end = min(
                current + timedelta(minutes=PLACEHOLDER_BLOCK_MINUTES),
                placeholder_end_global,
            )
            if gap_end > current:
                add_placeholder(lane_id, current, gap_end)
                placeholder_count += 1
            current = gap_end

    print(f"[DEBUG] Inserts done ({placeholder_count:,} placeholders), committing...")
    conn.commit()
    print(f"Created {placeholder_count} placeholders")
    print(f"Dropped {len(dropped)} events")


def main():
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent if script_dir.name == "bin" else script_dir
    default_db = str(repo_root / "data" / "fruit_events.db")

    env_db = os.getenv("FRUIT_DB_PATH") or os.getenv("PEACOCK_DB_PATH")
    env_lanes = os.getenv("FRUIT_LANES") or os.getenv("PEACOCK_LANES")
    env_days = os.getenv("FRUIT_DAYS_AHEAD") or os.getenv("PEACOCK_DAYS_AHEAD")

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=env_db or default_db)
    ap.add_argument(
        "--lanes", type=lane_count_arg, default=lane_count_arg(env_lanes) if env_lanes else lane_count_arg(LANE_COUNT_DEFAULT)
    )
    ap.add_argument(
        "--days-ahead", type=int, default=int(env_days) if env_days else 7
    )
    ap.add_argument("--canonical-ai-mode", choices=("disabled", "bounded", "unlimited"), default="disabled",
                    help="Canonical sync AI mode; refresh selects this explicitly.")
    ap.add_argument("--ai-budget-state", type=Path,
                    help="Remaining bounded local-AI budget after streaming Xtream resolution.")
    args = ap.parse_args()
    conn = sqlite3.connect(args.db)
    ensure_lane_schema(conn)
    previous_assignments = published_lane_assignments(conn, args.lanes)
    reset_lanes(conn)
    create_lanes(conn, args.lanes)

    ai_budget_remaining = None
    if args.canonical_ai_mode == "bounded" and args.ai_budget_state and args.ai_budget_state.exists():
        try:
            state = json.loads(args.ai_budget_state.read_text(encoding="utf-8"))
            remaining = state.get("remaining")
            if isinstance(remaining, int) and remaining >= 0:
                ai_budget_remaining = remaining
        except (OSError, ValueError, AttributeError):
            pass
    events = load_future_events(conn, args.days_ahead, canonical_ai_mode=args.canonical_ai_mode,
                                ai_budget_remaining=ai_budget_remaining)
    print(f"Loaded {len(events)} future events (after sports/league filtering)")
    build_lanes_with_placeholders(conn, events, args.lanes, previous_assignments)

    conn.close()
    print("Lane planning complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
