"""Dry-run the existing lane scheduler on an in-memory SQLite copy."""
from __future__ import annotations

import sqlite3
from typing import Any


def peak_concurrency(intervals):
    """Count simultaneous programmes in half-open intervals."""
    boundaries = []
    for start, end in intervals:
        if start < end:
            boundaries.extend(((start, 1), (end, -1)))
    active = peak = 0
    for _, change in sorted(boundaries):
        active += change
        peak = max(peak, active)
    return peak


def simulate(conn: sqlite3.Connection, lane_count: int, days_ahead: int) -> dict[str, Any]:
    """Run the production lane-builder without modifying live lanes/exports."""
    from fruit_build_lanes import (build_lanes_with_placeholders, create_lanes,
                                   ensure_lane_schema, load_future_events,
                                   published_lane_assignments, reset_lanes)

    copy = sqlite3.connect(":memory:")
    copy.row_factory = sqlite3.Row
    try:
        conn.backup(copy)
        # A simulation must inspect already-materialized state, never invoke a
        # local model while servicing an interactive request.
        events = load_future_events(copy, days_ahead, canonical_ai_mode="disabled")
        previous_assignments = published_lane_assignments(copy, lane_count)
        ensure_lane_schema(copy); reset_lanes(copy); create_lanes(copy, lane_count)
        copy.execute("DELETE FROM scheduling_decisions")
        build_lanes_with_placeholders(copy, events, lane_count, previous_assignments)
        scheduled = [dict(row) for row in copy.execute(
            "SELECT le.lane_id,le.event_id,le.start_utc,le.end_utc,le.chosen_provider,le.chosen_playable_id FROM lane_events le WHERE COALESCE(le.is_placeholder,0)=0 ORDER BY le.start_utc,le.lane_id")]
        scheduled_ids = {row["event_id"] for row in scheduled}
        decisions = {row[0]: row[1] for row in copy.execute(
            "SELECT canonical_event_id,decision FROM scheduling_decisions ORDER BY generation_utc"
        )}
        dropped = [{"event_id": event.event_id, "canonical_event_id": event.canonical_event_id,
                    "rule": event.sports_rule, "reason": decisions.get(event.canonical_event_id, "not_scheduled")}
                   for event in events if event.event_id not in scheduled_ids]
        from sports_metadata import normalize_provider
        capacities = {normalize_provider(row[0]): row[1] for row in copy.execute(
            "SELECT provider,max_concurrent FROM provider_capacities"
        ) if normalize_provider(row[0]) != "xtream"}
        conflicts = []
        for provider, maximum in capacities.items():
            provider_rows = [row for row in scheduled if normalize_provider(row.get("chosen_provider")) == provider]
            for row in provider_rows:
                peak = peak_concurrency((max(other["start_utc"], row["start_utc"]),
                                         min(other["end_utc"], row["end_utc"])) for other in provider_rows)
                if peak > maximum:
                    conflicts.append({"event_id": row["event_id"], "provider": provider,
                                      "capacity": maximum, "overlap_count": peak, "reason": "provider_concurrency"})
        return {"scheduled": scheduled, "dropped": dropped, "provider_conflicts": conflicts,
                "uses": "fruit_build_lanes.build_lanes_with_placeholders"}
    finally:
        copy.close()
