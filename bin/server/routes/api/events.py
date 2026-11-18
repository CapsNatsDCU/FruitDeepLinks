#!/usr/bin/env python3
"""
routes/api/events.py - Event search and detail endpoints

Routes:
  GET /api/events
  GET /api/events/stats
  GET /api/events/<event_id>
"""

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request

from db.connection import db_exists, get_conn
from server.logging_setup import log
from server.utils import db_has_column, parse_int_arg, pretty_json, row_to_dict
from manual_lane_overrides import ensure_schema as ensure_manual_lane_schema

bp = Blueprint("events_api", __name__)

try:
    from filter_integration import (
        get_best_deeplink_for_event,
        get_filtered_playables,
        load_user_preferences,
    )
    from server.services.filters import expand_amazon
    _FILTER_AVAILABLE = True
except ImportError:
    _FILTER_AVAILABLE = False

try:
    from core.service_catalog import get_display_name
except ImportError:
    def get_display_name(code):
        return code

try:
    from event_naming import ensure_normalized_name_column, programming_name
except ImportError:  # pragma: no cover - minimal installs
    def ensure_normalized_name_column(conn):
        return False

    def programming_name(event):
        return event.get("normalized_name") or event.get("title") or "Sports Event"


@bp.route("/api/events")
def api_events():
    if not db_exists():
        return jsonify({"ok": False, "error": "Database not found"}), 404

    q = _str_arg("q")
    provider = _str_arg("provider")
    sort = _str_arg("sort") or "start_desc"
    page = parse_int_arg("page", 1, 1, 99999)
    page_size = parse_int_arg("page_size", 50, 1, 500)
    days_back = parse_int_arg("days_back", 2, 0, 90)
    days_forward = parse_int_arg("days_forward", 7, 0, 90)

    live = parse_int_arg("live", 0, 0, 1)
    has_playables = parse_int_arg("has_playables", 0, 0, 1)
    multi = parse_int_arg("multi", 0, 0, 1)
    missing_http = parse_int_arg("missing_http", 0, 0, 1)

    try:
        with get_conn() as conn:
            conn.row_factory = sqlite3.Row
            has_logical = db_has_column(conn, "playables", "logical_service")
            has_normalized_name = db_has_column(conn, "events", "normalized_name")
            svc = "COALESCE(p.logical_service, p.provider)" if has_logical else "p.provider"
            playable_mode_clause = " AND LOWER(COALESCE(p.provider, '')) = 'xtream'" if _is_xtream_only(conn) else ""

            where, params = _build_where(
                q, provider, svc, days_back, days_forward,
                live, has_playables, multi, missing_http,
                conn
            )
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            order_sql = _build_order(sort)

            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) FROM events e {where_sql}", params)
            total = int(cur.fetchone()[0] or 0)

            offset = (page - 1) * page_size
            cur.execute(
                f"""
                SELECT e.id, e.title, {"e.normalized_name," if has_normalized_name else ""}
                       e.start_utc, e.end_utc, e.channel_name,
                       e.classification_json, e.raw_attributes_json,
                       e.last_seen_utc,
                       (SELECT COUNT(*) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) AS playables_count,
                       (SELECT GROUP_CONCAT(DISTINCT {svc}) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) AS providers_csv,
                       CASE WHEN datetime(e.start_utc) <= datetime('now')
                                 AND datetime(e.end_utc) > datetime('now') THEN 1 ELSE 0 END AS is_live_now
                FROM events e
                {where_sql}
                {order_sql}
                LIMIT ? OFFSET ?
                """,
                params + [page_size, offset],
            )
            items = []
            for row in cur.fetchall():
                d = row_to_dict(row)
                d["programming_name"] = programming_name(d)
                csv_ = d.pop("providers_csv", "") or ""
                d["providers"] = [p for p in csv_.split(",") if p]
                items.append(d)

    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({"ok": True, "page": page, "page_size": page_size, "total": total, "items": items})


@bp.route("/api/events/stats")
def api_events_stats():
    if not db_exists():
        return jsonify({"ok": False, "error": "Database not found"}), 404

    days_back = parse_int_arg("days_back", 2, 0, 90)
    days_forward = parse_int_arg("days_forward", 7, 0, 90)

    try:
        with get_conn() as conn:
            conn.row_factory = sqlite3.Row
            has_logical = db_has_column(conn, "playables", "logical_service")
            svc = "COALESCE(p.logical_service, p.provider)" if has_logical else "p.provider"
            playable_mode_clause = " AND LOWER(COALESCE(p.provider, '')) = 'xtream'" if _is_xtream_only(conn) else ""
            ww = "WHERE datetime(e.end_utc) >= datetime('now', ?) AND datetime(e.start_utc) <= datetime('now', ?)"
            if _is_xtream_only(conn):
                ww += " AND EXISTS (SELECT 1 FROM playables xp WHERE xp.event_id = e.id AND LOWER(COALESCE(xp.provider, '')) = 'xtream')"
            wp = [f"-{days_back} days", f"+{days_forward} days"]

            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) FROM events e {ww}", wp)
            window_total = int(cur.fetchone()[0] or 0)

            cur.execute(
                f"""SELECT COUNT(*) FROM events e {ww}
                AND datetime(e.start_utc) <= datetime('now')
                AND datetime(e.end_utc) > datetime('now')
                AND (SELECT COUNT(*) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) > 0""",
                wp,
            )
            live_now = int(cur.fetchone()[0] or 0)

            cur.execute(
                f"""SELECT COUNT(*) FROM events e {ww}
                AND (SELECT COUNT(DISTINCT {svc}) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) >= 2""",
                wp,
            )
            multi_service = int(cur.fetchone()[0] or 0)

            missing_http = 0
            if db_has_column(conn, "playables", "http_deeplink_url"):
                cur.execute(
                    f"""SELECT COUNT(*) FROM events e {ww}
                    AND EXISTS (SELECT 1 FROM playables p WHERE p.event_id = e.id{playable_mode_clause}
                               AND (p.http_deeplink_url IS NULL OR p.http_deeplink_url = '')
                               AND (p.deeplink_play IS NOT NULL OR p.deeplink_open IS NOT NULL))""",
                    wp,
                )
                missing_http = int(cur.fetchone()[0] or 0)

    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({
        "ok": True,
        "window_total": window_total,
        "live_now": live_now,
        "multi_service": multi_service,
        "missing_http": missing_http,
    })


@bp.route("/api/events/<path:event_id>", methods=["GET", "PATCH"])
def api_event_detail(event_id):
    if not db_exists():
        return jsonify({"ok": False, "error": "Database not found"}), 404

    try:
        with get_conn() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            if request.method == "PATCH":
                existing = cur.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone()
                if not existing:
                    return jsonify({"ok": False, "error": "Event not found"}), 404
                payload = request.get_json(silent=True) or {}
                if "normalized_name" not in payload:
                    return jsonify({"ok": False, "error": "normalized_name is required"}), 400
                value = payload.get("normalized_name")
                if value is not None and not isinstance(value, str):
                    return jsonify({"ok": False, "error": "normalized_name must be a string or null"}), 400
                value = (value or "").strip()
                if len(value) > 256:
                    return jsonify({"ok": False, "error": "normalized_name must be 256 characters or fewer"}), 400
                ensure_normalized_name_column(conn)
                cur.execute("UPDATE events SET normalized_name = ? WHERE id = ?", (value or None, event_id))
                conn.commit()

            cur.execute("SELECT * FROM events WHERE id = ?", (event_id,))
            event_row = cur.fetchone()
            if not event_row:
                return jsonify({"ok": False, "error": "Event not found"}), 404
            event = row_to_dict(event_row)
            event["programming_name"] = programming_name(event)
            override_table = cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_lane_overrides'").fetchone()
            manual_force = bool(override_table and cur.execute(
                "SELECT 1 FROM manual_lane_overrides WHERE event_id=?", (event_id,)
            ).fetchone())
            lane_table = cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_events'").fetchone()
            lane_row = cur.execute(
                "SELECT lane_id FROM lane_events WHERE event_id=? AND COALESCE(is_placeholder,0)=0 AND datetime(end_utc)>datetime('now') ORDER BY start_utc LIMIT 1",
                (event_id,),
            ).fetchone() if lane_table else None
            xtream_only = _is_xtream_only(conn)
            if xtream_only:
                eligible = cur.execute(
                    "SELECT 1 FROM playables WHERE event_id = ?"
                    " AND LOWER(COALESCE(provider, '')) = 'xtream' LIMIT 1",
                    (event_id,),
                ).fetchone()
                if not eligible:
                    return jsonify({"ok": False, "error": "Event not found"}), 404

            # Playables ordered by priority
            cur.execute("PRAGMA table_info(playables)")
            playable_cols = [r[1] for r in cur.fetchall()]
            order_bits = []
            if "priority" in playable_cols:
                order_bits.append("COALESCE(priority, -999999) DESC")
            if "created_utc" in playable_cols:
                order_bits.append("COALESCE(datetime(created_utc), datetime('now')) DESC")
            if not order_bits:
                order_bits.append("rowid DESC")

            playable_mode_clause = " AND LOWER(COALESCE(provider, '')) = 'xtream'" if xtream_only else ""
            cur.execute(
                f"SELECT * FROM playables WHERE event_id = ?{playable_mode_clause} ORDER BY {', '.join(order_bits)}",
                (event_id,),
            )
            playables = [row_to_dict(r) for r in cur.fetchall()]
            for p in playables:
                code = p.get("logical_service") or p.get("provider") or ""
                p["display_name"] = get_display_name(code) if code else ""

            # Providers list
            if playables and "logical_service" in playables[0]:
                providers = sorted({
                    p.get("logical_service") or p.get("provider") or ""
                    for p in playables
                    if p.get("logical_service") or p.get("provider")
                })
            else:
                providers = sorted({p.get("provider") or "" for p in playables if p.get("provider")})

            # Is live now?
            is_live_now = False
            try:
                cur.execute(
                    "SELECT CASE WHEN datetime(?) <= datetime('now') AND datetime(?) > datetime('now') THEN 1 ELSE 0 END",
                    (event.get("start_utc"), event.get("end_utc")),
                )
                is_live_now = bool(cur.fetchone()[0])
            except Exception:
                pass

            # Pretty-print JSON fields
            json_keys = ["classification_json", "genres_json", "content_segments_json", "raw_attributes_json"]
            pretty_json_fields = [
                {"key": k, "value": pretty_json(event.get(k))}
                for k in json_keys if k in event
            ]

            # Best deeplink under current prefs
            best = _compute_best(conn, event_id, playables)

    except Exception as e:
        log(f"Error in event detail {event_id}: {e}", "ERROR")
        return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({
        "ok": True,
        "event": event,
        "playables": playables,
        "providers": providers,
        "is_live_now": is_live_now,
        "pretty_json_fields": pretty_json_fields,
        "best": best,
        "manual_force": manual_force,
        "lane_id": int(lane_row[0]) if lane_row else None,
    })


@bp.route("/api/manual-lane-overrides/<path:event_id>", methods=["POST", "DELETE"])
def api_manual_lane_override(event_id):
    """Save an operator decision and rebuild lane/guide exports without scraping."""
    if not db_exists():
        return jsonify({"ok": False, "error": "Database not found"}), 404
    from server.refresh import refresh_status, start_apply_filters_thread
    from update_protocol import installation_active
    if refresh_status["running"] or installation_active():
        return jsonify({"ok": False, "error": "A refresh or app update is running. Try again when it finishes."}), 409
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT start_utc,end_utc FROM events WHERE id=?", (event_id,)).fetchone()
            if not row:
                return jsonify({"ok": False, "error": "Event not found"}), 404
            if request.method == "POST":
                from sports_metadata import utc_instant
                start, end = utc_instant(row[0]), utc_instant(row[1])
                now = datetime.now(timezone.utc)
                days_ahead = int(os.getenv("FRUIT_DAYS_AHEAD") or os.getenv("PEACOCK_DAYS_AHEAD") or 7)
                if not start or not end or end <= now or start > now + timedelta(days=days_ahead):
                    return jsonify({"ok": False, "error": "Event must be live or within the lane planning window, with a valid end time."}), 400
                playable_clause = "AND LOWER(COALESCE(provider,''))='xtream' AND COALESCE(TRIM(stream_id),'')!=''" if _is_xtream_only(conn) else ""
                playable = conn.execute(
                    f"SELECT 1 FROM playables WHERE event_id=? {playable_clause} LIMIT 1", (event_id,)
                ).fetchone()
                if not playable:
                    return jsonify({"ok": False, "error": "This event has no playable source for the current mode."}), 400
            ensure_manual_lane_schema(conn)
            if request.method == "POST":
                conn.execute("INSERT OR IGNORE INTO manual_lane_overrides(event_id) VALUES (?)", (event_id,))
            else:
                conn.execute("DELETE FROM manual_lane_overrides WHERE event_id=?", (event_id,))
            conn.commit()
        start_apply_filters_thread()
    except Exception as exc:
        log(f"Manual lane override failed for {event_id}: {exc}", "ERROR")
        return jsonify({"ok": False, "error": "Could not update the lane override."}), 500
    return jsonify({"ok": True, "manual_force": request.method == "POST", "rebuild": "started"}), 202


# ---- Private helpers ----

def _str_arg(name: str) -> str:
    from flask import request
    return (request.args.get(name) or "").strip()


def _build_where(q, provider, svc, days_back, days_forward,
                 live, has_playables, multi, missing_http, conn):
    where, params = [], []
    where.append("datetime(e.end_utc) >= datetime('now', ?)")
    params.append(f"-{days_back} days")
    where.append("datetime(e.start_utc) <= datetime('now', ?)")
    params.append(f"+{days_forward} days")

    if _is_xtream_only(conn):
        where.append(
            "EXISTS (SELECT 1 FROM playables xp WHERE xp.event_id = e.id "
            "AND LOWER(COALESCE(xp.provider, '')) = 'xtream')"
        )

    if q:
        like = f"%{q}%"
        search_columns = [
            "e.title", "e.id", "e.pvid", "e.slug", "e.synopsis", "e.synopsis_brief"
        ]
        if db_has_column(conn, "events", "normalized_name"):
            search_columns.append("e.normalized_name")
        where.append("(" + " OR ".join(f"{column} LIKE ?" for column in search_columns) + ")")
        params.extend([like] * len(search_columns))

    playable_mode_clause = " AND LOWER(COALESCE(p.provider, '')) = 'xtream'" if _is_xtream_only(conn) else ""

    if provider:
        where.append(f"EXISTS (SELECT 1 FROM playables p WHERE p.event_id = e.id{playable_mode_clause} AND {svc} = ?)")
        params.append(provider)

    if has_playables:
        where.append(f"(SELECT COUNT(*) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) > 0")

    if multi:
        where.append(f"(SELECT COUNT(DISTINCT {svc}) FROM playables p WHERE p.event_id = e.id{playable_mode_clause}) >= 2")

    if missing_http:
        if db_has_column(conn, "playables", "http_deeplink_url"):
            where.append(
                f"EXISTS (SELECT 1 FROM playables p WHERE p.event_id = e.id{playable_mode_clause} "
                "AND (p.http_deeplink_url IS NULL OR p.http_deeplink_url = '') "
                "AND (p.deeplink_play IS NOT NULL OR p.deeplink_open IS NOT NULL))"
            )
        else:
            where.append("0")

    if live:
        where.append("datetime(e.start_utc) <= datetime('now') AND datetime(e.end_utc) > datetime('now')")

    return where, params


def _is_xtream_only(conn) -> bool:
    try:
        from xtream_mode import is_xtream_only
        return is_xtream_only(conn)
    except Exception:
        return False


def _build_order(sort: str) -> str:
    return {
        "start_asc": "ORDER BY datetime(e.start_utc) ASC",
        "seen_desc": "ORDER BY COALESCE(datetime(e.last_seen_utc), datetime(e.created_utc)) DESC",
        "playables_desc": "ORDER BY playables_count DESC, datetime(e.start_utc) DESC",
    }.get(sort, "ORDER BY datetime(e.start_utc) DESC")


def _compute_best(conn, event_id, playables) -> dict | None:
    if not _FILTER_AVAILABLE:
        return None
    try:
        prefs = load_user_preferences(conn)
        enabled = expand_amazon(prefs.get("enabled_services", []))
        amazon_master = prefs.get("amazon_master_enabled", True)
        priority_map = prefs.get("service_priorities", {})
        amazon_penalty = prefs.get("amazon_penalty", True)

        deeplink = None
        try:
            deeplink = get_best_deeplink_for_event(
                conn, event_id, enabled, priority_map=priority_map,
                amazon_penalty=amazon_penalty,
                amazon_master_enabled=amazon_master,
                language_preference=prefs.get("language_preference", "en"),
                prefer_favorite_team_broadcaster=prefs.get(
                    "prefer_favorite_team_broadcaster", False
                ),
                favorite_teams=prefs.get("favorite_teams", []),
            )
        except Exception:
            pass

        top = None
        try:
            filtered = get_filtered_playables(
                conn, event_id, enabled,
                priority_map=priority_map, amazon_penalty=amazon_penalty,
                amazon_master_enabled=amazon_master,
                language_preference=prefs.get("language_preference", "en"),
                prefer_favorite_team_broadcaster=prefs.get(
                    "prefer_favorite_team_broadcaster", False
                ),
                favorite_teams=prefs.get("favorite_teams", []),
            )
            if filtered:
                top = filtered[0]
                ranked_by_id = {
                    p.get("playable_id"): p for p in filtered if p.get("playable_id")
                }
                rank_by_id = {
                    p.get("playable_id"): position
                    for position, p in enumerate(filtered, start=1)
                    if p.get("playable_id")
                }
                for raw_playable in playables:
                    ranked = ranked_by_id.get(raw_playable.get("playable_id"))
                    if ranked:
                        raw_playable["ranking_position"] = rank_by_id.get(
                            raw_playable.get("playable_id")
                        )
                        raw_playable["selected"] = raw_playable["ranking_position"] == 1
                        raw_playable["existing_service_priority"] = priority_map.get(
                            ranked.get("logical_service"), 50
                        )
                        if ranked.get("team_preference") is not None:
                            raw_playable["team_preference"] = ranked["team_preference"]
        except Exception:
            pass

        if top:
            actual = (
                deeplink or top.get("deeplink_play") or top.get("deeplink_open")
                or top.get("playable_url")
            )
            if top.get("stream_id"):
                src = "Direct stream (resolved at tune time)"
            else:
                src = "ESPN Watch Graph" if (deeplink and top.get("espn_graph_id")) else "Apple TV"
            code = top.get("logical_service") or top.get("provider") or ""
            team_preference = top.get("team_preference")
            reason = "Top of filtered playables order"
            if (
                team_preference
                and team_preference.get("applied")
                and team_preference.get("reasons")
            ):
                details = "; ".join(
                    f"{item.get('score', 0):+d} {item.get('reason', '')}"
                    for item in team_preference["reasons"]
                )
                reason = f"Team preference {team_preference.get('score', 0):+d}: {details}"
            return {
                "provider": top.get("provider"),
                "playable_id": top.get("playable_id"),
                "logical_service": top.get("logical_service"),
                "display_name": get_display_name(code) if code else "",
                "deeplink": actual,
                "http_deeplink_url": top.get("http_deeplink_url"),
                "espn_graph_id": top.get("espn_graph_id"),
                "stream_id": top.get("stream_id"),
                "deeplink_source": src,
                "reason": reason,
                "team_preference": team_preference,
                "ranking_position": 1,
                "existing_service_priority": priority_map.get(
                    top.get("logical_service"), 50
                ),
            }
        if deeplink:
            match = next(
                (p for p in playables
                 if deeplink and (p.get("deeplink_play") == deeplink or p.get("deeplink_open") == deeplink)),
                None,
            )
            return {
                "provider": match.get("provider") if match else None,
                "logical_service": match.get("logical_service") if match else None,
                "deeplink": deeplink,
                "http_deeplink_url": match.get("http_deeplink_url") if match else None,
                "espn_graph_id": match.get("espn_graph_id") if match else None,
                "deeplink_source": "get_best_deeplink_for_event()",
                "reason": "get_best_deeplink_for_event()",
            }
    except Exception:
        pass
    return None
