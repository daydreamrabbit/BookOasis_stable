"""Native recent reading cards for the current user's visible book editions."""

from repositories.catalog import browsing_repository as browsing
from repositories.catalog.connection import connection
from repositories.catalog.settings_repository import _text_value


_DEFAULT_LIMIT = 30
_MAX_LIMIT = 100
_RECENT_WINDOW_DAYS = 7

# Begin with the current reader's indexed activity, and include each visited
# edition's siblings so ratings and unfinished volumes match ordinary browsing.
_HISTORY_SCOPE = """
    AND item.id IN (
        WITH visited AS MATERIALIZED (
            SELECT DISTINCT anchor.library_id, anchor.series_id,
                   CASE WHEN anchor.series_id IS NULL THEN anchor.id END AS standalone_id
            FROM user_item_progress AS progress
            JOIN catalog_items AS anchor ON anchor.id = progress.item_id
            JOIN accessible_libraries AS allowed ON allowed.id = anchor.library_id
            JOIN library_sources AS anchor_source ON anchor_source.id = anchor.source_id
                                                 AND anchor_source.library_id = anchor.library_id
            WHERE progress.user_id = %(user_id)s AND progress.last_activity_at IS NOT NULL
              AND progress.pages_read > 0 AND anchor.deleted_at IS NULL
              AND anchor_source.enabled AND anchor_source.source_type = 'local'
              AND (%(section_id)s::bigint IS NULL OR allowed.section_id = %(section_id)s)
        )
        SELECT standalone_id FROM visited WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id
        FROM visited
        JOIN catalog_items AS sibling ON sibling.series_id = visited.series_id
                                    AND sibling.library_id = visited.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""

_HISTORY_OPTIONS = """
SELECT (
    SELECT value FROM settings WHERE setting_key = 'RECENT_BOOKS_LIMIT'
) AS row_limit, COALESCE(
    (SELECT value FROM user_settings WHERE user_id = %s AND setting_key = 'HIDE_COMPLETED_IN_HISTORY'),
    (SELECT value FROM settings WHERE setting_key = 'HIDE_COMPLETED_IN_HISTORY')
) AS hide_completed
"""


def _history_limit(value):
    setting = _text_value(value)
    if not setting or not setting.isdecimal():
        return _DEFAULT_LIMIT
    try:
        return max(1, min(int(setting), _MAX_LIMIT))
    except ValueError:
        return _DEFAULT_LIMIT


def _history_card(row, db_type):
    book = browsing._book(row, db_type)
    series_alias = "" if row["hide_title"] else row["series_alias"]
    card = {
        **book,
        "series_alias": series_alias,
        "display_name": series_alias or book["series_name"],
        "representative_book_id": book["id"],
        "representative_title": book["title_alias"] or book["title"],
        "book_count": row["history_book_count"],
        "has_unfinished_siblings": int(row["has_unfinished_siblings"]),
    }
    if row["recent_added_count"]:
        card.update(
            recent_added_count=row["recent_added_count"],
            is_new_series=row["recent_added_count"] == row["edition_book_count"],
            recent_window_days=_RECENT_WINDOW_DAYS,
        )
    return card


def recent_history(user_id, db_type, *, section_id=None):
    """List recent history newest-first, with one card per local book edition."""
    params = browsing._parameters(user_id, db_type, None, section_id=section_id)
    with connection() as conn:
        options = conn.execute(_HISTORY_OPTIONS, (user_id,)).fetchone()
        params.update(
            row_limit=_history_limit(options["row_limit"]),
            hide_completed=_text_value(options["hide_completed"]) == "1",
            window_days=_RECENT_WINDOW_DAYS,
        )
        rows = conn.execute(
            browsing._catalog_ctes(_HISTORY_SCOPE) + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            , edition_state AS (
                SELECT book_rows.library_id, book_rows.series_id, book_rows.standalone_id,
                       COUNT(*) AS edition_book_count,
                       COUNT(*) FILTER (
                           WHERE book_rows.created_at >= CURRENT_TIMESTAMP - make_interval(days => %(window_days)s)
                       ) AS recent_added_count,
                       BOOL_OR(NOT book_rows.is_completed OR (
                           lower(book_rows.file_format) <> 'epub'
                           AND book_rows.pages_read < COALESCE(book_rows.total_pages, 0)
                       )) AS has_unfinished_siblings
                FROM book_rows
                JOIN editions AS edition ON {browsing._EDITION_JOIN}
                GROUP BY book_rows.library_id, book_rows.series_id, book_rows.standalone_id
            )
            , ranked_history AS (
                SELECT book_rows.*, edition.has_unfinished_siblings, edition.recent_added_count,
                       edition.edition_book_count,
                       COUNT(*) OVER history_edition AS history_book_count,
                       ROW_NUMBER() OVER (history_edition ORDER BY book_rows.last_activity_at DESC, book_rows.id DESC)
                           AS history_rank
                FROM book_rows
                JOIN edition_state AS edition ON {browsing._EDITION_JOIN}
                WHERE book_rows.pages_read > 0 AND book_rows.last_activity_at IS NOT NULL
                  AND (NOT %(hide_completed)s OR edition.has_unfinished_siblings)
                WINDOW history_edition AS (PARTITION BY book_rows.library_id, book_rows.series_id, book_rows.standalone_id)
            )
            SELECT * FROM ranked_history
            WHERE history_rank = 1
            ORDER BY last_activity_at DESC, id DESC
            LIMIT %(row_limit)s
            """,
            params,
        ).fetchall()
    return [_history_card(row, db_type) for row in rows]
