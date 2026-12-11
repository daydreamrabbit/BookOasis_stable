"""Persist scanned book facts with stable source identities and worker ownership."""

from dataclasses import dataclass
import json
import math
from pathlib import PureWindowsPath
import posixpath
from typing import Literal

from repositories.catalog.connection import connection


MAX_BOOK_INGEST_BATCH = 500


class BookIngestScopeUnavailable(ValueError):
    """The source cannot accept books in the requested library."""


class BookIngestLeaseLost(RuntimeError):
    """The scanner no longer owns a live job for this source."""


@dataclass(frozen=True)
class ScannedBook:
    relative_path: str
    title: str
    file_format: str
    total_pages: int
    file_mtime: float = 0.0
    file_size: int = 0
    series_title: str | None = None
    series_key: str | None = None  # The source-relative comparison directory.
    author: str | None = None
    genre: str | None = None
    tags: str | None = None
    rating_label: str | None = None
    publisher: str | None = None
    cover_artist: str | None = None
    publication_status: str | None = None


@dataclass(frozen=True)
class BookIngestResult:
    item_id: int
    status: Literal["created", "updated", "unchanged", "deleted"]


def _relative_path(value: str) -> str:
    """Normalize source-relative identity after the scanner has verified containment."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("a relative book file path is required")
    parts = value.replace("\\", "/").split("/")
    if not parts[0] or parts[-1] in ("", ".") or ".." in parts:
        raise ValueError("book path must identify a file within its source")
    normalized = "/".join(part for part in parts if part not in ("", "."))
    if PureWindowsPath(normalized).drive:
        raise ValueError("book path must be relative to its source")
    return normalized


def _folder_path(value: str) -> str:
    return "." if value == "." else _relative_path(value)


def _scanned_text(value):
    if value is None:
        return None
    return value.strip() or None


def _book_record(book, source_id, *, existing_series_id=None):
    path = _relative_path(book.relative_path)
    if not book.title.strip() or not book.file_format.strip():
        raise ValueError("a book title and file format are required")
    if not 0 <= book.total_pages <= 2**31 - 1 or not 0 <= book.file_size <= 2**63 - 1:
        raise ValueError("book page count and file size must fit their nonnegative integer ranges")
    if not math.isfinite(book.file_mtime):
        raise ValueError("book modification time must be finite")

    series_key = None
    if book.series_title is not None or book.series_key is not None:
        if not book.series_title or not book.series_title.strip() or book.series_key is None:
            raise ValueError("a scanned series needs both a title and comparison directory")
        series_key = json.dumps(
            [source_id, _folder_path(book.series_key), book.series_title],
            ensure_ascii=False, separators=(",", ":"),
        )
    genre = _scanned_text(book.genre)
    tags = _scanned_text(book.tags)
    rating_label = _scanned_text(book.rating_label)
    rating_level = None
    if rating_label or genre or tags:
        from services.content_rating_service import ContentRatingService

        # The read path applies the current configured keywords to the raw signals.
        # Persisting that boost would stop a removed keyword from taking effect.
        rating_level = ContentRatingService.compute_effective_level(rating_label, genre, tags, adult_keywords=())
    return {
        "relative_path": path,
        "title": book.title,
        "file_format": book.file_format,
        "total_pages": book.total_pages,
        "file_mtime": book.file_mtime,
        "file_size": book.file_size,
        "series_id": existing_series_id,
        "series_key": series_key,
        "series_title": book.series_title,
        "author": _scanned_text(book.author),
        "publisher": _scanned_text(book.publisher),
        "cover_artist": _scanned_text(book.cover_artist),
        "publication_status": _scanned_text(book.publication_status),
        "genre": genre,
        "tags": tags,
        "rating_label": rating_label,
        "rating_level": rating_level,
    }


def _lock_source(conn, library_id, source_id, *, source_revision=None, media_type="book"):
    local_only = source_revision is not None
    scope = conn.execute("""
        WITH active_library AS MATERIALIZED (
            SELECT id FROM libraries
            WHERE id = %s AND status = 'active' AND media_type = %s
              AND (NOT %s OR NOT is_remote)
            FOR SHARE
        )
        SELECT source.id FROM active_library
        JOIN library_sources AS source ON source.library_id = active_library.id
        WHERE source.id = %s AND source.enabled
          AND (NOT %s OR (source.source_type = 'local' AND source.revision = %s))
        FOR NO KEY UPDATE OF source
    """, (library_id, media_type, local_only, source_id, local_only, source_revision)).fetchone()
    if scope is None:
        raise BookIngestScopeUnavailable("the book library or source is unavailable or its revision changed")


def _require_live_lease(conn, job_id, worker_token, library_id, source_id):
    # The caller holds the job row lock, so this checks the clock after waiting.
    row = conn.execute("""
        SELECT 1 FROM jobs
        WHERE id = %s AND worker_token = %s AND status = 'running' AND kind = 'library_scan'
          AND library_id = %s AND source_id = %s AND NOT cancel_requested
          AND lease_until > clock_timestamp()
    """, (job_id, worker_token, library_id, source_id)).fetchone()
    if row is None:
        raise BookIngestLeaseLost("the scanner job was cancelled, expired, or claimed by another worker")


def _save_books(conn, library_id, source_id, records, *, restore_scan_missing=False, metadata_job_id=None):
    if not records:
        return []
    from psycopg.types.json import Jsonb

    params = {
        "library": library_id, "source": source_id, "books": Jsonb(records), "restore": restore_scan_missing,
    }
    # The source lock serializes same-path imports. Only new paths need a series.
    conn.execute("""
        INSERT INTO series (library_id, series_key, title)
        SELECT DISTINCT %(library)s, input.series_key, input.series_title
        FROM jsonb_to_recordset(%(books)s) AS input(relative_path text, series_key text, series_title text)
        WHERE input.series_key IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM catalog_items AS item
              WHERE item.source_id = %(source)s AND item.relative_path = input.relative_path
          )
        ON CONFLICT (library_id, series_key) DO NOTHING
    """, params)
    result = conn.execute("""
        WITH input AS MATERIALIZED (
            SELECT * FROM jsonb_to_recordset(%(books)s) AS item(
                relative_path text, title text, file_format text, total_pages integer,
                file_mtime double precision, file_size bigint, series_id bigint, series_key text,
                author text, genre text, tags text, rating_label text, rating_level smallint,
                publisher text, cover_artist text, publication_status text
            )
        ),
        existing AS MATERIALIZED (
            SELECT item.id, item.relative_path, item.deleted_at, item.scan_missing
            FROM catalog_items AS item JOIN input USING (relative_path)
            WHERE item.source_id = %(source)s
            ORDER BY item.id
            FOR UPDATE OF item
        ),
        inserted AS (
            INSERT INTO catalog_items (
                library_id, source_id, media_type, series_id, relative_path, title, rating_level
            )
            SELECT %(library)s, %(source)s, 'book', coalesce(input.series_id, series.id),
                   input.relative_path, input.title, input.rating_level
            FROM input LEFT JOIN existing USING (relative_path)
            LEFT JOIN series ON series.library_id = %(library)s AND series.series_key = input.series_key
            WHERE existing.id IS NULL
            RETURNING id, relative_path
        ),
        inserted_details AS (
            INSERT INTO book_details (
                item_id, file_format, total_pages, file_mtime, file_size, author, genre, tags, rating_label,
                publisher, cover_artist, publication_status
            )
            SELECT inserted.id, input.file_format, input.total_pages, input.file_mtime, input.file_size,
                   input.author, input.genre, input.tags, input.rating_label,
                   input.publisher, input.cover_artist, input.publication_status
            FROM inserted JOIN input USING (relative_path)
            RETURNING item_id
        ),
        changed_details AS (
            UPDATE book_details AS detail
            SET (file_format, total_pages, file_mtime, file_size) =
                (input.file_format, input.total_pages, input.file_mtime, input.file_size)
            FROM input JOIN existing USING (relative_path)
            WHERE detail.item_id = existing.id
              AND (existing.deleted_at IS NULL OR (%(restore)s AND existing.scan_missing))
              AND (detail.file_format, detail.total_pages, detail.file_mtime, detail.file_size)
                  IS DISTINCT FROM (input.file_format, input.total_pages, input.file_mtime, input.file_size)
            RETURNING detail.item_id
        ),
        stale_offsets AS (
            DELETE FROM book_offsets AS offset_data USING changed_details
            WHERE offset_data.item_id = changed_details.item_id
        ),
        touched AS (
            UPDATE catalog_items AS item
            SET updated_at = CURRENT_TIMESTAMP,
                deleted_at = NULL,
                scan_missing = FALSE,
                rating_level = CASE WHEN item.metadata_locked THEN item.rating_level
                                    ELSE greatest(item.rating_level, input.rating_level) END
            FROM input JOIN existing USING (relative_path)
            LEFT JOIN changed_details ON changed_details.item_id = existing.id
            WHERE item.id = existing.id
              AND (
                  (%(restore)s AND existing.scan_missing)
                  OR (existing.deleted_at IS NULL AND (
                      changed_details.item_id IS NOT NULL OR
                      (NOT item.metadata_locked AND input.rating_level > coalesce(item.rating_level, -1))
                  ))
              )
            RETURNING item.id
        )
        SELECT input.relative_path, coalesce(inserted_details.item_id, existing.id) AS item_id,
               CASE
                   WHEN inserted_details.item_id IS NOT NULL THEN 'created'
                   WHEN detail.item_id IS NULL THEN NULL
                   WHEN touched.id IS NOT NULL THEN 'updated'
                   WHEN existing.deleted_at IS NOT NULL THEN 'deleted'
                   ELSE 'unchanged'
               END AS status
        FROM input
        LEFT JOIN existing USING (relative_path)
        LEFT JOIN inserted USING (relative_path)
        LEFT JOIN inserted_details ON inserted_details.item_id = inserted.id
        LEFT JOIN book_details AS detail ON detail.item_id = existing.id
        LEFT JOIN touched ON touched.id = existing.id
    """, params).fetchall()
    if any(row["status"] is None for row in result):
        raise RuntimeError("an existing catalog item has no book details")
    filled = _fill_scanned_metadata(conn, params, records)
    if metadata_job_id is not None:
        from services.catalog.metadata_history import record_file_metadata

        record_file_metadata(conn, metadata_job_id, library_id, records, result, filled)
    by_path = {
        row["relative_path"]: BookIngestResult(
            row["item_id"], "updated" if row["status"] == "unchanged" and row["item_id"] in filled else row["status"],
        )
        for row in result
    }
    return [by_path[record["relative_path"]] for record in records]


def _fill_scanned_metadata(conn, params, records):
    fields = ("publisher", "cover_artist", "publication_status")
    if not any(any(book[field] for field in fields) for book in records):
        return set()
    # Fill newly supported metadata on existing books without overriding edits
    # or invalidating offsets for an unchanged file.
    return {
        row["item_id"] for row in conn.execute("""
            WITH filled AS (
                UPDATE book_details AS detail
                SET publisher = CASE WHEN input.publisher IS NOT NULL
                                          AND NULLIF(btrim(detail.publisher), '') IS NULL
                                     THEN input.publisher ELSE detail.publisher END,
                    cover_artist = CASE WHEN input.cover_artist IS NOT NULL
                                          AND NULLIF(btrim(detail.cover_artist), '') IS NULL
                                     THEN input.cover_artist ELSE detail.cover_artist END,
                    publication_status = CASE WHEN input.publication_status IS NOT NULL
                                          AND NULLIF(btrim(detail.publication_status), '') IS NULL
                                     THEN input.publication_status ELSE detail.publication_status END
                FROM jsonb_to_recordset(%(books)s) AS input(
                    relative_path text, publisher text, cover_artist text, publication_status text
                )
                JOIN catalog_items AS item ON item.source_id = %(source)s AND item.relative_path = input.relative_path
                WHERE detail.item_id = item.id AND item.deleted_at IS NULL AND NOT item.metadata_locked
                  AND ((input.publisher IS NOT NULL AND NULLIF(btrim(detail.publisher), '') IS NULL)
                    OR (input.cover_artist IS NOT NULL AND NULLIF(btrim(detail.cover_artist), '') IS NULL)
                    OR (input.publication_status IS NOT NULL AND NULLIF(btrim(detail.publication_status), '') IS NULL))
                RETURNING detail.item_id
            )
            UPDATE catalog_items AS item SET updated_at = CURRENT_TIMESTAMP
            FROM filled WHERE item.id = filled.item_id
            RETURNING filled.item_id
        """, params).fetchall()
    }


_UNSEEN_LOCAL_ITEMS = """
    FROM catalog_items AS item
    JOIN book_details AS detail ON detail.item_id = item.id
    LEFT JOIN pg_temp.scan_seen_items AS observed ON observed.item_id = item.id
    WHERE item.library_id = %s AND item.source_id = %s
      AND item.deleted_at IS NULL AND observed.item_id IS NULL
"""


def _reconcile_scan_items(conn, library_id, source_id, observed, previous_count, db_type, is_missing):
    """Soft-delete only verified missing paths after complete, nonempty enumeration."""
    from services.scan_problem_service import is_mass_missing

    conn.execute("CREATE TEMP TABLE scan_seen_items (item_id BIGINT PRIMARY KEY) ON COMMIT DROP")
    observed.seek(0)
    with conn.cursor().copy("COPY pg_temp.scan_seen_items (item_id) FROM STDIN") as copy:
        while chunk := observed.read(128 * 1024):
            copy.write(chunk)
    conn.execute("ANALYZE pg_temp.scan_seen_items")
    scope = (library_id, source_id)
    unobserved = conn.execute(
        "SELECT count(*) AS total" + _UNSEEN_LOCAL_ITEMS, scope,
    ).fetchone()["total"]
    if is_mass_missing(db_type, library_id, unobserved, previous_count):
        return "missing_held"
    if not unobserved:
        return "succeeded"
    with conn.cursor(name="scan_missing_candidates") as rows:
        rows.execute("SELECT item.id, item.relative_path, detail.file_format" + _UNSEEN_LOCAL_ITEMS, scope)
        while batch := rows.fetchmany(MAX_BOOK_INGEST_BATCH):
            missing_ids = [row["id"] for row in batch if is_missing(row["relative_path"], row["file_format"])]
            if missing_ids:
                conn.execute("""
                    UPDATE catalog_items
                    SET deleted_at = CURRENT_TIMESTAMP, scan_missing = TRUE, updated_at = CURRENT_TIMESTAMP
                    WHERE library_id = %s AND source_id = %s AND deleted_at IS NULL AND id = ANY(%s)
                """, (*scope, missing_ids))
    return "succeeded"


class BookIngestRepository:
    def ingest_book(
        self,
        library_id: int,
        source_id: int,
        *,
        relative_path: str,
        title: str,
        file_format: str,
        total_pages: int,
        file_mtime: float = 0.0,
        file_size: int = 0,
        series_id: int | None = None,
    ) -> BookIngestResult:
        """Refresh a known source item without changing its metadata or deletion state."""
        book = ScannedBook(relative_path, title, file_format, total_pages, file_mtime, file_size)
        record = _book_record(book, source_id, existing_series_id=series_id)
        with connection() as conn:
            _lock_source(conn, library_id, source_id)
            return _save_books(conn, library_id, source_id, [record])[0]

    def ingest_batch(
        self,
        *,
        job_id: int,
        worker_token: str,
        library_id: int,
        source_id: int,
        source_revision: int,
        books,
        completed_folder: str | None = None,
    ) -> list[BookIngestResult]:
        """Save up to 500 scanned books and optionally checkpoint their folder."""
        if type(source_revision) is not int or source_revision < 0:
            raise ValueError("a valid source revision is required")
        folder = None if completed_folder is None else _folder_path(completed_folder)
        records = []
        paths = set()
        for book in books:
            if len(records) == MAX_BOOK_INGEST_BATCH:
                raise ValueError(f"book ingest accepts at most {MAX_BOOK_INGEST_BATCH} records per batch")
            record = _book_record(book, source_id)
            path = record["relative_path"]
            if path in paths:
                raise ValueError("book ingest batch contains duplicate paths")
            if folder is not None and (posixpath.dirname(path) or ".") != folder:
                raise ValueError("completed folder does not match the book paths")
            records.append(record)
            paths.add(path)

        with connection() as conn:
            _lock_source(conn, library_id, source_id, source_revision=source_revision)
            conn.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
            _require_live_lease(conn, job_id, worker_token, library_id, source_id)
            result = _save_books(conn, library_id, source_id, records, restore_scan_missing=True, metadata_job_id=job_id)
            if folder is not None:
                conn.execute("""
                    INSERT INTO scan_job_folders (job_id, source_id, relative_path)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (job_id, source_id, relative_path) DO NOTHING
                """, (job_id, source_id, folder))
            _require_live_lease(conn, job_id, worker_token, library_id, source_id)
            return result

    def finish_scan(
        self, *, job_id, worker_token, library_id, source_id, source_revision,
        observed, previous_count, db_type, is_missing, root_is_available,
        watch_job=False, reconcile_missing=True,
    ):
        """Commit reconciliation and successful acknowledgement under the same live lease."""
        with connection() as conn:
            _lock_source(conn, library_id, source_id, source_revision=source_revision)
            conn.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
            _require_live_lease(conn, job_id, worker_token, library_id, source_id)
            if watch_job:
                from services.catalog.folder_watch import require_active_watch_job

                require_active_watch_job(conn, job_id, source_id)
            stage = "succeeded"
            if previous_count and reconcile_missing:
                if observed.tell() and root_is_available():
                    stage = _reconcile_scan_items(
                        conn, library_id, source_id, observed, previous_count, db_type, is_missing,
                    )
                    if not root_is_available():
                        raise BookIngestScopeUnavailable("the scan root changed during reconciliation")
                elif not observed.tell():
                    stage = "empty_held"
                else:
                    stage = "missing_held"
            _require_live_lease(conn, job_id, worker_token, library_id, source_id)
            conn.execute("""
                UPDATE jobs
                SET status = 'succeeded', stage = %s, finished_at = clock_timestamp(),
                    worker_token = NULL, lease_until = NULL, error_message = NULL
                WHERE id = %s
            """, (stage, job_id))
            return "succeeded"
