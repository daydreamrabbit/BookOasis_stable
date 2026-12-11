"""The browser's PostgreSQL sidebar counts and home overview queries."""

from repositories.catalog import browsing_repository as browsing


def library_counts(user_id, db_type, *, section_id=None):
    """Return visible book and series counts, including accessible empty libraries."""
    params = browsing._parameters(user_id, db_type, None, section_id=section_id)
    with browsing.aggregation_connection() as conn:
        rows = conn.execute(
            browsing._catalog_ctes() + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            , counts AS (
                SELECT library_id, COUNT(*) AS series_count, SUM(book_count)::bigint AS book_count
                FROM editions GROUP BY library_id
            )
            SELECT library.id, COALESCE(counts.series_count, 0) AS series_count,
                   COALESCE(counts.book_count, 0) AS book_count
            FROM accessible_libraries AS library
            LEFT JOIN counts ON counts.library_id = library.id
            WHERE (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
            """,
            params,
        ).fetchall()
    return {
        row["id"]: {"series_count": row["series_count"], "book_count": row["book_count"]}
        for row in rows
    }


def list_totals(user_id, db_type, library_id=None, *, search="", section_id=None, read_filter=""):
    """Count the editions and volumes the corresponding ordinary list can show."""
    params = browsing._list_options(user_id, db_type, library_id, section_id, search, read_filter)
    params.update(favorite_only=False)
    with browsing.aggregation_connection() as conn:
        return conn.execute(
            browsing._catalog_ctes() + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS}{browsing._LIST_FILTERS})
            SELECT COUNT(*) AS total_series_count,
                   COALESCE(SUM(book_count), 0)::bigint AS total_book_count
            FROM editions
            """,
            params,
        ).fetchone()


_RECENT_PAGE_SIZE = 20
_RECENT_SCAN_SIZE = 128
_RECENT_CANDIDATES = """
    , recent_candidates AS MATERIALIZED (
        SELECT item.id, item.library_id, item.series_id, item.created_at
        FROM accessible_libraries AS library
        CROSS JOIN LATERAL (
            SELECT item.id, item.library_id, item.series_id, item.created_at
            FROM catalog_items AS item
            JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
            JOIN book_details AS details ON details.item_id = item.id
            WHERE item.library_id = library.id AND item.deleted_at IS NULL
              AND source.enabled AND source.source_type = ANY(%(source_types)s::text[])
              AND COALESCE(item.rating_level, 0) <= LEAST(library.content_rating_max, 20)
            ORDER BY item.created_at DESC, item.id DESC
            LIMIT %(candidate_limit)s
        ) AS item
        WHERE (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
        ORDER BY item.created_at DESC, item.id DESC
        LIMIT %(candidate_limit)s
    ), candidate_items AS (
        SELECT id FROM recent_candidates WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id
        FROM (SELECT DISTINCT library_id, series_id FROM recent_candidates WHERE series_id IS NOT NULL) AS edition
        JOIN catalog_items AS sibling ON sibling.series_id = edition.series_id AND sibling.library_id = edition.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""


_VISIBLE_RECENT_BOOKS = f"""
    , editions AS ({browsing._VISIBLE_EDITIONS})
    , visible_books AS (
        SELECT book_rows.*
        FROM book_rows JOIN editions AS edition ON {browsing._EDITION_JOIN}
    )
"""


def recently_added(user_id, db_type, *, section_id=None):
    """Return the latest visible volumes for the existing home cards."""
    params = browsing._parameters(user_id, db_type, None, section_id=section_id)
    params.update(candidate_limit=_RECENT_SCAN_SIZE, page_size=_RECENT_PAGE_SIZE)
    with browsing.aggregation_connection() as conn:
        candidates = conn.execute(
            browsing._catalog_ctes(
                " AND item.id IN (SELECT id FROM candidate_items)",
                candidate_ctes=_RECENT_CANDIDATES,
            ) + _VISIBLE_RECENT_BOOKS + """
            SELECT visible_books.*
            FROM recent_candidates AS candidate
            LEFT JOIN visible_books ON visible_books.id = candidate.id
            ORDER BY candidate.created_at DESC, candidate.id DESC
            """,
            params,
        ).fetchall()
        rows = [row for row in candidates if row["id"] is not None]
        if len(candidates) == _RECENT_SCAN_SIZE and len(rows) < _RECENT_PAGE_SIZE:
            # Ratings and edition membership can hide most recent candidates.
            # Use one exact query so sparse visibility cannot cause repeated scans.
            rows = conn.execute(
                browsing._catalog_ctes() + _VISIBLE_RECENT_BOOKS + """
                SELECT * FROM visible_books
                ORDER BY created_at DESC, id DESC
                LIMIT %(page_size)s
                """,
                params,
            ).fetchall()
    return [
        {
            **browsing._book(row, db_type),
            "series_alias": "" if row["hide_title"] else row["series_alias"],
            "genre": "" if row["hide_title"] else browsing._text(row, "genre"),
            "created_at": browsing._date(row["created_at"]),
        }
        for row in rows[:_RECENT_PAGE_SIZE]
    ]
