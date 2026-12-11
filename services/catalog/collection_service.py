"""Private PostgreSQL collections backed by the visible native catalog."""

from collections import defaultdict

from repositories.catalog import browsing_repository as browsing
from repositories.catalog import favorites_repository as favorites
from repositories.catalog import playable_media_repository as playback
from repositories.catalog.connection import connection
from repositories.series_search_query import normalize_author_key
from services.collection_service import _collection_name
from utils.collection_errors import CollectionError


_COLUMNS = "id, name, description, color, cover_image, created_at, updated_at"
_CONTEXT = "collection_kind = %s AND owner_user_id = %s"
_REFERENCES = """
    AND (item.id = ANY(%(books)s) OR item.series_id = ANY(%(series)s)
         OR item.series_id IN (SELECT series_id FROM catalog_items WHERE id = ANY(%(books)s)))
"""


def _owned(conn, kind, identifier, user_id, *, lock=False):
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM collections WHERE {_CONTEXT} AND id = %s" + (" FOR UPDATE" if lock else ""),
        (kind, user_id, identifier),
    ).fetchone()
    if row is None:
        raise CollectionError('not_found')
    return row


def _name(name, description, color):
    normalized = _collection_name(name, description, color)
    if any(value is not None and ('\x00' in value or len(value) > 20000)
           for value in (normalized, description, color)):
        raise CollectionError('invalid_fields')
    return normalized


def _book_rows(conn, kind, user_id, scope, *, match="TRUE", **filters):
    params = browsing._parameters(user_id, kind, None)
    params.update(filters)
    return conn.execute(
        browsing._catalog_ctes(scope) + f"""
        , editions AS ({browsing._VISIBLE_EDITIONS})
        SELECT book_rows.*
        FROM editions AS edition JOIN book_rows ON {browsing._EDITION_JOIN}
        WHERE NOT book_rows.hide_title AND ({match})
        ORDER BY book_rows.id
        """,
        params,
    ).fetchall()


def _media_rows(conn, kind, user_id, item_ids=None):
    params = playback._params(user_id, kind)
    params['ids'] = item_ids
    return conn.execute(
        playback._VISIBLE + """
        SELECT * FROM visible_media WHERE NOT hide_title
        AND (%(ids)s::bigint[] IS NULL OR id = ANY(%(ids)s))
        ORDER BY id
        """, params,
    ).fetchall()


def _book_entry(entry, row, kind):
    public = browsing._book(row, kind)
    return dict(entry, type='book', book_id=row['id'], title=public['title'], book_title=public['title'],
                cover_image=public['cover_image'], book_cover=public['cover_image'],
                book_series=public['series_name'], series_name=None, book_format=public['file_format'],
                file_format=public['file_format'], library_id=row['library_id'])


def _series_entry(entry, rows, kind):
    row = rows[0]
    cover = next((value for volume in rows if (value := browsing._cover(volume, kind))), '')
    return dict(entry, type='series', book_id=None, title=row['series_name'], series_name=row['series_name'],
                library_id=row['library_id'], book_count=len(rows), representative_book_id=row['id'],
                file_format=row['file_format'], cover_image=cover)


def _media_entry(entry, row, kind):
    cover_prefix = 'audiobooks' if kind == 'audiobook' else 'videos'
    return {
        **entry, 'type': kind, 'title': row['title'], 'cover_image': f"/api/media/{cover_prefix}/{row['id']}/cover",
        'library_id': row['library_id'], 'file_format': kind,
        f'{kind}_id': row['id'], f'{kind}_title': row['title'], f'{kind}_folder': row['folder_name'],
    }


def _entries(conn, kind, user_id, collections):
    if not collections:
        return {}
    entries = conn.execute("""
        SELECT id, collection_id, item_id, series_id, sort_order, created_at
        FROM collection_items WHERE collection_id = ANY(%s) ORDER BY collection_id, sort_order, id
    """, ([row['id'] for row in collections],)).fetchall()
    if not entries:
        return {}
    item_ids = [entry['item_id'] for entry in entries if entry['item_id'] is not None]
    series_ids = [entry['series_id'] for entry in entries if entry['series_id'] is not None]
    if kind in ('general', 'adult'):
        rows = _book_rows(conn, kind, user_id, _REFERENCES, books=item_ids, series=series_ids)
    else:
        rows = _media_rows(conn, kind, user_id, item_ids)
    by_id = {row['id']: row for row in rows}
    by_series = defaultdict(list)
    if kind in ('general', 'adult'):
        for row in rows:
            if row['series_id'] is not None:
                by_series[row['series_id']].append(row)
    visible = defaultdict(list)
    for entry in entries:
        row = by_id.get(entry['item_id'])
        group = by_series.get(entry['series_id'])
        if group:
            item = _series_entry(entry, group, kind)
        elif row is not None:
            item = _book_entry(entry, row, kind) if kind in ('general', 'adult') else _media_entry(entry, row, kind)
        else:
            continue
        visible[entry['collection_id']].append(item)
    return visible


def _insert(conn, collection_id, refs):
    if not refs:
        return []
    items, series = zip(*refs)
    return conn.execute("""
        INSERT INTO collection_items (collection_id, item_id, series_id)
        SELECT %s, member.item_id, member.series_id
        FROM unnest(%s::bigint[], %s::bigint[]) AS member(item_id, series_id)
        ON CONFLICT DO NOTHING
        RETURNING id
    """, (collection_id, list(items), list(series))).fetchall()


def _reference(row):
    return (None, row['series_id']) if row.get('series_id') is not None else (row['id'], None)


class NativeCollectionService:
    @staticmethod
    def get_user_collections(kind, user_id):
        with connection() as conn:
            collections = conn.execute(
                f"SELECT {_COLUMNS} FROM collections WHERE {_CONTEXT} ORDER BY updated_at DESC, id DESC",
                (kind, user_id),
            ).fetchall()
            visible = _entries(conn, kind, user_id, collections)
        return [dict(row, item_count=len(visible.get(row['id'], ()))) for row in collections]

    @staticmethod
    def create_collection(kind, user_id, name, description=None, color='#7c3aed'):
        name = _name(name, description, color)
        with connection() as conn:
            return conn.execute("""
                INSERT INTO collections (collection_kind, owner_user_id, name, description, color)
                VALUES (%s, %s, %s, %s, %s) RETURNING id
            """, (kind, user_id, name, description, color)).fetchone()['id']

    @staticmethod
    def get_collection_detail(kind, collection_id, user_id):
        with connection() as conn:
            row = _owned(conn, kind, collection_id, user_id)
            visible = _entries(conn, kind, user_id, [row])
        return dict(row, items=visible.get(collection_id, []))

    @staticmethod
    def update_collection(kind, collection_id, user_id, name, description=None, color='#7c3aed'):
        name = _name(name, description, color)
        with connection() as conn:
            changed = conn.execute(f"""
                UPDATE collections SET name = %s, description = %s, color = %s, updated_at = CURRENT_TIMESTAMP
                WHERE {_CONTEXT} AND id = %s
            """, (name, description, color, kind, user_id, collection_id)).rowcount
        if not changed:
            raise CollectionError('not_found')
        return True

    @staticmethod
    def delete_collection(kind, collection_id, user_id):
        with connection() as conn:
            changed = conn.execute(f"DELETE FROM collections WHERE {_CONTEXT} AND id = %s",
                                   (kind, user_id, collection_id)).rowcount
        if not changed:
            raise CollectionError('not_found')
        return True

    @staticmethod
    def add_item(kind, collection_id, user_id, book_id=None, series_name=None, audiobook_id=None, video_id=None):
        given = [value for value in (book_id, series_name, audiobook_id, video_id) if value is not None]
        if len(given) != 1:
            raise CollectionError('media_unavailable')
        with connection() as conn:
            _owned(conn, kind, collection_id, user_id, lock=True)
            if kind in ('general', 'adult') and isinstance(series_name, str) and 0 < len(series_name) <= 1024 and '\x00' not in series_name:
                rows = _book_rows(conn, kind, user_id, browsing._NAME_SCOPE, series_name=series_name)
                refs = [_reference(rows[0])] if rows else []
            else:
                item_id = {'general': book_id, 'adult': book_id, 'audiobook': audiobook_id, 'video': video_id}[kind]
                if type(item_id) not in (str, int) or not str(item_id).isascii() or not str(item_id).isdecimal() \
                        or len(str(item_id)) > 19 or not 0 < int(item_id) <= browsing._MAX_ID:
                    raise CollectionError('media_unavailable')
                item_id = int(item_id)
                if kind in ('general', 'adult'):
                    rows = _book_rows(conn, kind, user_id, browsing._ANCHOR_SCOPE, anchor=item_id)
                else:
                    rows = _media_rows(conn, kind, user_id, [item_id])
                refs = [(item_id, None)] if any(row['id'] == item_id for row in rows) else []
            if not refs:
                raise CollectionError('media_unavailable')
            if new := _insert(conn, collection_id, refs):
                return new[0]['id']
            return None

    @staticmethod
    def add_items_by_author(kind, collection_id, user_id, author_key):
        key = normalize_author_key(author_key) if isinstance(author_key, str) else ''
        if not key or len(key) > 1024 or '\x00' in key:
            raise CollectionError('author_required')
        with connection() as conn:
            _owned(conn, kind, collection_id, user_id, lock=True)
            if kind in ('general', 'adult'):
                rows = _book_rows(conn, kind, user_id, '', match=favorites._AUTHOR_MATCH,
                                  author=key, whitespace=favorites._AUTHOR_SPACES)
                refs = {_reference(row) for row in rows if normalize_author_key(row['author']) == key}
            elif kind == 'audiobook':
                refs = {(row['id'], None) for row in _media_rows(conn, kind, user_id)
                        if normalize_author_key(row['author']) == key}
            else:
                refs = set()
            added = len(_insert(conn, collection_id, sorted(refs, key=lambda ref: (ref[0] is None, ref[0] or ref[1]))))
        return {'added': added, 'skipped': len(refs) - added}

    @staticmethod
    def remove_item(kind, collection_id, user_id, item_id):
        with connection() as conn:
            _owned(conn, kind, collection_id, user_id, lock=True)
            if not conn.execute("DELETE FROM collection_items WHERE collection_id = %s AND id = %s",
                                (collection_id, item_id)).rowcount:
                raise CollectionError('item_not_found')
        return True
