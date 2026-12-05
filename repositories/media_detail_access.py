"""Select audiobook and video detail only from the current account's active shelves."""

from database import connection
from repositories.library_access import active_library_grant


_TABLES = {'audiobook': 'audiobooks', 'video': 'videos'}


def _positive_id(value):
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if 1 <= value <= 9223372036854775807 else None


def visible_media_detail(kind, user_id, library_id, series_name, representative_id):
    if not user_id:
        return None
    conditions = ['COALESCE(b.is_deleted, 0) = 0']
    values = []
    if library_id not in (None, '', 'all'):
        shelf_id = _positive_id(library_id)
        if shelf_id is None:
            return None
        conditions.append('b.library_id = ?')
        values.append(shelf_id)
    if representative_id not in (None, ''):
        item_id = _positive_id(representative_id)
        if item_id is None:
            return None
        conditions.append('b.id = ?')
        values.append(item_id)
    elif series_name:
        conditions.append('(b.title = ? OR b.folder_name = ?)')
        values.extend((series_name, series_name))
    elif kind != 'audiobook':
        return None

    where = ' AND '.join(conditions)
    with connection(kind) as conn:
        grant, grant_values = active_library_grant(conn, kind, user_id)
        cursor = conn.cursor()
        cursor.execute(f"SELECT b.* FROM {_TABLES[kind]} b WHERE {where}{grant} ORDER BY b.id LIMIT 1",
                       (*values, *grant_values))
        row = cursor.fetchone()
    return dict(row) if row else None
