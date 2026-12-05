"""Explicit, previewed EPUB metadata synchronization; never part of auto scans."""
import os
from concurrent.futures import ThreadPoolExecutor

import database
from services.batch_book_scan_targets import (
    BatchScanTargetsNotFound, resolve_batch_book_scan_targets, resolve_permitted_book_menu_targets,
)
from services.content_rating_service import ContentRatingService
from utils.i18n import _t

FIELDS = ('genre', 'tags', 'author', 'translator', 'publisher', 'summary', 'isbn')
_SOURCE_COLUMNS = ('library_id', 'series_name', 'file_path', 'file_format')


class RefreshValidationError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(_t(f'api.epub_refresh.{code}'))


class EpubSourceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _item_error(code):
    return {'error_code': code, 'error': _t(f'api.epub_refresh.{code}')}


def _source_guard(identity):
    """Compare the verified source row atomically with the metadata write."""
    conditions, values = [], []
    mariadb = database.is_mariadb_mode()
    for column, value in zip(_SOURCE_COLUMNS, identity):
        if value is None:
            conditions.append(f'{column} IS NULL')
        elif column == 'library_id':
            conditions.append(f'{column}=?')
            values.append(value)
        else:
            if mariadb:
                conditions.append(
                    f'CAST(CONVERT({column} USING utf8mb4) AS BINARY)=CAST(CONVERT(? USING utf8mb4) AS BINARY)'
                )
            else:
                conditions.append(f'CAST({column} AS BLOB)=CAST(? AS BLOB)')
            values.append(value)
    return ' AND '.join(conditions), tuple(values)


def validate_request(payload):
    if not isinstance(payload, dict):
        raise RefreshValidationError('invalid_request')
    kind = payload.get('type', 'general')
    ids, fields = payload.get('book_ids'), payload.get('fields', ['genre'])
    if kind not in ('general', 'adult'):
        raise RefreshValidationError('invalid_type')
    if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or any(type(i) is not int or i <= 0 for i in ids):
        raise RefreshValidationError('invalid_book_ids')
    if not isinstance(fields, list) or not fields or any(f not in FIELDS for f in fields):
        raise RefreshValidationError('invalid_fields')
    if payload.get('scope', 'book') not in ('book', 'series'):
        raise RefreshValidationError('invalid_scope')
    if payload.get('mode', 'replace') not in ('replace', 'merge'):
        raise RefreshValidationError('invalid_mode')
    if payload.get('mode') == 'merge' and any(f not in ('genre', 'tags') for f in fields):
        raise RefreshValidationError('invalid_merge_fields')
    return kind, list(dict.fromkeys(ids)), list(dict.fromkeys(fields))


def read_source(book):
    from tools.scanner.metadata import parse_embedded_metadata
    from utils.drive_helper import is_remote_path, is_gdrive_url, resolve_gdrive_local_path
    path = book['file_path']
    if is_gdrive_url(path):
        path = resolve_gdrive_local_path(path)
    if not os.path.isfile(path):
        raise EpubSourceError('unreadable')
    status = {}
    source = parse_embedded_metadata(path, 'epub', is_remote=is_remote_path(path), status_out=status)
    if not status.get('parsed'):
        raise EpubSourceError('parse_failed')
    return source


def proposed_value(before, source, mode):
    if mode != 'merge':
        return source
    from tools.scanner.metadata import normalize_metadata_list_field
    return normalize_metadata_list_field(', '.join(filter(None, (before, source))))


def preview(payload, *, account=None, include_source_identity=False):
    kind, ids, fields = validate_request(payload)
    keywords = ContentRatingService.get_adult_keywords() if account is not None else []
    with database.connection(kind) as conn:
        cursor = conn.cursor()
        try:
            scope = payload.get('scope', 'book')
            if account is None:
                targets = resolve_batch_book_scan_targets(cursor, ids, scope)
            else:
                user_id, rating = account
                targets = resolve_permitted_book_menu_targets(conn, kind, ids, scope, user_id, rating, keywords)
        except BatchScanTargetsNotFound as error:
            raise RefreshValidationError('books_not_found') from error
        if len(targets) > 50:
            raise RefreshValidationError('too_many_targets')
        selected = ','.join('?' for _ in targets)
        cursor.execute(f"SELECT id,title,metadata_locked,{','.join(_SOURCE_COLUMNS)},{','.join(FIELDS)} FROM books WHERE id IN ({selected}) AND COALESCE(is_deleted,0)=0", tuple(row['id'] for row in targets))
        books = [dict(row) for row in cursor.fetchall()]

    authorized = {row['id']: row for row in targets} if account is not None else {}

    def inspect(book):
        book_id = book['id']
        result = {'id': book_id, 'title': book['title'], 'changes': {}}
        identity = tuple(book[column] for column in _SOURCE_COLUMNS)
        original = authorized.get(book_id)
        if original is not None and identity != tuple(original[column] for column in _SOURCE_COLUMNS):
            return {**result, 'title': original['title'], 'error_code': 'stale'}
        if include_source_identity:
            result['_source_identity'] = identity
        if book['metadata_locked']:
            return {**result, 'error_code': 'locked'}
        if str(book['file_format']).lower() != 'epub':
            return {**result, 'error_code': 'not_epub'}
        try:
            source = read_source(book)
            for field in fields:
                value = str(source.get(field) or '').strip()
                if not value:  # Missing source fields must never erase stored data.
                    continue
                before = str(book[field] or '')
                after = proposed_value(before, value, payload.get('mode', 'replace'))
                if before != after:
                    result['changes'][field] = {'before': before, 'after': after, 'source': value}
        except EpubSourceError as error:
            result['error_code'] = error.code
        except OSError:
            result['error_code'] = 'unreadable'
        except Exception:
            result['error_code'] = 'parse_failed'
        return result

    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(inspect, books))
    for entry in entries:
        if 'error_code' in entry:
            entry.update(_item_error(entry['error_code']))
    return {'success': True, 'entries': entries}


def apply(payload, *, account=None):
    kind, ids, fields = validate_request(payload)
    approved = payload.get('approved')
    if not isinstance(approved, list) or not approved or len(approved) > 50:
        raise RefreshValidationError('preview_required')
    approval = {}
    for entry in approved:
        if not isinstance(entry, dict) or type(entry.get('id')) is not int or not isinstance(entry.get('changes'), dict):
            raise RefreshValidationError('invalid_approval')
        if entry['id'] in approval:
            raise RefreshValidationError('duplicate_approval')
        approval[entry['id']] = entry['changes']
    # Re-read the actual EPUB; never trust client-supplied replacement values.
    fresh = preview(payload, account=account, include_source_identity=True)['entries']
    allowed = {entry['id'] for entry in fresh}
    if not set(approval).issubset(allowed):
        raise RefreshValidationError('approval_out_of_scope')
    results = []
    for entry in fresh:
        book_id = entry['id']
        if book_id not in approval:
            continue
        changes = entry['changes']
        if entry.get('error_code') or changes != approval[book_id]:
            results.append({'id': book_id, 'status': 'skipped', **_item_error(entry.get('error_code') or 'stale')})
            continue
        if not changes:
            results.append({'id': book_id, 'status': 'unchanged'})
            continue
        columns = [field for field in fields if field in changes]
        assignments = ','.join(f'{field}=?' for field in columns)
        guards = ' AND '.join(f"COALESCE({field},'')=?" for field in columns)
        source_guard, source_values = _source_guard(entry['_source_identity'])
        params = (*(changes[f]['after'] for f in columns), book_id,
                  *(changes[f]['before'] for f in columns), *source_values)
        with database.connection(kind) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE books SET {assignments} WHERE id=? AND COALESCE(metadata_locked,0)=0 "
                f"AND COALESCE(is_deleted,0)=0 AND {guards} AND {source_guard}",
                params,
            )
            updated = cursor.rowcount > 0
            conn.commit()
        result = {'id': book_id, 'status': 'updated' if updated else 'skipped', 'fields': columns}
        if not updated:
            result.update(_item_error('stale'))
        results.append(result)
    if any(entry['status'] == 'updated' for entry in results):
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache(kind)
        try:
            from utils.redis_helper import redis_delete_pattern
            for prefix in ('cache:recent_added', 'cache:history', 'cache:series_summary'):
                redis_delete_pattern(f'{prefix}*:{kind}:*')
        except Exception:
            import logging
            logging.getLogger(__name__).warning('Metadata updated; Redis invalidation unavailable', exc_info=True)
    return {'success': True, 'results': results, 'updated': sum(row['status'] == 'updated' for row in results)}
