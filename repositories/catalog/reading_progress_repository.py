"""Transactional book progress for the canonical schema.

Callers authorize library access and normalize viewer positions before writing.
This slice is independent of the legacy Redis transport and application router.
"""

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime

from repositories.catalog.connection import connection
from repositories.progress_write_order import ACTIVITY, BARRIER, ProgressBookGone, number


_RESERVATION_SIZE = 256
_SYNC_FIELDS = "issued_version, reserved_token, applied_version, applied_token"
_POSITION_FIELDS = """
    pages_read, is_completed, last_activity_at, progress_percent, epub_cfi, epub_href,
    epub_spine_index, epub_percent, epub_fingerprint, epub_updated_at
"""


@dataclass(frozen=True)
class BookPosition:
    pages_read: int
    is_completed: bool
    last_activity_at: datetime | None = None
    progress_percent: float | None = None
    epub_cfi: str | None = None
    epub_href: str | None = None
    epub_spine_index: int | None = None
    epub_percent: float | None = None
    epub_fingerprint: str | None = None
    epub_updated_at: datetime | None = None

    def __post_init__(self):
        if self.epub_percent is not None and not 0 <= self.epub_percent <= 100:
            raise ValueError("EPUB progress must be between 0 and 100")


@dataclass(frozen=True)
class QueuedBookSave:
    epoch: int
    sequence: int
    activity: int
    position: BookPosition

    def __post_init__(self):
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("Queued reading progress requires a positive integer sequence")
        if any(type(value) is not int or value < 0 for value in (self.epoch, self.activity)):
            raise ValueError("Queued reading epoch and activity require nonnegative integers")


def _lock_book(conn, user_id, item_id):
    book = conn.execute(
        """
        SELECT details.file_format, details.total_pages
        FROM catalog_items AS item
        JOIN book_details AS details ON details.item_id = item.id
        JOIN users AS account ON account.id = %s AND account.disabled_at IS NULL
        WHERE item.id = %s AND item.deleted_at IS NULL
        FOR SHARE OF item, details
        """,
        (user_id, item_id),
    ).fetchone()
    if book is None:
        raise ProgressBookGone(item_id)
    return book


def _lock_order(conn, user_id, item_id, *, create=True):
    if create:
        conn.execute(
            """
            INSERT INTO reading_progress_sync_state (user_id, item_id)
            VALUES (%s, %s) ON CONFLICT (user_id, item_id) DO NOTHING
            """,
            (user_id, item_id),
        )
    return conn.execute(
        f"""SELECT {_SYNC_FIELDS} FROM reading_progress_sync_state
            WHERE user_id = %s AND item_id = %s FOR UPDATE""",
        (user_id, item_id),
    ).fetchone()


def _accepts(order, save):
    return bool(
        order
        and save.epoch == number(order["reserved_token"], BARRIER)
        and order["applied_version"] < save.sequence <= order["issued_version"]
    )


def _barrier(conn, user_id, item_id, order):
    version = max(order["issued_version"], order["applied_version"]) + 1
    conn.execute(
        """UPDATE reading_progress_sync_state
           SET issued_version = %s, applied_version = %s, reserved_token = %s,
               applied_token = %s, payload_hash = NULL
           WHERE user_id = %s AND item_id = %s""",
        (version, version, BARRIER + str(version), ACTIVITY + "0", user_id, item_id),
    )


def _get_position(conn, user_id, item_id):
    return conn.execute(
        f"""
        SELECT {_POSITION_FIELDS}
        FROM user_item_progress AS progress
        WHERE progress.user_id = %s AND progress.item_id = %s AND progress.media_type = 'book'
          AND EXISTS (SELECT 1 FROM catalog_items AS item
                      WHERE item.id = progress.item_id AND item.deleted_at IS NULL)
          AND EXISTS (SELECT 1 FROM users AS account
                      WHERE account.id = progress.user_id AND account.disabled_at IS NULL)
        """,
        (user_id, item_id),
    ).fetchone()


def _write_position(conn, user_id, item_id, position, activity_date, delta):
    values = dict(asdict(position), user_id=user_id, item_id=item_id, is_completed=bool(position.is_completed))
    conn.execute(
        """
        INSERT INTO user_item_progress AS progress
            (user_id, item_id, media_type, pages_read, is_completed, last_activity_at, progress_percent,
             epub_cfi, epub_href, epub_spine_index, epub_percent, epub_fingerprint, epub_updated_at)
        VALUES
            (%(user_id)s, %(item_id)s, 'book', %(pages_read)s, %(is_completed)s,
             COALESCE(%(last_activity_at)s, clock_timestamp()), %(progress_percent)s,
             %(epub_cfi)s, %(epub_href)s, %(epub_spine_index)s, %(epub_percent)s,
             %(epub_fingerprint)s, %(epub_updated_at)s)
        ON CONFLICT (user_id, item_id) DO UPDATE SET
            pages_read = EXCLUDED.pages_read,
            is_completed = progress.is_completed OR EXCLUDED.is_completed,
            last_activity_at = EXCLUDED.last_activity_at,
            progress_percent = EXCLUDED.progress_percent,
            epub_cfi = EXCLUDED.epub_cfi,
            epub_href = EXCLUDED.epub_href,
            epub_spine_index = EXCLUDED.epub_spine_index,
            epub_percent = EXCLUDED.epub_percent,
            epub_fingerprint = EXCLUDED.epub_fingerprint,
            epub_updated_at = EXCLUDED.epub_updated_at,
            updated_at = clock_timestamp()
        """,
        values,
    )
    # The legacy reader counts one minute for each committed forward progress event.
    if delta > 0:
        conn.execute(
            """
            INSERT INTO daily_item_activity AS activity
                (user_id, item_id, media_type, activity_date, pages_read, reading_seconds)
            VALUES (%s, %s, 'book', %s, %s, 60)
            ON CONFLICT (user_id, item_id, activity_date) DO UPDATE
            SET pages_read = activity.pages_read + EXCLUDED.pages_read,
                reading_seconds = activity.reading_seconds + EXCLUDED.reading_seconds
            """,
            (user_id, item_id, activity_date, delta),
        )


class ReadingProgressRepository:
    """Book progress scoped to a trusted account ID and canonical catalog item ID."""

    @staticmethod
    def get(user_id, item_id):
        with connection() as conn:
            return _get_position(conn, user_id, item_id)

    @staticmethod
    def get_state(user_id, item_id):
        """Return an atomic snapshot of the bookmark and epoch, even after an unread reset."""
        with connection() as conn:
            state = conn.execute(
                f"""
                SELECT details.file_format, details.total_pages, progress.user_id IS NOT NULL AS has_position,
                       order_state.reserved_token, order_state.applied_token,
                       COALESCE(order_state.issued_version, 0) AS issued_version,
                       COALESCE(order_state.applied_version, 0) AS applied_version,
                       {_POSITION_FIELDS}
                FROM book_details AS details
                JOIN catalog_items AS item ON item.id = details.item_id AND item.deleted_at IS NULL
                JOIN users AS account ON account.id = %s AND account.disabled_at IS NULL
                LEFT JOIN user_item_progress AS progress ON progress.item_id = item.id
                    AND progress.user_id = account.id AND progress.media_type = 'book'
                LEFT JOIN reading_progress_sync_state AS order_state
                    ON order_state.user_id = account.id AND order_state.item_id = item.id
                WHERE item.id = %s
                """,
                (user_id, item_id),
            ).fetchone()
        if state is not None:
            state["epoch"] = number(state["reserved_token"], BARRIER)
        return state

    @staticmethod
    def reserve(user_id, item_id, epoch):
        """Reserve one disjoint block of sequences and return the latest saved position."""
        with connection() as conn:
            _lock_book(conn, user_id, item_id)
            order = _lock_order(conn, user_id, item_id, create=epoch == 0)
            if order is None or epoch != number(order["reserved_token"], BARRIER):
                return None
            first = max(order["issued_version"], order["applied_version"]) + 1
            last = first + _RESERVATION_SIZE - 1
            conn.execute(
                """UPDATE reading_progress_sync_state SET issued_version = %s
                   WHERE user_id = %s AND item_id = %s""",
                (last, user_id, item_id),
            )
            position = _get_position(conn, user_id, item_id) or {}
            return (first, last), {**order, **position}

    @staticmethod
    def save_queued(user_id, item_id, save: QueuedBookSave, *, activity_date: date):
        """Commit the latest reserved position and count each cumulative page delta once."""
        with connection() as conn:
            _lock_book(conn, user_id, item_id)
            order = _lock_order(conn, user_id, item_id, create=False)
            if not _accepts(order, save):
                return False
            already_counted = number(order["applied_token"], ACTIVITY)
            total = max(already_counted, save.activity)
            conn.execute(
                """UPDATE reading_progress_sync_state
                   SET applied_version = %s, applied_token = %s, payload_hash = NULL
                   WHERE user_id = %s AND item_id = %s""",
                (save.sequence, ACTIVITY + str(total), user_id, item_id),
            )
            _write_position(conn, user_id, item_id, save.position, activity_date, total - already_counted)
            return True

    @staticmethod
    def save_direct(user_id, item_id, position: BookPosition, *, activity_date: date,
                    expected_epoch=None, pending: QueuedBookSave | None = None):
        """Save immediately, fence delayed queue callbacks and carry unflushed reader activity."""
        with connection() as conn:
            _lock_book(conn, user_id, item_id)
            order = _lock_order(conn, user_id, item_id, create=expected_epoch in (None, 0))
            if order is None or (
                expected_epoch is not None and expected_epoch != number(order["reserved_token"], BARRIER)
            ):
                return False
            previous = _get_position(conn, user_id, item_id) or {}
            prior_pages = previous.get("pages_read") or 0
            carry = 0
            if pending is not None and _accepts(order, pending):
                prior_pages = pending.position.pages_read
                carry = max(0, pending.activity - number(order["applied_token"], ACTIVITY))
                if pending.position.is_completed:
                    position = replace(position, is_completed=True)
            _barrier(conn, user_id, item_id, order)
            delta = carry + max(0, position.pages_read - prior_pages)
            _write_position(conn, user_id, item_id, position, activity_date, delta)
            return True

    @staticmethod
    def mark_read(user_id, item_id, *, when: datetime):
        """Explicitly complete a book without recording new reading activity."""
        with connection() as conn:
            book = _lock_book(conn, user_id, item_id)
            order = _lock_order(conn, user_id, item_id)
            epub = book["file_format"].lower() == "epub"
            position = BookPosition(
                pages_read=100 if epub else max(1, book["total_pages"]),
                is_completed=True,
                last_activity_at=when,
                progress_percent=100,
                epub_percent=100 if epub else None,
                epub_updated_at=when if epub else None,
            )
            _barrier(conn, user_id, item_id, order)
            _write_position(conn, user_id, item_id, position, when.date(), 0)

    @staticmethod
    def mark_unread(user_id, item_id):
        """Clear reading progress and TTS positions, preserving bookmarks and voice preferences."""
        with connection() as conn:
            _lock_book(conn, user_id, item_id)
            order = _lock_order(conn, user_id, item_id)
            _barrier(conn, user_id, item_id, order)
            conn.execute(
                "DELETE FROM user_item_progress WHERE user_id = %s AND item_id = %s", (user_id, item_id),
            )
            conn.execute(
                "DELETE FROM daily_item_activity WHERE user_id = %s AND item_id = %s", (user_id, item_id),
            )
            conn.execute(
                """
                UPDATE tts_progress SET
                    listen_chapter = NULL, listen_offset = NULL, listen_text_len = NULL,
                    listen_anchor = NULL, listen_updated_ms = NULL,
                    read_chapter = NULL, read_offset = NULL, read_text_len = NULL,
                    read_anchor = NULL, read_updated_ms = NULL
                WHERE user_id = %s AND item_id = %s
                """,
                (user_id, item_id),
            )
