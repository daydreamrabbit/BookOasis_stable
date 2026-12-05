"""Collection targets as seen by one current account, in one media database."""

from itertools import chain

import database
from repositories.library_access import active_library_grant
from repositories.rated_series_page import _rating_expressions
from services.content_rating_service import ContentRatingService, get_user_content_rating_max


MEDIA = {
    'general': ('books', 'book_id', 'cover_image'),
    'adult': ('books', 'book_id', 'cover_image'),
    'audiobook': ('audiobooks', 'audiobook_id', 'poster'),
    'video': ('videos', 'video_id', 'poster'),
}


def collection_rows(db_type, user_id, collection_id=None):
    sql = """SELECT ci.* FROM collection_items ci
             JOIN collections c ON c.id=ci.collection_id WHERE c.user_id=?"""
    params = [user_id]
    if collection_id is not None:
        sql += ' AND c.id=?'
        params.append(collection_id)
    with database.connection(db_type) as conn:
        cur = conn.cursor()
        cur.execute(sql + ' ORDER BY ci.sort_order,ci.created_at,ci.id', params)
        return [dict(row) for row in cur.fetchall()]


def _matches(alias, field, values):
    return f"{alias}.{field} IN ({','.join('?' for _ in values)})"


def _target_query(conn, db_type, account, conditions, keywords):
    table, _, cover = MEDIA[db_type]
    permission, permission_params = active_library_grant(conn, db_type, account['id'])
    active = 'COALESCE(b.is_deleted,0)=0' + permission
    filters = ' OR '.join(_matches('b', k, v) for k, v in conditions)
    values = [value for _, group in conditions for value in group]
    if table != 'books':
        author = 'b.author' if table == 'audiobooks' else 'NULL'
        sql = f"""SELECT b.id,b.library_id,b.title,b.{cover} AS cover_image,b.folder_name,{author} AS author
                  FROM {table} b WHERE {active}"""
        if filters:
            sql += f' AND ({filters})'
        return sql, [*permission_params, *values]

    # Select complete candidate series before ranking. A volume outside the
    # collection still sets the maximum rating for its library and directory.
    level, directory, level_params = _rating_expressions(conn, keywords)
    group_name = "COALESCE(NULLIF(b.series_name,''),'기타 단행본')"
    if filters:
        active += f""" AND (b.library_id,{group_name}) IN (
                      SELECT b.library_id,{group_name} FROM books b WHERE {filters})"""
    sql = f"""WITH rated AS (
                  SELECT b.id,b.library_id,b.title,b.cover_image,b.author,b.series_name,b.file_format,
                         MAX({level}) OVER(PARTITION BY b.library_id,{group_name},{directory}) AS series_level
                  FROM books b WHERE {active}
              ) SELECT b.* FROM rated b WHERE b.series_level<=?"""
    params = [*level_params, *permission_params, *values, get_user_content_rating_max(account)]
    if filters:
        sql += f' AND ({filters})'
        params.extend(values)
    return sql, params


def visible_media(db_type, account, *, ids=(), series=(), covers=(), all_authors=False):
    """Fetch just the requested targets, or the visible author catalog for bulk addition."""
    _, _, cover = MEDIA[db_type]
    targets = list(
        dict.fromkeys(
            chain(
                (('id', i) for i in ids if i),
                (('series_name', s) for s in series if s),
                ((cover, c) for c in covers if c),
            )
        )
    )
    if not targets and not all_authors:
        return {}
    keywords = ContentRatingService.get_adult_keywords() if db_type in ('general', 'adult') else []
    results = {}
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        # Values occur twice in book queries. Bound the parameters on older SQLite installations.
        for start in range(0, len(targets) or int(all_authors), 200):
            groups = {}
            for field, value in targets[start : start + 200]:
                groups.setdefault(field, []).append(value)
            sql, params = _target_query(conn, db_type, account, groups.items(), keywords)
            cursor.execute(sql + ' ORDER BY b.id', params)
            results.update((row['id'], dict(row)) for row in cursor.fetchall())
    return results


def known_covers(db_type, covers):
    """Identify stored media covers while leaving standalone custom collection artwork alone."""
    table, _, field = MEDIA[db_type]
    known = set()
    with database.connection(db_type) as conn:
        cur = conn.cursor()
        for start in range(0, len(covers), 200):
            chunk = covers[start : start + 200]
            cur.execute(
                f'SELECT DISTINCT b.{field} AS cover FROM {table} b WHERE '
                + _matches('b', field, chunk),
                chunk,
            )
            known.update(row['cover'] for row in cur.fetchall())
    return known
