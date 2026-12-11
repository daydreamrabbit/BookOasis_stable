"""PostgreSQL edition-backed administrator table queries and edits."""

from psycopg import sql

from repositories.catalog import browsing_repository as browsing
from repositories.catalog.connection import connection
from repositories.series_table_query import build_table_queries
from services.series_metadata_patch import SeriesMetadataError


_DETAIL_COLUMNS = {
    'author': 'author', 'publisher': 'publisher', 'isbn': 'isbn', 'genre': 'genre',
    'tags': 'tags', 'books_lv': 'rating_label', 'publication_status': 'publication_status',
}


def _library_id(value):
    text = str(value or '').strip()
    return int(text) if text.isascii() and text.isdecimal() and len(text) <= 19 and 0 < int(text) <= browsing._MAX_ID else None


def _bind(query, parameters, scope):
    params = dict(scope)
    for index, value in enumerate(parameters):
        key = f'table_arg_{index}'
        query = query.replace('%s', f'%({key})s', 1)
        params[key] = value
    return query, params


def fetch_table(user_id, kind, *, library_id, with_total, **filters):
    library = _library_id(library_id)
    params = browsing._parameters(user_id, kind, library)
    base = browsing._catalog_ctes() + f"""
        , series_summary AS (
            SELECT edition.library_id, edition.representative_book_id,
                   COALESCE(edition.series_id, edition.standalone_id) AS series_key,
                   edition.sort_title AS sort_series_name, edition.book_count AS series_book_count,
                   edition.latest_added
            FROM ({browsing._VISIBLE_EDITIONS}) AS edition
        )
        , books AS (
            SELECT id, library_id, series_name, COALESCE(NULLIF(series_alias, ''), title_alias) AS series_alias,
                   author, cover_artist, publisher, isbn, genre, tags, rating_label AS books_lv,
                   publication_status, description AS summary, score, file_format, metadata_locked::int,
                   CASE WHEN hide_cover THEN NULL ELSE cover_image END AS cover_image, cover_updated_at
            FROM book_rows WHERE NOT hide_title
        )
    """
    listing, values, count, count_values = build_table_queries('postgresql', library_id=library, **filters)
    with connection() as conn:
        total = conn.execute(*_bind(base + count, count_values, params)).fetchone()['total'] if with_total else None
        rows = conn.execute(*_bind(base + listing, values, params)).fetchall()
    return dict(rows=rows, total=total)


def save_field(user_id, kind, series_name, library_id, anchor, field, value):
    library = _library_id(library_id)
    if library_id and str(library_id).strip().lower() != 'all' and library is None:
        raise SeriesMetadataError('library_not_found', '해당 서재에서 시리즈를 찾을 수 없습니다.')
    if len(series_name) > 1024 or '\x00' in series_name or len(value) > 20000 or '\x00' in value:
        raise SeriesMetadataError('value_invalid', '필드와 시리즈 이름의 길이 또는 문자를 확인해 주세요.')
    params = browsing._parameters(user_id, kind, library)
    params.update(anchor=anchor, series_name=series_name)
    scope = browsing._ANCHOR_SCOPE if anchor is not None else browsing._NAME_SCOPE
    with connection() as conn:
        rows = conn.execute(
            browsing._catalog_ctes(scope) + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            SELECT book_rows.* FROM editions AS edition
            JOIN book_rows ON {browsing._EDITION_JOIN}
            JOIN catalog_items AS item ON item.id = book_rows.id
            WHERE NOT book_rows.hide_title AND book_rows.series_name = %(series_name)s
              AND item.deleted_at IS NULL
            ORDER BY item.id FOR UPDATE OF item
            """, params,
        ).fetchall()
        if not rows or (anchor is not None and not any(row['id'] == anchor for row in rows)):
            raise SeriesMetadataError('target_unavailable', '편집할 작품을 다시 선택해 주세요.')
        keys = {(row['library_id'], row['series_id'], row['standalone_id']) for row in rows}
        if len(keys) != 1:
            raise SeriesMetadataError('library_required', '같은 이름의 작품이 여러 개 있습니다. 표에서 작품을 선택해 주세요.')
        original = next((row for row in rows if row['id'] == anchor), rows[0])
        preceding = original['description'] if field == 'summary' else original[
            {'books_lv': 'rating_label'}.get(field, field)]
        if field == 'series_alias' and original['series_id'] is None:
            preceding = original['title_alias']
        if str(preceding or '') == value:
            return {}
        ids = [row['id'] for row in rows]
        if field == 'series_alias' and original['series_id'] is not None:
            conn.execute("UPDATE series SET title_alias = %s WHERE id = %s AND library_id = %s",
                         (value, original['series_id'], original['library_id']))
        elif field in ('series_alias', 'summary'):
            column = sql.Identifier('title_alias' if field == 'series_alias' else 'description')
            conn.execute(sql.SQL("UPDATE catalog_items SET {} = %s WHERE id = ANY(%s)").format(column), (value, ids))
        else:
            column = sql.Identifier(_DETAIL_COLUMNS[field])
            conn.execute(sql.SQL("UPDATE book_details SET {} = %s WHERE item_id = ANY(%s)").format(column), (value, ids))
        conn.execute("UPDATE catalog_items SET updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%s)", (ids,))
        return {field: value}
