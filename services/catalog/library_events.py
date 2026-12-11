"""Bounded library invalidations from committed PostgreSQL scan activity."""

from hashlib import blake2s
import json
import logging
import time

from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection
from services.library_events import LIBRARY_EVENT_RETRY_SECONDS


_TABS = ("general", "adult", "audiobook", "video")
_POLL_INTERVAL_SECONDS = 15
_STREAM_SECONDS = 180
_LOGGER = logging.getLogger(__name__)

_LATEST_VISIBLE_SCANS = _ACCESSIBLE_LIBRARIES + """
, book_tabs(tab, is_adult) AS (VALUES ('general', FALSE), ('adult', TRUE))
SELECT scope.tab, completed.id, completed.finished_at
FROM book_tabs AS scope
CROSS JOIN LATERAL (
    SELECT job.id, job.finished_at
    FROM jobs AS job
    JOIN accessible_libraries AS visible
      ON visible.id = job.library_id AND visible.is_adult = scope.is_adult
    JOIN libraries AS library ON library.id = job.library_id AND NOT library.is_remote
    JOIN library_sources AS source
      ON source.id = job.source_id AND source.library_id = job.library_id
      AND source.enabled AND source.source_type = 'local'
    WHERE job.kind = 'library_scan' AND job.hidden_at IS NULL AND job.finished_at IS NOT NULL
      AND (%(section_id)s::bigint IS NULL OR visible.section_id = %(section_id)s)
      AND (
          job.status = 'succeeded'
          OR (job.status IN ('failed', 'cancelled', 'interrupted') AND EXISTS (
              SELECT 1 FROM scan_job_folders AS work
              WHERE work.job_id = job.id AND work.source_id = job.source_id
          ))
      )
    ORDER BY job.finished_at DESC, job.id
    LIMIT 1
) AS completed
WHERE (%(tab)s::text IS NULL OR scope.tab = %(tab)s)
"""


def library_revisions(user_id, *, tab=None, section_id=None):
    """Return opaque revisions for visible native scans and the requested scope."""
    if tab is not None and tab not in _TABS:
        raise ValueError("invalid media tab")
    revisions = dict.fromkeys((tab,) if tab is not None else _TABS, "")
    if tab in ("audiobook", "video"):
        return revisions
    with connection(wait_timeout=2) as conn:
        conn.execute("SET LOCAL statement_timeout = '2s'")
        rows = conn.execute(
            _LATEST_VISIBLE_SCANS,
            {
                "user_id": user_id, "media_type": "book", "library_id": None,
                "is_adult": None, "tab": tab, "section_id": section_id,
            },
        ).fetchall()
    for row in rows:
        revision = f'{row["id"]}:{row["finished_at"].isoformat()}'
        revisions[row["tab"]] = blake2s(revision.encode("utf-8"), digest_size=12).hexdigest()
    return revisions


def library_event_stream(user_id, initial_revisions, *, tab=None, section_id=None):
    """Yield the existing EventSource protocol without retaining a DB connection."""
    previous = initial_revisions
    yield (
        f"retry: {LIBRARY_EVENT_RETRY_SECONDS * 1000}\nevent: snapshot\ndata: "
        + json.dumps(previous) + "\n\n"
    )
    deadline = time.monotonic() + _STREAM_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
        if time.monotonic() >= deadline:
            break
        try:
            current = library_revisions(user_id, tab=tab, section_id=section_id)
        except Exception as error:
            _LOGGER.warning("PostgreSQL library events unavailable (%s)", type(error).__name__)
            return
        changed = {kind: update for kind, update in current.items() if previous.get(kind) != update}
        previous = current
        if not changed:
            yield ": keepalive\n\n"
        for kind, revision in changed.items():
            yield "event: changed\ndata: " + json.dumps({"type": kind, "revision": revision}) + "\n\n"
