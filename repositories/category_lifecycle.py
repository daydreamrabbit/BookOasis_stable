"""Durable, bounded category operations shared by SQLite and MariaDB.

Only database metadata is removed; source media and shared cover files are never
deleted here. Destination commits precede source cleanup during transfers.
"""
from contextlib import contextmanager

import database
import json
import hashlib
from utils.category_operation_lock import operation_guard

BOOK_DEPENDENTS = ('user_progress', 'user_reading_log', 'book_offsets', 'user_favorites',
                   'tts_progress', 'book_annotations', 'epub_bookmarks', 'gdrive_book_copies',
                   'reading_progress_sync_state')
KINDS = ('general', 'adult', 'audiobook', 'video')


@contextmanager
def transaction(kind, write=True):
    if kind not in KINDS:
        raise ValueError('지원하지 않는 보관함입니다.')
    conn = database.get_connection(kind)
    try:
        if write and not database.is_mariadb_mode():
            conn.cursor().execute('BEGIN IMMEDIATE')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def assert_library_writable(cursor, library_id):
    """Lock the parent row in the same transaction as a scanner's final write."""
    cursor.execute('UPDATE libraries SET pending_delete=pending_delete WHERE id=? AND COALESCE(pending_delete,0)=0', (library_id,))
    cursor.execute('SELECT pending_delete FROM libraries WHERE id=?', (library_id,))
    row = cursor.fetchone()
    if not row or int(row['pending_delete'] or 0):
        raise ValueError('삭제·이동 중이거나 존재하지 않는 카테고리는 갱신할 수 없습니다.')


def assert_book_writable(cursor, book_id):
    cursor.execute('SELECT library_id FROM books WHERE id=?', (book_id,))
    row = cursor.fetchone()
    if not row:
        return False
    assert_library_writable(cursor, row['library_id'])
    return True


def columns(cursor, table):
    try:
        cursor.execute(f'SELECT * FROM `{table}` WHERE 1=0')
        return {row[0] for row in cursor.description}
    except Exception as error:
        # Optional historical tables may not exist; connectivity/permission
        # errors must stop the operation instead of silently losing records.
        if 'no such table' in str(error).lower() or (error.args and error.args[0] == 1146):
            return set()
        raise


def insert(cursor, table, row, overrides=None):
    available = columns(cursor, table)
    data = {k: v for k, v in dict(row).items() if k != 'id' and k in available}
    data.update({k: v for k, v in (overrides or {}).items() if k in available})
    if not data:
        raise ValueError(f'대상 테이블에 저장할 컬럼이 없습니다: {table}')
    names = ','.join(f'`{key}`' for key in data)
    cursor.execute(f'INSERT INTO `{table}` ({names}) VALUES ({",".join("?" for _ in data)})', tuple(data.values()))
    return int(cursor.lastrowid)


def _marks(ids):
    return ','.join('?' for _ in ids)


def _validate_deferred_plugin_references(cursor, keys, source, library_id, books):
    """Only defer to a remaining book in this exact source series."""
    identities = {}
    for name in {str(book.get('series_name') or '') for book in books}:
        for prefix, identity in (
                ('metadata_hold:', [str(library_id), name]),
                ('publication_dates:', [str(library_id), name]),
                ('collection-history:v1:', [source, library_id, name.casefold()])):
            digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
            identities['rabbit_plugins:' + prefix + digest] = name
    current_ids = {int(book['id']) for book in books}
    lock = ' FOR UPDATE' if database.is_mariadb_mode() else ''
    for key in keys:
        cursor.execute('SELECT `value` FROM settings WHERE `key`=?' + lock, (key,))
        setting = cursor.fetchone()
        value = json.loads(setting['value']) if setting else {}
        anchor = value.get('book_id')
        if (type(anchor) not in (int, str) or not str(anchor).isdigit()
                or int(anchor) <= 0 or str(int(anchor)) != str(anchor)):
            raise ValueError('Rabbit 설정의 참조 도서 ID가 올바르지 않습니다: ' + key)
        cursor.execute('SELECT id,library_id,series_name FROM books WHERE id=?' + lock, (anchor,))
        book = cursor.fetchone()
        expected_series = identities.get(key)
        if (not book or int(book['id']) in current_ids
                or int(book['library_id'] or 0) != int(library_id)
                or expected_series is None or str(book['series_name'] or '') != expected_series
                or ('series_name' in value and str(value['series_name']) != expected_series)):
            raise ValueError('Rabbit 설정이 참조하는 다음 도서가 없거나 시리즈·카테고리가 달라 이동을 보류했습니다: ' + key)


def _purge_books(cursor, ids):
    if not ids:
        return
    marks = _marks(ids)
    for table in BOOK_DEPENDENTS + ('collection_items',):
        if columns(cursor, table):
            cursor.execute(f'DELETE FROM `{table}` WHERE book_id IN ({marks})', ids)


def _kosync(cursor, from_type, ids, to_type=None, mapping=None):
    if not ids or not columns(cursor, 'kosync_documents'):
        return
    if to_type is None:
        cursor.execute(f'DELETE FROM kosync_documents WHERE db_type=? AND book_id IN ({_marks(ids)})', [from_type]+list(ids))
    else:
        for old, new in mapping.items():
            cursor.execute('UPDATE kosync_documents SET db_type=?,book_id=? WHERE db_type=? AND book_id=?',
                           (to_type, new, from_type, old))


def _drop_summaries(cursor, library_id):
    for table in ('series_summary', 'series'):
        if columns(cursor, table):
            cursor.execute(f'DELETE FROM `{table}` WHERE library_id=?', (library_id,))


def pending_operations():
    result = []
    for kind in KINDS:
        with transaction(kind, write=False) as conn:
            q = conn.cursor()
            q.execute('SELECT id,pending_delete,transfer_target_id FROM libraries WHERE pending_delete IN (1,2)')
            result.extend({'db_type': kind, **dict(row)} for row in q.fetchall())
    return result


def failed_operations():
    with transaction('general', write=False) as conn:
        q = conn.cursor()
        q.execute("SELECT task_type,task_key,kwargs,error_message,finished_at FROM scanner_tasks WHERE task_type IN ('library_delete','library_transfer') AND status IN ('failed','cancelled') ORDER BY id DESC LIMIT 20")
        result = []
        for row in q.fetchall():
            options = json.loads(row['kwargs'] or '{}')
            result.append({'type': row['task_type'], 'key': row['task_key'],
                           'library_name': options.get('library_name') or f"카테고리 #{options.get('library_id')}",
                           'stage': str(row['error_message'] or '작업이 중단됐습니다.').splitlines()[0][:240],
                           'finished_at': str(row['finished_at'] or '')})
        return result


def retry_operation(key):
    with transaction('general', write=False) as conn:
        q = conn.cursor()
        q.execute("SELECT task_type,kwargs,status FROM scanner_tasks WHERE task_key=? AND task_type IN ('library_delete','library_transfer')", (key,))
        row = q.fetchone()
        if not row or row['status'] not in ('failed','cancelled'):
            raise ValueError('다시 시도할 카테고리 작업이 없습니다.')
        options = json.loads(row['kwargs'] or '{}')
        task_type = row['task_type']
    kind, library_id = options['db_type'], int(options['library_id'])
    with transaction(kind, write=False) as conn:
        q = conn.cursor()
        q.execute('SELECT pending_delete FROM libraries WHERE id=?', (library_id,))
        marker = q.fetchone()
    if marker and int(marker['pending_delete'] or 0) != (1 if task_type == 'library_delete' else 2):
        raise ValueError('카테고리 상태가 바뀌었습니다. 목록을 새로고침해 주세요.')
    if not marker and task_type == 'library_delete':
        raise ValueError('이미 삭제가 완료된 카테고리입니다.')
    from services.scanner_queue import scanner_queue
    return scanner_queue.enqueue(task_type, **options)


@operation_guard()
def mark_delete(kind, library_id):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT * FROM libraries WHERE id=?', (library_id,))
        row = q.fetchone()
        if not row:
            raise ValueError('삭제할 카테고리를 찾을 수 없습니다.')
        if int(row['pending_delete'] or 0) not in (0, 1):
            raise ValueError('이동 중인 카테고리는 삭제할 수 없습니다.')
        q.execute('UPDATE libraries SET pending_delete=1 WHERE id=? AND COALESCE(pending_delete,0)=0', (library_id,))
        _drop_summaries(q, library_id)


@operation_guard()
def prepare_transfer(source, target, library_id):
    if {source, target} != {'general', 'adult'}:
        raise ValueError('일반·성인 보관함 사이에서만 이동할 수 있습니다.')
    with transaction(source) as src:
        sq = src.cursor()
        sq.execute('SELECT * FROM libraries WHERE id=?', (library_id,))
        row = sq.fetchone()
        if not row or int(row['pending_delete'] or 0) not in (0, 2):
            raise ValueError('이동 가능한 원본 카테고리가 아닙니다.')
        original = dict(row)
        # A source marker is durable before any target row is committed.
        sq.execute('UPDATE libraries SET pending_delete=2 WHERE id=? AND COALESCE(pending_delete,0)=0', (library_id,))
        _drop_summaries(sq, library_id)
        src.commit()
        with transaction(target) as dst:
            dq = dst.cursor()
            dq.execute('SELECT id FROM libraries WHERE pending_delete=3 AND transfer_target_id=?', (library_id,))
            resumed = dq.fetchall()
            if len(resumed) > 1:
                raise ValueError('중복된 카테고리 이동 대상이 있습니다. 관리자 확인이 필요합니다.')
            if resumed:
                target_id = int(resumed[0]['id'])
            else:
                dq.execute('SELECT id FROM libraries WHERE name=?', (original['name'],))
                if dq.fetchone():
                    sq.execute('UPDATE libraries SET pending_delete=0 WHERE id=? AND transfer_target_id IS NULL', (library_id,))
                    src.commit()
                    raise ValueError('대상 보관함에 같은 이름의 카테고리가 있습니다.')
                target_id = insert(dq, 'libraries', original, {
                    'pending_delete': 3, 'transfer_target_id': library_id,
                    'group_id': None, 'scan_status': 'ready'})
                sq.execute('SELECT * FROM user_category_permissions WHERE library_id=?', (library_id,))
                for permission in sq.fetchall():
                    insert(dq, 'user_category_permissions', permission, {'library_id': target_id})
            dst.commit()
        sq.execute('UPDATE libraries SET transfer_target_id=? WHERE id=? AND pending_delete=2', (target_id, library_id))
        return target_id


def _copy_books(sq, dq, books, target_id, with_details=False):
    ids = {}
    new_ids = {}
    for book in books:
        dq.execute('SELECT id,library_id FROM books WHERE file_path=?', (book['file_path'],))
        existing = dq.fetchone()
        if existing:
            if int(existing['library_id'] or 0) != int(target_id):
                raise ValueError(f'대상 보관함의 다른 카테고리에 같은 파일이 있습니다: {book["file_path"]}')
            ids[int(book['id'])] = int(existing['id'])
        else:
            new_ids[int(book['id'])] = insert(dq, 'books', book, {'library_id': target_id})
    ids.update(new_ids)
    if new_ids:
        for table in BOOK_DEPENDENTS:
            if not columns(sq, table):
                continue
            if not columns(dq, table):
                raise ValueError(f'대상 보관함에 기록을 보존할 테이블이 없습니다: {table}')
            sq.execute(f'SELECT * FROM `{table}` WHERE book_id IN ({_marks(new_ids)})', list(new_ids))
            for row in sq.fetchall():
                overrides = {'book_id': new_ids[int(row['book_id'])]}
                if table == 'gdrive_book_copies':
                    overrides['library_id'] = target_id
                insert(dq, table, row, overrides)
    from repositories.category_transfer_collections import copy_collection_memberships
    memberships = copy_collection_memberships(
        sq, dq, ids, '%s' if database.is_mariadb_mode() else '?', columns_of=columns)
    return (ids, memberships) if with_details else ids


@operation_guard()
def rollback_empty_transfer(source, target, library_id, target_id):
    """Restore visibility after a pre-copy conflict; never undo a partial move."""
    with transaction(source) as src, transaction(target) as dst:
        sq,dq=src.cursor(),dst.cursor()
        dq.execute('SELECT id FROM books WHERE library_id=? LIMIT 1',(target_id,))
        if dq.fetchone():
            return False
        dq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?',(target_id,))
        receiver=dq.fetchone()
        if not receiver or int(receiver['pending_delete'] or 0)!=3 or int(receiver['transfer_target_id'] or 0)!=int(library_id):
            return False
        sq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?',(library_id,))
        marker=sq.fetchone()
        if not marker or int(marker['pending_delete'] or 0)!=2 or int(marker['transfer_target_id'] or 0)!=int(target_id):
            return False
        dq.execute('DELETE FROM user_category_permissions WHERE library_id=?',(target_id,))
        dq.execute('DELETE FROM libraries WHERE id=? AND pending_delete=3',(target_id,))
        dst.commit()
        sq.execute('UPDATE libraries SET pending_delete=0,transfer_target_id=NULL WHERE id=? AND pending_delete=2 AND transfer_target_id=?',(library_id,target_id))
        return True


@operation_guard()
def transfer_chunk(source, target, library_id, target_id, batch_size=200):
    with transaction(source) as src, transaction(target) as dst:
        sq, dq = src.cursor(), dst.cursor()
        sq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?', (library_id,))
        marker = sq.fetchone()
        if not marker:
            return 0
        if int(marker['pending_delete'] or 0) != 2 or int(marker['transfer_target_id'] or 0) != int(target_id):
            raise ValueError('카테고리 이동 상태가 변경됐습니다.')
        dq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?', (target_id,))
        receiver = dq.fetchone()
        if not receiver or int(receiver['pending_delete'] or 0) != 3 or int(receiver['transfer_target_id'] or 0) != int(library_id):
            raise ValueError('대상 카테고리의 이동 상태가 올바르지 않습니다.')
        lock = ' FOR UPDATE' if database.is_mariadb_mode() else ''
        sq.execute('SELECT * FROM books WHERE library_id=? ORDER BY id LIMIT ?'+lock, (library_id, int(batch_size)))
        books = [dict(row) for row in sq.fetchall()]
        if not books:
            return 0
        mapping, memberships = _copy_books(sq, dq, books, target_id, with_details=True)
        from repositories.category_transfer_plugin_state import copy_plugin_state, cleanup_plugin_state
        dialect = '%s' if database.is_mariadb_mode() else '?'
        plugin_state = copy_plugin_state(sq, dq, mapping, int(library_id), int(target_id),
                                         source, target, books, dialect)
        _validate_deferred_plugin_references(
            sq, plugin_state['deferred_keys'], source, library_id, books)
        if any(warning.get('reason') == 'manual_relation_not_transferred'
               for warning in plugin_state['warnings']):
            raise ValueError('관련작품 수동 관계를 안전하게 옮길 수 없어 이동을 보류했습니다.')
        dst.commit()  # Never remove source rows before their copies are durable.
        old_ids = list(mapping)
        if source == 'general':
            _kosync(sq, source, old_ids, target, mapping)
        else:
            _kosync(dq, source, old_ids, target, mapping)
            dst.commit()
        _purge_books(sq, old_ids)
        sq.execute(f'DELETE FROM books WHERE id IN ({_marks(old_ids)})', old_ids)
        from repositories.category_transfer_collections import cleanup_transferred_series_memberships
        cleanup_transferred_series_memberships(
            sq, memberships['source_series_items'], dialect,
            destination_committed=True, columns_of=columns)
        cleanup_plugin_state(sq, plugin_state['cleanup'], dialect)
        warnings = memberships['warnings'] + plugin_state['warnings']
        if warnings:
            import logging
            logging.getLogger('bookoasis').warning('카테고리 이관 보존 안내: %s', warnings)
        return len(books)


@operation_guard()
def delete_chunk(kind, library_id, batch_size=200):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT pending_delete FROM libraries WHERE id=?', (library_id,))
        marker = q.fetchone()
        if not marker:
            return 0
        if int(marker['pending_delete'] or 0) not in (1, 2):
            raise ValueError('삭제 대기 표시가 없는 카테고리는 정리하지 않습니다.')
        q.execute('SELECT id FROM books WHERE library_id=? ORDER BY id LIMIT ?', (library_id, int(batch_size)))
        ids = [int(row['id']) for row in q.fetchall()]
        if ids:
            from repositories.series_delete_repository_shared import _clear_plugin_series_state
            q.execute(f'SELECT library_id,COALESCE(NULLIF(series_name,\'\'),title) AS series_key FROM books WHERE id IN ({_marks(ids)})', ids)
            groups = {(int(row['library_id']), row['series_key']) for row in q.fetchall()}
            _clear_plugin_series_state(q, kind, groups, ids,
                                       '%s' if database.is_mariadb_mode() else '?')
            if kind == 'general':
                _kosync(q, kind, ids)
            else:
                with transaction('general') as general:
                    _kosync(general.cursor(), kind, ids)
            _purge_books(q, ids)
            q.execute(f'DELETE FROM books WHERE id IN ({_marks(ids)})', ids)
            return len(ids)
        # The other media types keep their own parent/child records.
        for parent, children, fk in (
                ('audiobooks', ('audiobook_progress', 'audiobook_track_progress', 'audiobook_music_lookups', 'audiobook_tracks'), 'audiobook_id'),
                ('videos', ('video_episode_progress', 'video_progress', 'video_episodes'), 'video_id')):
            if not columns(q, parent):
                continue
            q.execute(f'SELECT id FROM `{parent}` WHERE library_id=? ORDER BY id LIMIT ?', (library_id, max(1,int(batch_size)//10)))
            ids = [int(row['id']) for row in q.fetchall()]
            if not ids:
                continue
            if parent == 'audiobooks' and columns(q, 'audiobook_progress'):
                q.execute(f'DELETE FROM audiobook_progress WHERE current_track_id IN (SELECT id FROM audiobook_tracks WHERE audiobook_id IN ({_marks(ids)}))', ids)
            if parent == 'videos' and columns(q, 'video_progress'):
                q.execute(f'DELETE FROM video_progress WHERE current_episode_id IN (SELECT id FROM video_episodes WHERE video_id IN ({_marks(ids)}))', ids)
            for child in children:
                if columns(q, child):
                    q.execute(f'DELETE FROM `{child}` WHERE `{fk}` IN ({_marks(ids)})', ids)
            if columns(q, 'collection_items'):
                q.execute(f'DELETE FROM collection_items WHERE `{fk}` IN ({_marks(ids)})', ids)
            q.execute(f'DELETE FROM `{parent}` WHERE id IN ({_marks(ids)})', ids)
            return len(ids)
        return 0


@operation_guard()
def finalize_delete(kind, library_id):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT * FROM libraries WHERE id=?', (library_id,))
        row = q.fetchone()
        if not row:
            return
        if int(row['pending_delete'] or 0) not in (1, 2):
            raise ValueError('대기 중인 카테고리만 정리할 수 있습니다.')
        for parent in ('books', 'audiobooks', 'videos'):
            if columns(q, parent):
                q.execute(f'SELECT id FROM `{parent}` WHERE library_id=? LIMIT 1', (library_id,))
                if q.fetchone():
                    raise ValueError('아직 처리하지 않은 자료가 남아 있습니다.')
        _drop_summaries(q, library_id)
        q.execute('DELETE FROM user_category_permissions WHERE library_id=?', (library_id,))
        if columns(q, 'scanner_progress'):
            q.execute('DELETE FROM scanner_progress WHERE library_id=?', (str(library_id),))
        if row['physical_path'] and columns(q, 'folder_mtimes'):
            from tools.scanner.path_utils import canonical_path, descendant_like_pattern
            for root in str(row['physical_path']).splitlines():
                q.execute("DELETE FROM folder_mtimes WHERE folder_path=? OR folder_path LIKE ? ESCAPE '!'",
                          (canonical_path(root), descendant_like_pattern(root)))
        q.execute('DELETE FROM libraries WHERE id=?', (library_id,))


@operation_guard()
def finish_transfer(target, target_id, source_id):
    with transaction(target) as conn:
        q = conn.cursor()
        q.execute('UPDATE libraries SET pending_delete=0,transfer_target_id=NULL WHERE id=? AND pending_delete=3 AND transfer_target_id=?',
                  (target_id, source_id))
