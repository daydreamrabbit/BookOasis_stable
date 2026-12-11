"""Bounded admin history for metadata actually committed by local book scans."""

from psycopg.types.json import Jsonb

from repositories.catalog.connection import connection


_ENTRY_LIMIT = 200
_PAGE = 50
_FIELDS = ("author", "genre", "tags", "rating_label", "publisher", "cover_artist", "publication_status")

_RUNS = """
    WITH reported AS (
        SELECT run.id::text AS id, run.id AS native_id, run.library_id,
               CASE WHEN library.media_type IN ('audiobook', 'video') THEN library.media_type::text
                    WHEN library.is_adult THEN 'adult' ELSE 'general' END AS db_type,
               COALESCE(run.library_name_snapshot, library.name, '') AS library_name,
               extract(epoch FROM run.started_at)::double precision AS started,
               extract(epoch FROM GREATEST(run.updated_at, job.finished_at))::double precision AS updated,
               CASE WHEN run.status <> 'running' THEN run.status
                    WHEN job.status = 'succeeded' THEN 'completed'
                    WHEN job.status IN ('failed', 'cancelled') THEN 'failed'
                    WHEN job.id IS NULL AND run.updated_at < clock_timestamp() - interval '24 hours' THEN 'interrupted'
                    ELSE 'running' END AS status,
               COALESCE((summary.details->>'applied')::bigint, 0) AS applied,
               CASE WHEN run.plugin_id IS NULL THEN 'local_file' ELSE run.plugin_id END AS source,
               ''::text AS current_title
        FROM metadata_runs AS run
        LEFT JOIN jobs AS job ON job.id = run.job_id
        LEFT JOIN libraries AS library ON library.id = run.library_id
        LEFT JOIN LATERAL (
            SELECT details FROM metadata_run_entries
            WHERE run_id = run.id AND event_type = 'summary' ORDER BY id LIMIT 1
        ) AS summary ON TRUE
        WHERE run.hidden_at IS NULL
    ), visible AS (
        SELECT reported.*, applied AS total, applied AS processed, applied AS matched
        FROM reported
        WHERE status = 'running' OR (
            started >= extract(epoch FROM clock_timestamp() - interval '30 days')
            AND native_id IN (
                SELECT native_id FROM reported WHERE status <> 'running'
                ORDER BY started DESC, native_id DESC LIMIT 1000
            )
        )
    )
"""
_RUN_FIELDS = """
    id, library_id, db_type, library_name, started, updated, status, current_title,
    applied, total, processed, matched, source
"""
_LIST_FILTER = """
    FROM visible AS run
    WHERE (%(db_type)s = '' OR run.db_type = %(db_type)s)
      AND (%(status)s = '' OR run.status = %(status)s)
      AND (%(library)s::bigint IS NULL OR run.library_id = %(library)s)
      AND (%(query)s = '' OR EXISTS (
        SELECT 1 FROM metadata_run_entries AS entry
        WHERE entry.run_id = run.native_id AND entry.event_type <> 'summary'
          AND strpos(lower(COALESCE(entry.details->>'title', '')), lower(%(query)s)) > 0
      ))
"""
_ENTRY_FILTER = """
    FROM metadata_run_entries AS entry
    WHERE entry.run_id = %(id)s AND entry.event_type <> 'summary'
      AND (%(status)s = '' OR entry.event_type = %(status)s)
      AND (%(query)s = '' OR strpos(lower(COALESCE(entry.details->>'title', '')), lower(%(query)s)) > 0)
"""


def record_file_metadata(conn, job_id, library_id, records, result_rows, filled):
    """Write history in the same transaction as initial metadata or a verified fill."""
    materials = {row["relative_path"]: row for row in result_rows}
    applied = []
    for record in records:
        result = materials[record["relative_path"]]
        created_with_metadata = result["status"] == "created" and any(record[field] for field in _FIELDS)
        if result["item_id"] in filled or created_with_metadata:
            applied.append({"book_id": result["item_id"], "title": record["title"][:500]})
    if not applied:
        return
    row = conn.execute("""
        SELECT id FROM metadata_runs WHERE job_id = %s AND plugin_id IS NULL ORDER BY id LIMIT 1
    """, (job_id,)).fetchone()
    if row is None:
        row = conn.execute("""
            INSERT INTO metadata_runs (job_id, library_id, library_name_snapshot, status)
            SELECT %s, id, left(name, 200), 'running' FROM libraries WHERE id = %s RETURNING id
        """, (job_id, library_id)).fetchone()
        conn.execute("""
            INSERT INTO metadata_run_entries (run_id, event_type, details)
            VALUES (%s, 'summary', '{"applied": 0}'::jsonb)
        """, (row["id"],))
        _prune_runs(conn)
    run_id = row["id"]
    summary = conn.execute("""
        UPDATE metadata_run_entries
        SET details = jsonb_build_object('applied', (details->>'applied')::bigint + %s)
        WHERE run_id = %s AND event_type = 'summary'
        RETURNING (details->>'applied')::bigint AS applied
    """, (len(applied), run_id)).fetchone()
    already = summary["applied"] - len(applied)
    sample = applied[:max(0, _ENTRY_LIMIT - already)]
    if sample:
        conn.execute("""
            INSERT INTO metadata_run_entries (run_id, item_id, event_type, details)
            SELECT %s, book_id, 'applied',
                   jsonb_build_object('title', title, 'sources', 'local_file', 'book_id', book_id)
            FROM jsonb_to_recordset(%s) AS item(book_id bigint, title text)
        """, (run_id, Jsonb(sample)))
    conn.execute("UPDATE metadata_runs SET updated_at = clock_timestamp() WHERE id = %s", (run_id,))


def _prune_runs(conn):
    conn.execute("""
        WITH finished AS (
            SELECT run.id, run.started_at,
                row_number() OVER (ORDER BY run.started_at DESC, run.id DESC) AS newest
            FROM metadata_runs AS run
            LEFT JOIN jobs AS job ON job.id = run.job_id
            WHERE run.plugin_id IS NULL AND (
                job.status IN ('succeeded', 'failed', 'cancelled')
                OR (job.id IS NULL AND run.updated_at < clock_timestamp() - interval '24 hours')
            )
        )
        DELETE FROM metadata_runs USING finished
        WHERE metadata_runs.id = finished.id
          AND (finished.started_at < clock_timestamp() - interval '30 days' OR finished.newest > 1000)
    """)


def get_history(run_id='', page=1, query='', status='', library_id=None, db_type=''):
    page = max(1, page)
    filters = {
        "id": run_id, "query": str(query)[:200], "status": str(status)[:32], "library": library_id,
        "db_type": db_type, "offset": (page - 1) * _PAGE,
    }
    with connection() as conn:
        if run_id:
            run = conn.execute(_RUNS + "SELECT " + _RUN_FIELDS + " FROM visible WHERE id = %(id)s", filters).fetchone()
            if run is None:
                return None
            filters["id"] = int(run["id"])
            total = conn.execute("SELECT count(*) AS total" + _ENTRY_FILTER, filters).fetchone()["total"]
            rows = conn.execute("""
                SELECT run_id::text, COALESCE(item_id, (details->>'book_id')::bigint) AS book_id,
                       details->>'title' AS title, event_type AS status, details->>'sources' AS sources,
                       COALESCE(details->>'reason', '') AS reason,
                       extract(epoch FROM occurred_at)::double precision AS updated
            """ + _ENTRY_FILTER + """
                ORDER BY occurred_at DESC, id DESC LIMIT 50 OFFSET %(offset)s
            """, filters).fetchall()
            return {
                "run": run, "items": rows, "total": total, "page": page, "page_size": _PAGE,
                "sample_limit": _ENTRY_LIMIT, "sampled": run["applied"] > _ENTRY_LIMIT,
            }
        total = conn.execute(_RUNS + "SELECT count(*) AS total" + _LIST_FILTER, filters).fetchone()["total"]
        rows = conn.execute(_RUNS + "SELECT " + _RUN_FIELDS + _LIST_FILTER + """
            ORDER BY started DESC, native_id DESC LIMIT 50 OFFSET %(offset)s
        """, filters).fetchall()
        libraries = conn.execute(_RUNS + """
            SELECT DISTINCT ON (db_type, library_id) db_type, library_id, library_name
            FROM visible WHERE library_id IS NOT NULL
            ORDER BY db_type, library_id, started DESC, native_id DESC
        """).fetchall()
        return {"items": rows, "total": total, "page": page, "page_size": _PAGE, "libraries": libraries}


def delete_history(run_id):
    with connection() as conn:
        return conn.execute(_RUNS + """
            UPDATE metadata_runs AS run SET hidden_at = clock_timestamp()
            FROM visible
            WHERE run.id = visible.native_id AND run.hidden_at IS NULL AND visible.status <> 'running'
              AND (%(id)s::text IS NULL OR visible.id = %(id)s)
        """, {"id": run_id}).rowcount
