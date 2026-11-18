"""Operator choices that survive virtual-lane rebuilds."""


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS manual_lane_overrides (
        event_id TEXT PRIMARY KEY,
        created_utc TEXT NOT NULL DEFAULT (datetime('now'))
    )""")


def forced_event_ids(conn):
    ensure_schema(conn)
    return {row[0] for row in conn.execute("SELECT event_id FROM manual_lane_overrides")}
