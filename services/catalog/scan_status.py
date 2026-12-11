"""Build the old scan polling payload from visible PostgreSQL library jobs."""

from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection


_VISIBLE_SCANS = _ACCESSIBLE_LIBRARIES + """
, activity AS (
    SELECT job.id, visible.id AS library_id, visible.name AS library_name,
           job.status, job.started_at, job.queued_at, job.finished_at, job.priority,
           CASE WHEN job.status IN ('running', 'pending') THEN job.status ELSE 'recent' END AS bucket
    FROM public.jobs AS job
    JOIN accessible_libraries AS visible ON visible.id = job.library_id
    JOIN public.libraries AS library ON library.id = job.library_id AND NOT library.is_remote
    JOIN public.library_sources AS source
      ON source.id = job.source_id AND source.library_id = job.library_id
      AND source.enabled AND source.source_type = 'local'
    WHERE job.kind = 'library_scan' AND job.hidden_at IS NULL
      AND (
          (job.status = 'pending' AND NOT job.cancel_requested)
          OR (job.status = 'running' AND job.lease_until > statement_timestamp())
          OR (job.status IN ('succeeded', 'failed', 'cancelled')
              AND job.finished_at > statement_timestamp() - interval '10 minutes')
      )
), ranked AS (
    SELECT activity.*,
           count(*) OVER (PARTITION BY bucket) AS bucket_count,
           row_number() OVER (
               PARTITION BY bucket
               ORDER BY priority DESC NULLS LAST,
                        COALESCE(finished_at, '-infinity'::timestamptz) DESC,
                        queued_at, id
           ) AS rank
    FROM activity
)
SELECT id, library_id, library_name, status, started_at, queued_at, finished_at, bucket, bucket_count
FROM ranked
WHERE (bucket = 'running' AND rank = 1)
   OR (bucket = 'pending' AND rank <= 100)
   OR (bucket = 'recent' AND rank <= 10)
ORDER BY bucket, rank
"""


def _public_job(row, tab):
    fields = {
        "id": row["id"],
        "type": "library_scan",
        "status": "completed" if row["status"] == "succeeded" else row["status"],
        "library_name": row["library_name"],
        "kwargs": {"library_id": row["library_id"], "db_type": tab},
    }
    for source, output in (
        ("started_at", "started_at"), ("queued_at", "enqueued_at"), ("finished_at", "finished_at"),
    ):
        if row[source] is not None:
            fields[output] = row[source].isoformat()
    return fields


def get_scan_status(user_id, tab):
    """Return same-tab activity in a single ACL-filtered statement."""
    running = None
    pending = []
    recent = []
    pending_count = 0
    if tab in ("general", "adult", "audiobook", "video"):
        with connection() as conn:
            rows = conn.execute(
                _VISIBLE_SCANS,
                {
                    "user_id": user_id, "media_type": "book" if tab in ("general", "adult") else tab,
                    "library_id": None, "is_adult": tab == "adult",
                },
            ).fetchall()
        for row in rows:
            job = _public_job(row, tab)
            if row["bucket"] == "running":
                running = job
            elif row["bucket"] == "pending":
                pending.append(job)
                pending_count = row["bucket_count"]
            else:
                recent.append(job)

    return {
        "success": True, "is_active": bool(running or pending), "has_running": running is not None,
        "has_pending": bool(pending), "pending_count": pending_count, "tasks": [],
        "system_warnings": [], "problem_cards": [],
        "raw_status": {
            "running": running, "pending": pending, "recent_library_scans": recent,
            "recent_book_scans": [], "metadata_activities": [],
        },
    }
