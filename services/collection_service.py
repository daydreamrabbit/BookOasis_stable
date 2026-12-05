from collections import Counter, defaultdict
import re
from urllib.parse import unquote

from flask import g, has_request_context
from repositories.collection_repository import CollectionRepository
from repositories.collection_visibility import MEDIA, collection_rows, known_covers, visible_media
from repositories.series_search_query import normalize_author_key
from repositories.user_repository import UserRepository
from utils.collection_errors import CollectionError
from utils.media_types import MEDIA_DB_TYPES


def collection_account(db_type, user_id):
    if db_type not in MEDIA_DB_TYPES:
        raise CollectionError("invalid_library_type")
    account = (
        (getattr(g, 'auth_account', None) or getattr(g, 'collection_account', None))
        if has_request_context()
        else None
    )
    if not account or account['id'] != user_id:
        account = UserRepository.find_by_id('general', user_id) if user_id else None
    if not account or (db_type != 'general' and account.get(f'has_{db_type}_access') != 1):
        raise CollectionError('library_forbidden')
    if has_request_context():
        g.collection_account = account
    return account


def _collection(db_type, collection_id, user_id):
    coll = CollectionRepository.get_collection_by_id(db_type, collection_id, user_id=user_id)
    if not coll:
        raise CollectionError('not_found')
    return coll


def _collection_name(name, description, color):
    if name is not None and not isinstance(name, str):
        raise CollectionError('invalid_fields')
    if any(value is not None and not isinstance(value, str) for value in (description, color)):
        raise CollectionError('invalid_fields')
    name = (name or '').strip()
    if not name:
        raise CollectionError('name_required')
    if len(name) > 50:
        raise CollectionError('name_too_long')
    return name

def _visible_items(db_type, account, collections, collection_id=None):
    if not collections:
        return []
    table, key, _ = MEDIA[db_type]
    items = collection_rows(db_type, account['id'], collection_id)
    # Older collection artwork can reference a media cover by filename or by its API URL.
    covers = {c['cover_image'] for c in collections if c['cover_image']}
    file_refs = {}
    url_refs = {}
    for cover in covers:
        path = cover.split('?', 1)[0]
        link = re.fullmatch(r'/api/media/(audiobooks|videos)/([0-9]{1,19})/cover', path)
        if link:
            url_refs[cover] = (link.group(1), int(link.group(2)))
        else:
            file_refs[cover] = unquote(path[8:]) if path.startswith('/covers/') else cover
    ids = {item[key] for item in items if item[key]}
    ids.update(i for kind, i in url_refs.values() if kind == table and i <= 2**63 - 1)
    media = visible_media(
        db_type,
        account,
        ids=ids,
        series=(i['series_name'] for i in items) if table == 'books' else (),
        covers=[*file_refs, *file_refs.values()],
    )
    if covers:
        visible_covers = {m['cover_image'] for m in media.values()}
        known = known_covers(db_type, list(set(file_refs) | set(file_refs.values())))
        for coll in collections:
            cover = coll['cover_image']
            if cover in url_refs:
                kind, target = url_refs[cover]
                if kind != table or target not in media:
                    coll['cover_image'] = None
            elif cover in file_refs:
                names = {cover, file_refs[cover]}
                if names & known and not names & visible_covers:
                    coll['cover_image'] = None
    by_series = defaultdict(list)
    if table == 'books':
        for row in sorted(media.values(), key=lambda row: row['id']):
            by_series[row['series_name']].append(row)
    visible = []
    for item in items:
        series = item['series_name'] if table == 'books' else None
        # Older clients could store multiple reference fields. Emit only the
        # reference used by this collection's own media type.
        target = item[key]
        for field in ('series_name', 'book_id', 'audiobook_id', 'video_id'):
            item[field] = None
        item.update(
            book_title=None,
            book_cover=None,
            book_series=None,
            book_format=None,
            audiobook_title=None,
            audiobook_folder=None,
            video_title=None,
            video_folder=None,
        )
        if series:
            volumes = by_series.get(series)
            if not volumes:
                continue
            first = volumes[0]
            item.update(
                type='series',
                series_name=series,
                title=series,
                book_count=len(volumes),
                cover_image=next((v['cover_image'] for v in volumes if v['cover_image']), None),
                file_format=first['file_format'] or 'zip',
                representative_book_id=first['id'],
                library_id=(
                    first['library_id']
                    if all(v['library_id'] == first['library_id'] for v in volumes)
                    else 'all'
                ),
            )
        elif target in media:
            row = media[target]
            item[key] = target
            item.update(title=row['title'], cover_image=row['cover_image'], library_id=row['library_id'])
            if table == 'books':
                item.update(
                    type='book',
                    book_title=row['title'],
                    book_cover=row['cover_image'],
                    book_series=row['series_name'],
                    book_format=row['file_format'],
                    file_format=row['file_format'] or 'text',
                )
            else:
                item.update(type=db_type, file_format=db_type)
                item[f'{db_type}_title'] = row['title']
                item[f'{db_type}_folder'] = row['folder_name']
                if db_type == 'video':
                    item['cover_image'] = f'/api/media/videos/{target}/cover'
        else:
            continue
        visible.append(item)
    return visible


class CollectionService:
    @staticmethod
    def create_collection(db_type, user_id, name, description=None, color='#7c3aed', cover_image=None):
        collection_account(db_type, user_id)
        name = _collection_name(name, description, color)
        return CollectionRepository.create_collection(
            db_type, user_id, name, description, color, cover_image
        )

    @staticmethod
    def get_user_collections(db_type, user_id):
        account = collection_account(db_type, user_id)
        collections = CollectionRepository.get_user_collections(db_type, user_id)
        items = _visible_items(db_type, account, collections)
        counts = Counter(item['collection_id'] for item in items)
        for coll in collections:
            coll['item_count'] = counts[coll['id']]
        return collections

    @staticmethod
    def get_collection_detail(db_type, collection_id, user_id):
        account = collection_account(db_type, user_id)
        coll = _collection(db_type, collection_id, user_id)
        coll['items'] = _visible_items(db_type, account, [coll], collection_id)
        return coll

    @staticmethod
    def update_collection(
        db_type, collection_id, user_id, name, description=None, color='#7c3aed', cover_image=None
    ):
        collection_account(db_type, user_id)
        name = _collection_name(name, description, color)
        if not CollectionRepository.update_collection(
            db_type, collection_id, user_id, name, description, color, cover_image
        ):
            raise CollectionError('not_found')
        return True

    @staticmethod
    def delete_collection(db_type, collection_id, user_id):
        collection_account(db_type, user_id)
        if not CollectionRepository.delete_collection(db_type, collection_id, user_id):
            raise CollectionError('not_found')
        return True

    @staticmethod
    def add_item(
        db_type, collection_id, user_id, book_id=None, series_name=None, audiobook_id=None, video_id=None
    ):
        account = collection_account(db_type, user_id)
        _collection(db_type, collection_id, user_id)
        refs = {
            k: v
            for k, v in dict(
                book_id=book_id, series_name=series_name, audiobook_id=audiobook_id, video_id=video_id
            ).items()
            if v is not None
        }
        table, key, _ = MEDIA[db_type]
        if len(refs) == 1 and key in refs:
            value = refs[key]
            if (
                type(value) in (str, int)
                and len(str(value)) <= 19
                and str(value).isascii()
                and str(value).isdecimal()
            ):
                value = int(value)
                if 0 < value <= 2**63 - 1 and value in visible_media(db_type, account, ids=[value]):
                    return CollectionRepository.add_item_to_collection(
                        db_type, collection_id, user_id=user_id, **{key: value}
                    )
        elif (
            set(refs) == {'series_name'}
            and table == 'books'
            and isinstance(series_name, str)
            and series_name
        ):
            if visible_media(db_type, account, series=[series_name]):
                return CollectionRepository.add_item_to_collection(
                    db_type, collection_id, series_name=series_name, user_id=user_id
                )
        raise CollectionError('media_unavailable')

    @staticmethod
    def add_items_by_author(db_type, collection_id, user_id, author_key):
        account = collection_account(db_type, user_id)
        _collection(db_type, collection_id, user_id)
        author_key = normalize_author_key(author_key) if isinstance(author_key, str) else ''
        if not author_key:
            raise CollectionError('author_required')
        targets = set()
        if db_type != 'video':
            for row in visible_media(db_type, account, all_authors=True).values():
                if normalize_author_key(row['author']) != author_key:
                    continue
                if row.get('series_name'):
                    targets.add(('series_name', row['series_name']))
                else:
                    targets.add((MEDIA[db_type][1], row['id']))
        added = 0
        for key, value in sorted(targets):
            if CollectionRepository.add_item_to_collection(db_type, collection_id, user_id=user_id, **{key: value}):
                added += 1
        return {'added': added, 'skipped': len(targets) - added}

    @staticmethod
    def remove_item(db_type, collection_id, user_id, item_id):
        collection_account(db_type, user_id)
        _collection(db_type, collection_id, user_id)
        if not CollectionRepository.remove_item_from_collection(db_type, collection_id, item_id):
            raise CollectionError('item_not_found')
        return True
