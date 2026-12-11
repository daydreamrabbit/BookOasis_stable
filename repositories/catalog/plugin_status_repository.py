"""Read PostgreSQL's recorded plugin load events without starting provider code."""

from builtin_providers import RABBIT_PROVIDER_ID, SUPERSEDED_PLUGIN_IDS
from repositories.catalog.connection import connection


_HIDDEN_PROVIDER_IDS = [RABBIT_PROVIDER_ID, *SUPERSEDED_PLUGIN_IDS]


def registered_plugins():
    """Return active registry records, including their saved enable preference."""
    with connection() as conn:
        return conn.execute(
            """
            SELECT id, name, enabled AS stored_enabled
            FROM plugins
            WHERE retired_at IS NULL AND NOT (lower(id) = ANY(%s::text[]))
            ORDER BY sort_order, id
            """,
            (_HIDDEN_PROVIDER_IDS,),
        ).fetchall()


def load_status():
    """Return the newest event per active registry entry and its recent history."""
    with connection() as conn:
        events = conn.execute(
            """
            WITH available AS (
                SELECT id FROM plugins
                WHERE retired_at IS NULL AND NOT (lower(id) = ANY(%s::text[]))
            ), latest AS (
                SELECT DISTINCT ON (event.plugin_id) event.id, event.plugin_id,
                       event.status, event.message, event.occurred_at
                FROM available JOIN plugin_load_events AS event ON event.plugin_id = available.id
                ORDER BY event.plugin_id, event.id DESC
            ), recent AS (
                SELECT event.id, event.plugin_id, event.status, event.message, event.occurred_at
                FROM available JOIN plugin_load_events AS event ON event.plugin_id = available.id
                ORDER BY event.occurred_at DESC NULLS LAST, event.id DESC
                LIMIT 50
            )
            SELECT 0 AS list_order, * FROM latest
            UNION ALL
            SELECT 1 AS list_order, * FROM recent
            ORDER BY list_order, occurred_at DESC NULLS LAST, id DESC
            """,
            (_HIDDEN_PROVIDER_IDS,),
        ).fetchall()
    statuses, recent_events = [], []
    for row in events:
        target = recent_events if row["list_order"] else statuses
        target.append({key: row[key] for key in ("plugin_id", "status", "message", "occurred_at")})
    return dict(
        success=True, statuses=statuses, recent_events=recent_events,
        error_count=sum(row["status"] == "error" for row in statuses),
        runtime_discovery=False,
    )
