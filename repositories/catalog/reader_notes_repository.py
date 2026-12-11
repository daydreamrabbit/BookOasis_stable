"""Native storage for private per-volume reader marks."""

from repositories.book_transfer_map import BookGone
from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection


_BOOKMARK_FIELDS = "id, item_id AS book_id, user_id, format, chapter_idx, percent, label, created_at"
_ANNOTATION_FIELDS = """id, item_id AS book_id, user_id, format, chapter_idx, start_offset, end_offset,
    quote, prefix, suffix, color, note, plugin_marker, created_at, updated_at"""

# Record IDs are global in PostgreSQL. Preserve the existing media-bucket and
# owner protection for requests that address a note rather than a book.
_OWNED_RECORD = """
    id = %s AND user_id = %s AND item_id IN (
        SELECT item.id FROM catalog_items AS item
        JOIN libraries AS library ON library.id = item.library_id
        WHERE library.is_adult = %s AND library.media_type = 'book'
    )
"""


def _lock_book(conn, db_type, book_id, user_id, *, exclusive=False):
    lock_mode = "UPDATE" if exclusive else "SHARE"
    row = conn.execute(
        _ACCESSIBLE_LIBRARIES + f"""
        SELECT item.id FROM catalog_items AS item
        JOIN accessible_libraries AS library ON library.id = item.library_id
        JOIN book_details AS detail ON detail.item_id = item.id
        JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
        WHERE item.id = %(book_id)s AND item.deleted_at IS NULL AND source.enabled
        FOR {lock_mode} OF item
        """,
        {"book_id": book_id, "user_id": user_id, "media_type": "book",
         "library_id": None, "is_adult": db_type == "adult"},
    ).fetchone()
    if row is None:
        raise BookGone(book_id)


class BookmarkRepository:
    @staticmethod
    def create_bookmark(db_type, book_id, user_id, format, chapter_idx, percent=0, label=None):
        with connection() as conn:
            # Serialize retrying POSTs for this volume, as the legacy repository does.
            _lock_book(conn, db_type, book_id, user_id, exclusive=True)
            values = (book_id, user_id, format, chapter_idx, percent, label)
            existing = conn.execute(
                """SELECT id FROM epub_bookmarks
                   WHERE item_id = %s AND user_id = %s AND format = %s AND chapter_idx = %s
                     AND percent = %s AND label IS NOT DISTINCT FROM %s
                   ORDER BY id LIMIT 1""", values,
            ).fetchone()
            if existing is not None:
                return existing["id"]
            return conn.execute(
                """INSERT INTO epub_bookmarks (item_id, user_id, format, chapter_idx, percent, label)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""", values,
            ).fetchone()["id"]

    @staticmethod
    def get_book_bookmarks(db_type, book_id, user_id):
        with connection() as conn:
            return conn.execute(
                f"""SELECT {_BOOKMARK_FIELDS} FROM epub_bookmarks
                    WHERE item_id = %s AND user_id = %s
                    ORDER BY chapter_idx, created_at, id""", (book_id, user_id),
            ).fetchall()

    @staticmethod
    def delete_bookmark(db_type, bookmark_id, user_id):
        with connection() as conn:
            return conn.execute(
                f"DELETE FROM epub_bookmarks WHERE {_OWNED_RECORD}",
                (bookmark_id, user_id, db_type == "adult"),
            ).rowcount > 0


class AnnotationRepository:
    @staticmethod
    def create_annotation(db_type, book_id, user_id, format, chapter_idx, start_offset,
                          end_offset, quote, prefix=None, suffix=None, color="#fbbf24", note=None):
        with connection() as conn:
            _lock_book(conn, db_type, book_id, user_id)
            return conn.execute(
                """INSERT INTO book_annotations
                       (item_id, user_id, format, chapter_idx, start_offset, end_offset,
                        quote, prefix, suffix, color, note)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (book_id, user_id, format, chapter_idx, start_offset, end_offset, quote, prefix, suffix, color, note),
            ).fetchone()["id"]

    @staticmethod
    def get_book_annotations(db_type, book_id, user_id):
        with connection() as conn:
            return conn.execute(
                f"""SELECT {_ANNOTATION_FIELDS} FROM book_annotations
                    WHERE item_id = %s AND user_id = %s
                    ORDER BY chapter_idx NULLS FIRST, start_offset, id""", (book_id, user_id),
            ).fetchall()

    @staticmethod
    def get_annotation_by_id(db_type, annotation_id, user_id=None):
        with connection() as conn:
            return conn.execute(
                f"SELECT {_ANNOTATION_FIELDS} FROM book_annotations WHERE {_OWNED_RECORD}",
                (annotation_id, user_id, db_type == "adult"),
            ).fetchone()

    @staticmethod
    def update_annotation(db_type, annotation_id, user_id, color, note):
        with connection() as conn:
            return conn.execute(
                f"UPDATE book_annotations SET color = %s, note = %s, updated_at = now() WHERE {_OWNED_RECORD}",
                (color, note, annotation_id, user_id, db_type == "adult"),
            ).rowcount > 0

    @staticmethod
    def update_plugin_marker(db_type, annotation_id, user_id, marker):
        with connection() as conn:
            return conn.execute(
                f"UPDATE book_annotations SET plugin_marker = %s WHERE {_OWNED_RECORD}",
                (marker or None, annotation_id, user_id, db_type == "adult"),
            ).rowcount > 0

    @staticmethod
    def delete_annotation(db_type, annotation_id, user_id):
        with connection() as conn:
            return conn.execute(
                f"DELETE FROM book_annotations WHERE {_OWNED_RECORD}",
                (annotation_id, user_id, db_type == "adult"),
            ).rowcount > 0


class ImageDrawingRepository:
    @staticmethod
    def get_book_drawings(db_type, book_id, user_id):
        with connection() as conn:
            return conn.execute(
                """SELECT page_key, strokes::text AS strokes_json, updated_at FROM image_drawings
                   WHERE item_id = %s AND user_id = %s ORDER BY page_key""",
                (book_id, user_id),
            ).fetchall()

    @staticmethod
    def save_page_drawing(db_type, book_id, user_id, page_key, strokes_json):
        with connection() as conn:
            _lock_book(conn, db_type, book_id, user_id)
            conn.execute(
                """INSERT INTO image_drawings (item_id, user_id, page_key, strokes)
                   VALUES (%s, %s, %s, %s::jsonb)
                   ON CONFLICT (user_id, item_id, page_key) DO UPDATE
                   SET strokes = excluded.strokes, updated_at = now()""",
                (book_id, user_id, page_key, strokes_json),
            )

    @staticmethod
    def delete_page_drawing(db_type, book_id, user_id, page_key):
        with connection() as conn:
            _lock_book(conn, db_type, book_id, user_id)
            return conn.execute(
                "DELETE FROM image_drawings WHERE item_id = %s AND user_id = %s AND page_key = %s",
                (book_id, user_id, page_key),
            ).rowcount > 0
