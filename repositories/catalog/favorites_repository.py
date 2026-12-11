"""Save reader favorites only for accessible editions in the requested media tab."""

from repositories.book_transfer_map import BookGone
from repositories.catalog import browsing_repository as browsing
from repositories.catalog import playable_media_repository as playback
from repositories.catalog.connection import connection


_AUTHOR_SPACES = ''.join(chr(point) for point in (
    *range(9, 14), *range(28, 33), 133, 160, 5760, *range(8192, 8203), 8232, 8233,
    8239, 8287, 12288,
))
_AUTHOR_MATCH = "lower(translate(book_rows.author, %(whitespace)s, '')) = %(author)s"


def _save(user_id, db_type, state, scope_filter, match, **filters):
    params = browsing._parameters(user_id, db_type, None)
    params.update(filters)
    with connection() as conn:
        targets = conn.execute(
            browsing._catalog_ctes(scope_filter) + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            SELECT item.id FROM editions AS edition
            JOIN book_rows ON {browsing._EDITION_JOIN}
            JOIN catalog_items AS item ON item.id = book_rows.id
            WHERE ({match}) AND item.deleted_at IS NULL
            ORDER BY item.id FOR SHARE OF item
            """,
            params,
        ).fetchall()
        _write_favorites(conn, user_id, state, targets)


def _write_favorites(conn, user_id, state, targets):
    item_ids = [row['id'] for row in targets]
    if not item_ids:
        raise BookGone()
    if state:
        conn.execute("""
            INSERT INTO user_favorites (user_id, item_id)
            SELECT %s, unnest(%s::bigint[])
            ON CONFLICT (user_id, item_id) DO NOTHING
        """, (user_id, item_ids))
    else:
        conn.execute('DELETE FROM user_favorites WHERE user_id = %s AND item_id = ANY(%s)',
                     (user_id, item_ids))


def _save_playable(user_id, kind, state, *, item_id=None, name=None, author=None):
    params = playback._params(user_id, kind, item_id=item_id)
    params.update(name=name, author=author, whitespace=_AUTHOR_SPACES)
    with connection() as conn:
        targets = conn.execute(
            playback._VISIBLE + """
            SELECT item.id FROM visible_media AS media JOIN catalog_items AS item ON item.id = media.id
            WHERE item.deleted_at IS NULL AND (
                %(item_id)s::bigint IS NOT NULL OR
                (NOT media.hide_title AND (
                    %(name)s = ANY(ARRAY[media.title, media.title_alias, media.folder_name])
                    OR lower(translate(media.author, %(whitespace)s, '')) = %(author)s
                ))
            )
            ORDER BY item.id FOR SHARE OF item
            """,
            params,
        ).fetchall()
        _write_favorites(conn, user_id, state, targets)


def update_favorite(db_type, book_id, state, user_id):
    if db_type in ('audiobook', 'video'):
        return _save_playable(user_id, db_type, state, item_id=browsing._validate_id(book_id))
    _save(user_id, db_type, state, browsing._ANCHOR_SCOPE, 'book_rows.id = %(anchor)s',
          anchor=browsing._validate_id(book_id))


def update_series_favorite(db_type, series_name, state, user_id):
    if db_type in ('audiobook', 'video'):
        return _save_playable(user_id, db_type, state, name=series_name)
    _save(user_id, db_type, state, browsing._NAME_SCOPE, 'TRUE', series_name=series_name)


def update_author_favorite(db_type, author_key, state, user_id):
    if db_type in ('audiobook', 'video'):
        return _save_playable(user_id, db_type, state, author=author_key)
    _save(user_id, db_type, state, '', 'NOT book_rows.hide_title AND ' + _AUTHOR_MATCH,
          author=author_key, whitespace=_AUTHOR_SPACES)
