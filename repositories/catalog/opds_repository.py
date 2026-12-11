"""Acquisition search in the authorized PostgreSQL book catalog."""

from repositories.catalog import browsing_repository as browsing
from repositories.catalog.connection import connection


ACQUISITION_FORMATS = ("cbz", "zip", "epub", "pdf", "txt")


def search_books(user_id, db_type, query, *, limit, offset):
    if len(query) > 512 or "\x00" in query or not 0 <= offset <= browsing._MAX_ID:
        raise ValueError("invalid OPDS search or offset")
    params = browsing._parameters(user_id, db_type, None)
    params.update(query=query.strip(), formats=list(ACQUISITION_FORMATS), fetch=limit + 1, offset=offset)
    with connection() as conn:
        rows = conn.execute(
            browsing._catalog_ctes() + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            SELECT book_rows.id, book_rows.title, book_rows.title_alias, book_rows.metadata_title,
                   book_rows.description, book_rows.author, book_rows.file_format, book_rows.total_pages,
                   book_rows.hide_cover, book_rows.hide_title
            FROM editions AS edition JOIN book_rows ON {browsing._EDITION_JOIN}
            WHERE book_rows.file_format = ANY(%(formats)s) AND NOT book_rows.hide_title
              AND strpos(lower(concat_ws(' ', book_rows.title, book_rows.title_alias,
                         book_rows.metadata_title, book_rows.series_name, book_rows.series_alias,
                         book_rows.author, book_rows.file_name)), lower(%(query)s)) > 0
            ORDER BY book_rows.created_at DESC, book_rows.id DESC
            LIMIT %(fetch)s OFFSET %(offset)s
            """,
            params,
        ).fetchall()
    return rows[:limit], len(rows) > limit

_FAVORITE_SCOPE = """
    AND item.id IN (
        WITH anchors AS MATERIALIZED (
            SELECT DISTINCT favorite_item.library_id, favorite_item.series_id,
                   CASE WHEN favorite_item.series_id IS NULL THEN favorite_item.id END AS standalone_id
            FROM user_favorites AS favorite
            JOIN catalog_items AS favorite_item ON favorite_item.id = favorite.item_id
            JOIN accessible_libraries AS library ON library.id = favorite_item.library_id
            WHERE favorite.user_id = %(user_id)s AND favorite_item.deleted_at IS NULL
        )
        SELECT standalone_id FROM anchors WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id FROM anchors
        JOIN catalog_items AS sibling ON sibling.series_id = anchors.series_id
                                     AND sibling.library_id = anchors.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""


def favorite_books(user_id, db_type, *, limit, offset):
    if not 1 <= limit <= 200 or not 0 <= offset <= browsing._MAX_ID:
        raise ValueError("invalid OPDS favorites pagination")
    params = browsing._parameters(user_id, db_type, None)
    params.update(formats=list(ACQUISITION_FORMATS), fetch=limit + 1, offset=offset)
    with connection() as conn:
        rows = conn.execute(
            browsing._catalog_ctes(_FAVORITE_SCOPE) + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            SELECT book_rows.id, book_rows.title, book_rows.title_alias, book_rows.metadata_title,
                   book_rows.description, book_rows.author, book_rows.file_format, book_rows.total_pages,
                   book_rows.hide_cover, book_rows.hide_title
            FROM editions AS edition JOIN book_rows ON {browsing._EDITION_JOIN}
            WHERE book_rows.is_favorite AND book_rows.file_format = ANY(%(formats)s)
            ORDER BY book_rows.created_at DESC, book_rows.id DESC
            LIMIT %(fetch)s OFFSET %(offset)s
            """,
            params,
        ).fetchall()
    return rows[:limit], len(rows) > limit
