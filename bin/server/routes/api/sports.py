"""Metadata-first Sports Rules, coverage, resolver, and health APIs."""
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request

from db.connection import db_exists, get_conn
from sports_metadata import (applicable_rule, coverage, ensure_schema, resolve_source_event,
                             save_rule, normalize_provider)
from local_ai_event_parser import clear_cache as clear_local_ai_cache
from sports_catalog import apply_catalog_records
from sports_schedule_audit import (refresh as refresh_schedule_audit,
                                   save_enabled_keys as save_schedule_audit_leagues,
                                   snapshot as schedule_audit_snapshot)
from catalog_workbench import (add_alias, apply_all as apply_all_catalog_proposals,
                               apply_proposal as apply_catalog_proposal, entity_state,
                               cancel_run, merge_entities, merge_selected_entities, run_ai_review, set_archived,
                               set_entity_fields, undo_merge, edit_proposal, merge_details,
                               detach_merge_relationship, save_source_mapping,
                               save_classification_mapping, delete_classification_mapping,
                               effective_visibility, set_visibility_override,
                               set_visibility_bulk, undo_visibility_batch,
                               resolve_attention)

try:
    from db.preferences import get_setting
except ImportError:
    def get_setting(conn, key, fallback=None):
        return fallback

bp = Blueprint("sports_api", __name__)
_schedule_audit_lock = threading.Lock()


def _prepare_write(conn):
    """Schema/materialization boundary for explicit write tools only.

    My Sports GETs intentionally do not call this helper.  The refresh/import
    pipeline materializes canonical records before the UI reads them.
    """
    ensure_schema(conn)


@bp.route("/api/sports/catalog")
def catalog():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        sports = [dict(r) for r in conn.execute("SELECT * FROM sports ORDER BY name")]
        leagues = [dict(r) for r in conn.execute("SELECT * FROM leagues ORDER BY name")]
        teams = [dict(r) for r in conn.execute("SELECT * FROM teams ORDER BY name")]
        aliases = [dict(r) for r in conn.execute("SELECT entity_type,fruit_id,alias,source,confidence,operator_confirmed,last_verified_utc FROM catalog_aliases ORDER BY entity_type,alias")]
        provenance = [dict(r) for r in conn.execute("SELECT entity_type,fruit_id,source,external_id,source_url,details_json,operator_confirmed,last_verified_utc FROM catalog_entity_provenance ORDER BY entity_type,source,external_id")]
        source_mappings = [dict(r) for r in conn.execute("SELECT source,entity_type,source_id,canonical_id,confidence,manual,evidence_json,last_seen_utc FROM source_entity_mappings ORDER BY entity_type,source,source_id")]
        classification_mappings = [dict(r) for r in conn.execute(
            "SELECT source,label,target_type,canonical_id,created_utc,updated_utc "
            "FROM catalog_classification_mappings ORDER BY source,label"
        )]
        racing_events = [dict(r) for r in conn.execute("SELECT * FROM catalog_recurring_events ORDER BY name")]
        for entity_type, entities in (("sport", sports), ("league", leagues), ("team", teams), ("racing_event", racing_events)):
            for entity in entities:
                entity["state"] = entity_state(conn, entity_type, entity["id"])
                entity["effective_visibility"] = effective_visibility(conn, entity_type, entity["id"])
        from team_identity import clean_team_name
        for team in teams:
            team["rule_label"] = clean_team_name(team["name"])
        proposals = [dict(r) for r in conn.execute("SELECT id,run_id,entity_type,action,target_id,payload_json,evidence_json,confidence,status,result_json,created_utc,decided_utc FROM catalog_change_proposals ORDER BY id DESC LIMIT 250")]
        runs = [dict(r) for r in conn.execute("SELECT * FROM catalog_change_runs ORDER BY id DESC LIMIT 25")]
        merges = [dict(r) for r in conn.execute("SELECT id,entity_type,survivor_id,source_id,status,created_utc,undone_utc FROM catalog_merge_groups ORDER BY id DESC LIMIT 250")]
    return jsonify({"ok": True, "sports": sports, "leagues": leagues, "teams": teams,
                    "racing_events": racing_events, "aliases": aliases, "provenance": provenance, "source_mappings": source_mappings,
                    "classification_mappings": classification_mappings,
                    "proposals": proposals, "runs": runs, "merges": merges,
                    "materialization": "refresh_pipeline"})


def _catalog_identity_rows(conn):
    """Materialized catalog facts for filterable operator reads only."""
    conn.row_factory = sqlite3.Row
    tables = (("sport", "sports"), ("league", "leagues"), ("team", "teams"),
              ("racing_event", "catalog_recurring_events"))
    available_tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    aliases, provenance, mappings, attention = {}, {}, {}, {}
    for row in conn.execute("SELECT entity_type,fruit_id,alias FROM catalog_aliases"):
        aliases.setdefault((row[0], str(row[1])), []).append(str(row[2]))
    for row in conn.execute("SELECT entity_type,fruit_id,source,external_id FROM catalog_entity_provenance"):
        provenance.setdefault((row[0], str(row[1])), []).append({"source": row[2], "external_id": row[3]})
    for row in conn.execute("SELECT entity_type,canonical_id,source,source_id FROM source_entity_mappings"):
        mappings.setdefault((row[0], str(row[1])), []).append({"source": row[2], "source_id": row[3]})
    if "catalog_identity_attention" in available_tables:
        for row in conn.execute("SELECT id,entity_type,fruit_id,kind,evidence_json,last_seen_utc FROM catalog_identity_attention WHERE status='open'"):
            try:
                evidence = json.loads(row[4] or "{}")
            except (TypeError, ValueError):
                evidence = {}
            attention.setdefault((row[1], str(row[2])), []).append({"id": row[0], "kind": row[3], "evidence": evidence, "last_seen_utc": row[5]})
    sport_names = {str(row[0]): str(row[1]) for row in conn.execute("SELECT id,name FROM sports")}
    league_names = {str(row[0]): str(row[1]) for row in conn.execute("SELECT id,name FROM leagues")}
    now_sql = "datetime('now')"
    upcoming = {("sport", str(row[0])): int(row[1]) for row in conn.execute(
        f"SELECT sport_id,COUNT(*) FROM canonical_events WHERE COALESCE(status,'')!='superseded' AND sport_id IS NOT NULL AND datetime(start_utc)>= {now_sql} GROUP BY sport_id")}
    upcoming.update({("league", str(row[0])): int(row[1]) for row in conn.execute(
        f"SELECT league_id,COUNT(*) FROM canonical_events WHERE COALESCE(status,'')!='superseded' AND league_id IS NOT NULL AND datetime(start_utc)>= {now_sql} GROUP BY league_id")})
    upcoming.update({("racing_event", str(row[0])): int(row[1]) for row in conn.execute(
        f"SELECT recurring_event_id,COUNT(*) FROM canonical_events WHERE COALESCE(status,'')!='superseded' AND recurring_event_id IS NOT NULL AND datetime(start_utc)>= {now_sql} GROUP BY recurring_event_id")})
    upcoming.update({("team", str(row[0])): int(row[1]) for row in conn.execute(
        f"SELECT cep.team_id,COUNT(DISTINCT cep.event_id) FROM canonical_event_participants cep JOIN canonical_events ce ON ce.id=cep.event_id WHERE COALESCE(ce.status,'')!='superseded' AND cep.team_id IS NOT NULL AND datetime(ce.start_utc)>= {now_sql} GROUP BY cep.team_id")})
    result = []
    for entity_type, table in tables:
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY name"):
            entity = dict(row); fruit_id = str(entity["id"])
            state = entity_state(conn, entity_type, fruit_id)
            effective = effective_visibility(conn, entity_type, fruit_id)
            scope = None
            if entity_type == "league": scope = sport_names.get(str(entity.get("sport_id") or ""))
            elif entity_type in {"team", "racing_event"}:
                scope = league_names.get(str(entity.get("league_id") or "")) or sport_names.get(str(entity.get("sport_id") or ""))
            key = (entity_type, fruit_id)
            result.append({"id": fruit_id, "entity_type": entity_type, "name": entity["name"], "scope": scope,
                           "state": state, "effective_visibility": effective,
                           "aliases": aliases.get(key, []), "provenance": provenance.get(key, []),
                           "mappings": mappings.get(key, []), "upcoming_event_count": upcoming.get(key, 0),
                           "attention": attention.get(key, [])})
    return result


@bp.route("/api/sports/catalog/identities")
def catalog_identities():
    """Server-side catalog filtering; unlike the compatibility catalog payload this is paginated."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    query = (request.args.get("q") or "").strip().casefold()
    entity_types = {value for value in (request.args.get("types") or "").split(",") if value}
    visibility = {value for value in (request.args.get("visibility") or "").split(",") if value}
    source = (request.args.get("source") or "").strip().casefold()
    mapping = (request.args.get("mapping") or "").strip()
    aliases = (request.args.get("aliases") or "").strip()
    upcoming = (request.args.get("upcoming") or "").strip()
    needs_attention = (request.args.get("needs_attention") or "").strip().lower() in {"1", "true", "yes"}
    include_hidden = (request.args.get("include_hidden") or "").strip().lower() in {"1", "true", "yes"} or "hidden" in visibility
    include_archived = (request.args.get("include_archived") or "").strip().lower() in {"1", "true", "yes"} or "archived" in visibility
    page = max(1, request.args.get("page", 1, type=int)); per_page = min(200, max(10, request.args.get("per_page", 50, type=int)))
    with get_conn() as conn:
        rows = _catalog_identity_rows(conn)
        total_before_hidden = len(rows)
        def matches(item):
            state, effective = item["state"], item["effective_visibility"]["visibility"]
            if state["archived"] and not include_archived: return False
            if effective == "hidden" and not include_hidden: return False
            if entity_types and item["entity_type"] not in entity_types: return False
            if visibility and effective not in visibility: return False
            if source and source not in " ".join([p["source"] for p in item["provenance"]] + [m["source"] for m in item["mappings"]]).casefold(): return False
            if mapping == "mapped" and not (item["mappings"] or item["provenance"]): return False
            if mapping == "unmapped" and (item["mappings"] or item["provenance"]): return False
            if aliases == "yes" and not item["aliases"]: return False
            if aliases == "no" and item["aliases"]: return False
            if upcoming == "yes" and not item["upcoming_event_count"]: return False
            if upcoming == "no" and item["upcoming_event_count"]: return False
            if needs_attention and not item["attention"]: return False
            haystack = " ".join([item["name"], item.get("scope") or "", *item["aliases"],
                                  *[p["source"] + " " + str(p["external_id"]) for p in item["provenance"]],
                                  *[m["source"] + " " + str(m["source_id"]) for m in item["mappings"]]]).casefold()
            return not query or query in haystack
        rows = [row for row in rows if matches(row)]
        hidden_count = sum(1 for row in _catalog_identity_rows(conn) if row["effective_visibility"]["visibility"] == "hidden")
        saved_views = ([dict(row) for row in conn.execute("SELECT id,name,filters_json,created_utc,updated_utc FROM catalog_saved_views ORDER BY name")]
                       if "catalog_saved_views" in {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} else [])
    page = min(page, max(1, (len(rows) + per_page - 1) // per_page))
    start = (page - 1) * per_page
    return jsonify({"ok": True, "items": rows[start:start + per_page], "page": page, "per_page": per_page,
                    "total": len(rows), "hidden_count": hidden_count, "catalog_count": total_before_hidden,
                    "saved_views": saved_views})


@bp.route("/api/sports/catalog/entities", methods=["POST"])
def catalog_create_entity():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    record = {"entity_type": body.get("entity_type"), "name": body.get("name"), "sport": body.get("sport"),
              "league": body.get("league"), "aliases": body.get("aliases") or [], "source": "manual", "operator_confirmed": True}
    with get_conn() as conn:
        _prepare_write(conn)
        result = apply_catalog_records(conn, [record], dry_run=False)
    if result["invalid"] or result["conflicts"]: return jsonify({"ok": False, "error": "catalog record rejected", "result": result}), 400
    return jsonify({"ok": True, "result": result}), 201


@bp.route("/api/sports/catalog/entities/<entity_type>/<fruit_id>", methods=["PATCH", "DELETE"])
def catalog_entity(entity_type, fruit_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            if request.method == "DELETE": set_archived(conn, entity_type=entity_type, fruit_id=fruit_id, archived=True)
            else: set_entity_fields(conn, entity_type=entity_type, fruit_id=fruit_id, fields=request.get_json(silent=True) or {})
            conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/entities/<entity_type>/<fruit_id>/restore", methods=["POST"])
def catalog_restore(entity_type, fruit_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: set_archived(conn, entity_type=entity_type, fruit_id=fruit_id, archived=False); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/entities/<entity_type>/<fruit_id>/visibility", methods=["PUT"])
def catalog_entity_visibility(entity_type, fruit_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            state = set_visibility_override(conn, entity_type=entity_type, fruit_id=fruit_id,
                                            visibility=body.get("visibility"), reason=body.get("reason")); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "state": state})


@bp.route("/api/sports/catalog/visibility/bulk", methods=["POST"])
def catalog_visibility_bulk():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            result = set_visibility_bulk(conn, entity_type=str(body.get("entity_type", "")),
                                         fruit_ids=body.get("ids") or [], visibility=body.get("visibility"),
                                         reason=body.get("reason")); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result})


@bp.route("/api/sports/catalog/visibility/batches/<int:batch_id>/undo", methods=["POST"])
def catalog_visibility_undo(batch_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: result = undo_visibility_batch(conn, batch_id); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result})


@bp.route("/api/sports/catalog/attention/<int:attention_id>/resolve", methods=["POST"])
def catalog_resolve_attention(attention_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: resolve_attention(conn, attention_id); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 404
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/saved-views", methods=["GET", "POST"])
def catalog_saved_views():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    if request.method == "GET":
        with get_conn() as conn:
            tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "catalog_saved_views" not in tables:
                return jsonify({"ok": True, "views": []})
            return jsonify({"ok": True, "views": [dict(row) for row in conn.execute("SELECT id,name,filters_json,created_utc,updated_utc FROM catalog_saved_views ORDER BY name")]})
    body = request.get_json(silent=True) or {}
    name = " ".join(str(body.get("name") or "").split())
    filters = body.get("filters")
    if not name or not isinstance(filters, dict): return jsonify({"ok": False, "error": "name and filters are required"}), 400
    allowed = {"q", "types", "visibility", "source", "mapping", "aliases", "upcoming", "needs_attention", "include_hidden", "include_archived"}
    clean = {key: value for key, value in filters.items() if key in allowed}
    with get_conn() as conn:
        _prepare_write(conn)
        conn.execute("INSERT INTO catalog_saved_views(name,filters_json,created_utc,updated_utc) VALUES(?,?,datetime('now'),datetime('now')) "
                     "ON CONFLICT(name) DO UPDATE SET filters_json=excluded.filters_json,updated_utc=excluded.updated_utc",
                     (name, json.dumps(clean, sort_keys=True))); conn.commit()
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/saved-views/<int:view_id>", methods=["DELETE"])
def catalog_delete_saved_view(view_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn); cursor = conn.execute("DELETE FROM catalog_saved_views WHERE id=?", (view_id,)); conn.commit()
    return jsonify({"ok": True, "deleted": bool(cursor.rowcount)})


@bp.route("/api/sports/catalog/entities/<entity_type>/<fruit_id>/aliases", methods=["POST"])
def catalog_alias(entity_type, fruit_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: add_alias(conn, entity_type=entity_type, fruit_id=fruit_id, alias=(request.get_json(silent=True) or {}).get("alias")); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/source-mappings", methods=["PUT"])
def catalog_source_mapping():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            save_source_mapping(conn, entity_type=str(body.get("entity_type", "")), source=body.get("source"), source_id=body.get("source_id"), canonical_id=body.get("canonical_id"), confidence=body.get("confidence", 1)); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/classification-mappings", methods=["PUT", "DELETE"])
def catalog_classification_mapping():
    """Maintain operator label overrides for providers that misuse sport fields."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            if request.method == "DELETE":
                if not delete_classification_mapping(conn, source=body.get("source"), label=body.get("label")):
                    return jsonify({"ok": False, "error": "classification mapping not found"}), 404
            else:
                save_classification_mapping(
                    conn, source=body.get("source"), label=body.get("label"),
                    target_type=str(body.get("target_type", "")), canonical_id=body.get("canonical_id"),
                )
            conn.commit()
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/merges", methods=["POST"])
def catalog_merge():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            merge_id = merge_entities(conn, entity_type=str(body.get("entity_type", "")), survivor_id=str(body.get("survivor_id", "")), source_id=str(body.get("source_id", ""))); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "merge_id": merge_id}), 201


@bp.route("/api/sports/catalog/merges/bulk", methods=["POST"])
def catalog_merge_selected():
    """Merge a UI-checked set into one selected survivor in one transaction."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            merge_ids = merge_selected_entities(
                conn, entity_type=str(body.get("entity_type", "")),
                survivor_id=body.get("survivor_id"), source_ids=body.get("source_ids") or [],
            )
            conn.commit()
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "merge_ids": merge_ids, "merged": len(merge_ids)}), 201


@bp.route("/api/sports/catalog/merges/<int:merge_id>/undo", methods=["POST"])
def catalog_undo_merge(merge_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: undo_merge(conn, merge_id); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@bp.route("/api/sports/catalog/merges/<int:merge_id>")
def catalog_merge_details(merge_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn)
        try: result = merge_details(conn, merge_id)
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 404
    return jsonify({"ok": True, "merge": result})


@bp.route("/api/sports/catalog/merges/<int:merge_id>/detach", methods=["POST"])
def catalog_detach_merge_relationship(merge_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        _prepare_write(conn)
        try: detached = detach_merge_relationship(conn, merge_id=merge_id, relationship=str(body.get("relationship", "")), rowids=body.get("rowids") or []); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "detached": detached})


@bp.route("/api/sports/catalog/proposals/apply-all", methods=["POST"])
def catalog_apply_all():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn); result = apply_all_catalog_proposals(conn); conn.commit()
    return jsonify({"ok": True, **result})


@bp.route("/api/sports/catalog/proposals/<int:proposal_id>", methods=["POST", "PATCH"])
def catalog_decide_proposal(proposal_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    reject = bool((request.get_json(silent=True) or {}).get("reject"))
    with get_conn() as conn:
        _prepare_write(conn)
        try:
            result = (edit_proposal(conn, proposal_id, (request.get_json(silent=True) or {}).get("payload"))
                      if request.method == "PATCH" else apply_catalog_proposal(conn, proposal_id, reject=reject)); conn.commit()
        except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "proposal": result})


@bp.route("/api/sports/catalog/review", methods=["POST"])
def catalog_review():
    """Explicit compatible-AI review.  It queues recommendations only."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    def worker():
        with get_conn() as conn:
            _prepare_write(conn); run_ai_review(conn, source="manual"); conn.commit()
    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True, "status": "started"}), 202


@bp.route("/api/sports/catalog/runs/<int:run_id>/cancel", methods=["POST"])
def catalog_cancel_run(run_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        _prepare_write(conn); cancelled = cancel_run(conn, run_id); conn.commit()
    return jsonify({"ok": True, "cancelled": cancelled})


@bp.route("/api/sports/catalog/runs/<int:run_id>/resume", methods=["POST"])
def catalog_resume_run(run_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    def worker():
        with get_conn() as conn:
            _prepare_write(conn); run_ai_review(conn, source="manual", resume_run_id=run_id); conn.commit()
    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True, "status": "started"}), 202


@bp.route("/api/sports/rules", methods=["GET", "POST", "DELETE"])
def rules():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        if request.method == "POST":
            _prepare_write(conn)
            body = request.get_json(silent=True) or {}
            try:
                rule_id = save_rule(conn, target_type=str(body.get("target_type", "")), target_id=str(body.get("target_id", "")),
                                    policy=str(body.get("policy", "NORMAL")), event_type=body.get("event_type"),
                                    broadcasts=body.get("broadcast_preferences") or [])
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            return jsonify({"ok": True, "id": rule_id}), 201
        if request.method == "DELETE":
            rule_id = request.args.get("id", type=int)
            if not rule_id: return jsonify({"ok": False, "error": "id is required"}), 400
            conn.execute("UPDATE sports_rules SET enabled=0,updated_utc=datetime('now') WHERE id=?", (rule_id,)); conn.commit()
            return jsonify({"ok": True})
        rows = [dict(r) for r in conn.execute("SELECT * FROM sports_rules WHERE enabled=1 ORDER BY target_type,target_id,id")]
        # Rules store canonical IDs; supply their friendly materialized labels
        # without turning the browser into a write/synchronization boundary.
        labels = {}
        for target_type, table in (("sport", "sports"), ("league", "leagues"),
                                   ("team", "teams"), ("competition", "catalog_recurring_events")):
            labels[target_type] = {str(row[0]): str(row[1]) for row in conn.execute(f"SELECT id,name FROM {table}")}
        labels["event"] = {str(row[0]): str(row[1] or row[0]) for row in conn.execute("SELECT id,title FROM canonical_events")}
        for row in rows:
            row["target_name"] = labels.get(row["target_type"], {}).get(str(row["target_id"]), row["target_id"])
    return jsonify({"ok": True, "rules": rows})


@bp.route("/api/sports/coverage")
def upcoming_coverage():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    days = min(max(request.args.get("days", 14, type=int), 1), 90)
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        items = coverage(conn, days=days)
        display_timezone = get_setting(conn, "timezone") or os.getenv("FRUIT_TIMEZONE") or os.getenv("TZ") or "UTC"
    summary = {"wanted": len(items), "ready": sum(x["coverage_state"] == "scheduled" for x in items),
               "awaiting_source": sum(x["coverage_state"] == "awaiting_source" for x in items)}
    return jsonify({"ok": True, "days": days, "items": items, "summary": summary,
                    "display_timezone": display_timezone, "timestamp_contract": "absolute_utc"})


@bp.route("/api/sports/schedule-audit")
def external_schedule_audit():
    """Read the materialized outside-schedule comparison without network I/O."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    days = min(max(request.args.get("days", 14, type=int), 1), 90)
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        result = schedule_audit_snapshot(conn, days=days)
        display_timezone = get_setting(conn, "timezone") or os.getenv("FRUIT_TIMEZONE") or os.getenv("TZ") or "UTC"
    return jsonify({"ok": True, "days": days,
                    "display_timezone": display_timezone, "timestamp_contract": "absolute_utc", **result})


@bp.route("/api/sports/schedule-audit/config", methods=["POST"])
def configure_external_schedule_audit():
    """Save the operator-selected coverage leagues; an empty selection disables checks."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    keys = body.get("enabled_keys")
    if not isinstance(keys, list):
        return jsonify({"ok": False, "error": "enabled_keys must be an array"}), 400
    try:
        with get_conn() as conn:
            selected = save_schedule_audit_leagues(conn, keys)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "enabled_keys": selected})


@bp.route("/api/sports/schedule-audit/refresh", methods=["POST"])
def refresh_external_schedule_audit():
    """Run the bounded reference refresh on demand; it cannot schedule events."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    if not _schedule_audit_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "Schedule coverage check is already running"}), 409
    try:
        body = request.get_json(silent=True) or {}
        try:
            days = min(max(int(body.get("days", 14)), 1), 31)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "days must be an integer"}), 400
        with get_conn() as conn:
            conn.row_factory = sqlite3.Row
            result = refresh_schedule_audit(conn, days=days, force=True)
        return jsonify({"ok": True, **result})
    finally:
        _schedule_audit_lock.release()


@bp.route("/api/sports/events/<canonical_event_id>")
def inspect_event(canonical_event_id):
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        event = conn.execute("SELECT ce.*,s.name AS sport,l.name AS league FROM canonical_events ce LEFT JOIN sports s ON s.id=ce.sport_id LEFT JOIN leagues l ON l.id=ce.league_id WHERE ce.id=?", (canonical_event_id,)).fetchone()
        if not event: return jsonify({"ok": False, "error": "Not found"}), 404
        sources = [dict(r) for r in conn.execute("SELECT source,source_event_id,confidence,resolution_kind,evidence_json,last_seen_utc FROM source_event_records WHERE canonical_event_id=?", (canonical_event_id,))]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Keep the untrusted AI interpretation visibly separate from Fruit's
        # canonical resolution fields.  Cache rows intentionally contain no
        # provider credentials or transport URLs.  Fetch this event's cache
        # rows in one query: a merged event commonly has several providers.
        ai_by_source = {}
        if sources and "local_ai_event_cache" in tables:
            conditions = " OR ".join("(provider=? AND source_event_id=?)" for _ in sources)
            values = [value for source_row in sources
                      for value in (source_row["source"], source_row["source_event_id"])]
            for ai_row in conn.execute(
                "SELECT model,result_json,confidence,validation_status,failure_kind,parsed_utc,provider,source_event_id "
                f"FROM local_ai_event_cache WHERE {conditions} ORDER BY updated_utc DESC",
                values,
            ):
                item = dict(ai_row)
                ai_by_source.setdefault((item.pop("provider"), item.pop("source_event_id")), item)
        for source_row in sources:
            ai_row = ai_by_source.get((source_row["source"], source_row["source_event_id"]))
            if ai_row:
                item = dict(ai_row)
                item["interpretation"] = _safe_metadata(item.pop("result_json"))
                source_row["local_ai_interpretation"] = item
            source_row["resolver_evidence"] = _safe_metadata(source_row.pop("evidence_json", "{}"))
        participants = [dict(r) for r in conn.execute("SELECT p.*,t.name AS canonical_team FROM canonical_event_participants p LEFT JOIN teams t ON t.id=p.team_id WHERE p.event_id=?", (canonical_event_id,))]
        rule = applicable_rule(conn, canonical_event_id)
        source_ids = [row["source_event_id"] for row in sources]
        playables = []; lanes = []
        if source_ids:
            marks = ",".join("?" for _ in source_ids)
            if "playables" in tables: playables = [dict(r) for r in conn.execute(f"SELECT event_id,playable_id,provider,logical_service,service_name,priority FROM playables WHERE event_id IN ({marks})", source_ids)]
            if "lane_events" in tables: lanes = [dict(r) for r in conn.execute(f"SELECT lane_id,event_id,start_utc,end_utc,chosen_playable_id,chosen_provider FROM lane_events WHERE event_id IN ({marks}) AND COALESCE(is_placeholder,0)=0", source_ids)]
        decisions = [dict(r) for r in conn.execute("SELECT * FROM scheduling_decisions WHERE canonical_event_id=? ORDER BY generation_utc DESC LIMIT 20", (canonical_event_id,))]
        capacities = [dict(r) for r in conn.execute("SELECT provider,max_concurrent,updated_utc FROM provider_capacities ORDER BY provider")] if "provider_capacities" in tables else []
        display_timezone = get_setting(conn, "timezone") or os.getenv("FRUIT_TIMEZONE") or os.getenv("TZ") or "UTC"
    event_data = dict(event)
    event_data["metadata"] = _safe_metadata(event_data.pop("metadata_json", "{}"))
    return jsonify({"ok": True, "event": event_data, "participants": participants, "source_records": sources, "applicable_rule": rule, "lanes": lanes, "playables": playables, "scheduling_decisions": decisions, "provider_capacities": capacities, "diagnostics": {"pipeline": ["provider observation", "deterministic/catalog resolution", "canonical event", "attached playables", "sports rule", "scheduler decision"], "source_resolution_count": len(sources), "selected_playable_count": len(playables)}, "time_resolution": {"raw": event_data["metadata"].get("raw_start"), "canonical_utc": event_data["start_utc"], "display_timezone": display_timezone, "contract": "absolute_utc"}})


@bp.route("/api/sports/resolver", methods=["POST"])
def resolver_bench():
    """Resolve an inspector-supplied source record; explicit source IDs are persistent mappings."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    if not body.get("source") or not body.get("source_event_id"):
        return jsonify({"ok": False, "error": "source and source_event_id are required"}), 400
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row; _prepare_write(conn)
        result = resolve_source_event(conn, source=str(body["source"]), source_event_id=str(body["source_event_id"]), data=body.get("event") or {})
    return jsonify({"ok": True, "result": result})


@bp.route("/api/sports/local-ai/cache/clear", methods=["POST"])
def clear_local_ai_interpretations():
    """Explicitly clear local-AI parser cache so a later sync reparses data."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    provider = str(body.get("provider") or "").strip().casefold() or None
    source_event_id = str(body.get("source_event_id") or "").strip() or None
    with get_conn() as conn:
        if request.method == "POST":
            _prepare_write(conn)
        cleared = clear_local_ai_cache(conn, provider=provider, source_event_id=source_event_id)
        conn.commit()
    return jsonify({"ok": True, "cleared": cleared, "reparse": "Run the next refresh or resolver request to reparse eligible records."})


@bp.route("/api/sports/mappings", methods=["POST"])
def manual_mapping():
    """Store an operator-confirmed source-event association above inference."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    source, source_event_id, canonical_event_id = (str(body.get(key, "")).strip() for key in ("source", "source_event_id", "canonical_event_id"))
    if not all((source, source_event_id, canonical_event_id)):
        return jsonify({"ok": False, "error": "source, source_event_id, and canonical_event_id are required"}), 400
    with get_conn() as conn:
        _prepare_write(conn)
        if not conn.execute("SELECT 1 FROM canonical_events WHERE id=?", (canonical_event_id,)).fetchone():
            return jsonify({"ok": False, "error": "Canonical event not found"}), 404
        conn.execute("INSERT INTO source_event_records(source,source_event_id,canonical_event_id,confidence,resolution_kind,evidence_json,raw_json,last_seen_utc) VALUES(?,?,?,?,?,?,?,datetime('now')) "
                     "ON CONFLICT(source,source_event_id) DO UPDATE SET canonical_event_id=excluded.canonical_event_id,confidence=1,resolution_kind='manual_override',evidence_json=excluded.evidence_json,last_seen_utc=excluded.last_seen_utc",
                     (source.casefold(), source_event_id, canonical_event_id, 1.0, "manual_override", '{"operator_confirmed":true}', '{}'))
        conn.commit()
    return jsonify({"ok": True, "resolution_kind": "manual_override"})


@bp.route("/api/sports/schedule-simulation", methods=["POST"])
def schedule_simulation():
    """Execute the actual allocator on a temporary database, never live lanes."""
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    body = request.get_json(silent=True) or {}
    with get_conn() as conn:
        from fruit_build_lanes import MAX_LANE_COUNT
        try:
            lanes = int(body["lanes"] if "lanes" in body else get_setting(conn, "num_lanes", 50))
            lanes = min(max(lanes, 1), MAX_LANE_COUNT)
            days = min(max(int(body.get("days", 14)), 1), 90)
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "Lanes and days must be integers"}), 400
        from sports_scheduler import simulate
        result = simulate(conn, lanes, days)
    return jsonify({"ok": True, "lanes": lanes, "days": days, **result})


def _safe_metadata(value):
    import json
    try: return json.loads(value or "{}")
    except (TypeError, ValueError): return {}


@bp.route("/api/sports/provider-capacities", methods=["GET", "POST"])
def provider_capacities():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        if request.method == "POST":
            _prepare_write(conn)
            body = request.get_json(silent=True) or {}
            provider = normalize_provider(body.get("provider"))
            from xtream_pool import scheduler_capacity
            if provider == "xtream" and scheduler_capacity(conn) is not None:
                return jsonify({"ok": False, "error": "Xtream capacity is the sum of account capacities; edit overrides in Settings → Xtream Account Pool"}), 409
            try: maximum = int(body.get("max_concurrent"))
            except (TypeError, ValueError): maximum = 0
            if not provider or maximum < 1: return jsonify({"ok": False, "error": "provider and positive max_concurrent are required"}), 400
            conn.execute("INSERT INTO provider_capacities(provider,max_concurrent,updated_utc) VALUES(?,?,datetime('now')) ON CONFLICT(provider) DO UPDATE SET max_concurrent=excluded.max_concurrent,updated_utc=excluded.updated_utc", (provider, maximum)); conn.commit()
        rows = [dict(r) for r in conn.execute("SELECT * FROM provider_capacities ORDER BY provider")]
        from xtream_pool import scheduler_capacity
        pooled_capacity = scheduler_capacity(conn)
        if pooled_capacity is not None:
            rows = [r for r in rows if r["provider"] != "xtream"] + [{"provider": "xtream", "max_concurrent": pooled_capacity, "source": "account_pool"}]
    return jsonify({"ok": True, "capacities": rows})


@bp.route("/api/sports/health")
def health():
    if not db_exists(): return jsonify({"ok": False, "error": "Database not found"}), 404
    with get_conn() as conn:
        conn.row_factory = sqlite3.Row
        counts = {name: conn.execute(sql).fetchone()[0] for name, sql in {
            "sports": "SELECT COUNT(*) FROM sports", "leagues": "SELECT COUNT(*) FROM leagues", "teams": "SELECT COUNT(*) FROM teams",
            "upcoming_events": "SELECT COUNT(*) FROM canonical_events WHERE COALESCE(status,'')!='superseded' AND datetime(start_utc)>=datetime('now')",
            "unresolved_source_records": "SELECT COUNT(*) FROM source_event_records WHERE confidence < .85",
            "invalid_or_naive_timestamps": "SELECT COUNT(*) FROM canonical_events WHERE start_utc NOT LIKE '%Z'",
        }.items()}
        counts["wanted_without_playable"] = sum(x["coverage_state"] == "awaiting_source" for x in coverage(conn))
    return jsonify({"ok": True, "metrics": counts})
