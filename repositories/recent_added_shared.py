# -*- coding: utf-8 -*-
"""권한 있는 카테고리별 최근 추가 도서를 빠르게 합치는 공용 SQL."""

MAX_UNION_CATEGORIES = 200  # SQLite compound SELECT의 500항 한도보다 여유를 둔다.

HOME_RECENT_COLUMNS = (
    "b.id, b.library_id, b.title, b.title_alias, b.series_name, b.series_alias, b.genre, "
    "b.cover_image, b.cover_updated_at, b.file_format, b.total_pages, b.created_at, "
    "COALESCE(b.metadata_locked, 0) AS metadata_locked"
)


def allowed_library_ids(cursor, placeholder, user_id):
    cursor.execute(
        f"SELECT DISTINCT library_id FROM user_category_permissions "
        f"WHERE user_id = {placeholder} AND has_access = 1",
        (int(user_id),),
    )
    ids = []
    for row in cursor.fetchall():
        value = row['library_id'] if hasattr(row, 'keys') else row[0]
        if value is not None:
            ids.append(int(value))
    return sorted(set(ids))


def newest_book_ids_sql(placeholder, library_ids, limit):
    """(id, created_at)만 카테고리별 상위 limit개씩 읽고 다시 합친다."""
    active = "COALESCE(b.is_deleted, 0) = 0"
    order = "ORDER BY b.created_at DESC, b.id DESC"
    if len(library_ids) > MAX_UNION_CATEGORIES:
        marks = ','.join([placeholder] * len(library_ids))
        sql = (f"SELECT b.id, b.created_at FROM books b WHERE {active} "
               f"AND b.library_id IN ({marks}) {order} LIMIT {placeholder}")
        return sql, list(library_ids) + [int(limit)]

    parts, params = [], []
    for index, library_id in enumerate(library_ids):
        parts.append(
            f"SELECT * FROM (SELECT b.id, b.created_at FROM books b "
            f"WHERE b.library_id = {placeholder} AND {active} {order} LIMIT {placeholder}) "
            f"AS per_category_{index}"
        )
        params.extend([int(library_id), int(limit)])
    return ' UNION ALL '.join(parts) + f" ORDER BY created_at DESC, id DESC LIMIT {placeholder}", params + [int(limit)]


def newest_books_sql(placeholder, library_ids, columns, limit):
    ids_sql, params = newest_book_ids_sql(placeholder, library_ids, limit)
    return f"SELECT {columns} FROM ({ids_sql}) newest_ids JOIN books b ON b.id = newest_ids.id", params
