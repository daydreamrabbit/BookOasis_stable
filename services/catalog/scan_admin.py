"""Project the native durable scan queue into the existing admin views."""
import re

from repositories.catalog.category_repository import _media_tab
from repositories.catalog.connection import connection
from utils.i18n import _t

_TASKS = ("library_scan", "library_delete", "library_transfer")
_SELECT = """
SELECT job.id, job.kind, job.status, job.stage, job.library_id, job.queued_at,
       job.started_at, job.finished_at, job.scheduled_for, job.error_message,
       job.args @> '{"folder_watch": true}'::jsonb AS watched,
       job.priority, job.cancel_requested, job.lease_until, library.name AS library_name,
       CASE WHEN library.media_type <> 'book' THEN library.media_type::text
            WHEN library.is_adult THEN 'adult' ELSE 'general' END AS db_type
FROM jobs AS job
LEFT JOIN libraries AS library ON library.id = job.library_id
"""


def _failure(row):
    if row["status"] not in ("failed", "cancelled"):
        return ""
    cause = row["error_message"] or ""
    # The native worker records exception names. Never return an arbitrary
    # diagnostic from a database row because it could contain a path or secret.
    return cause if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause) else _t("api.scan_history.no_reason")


def _entry(row):
    failure = _failure(row)
    return {
        "id": str(row["id"]),
        "type": row["kind"],
        "task_type": row["kind"],
        "status": "completed" if row["status"] == "succeeded" else row["status"],
        "stage": row["stage"],
        "library_name": row["library_name"] or "",
        "kwargs": {"library_id": row["library_id"], "db_type": row["db_type"]},
        "trigger_type": "watch" if row["watched"] else "cron" if row["scheduled_for"] is not None else "manual",
        "failure_reason": failure,
        "error_message": failure,
        **{
            key: value.isoformat() if value is not None else None
            for key, value in (
                ("started_at", row["started_at"]), ("started_at_iso", row["started_at"]),
                ("enqueued_at", row["queued_at"]), ("enqueued_at_iso", row["queued_at"]),
                ("enqueue_at", row["queued_at"]), ("finished_at", row["finished_at"]),
                ("finished_at_iso", row["finished_at"]),
            )
        },
    }


def _history(conn, limit):
    return conn.execute(_SELECT + """
        WHERE job.kind = ANY(%s) AND job.hidden_at IS NULL AND job.finished_at IS NOT NULL
        ORDER BY job.finished_at DESC, job.id DESC LIMIT %s
    """, (list(_TASKS), limit)).fetchall()


def scan_history(limit=20):
    with connection() as conn:
        return [_entry(row) for row in _history(conn, limit)]


def scan_queue():
    with connection() as conn:
        active = conn.execute(_SELECT + """
            WHERE job.kind = ANY(%s) AND job.status IN ('pending', 'running', 'interrupted')
            ORDER BY job.status = 'running' DESC, job.priority DESC, job.queued_at, job.id
            LIMIT 200
        """, (list(_TASKS),)).fetchall()
        recent = _history(conn, 20)
    running = next((_entry(row) for row in active if row["status"] == "running"), None)
    pending = [_entry(row) for row in active if row["status"] != "running"]
    return {
        "running": running,
        "pending": pending,
        "recent_library_scans": [_entry(row) for row in recent if row["kind"] == "library_scan"],
        "recent_book_scans": [],
        "failed_category_operations": [
            {**_entry(row), "error": _failure(row)}
            for row in recent if row["kind"] != "library_scan" and row["status"] == "failed"
        ],
    }


def hide_scan_history(job_id):
    with connection() as conn:
        return conn.execute("""
            UPDATE jobs SET hidden_at = clock_timestamp()
            WHERE id = %s AND kind = ANY(%s) AND finished_at IS NOT NULL AND hidden_at IS NULL
        """, (job_id, list(_TASKS))).rowcount == 1


def cancel_scans(*, job_id=None, library_id=None, db_type=None, pending_only=False):
    """Cancel a targeted or waiting scan while preserving structural jobs."""
    media_type, adult = _media_tab(db_type or "general")
    with connection() as conn:
        return conn.execute("""
            UPDATE jobs AS job SET cancel_requested = TRUE,
                status = CASE WHEN job.status = 'running' THEN job.status ELSE 'cancelled' END,
                finished_at = CASE WHEN job.status = 'running' THEN job.finished_at ELSE clock_timestamp() END
            WHERE job.kind = 'library_scan'
              AND job.status = ANY(%(statuses)s)
              AND (%(id)s::bigint IS NULL OR job.id = %(id)s)
              AND (%(library)s::bigint IS NULL OR (
                  job.library_id = %(library)s AND EXISTS (
                      SELECT 1 FROM libraries AS lib
                      WHERE lib.id = job.library_id AND lib.media_type = %(media_type)s AND lib.is_adult = %(adult)s
                  )
              ))
            RETURNING job.id, job.status
        """, {
            "statuses": ["pending", "interrupted"] if pending_only else ["pending", "running", "interrupted"],
            "id": job_id, "library": library_id, "media_type": media_type, "adult": adult,
        }).fetchall()


def library_exists(db_type, library_id):
    with connection() as conn:
        return conn.execute("""
            SELECT 1 FROM libraries WHERE id = %s AND media_type = %s AND is_adult = %s
        """, (library_id, *_media_tab(db_type))).fetchone() is not None


def scan_failure_reports(db_type, library_id, job_id=None):
    media_type, adult = _media_tab(db_type)
    with connection() as conn:
        rows = conn.execute(_SELECT + """
            WHERE job.kind = 'library_scan' AND job.status IN ('failed', 'cancelled')
              AND job.finished_at IS NOT NULL AND job.hidden_at IS NULL
              AND job.library_id = %(library)s AND library.media_type = %(media_type)s AND library.is_adult = %(adult)s
              AND (%(id)s::bigint IS NULL OR job.id = %(id)s)
              AND NOT EXISTS (
                  SELECT 1 FROM settings
                  WHERE setting_key = %(hidden_prefix)s || job.id::text
              )
            ORDER BY job.finished_at DESC, job.id DESC LIMIT 50
        """, {
            "library": library_id, "media_type": media_type, "adult": adult,
            "id": job_id, "hidden_prefix": f"scan_report_hidden:{db_type}:{library_id}:",
        }).fetchall()
    return [
        {
            "filename": f"task-{db_type}-{library_id}-{row['id']}.json",
            "timestamp": row["finished_at"].isoformat(),
            "errors_count": 1,
            "kind": "task_interruption",
            **({"errors": [{
                "filename": f"#{row['id']}", "error_type": row["status"],
                "message": _failure(row), "file_path": "", "status": row["status"],
            }]} if job_id is not None else {}),
        }
        for row in rows
    ]


def hide_scan_failure_report(db_type, library_id, job_id):
    if not scan_failure_reports(db_type, library_id, job_id):
        return False
    with connection() as conn:
        conn.execute("""
            INSERT INTO settings (setting_key, value) VALUES (%s, 'true'::jsonb)
            ON CONFLICT (setting_key) DO NOTHING
        """, (f"scan_report_hidden:{db_type}:{library_id}:{job_id}",))
    return True
