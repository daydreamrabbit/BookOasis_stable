"""Metadata previews and copies limited to editions in the reader's native catalog."""

from api.catalog.playable_media import cover_url
from repositories.catalog import browsing_repository as browsing
from repositories.catalog import playable_media_repository as playable
from repositories.catalog.connection import connection


_SUMMARY = "description IS NOT NULL AND btrim(description) NOT IN ('', '등록된 설명이 없습니다.')"
_BOOK_TABS = ("general", "adult")
_MATCH_BOOK_NAME = """
    AND NOT library.hide_title AND (
        (item.series_id IS NULL AND strpos(lower(item.title), lower(%(name)s)) > 0)
        OR EXISTS (
            SELECT 1 FROM series AS named WHERE named.id = item.series_id AND named.library_id = item.library_id
              AND strpos(lower(named.title), lower(%(name)s)) > 0
        )
    )
"""
_COPY_SCOPE = """
    AND NOT library.hide_title AND (
        item.id = %(source)s
        OR (item.series_id IS NOT NULL AND item.series_id = (
            SELECT anchor.series_id FROM catalog_items AS anchor WHERE anchor.id = %(source)s
        ))
        OR (library.id = %(target_library)s AND (
            (item.series_id IS NULL AND item.title = %(name)s)
            OR EXISTS (
                SELECT 1 FROM series AS named
                WHERE named.id = item.series_id AND named.library_id = item.library_id AND named.title = %(name)s
            )
        ))
    )
"""


def _visible_books(scope):
    return browsing._catalog_ctes(scope) + f"""
    , editions AS ({browsing._VISIBLE_EDITIONS})
    , visible_books AS (
        SELECT book_rows.* FROM book_rows JOIN editions AS edition ON {browsing._EDITION_JOIN}
    )
    """


def get_previews(user_id, db_type, name):
    with connection() as conn:
        if db_type in _BOOK_TABS:
            rows = conn.execute(
                _visible_books(_MATCH_BOOK_NAME) + f"""
                , candidates AS (
                    SELECT DISTINCT ON (series_name, author, publisher, description)
                           id, series_name, author, publisher, description, hide_cover, cover_image, cover_updated_at
                    FROM visible_books WHERE {_SUMMARY}
                    ORDER BY series_name, author, publisher, description, id
                )
                SELECT * FROM candidates ORDER BY id LIMIT 3
                """,
                {**browsing._parameters(user_id, db_type, None), "name": name},
            ).fetchall()
            return [{
                "id": row["id"], "series_name": row["series_name"], "author": row["author"] or "-",
                "publisher": row["publisher"] or "-", "summary": row["description"],
                "cover_image": browsing._cover(row, db_type),
            } for row in rows]

        rows = conn.execute(
            playable._VISIBLE + f"""
            SELECT id, media_type, title, author, publisher, description, hide_cover
            FROM visible_media WHERE NOT hide_title AND {_SUMMARY}
              AND strpos(lower(concat_ws(' ', title, title_alias)), lower(%(name)s)) > 0
            ORDER BY id LIMIT 3
            """,
            {**playable._params(user_id, db_type), "name": name},
        ).fetchall()
        return [{
            "id": row["id"], "series_name": row["title"], "author": row["author"] or "-",
            "publisher": row["publisher"] or "-", "summary": row["description"],
            "cover_image": "" if row["hide_cover"] else cover_url(row), "can_apply": False,
        } for row in rows]


def copy_metadata(user_id, db_type, target_series, target_library, source_book_id):
    """Copy supported metadata to the active, authorized volumes of the chosen series."""
    with connection() as conn:
        row = conn.execute(
            _visible_books(_COPY_SCOPE) + """
            , source_book AS (
                SELECT author, isbn, publisher, description, link, score FROM visible_books
                WHERE id = %(source)s
            ), target_rows AS (
                SELECT book.id FROM visible_books AS book
                JOIN libraries AS library ON library.id = book.library_id AND library.status = 'active'
                JOIN catalog_items AS item ON item.id = book.id
                JOIN library_sources AS source ON source.id = item.source_id AND source.enabled
                WHERE book.library_id = %(target_library)s AND book.series_name = %(name)s
                FOR SHARE OF library, source
            ), applied AS (
                UPDATE catalog_items AS item
                SET description = source_book.description, metadata_locked = TRUE, updated_at = CURRENT_TIMESTAMP
                FROM target_rows CROSS JOIN source_book
                WHERE item.id = target_rows.id AND item.deleted_at IS NULL
                RETURNING item.id
            ), changed AS (
                UPDATE book_details AS detail
                SET author = source_book.author, isbn = source_book.isbn, publisher = source_book.publisher,
                    link = source_book.link, score = source_book.score
                FROM applied CROSS JOIN source_book
                WHERE detail.item_id = applied.id RETURNING detail.item_id
            )
            SELECT EXISTS (SELECT 1 FROM source_book) AS source, EXISTS (SELECT 1 FROM changed) AS target
            """,
            {**browsing._parameters(user_id, db_type, None), "name": target_series,
             "target_library": target_library, "source": source_book_id},
        ).fetchone()
    if not row["source"]:
        return "source"
    return None if row["target"] else "target"
