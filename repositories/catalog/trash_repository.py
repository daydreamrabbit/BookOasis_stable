"""List or purge native catalog rows that are already in the trash."""

from repositories.catalog.connection import connection


_SCOPE = """
    FROM catalog_items AS item
    JOIN libraries AS library ON library.id = item.library_id AND library.status = 'active'
    JOIN library_sources AS source ON source.id = item.source_id AND source.enabled
    WHERE item.deleted_at IS NOT NULL AND item.media_type = %(media_type)s
      AND library.is_adult = %(adult)s
"""


def _filters(db_type, *, library_id=None, book_ids=None):
    return {
        "media_type": "book" if db_type in ("general", "adult") else db_type,
        "adult": db_type == "adult", "library_id": library_id, "ids": book_ids,
    }


class TrashRepository:
    @staticmethod
    def get_counts_by_library(db_type):
        with connection() as conn:
            rows = conn.execute("SELECT item.library_id, COUNT(*) AS count" + _SCOPE + """
                GROUP BY item.library_id
            """, _filters(db_type)).fetchall()
        return {row["library_id"]: row["count"] for row in rows}

    @staticmethod
    def get_deleted_books(db_type, library_id=None):
        with connection() as conn:
            rows = conn.execute("""
                SELECT item.id, item.title, item.relative_path, item.deleted_at, item.library_id,
                       library.name AS library_name, source.root_path
            """ + _SCOPE + """
                AND (%(library_id)s::bigint IS NULL OR item.library_id = %(library_id)s)
                ORDER BY item.deleted_at DESC, item.id DESC
            """, _filters(db_type, library_id=library_id)).fetchall()
        return [{
            "id": row["id"], "title": row["title"], "library_id": row["library_id"],
            "library_name": row["library_name"], "deleted_at": row["deleted_at"].isoformat(),
            "file_path": row["root_path"].rstrip("/\\") + "/" + row["relative_path"],
        } for row in rows]

    @staticmethod
    def restore_books(db_type, book_ids, *, source_exists):
        with connection() as conn:
            filters = _filters(db_type, book_ids=book_ids)
            conn.execute("""
                SELECT library.id FROM libraries AS library
                JOIN library_sources AS source ON source.library_id = library.id AND source.enabled
                WHERE library.status = 'active' AND library.is_adult = %(adult)s AND EXISTS (
                    SELECT 1 FROM catalog_items AS item
                    WHERE item.source_id = source.id AND item.media_type = %(media_type)s
                      AND item.deleted_at IS NOT NULL AND item.id = ANY(%(ids)s)
                )
                ORDER BY library.id, source.id FOR SHARE OF library, source
            """, filters)
            rows = conn.execute("""
                SELECT item.id, item.relative_path, item.media_type, source.source_type,
                       source.root_path AS source_root,
                       (SELECT file_format FROM book_details WHERE item_id = item.id) AS file_format
            """ + _SCOPE + """
                AND item.id = ANY(%(ids)s) ORDER BY item.id
                FOR UPDATE OF item
            """, filters).fetchall()
            if any(not source_exists(row) for row in rows):
                return None
            if not rows:
                return 0
            return conn.execute("""
                UPDATE catalog_items
                SET deleted_at = NULL, scan_missing = FALSE, updated_at = clock_timestamp()
                WHERE id = ANY(%s)
            """, ([row["id"] for row in rows],)).rowcount

    @staticmethod
    def empty_trash(db_type, library_id=None, book_ids=None):
        with connection() as conn:
            return conn.execute("""
                DELETE FROM catalog_items AS target
                USING libraries AS library, library_sources AS source
                WHERE target.library_id = library.id AND target.source_id = source.id
                  AND library.status = 'active' AND source.enabled
                  AND target.deleted_at IS NOT NULL AND target.media_type = %(media_type)s
                  AND library.is_adult = %(adult)s
                  AND (%(library_id)s::bigint IS NULL OR target.library_id = %(library_id)s)
                  AND (%(ids)s::bigint[] IS NULL OR target.id = ANY(%(ids)s))
            """, _filters(db_type, library_id=library_id, book_ids=book_ids)).rowcount
