"""Persist local audiobook and video scans without dropping stable part IDs."""

from repositories.catalog.book_ingest_repository import BookIngestScopeUnavailable, _lock_source, _require_live_lease
from repositories.catalog.connection import connection
from services.scan_problem_service import is_mass_missing


def previous_parts(scope, relative_folder):
    with connection() as conn:
        rows = conn.execute("""
            SELECT part.relative_path, part.file_mtime, part.file_size, part.duration_seconds,
                   part.title, part.artist, part.width, part.height, part.container_verified, part.needs_transcode
            FROM catalog_items AS item JOIN media_parts AS part ON part.item_id = item.id
            WHERE item.source_id = %s AND item.relative_path = %s
        """, (scope["source_id"], relative_folder)).fetchall()
    return {row["relative_path"]: row for row in rows}


def _locked_job(conn, scope):
    _lock_source(
        conn, scope["library_id"], scope["source_id"], source_revision=scope["source_revision"],
        media_type=scope["media_type"],
    )
    conn.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (scope["job_id"],)).fetchone()
    _require_live_lease(
        conn, scope["job_id"], scope["worker_token"], scope["library_id"], scope["source_id"],
    )


def save_folder(scope, *, relative_folder, name, parts):
    """Register one album/course; callers pass only fully enumerated folders."""
    with connection() as conn:
        _locked_job(conn, scope)
        item = conn.execute("""
            INSERT INTO catalog_items AS item (library_id, source_id, media_type, title, relative_path)
            VALUES (%(library_id)s, %(source_id)s, %(media_type)s, %(name)s, %(relative_folder)s)
            ON CONFLICT (source_id, relative_path) DO UPDATE
            SET deleted_at = NULL, scan_missing = FALSE, updated_at = CURRENT_TIMESTAMP
            WHERE item.scan_missing
            RETURNING id, deleted_at
        """, {**scope, "name": name, "relative_folder": relative_folder}).fetchone()
        if item is None:
            item = conn.execute("""
                SELECT id, deleted_at FROM catalog_items WHERE source_id = %s AND relative_path = %s
            """, (scope["source_id"], relative_folder)).fetchone()
        if item["deleted_at"] is not None:
            return item["id"], []
        item_id = item["id"]
        if scope["media_type"] == "audiobook":
            conn.execute("""
                INSERT INTO audiobook_details (item_id, folder_name, file_type)
                VALUES (%s, %s, %s)
                ON CONFLICT (item_id) DO UPDATE SET file_type = EXCLUDED.file_type
                WHERE audiobook_details.file_type IS DISTINCT FROM EXCLUDED.file_type
            """, (item_id, name, "single" if len(parts) == 1 else "multi"))
        else:
            conn.execute("""
                INSERT INTO video_details (item_id, folder_name) VALUES (%s, %s) ON CONFLICT DO NOTHING
            """, (item_id, name))
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO media_parts AS part (
                    item_id, media_type, relative_path, position, filename, title, format,
                    file_mtime, file_size, duration_seconds, artist, width, height, needs_transcode,
                    subtitle_path, container_verified
                ) VALUES (
                    %(item_id)s, %(media_type)s, %(relative_path)s, %(position)s, %(filename)s,
                    %(title)s, %(format)s, %(file_mtime)s, %(file_size)s, %(duration_seconds)s,
                    %(artist)s, %(width)s, %(height)s, %(needs_transcode)s, %(subtitle_path)s,
                    %(container_verified)s
                )
                ON CONFLICT (item_id, relative_path) DO UPDATE
                SET position = EXCLUDED.position, file_mtime = EXCLUDED.file_mtime,
                    file_size = EXCLUDED.file_size, duration_seconds = EXCLUDED.duration_seconds,
                    width = EXCLUDED.width, height = EXCLUDED.height, needs_transcode = EXCLUDED.needs_transcode,
                    subtitle_path = EXCLUDED.subtitle_path, container_verified = EXCLUDED.container_verified,
                    unavailable_at = NULL
                WHERE (part.position, part.file_mtime, part.file_size, part.duration_seconds,
                       part.width, part.height, part.needs_transcode, part.subtitle_path,
                       part.container_verified, part.unavailable_at)
                    IS DISTINCT FROM (EXCLUDED.position, EXCLUDED.file_mtime, EXCLUDED.file_size,
                       EXCLUDED.duration_seconds, EXCLUDED.width, EXCLUDED.height, EXCLUDED.needs_transcode,
                       EXCLUDED.subtitle_path, EXCLUDED.container_verified, NULL)
            """, ({**record, "item_id": item_id, "media_type": scope["media_type"]} for record in parts))
        part_ids = conn.execute("""
            SELECT id FROM media_parts WHERE item_id = %s AND relative_path = ANY(%s)
        """, (item_id, [entry["relative_path"] for entry in parts])).fetchall()
        _require_live_lease(
            conn, scope["job_id"], scope["worker_token"], scope["library_id"], scope["source_id"],
        )
        return item_id, [row["id"] for row in part_ids]


_CANDIDATE_ITEMS = """
    FROM catalog_items AS item
    LEFT JOIN pg_temp.scan_seen_media AS seen ON seen.item_id = item.id AND seen.part_id = 0
    WHERE item.source_id = %s AND item.deleted_at IS NULL AND seen.item_id IS NULL
"""

_CANDIDATE_PARTS = """
    FROM catalog_items AS item JOIN media_parts AS part ON part.item_id = item.id
    JOIN pg_temp.scan_seen_media AS album ON album.item_id = item.id AND album.part_id = 0
    LEFT JOIN pg_temp.scan_seen_media AS seen ON seen.item_id = item.id AND seen.part_id = part.id
    WHERE item.source_id = %s AND item.deleted_at IS NULL AND part.unavailable_at IS NULL AND seen.part_id IS NULL
"""


def _reconcile(conn, scope, observed, previous_count, is_missing):
    conn.execute("""
        CREATE TEMP TABLE scan_seen_media (
            item_id BIGINT, part_id BIGINT, PRIMARY KEY (item_id, part_id)
        ) ON COMMIT DROP
    """)
    observed.seek(0)
    with conn.cursor().copy("COPY pg_temp.scan_seen_media FROM STDIN") as copy:
        while chunk := observed.read(128 * 1024):
            copy.write(chunk)
    conn.execute("ANALYZE pg_temp.scan_seen_media")
    source = (scope["source_id"],)
    unobserved = conn.execute("SELECT count(*) AS total" + _CANDIDATE_ITEMS, source).fetchone()["total"]
    if is_mass_missing(scope["media_type"], scope["library_id"], unobserved, previous_count):
        return "missing_held"
    with conn.cursor(name="scan_missing_media_items") as cursor:
        cursor.execute("SELECT item.id, item.relative_path" + _CANDIDATE_ITEMS, source)
        while batch := cursor.fetchmany(200):
            missing = [row["id"] for row in batch if is_missing(row["relative_path"], directory=True)]
            if missing:
                conn.execute("""
                    UPDATE catalog_items SET deleted_at = CURRENT_TIMESTAMP, scan_missing = TRUE,
                                             updated_at = CURRENT_TIMESTAMP
                    WHERE id = ANY(%s) AND deleted_at IS NULL
                """, (missing,))
    with conn.cursor(name="scan_missing_media_parts") as cursor:
        cursor.execute("SELECT part.id, part.relative_path" + _CANDIDATE_PARTS, source)
        while batch := cursor.fetchmany(200):
            missing = [row["id"] for row in batch if is_missing(row["relative_path"], directory=False)]
            if missing:
                conn.execute("""
                    UPDATE media_parts SET unavailable_at = CURRENT_TIMESTAMP
                    WHERE id = ANY(%s) AND unavailable_at IS NULL
                """, (missing,))
    return "succeeded"


def finish_scan(scope, *, observed, previous_count, root_is_available, is_missing):
    with connection() as conn:
        _locked_job(conn, scope)
        stage = "succeeded"
        if previous_count:
            if not observed.tell():
                stage = "empty_held"
            elif root_is_available():
                stage = _reconcile(conn, scope, observed, previous_count, is_missing)
                if not root_is_available():
                    raise BookIngestScopeUnavailable("The media scan root changed during reconciliation")
            else:
                stage = "missing_held"
        _require_live_lease(
            conn, scope["job_id"], scope["worker_token"], scope["library_id"], scope["source_id"],
        )
        conn.execute("""
            UPDATE jobs SET status = 'succeeded', stage = %s, finished_at = clock_timestamp(),
                            worker_token = NULL, lease_until = NULL, error_message = NULL
            WHERE id = %s
        """, (stage, scope["job_id"]))
    return "succeeded"
