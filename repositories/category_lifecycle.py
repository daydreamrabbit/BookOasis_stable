"""Category delete and move in small steps that survive a restart (SQLite and MariaDB).

libraries.pending_delete keeps the state of a library: 0 normal, 1 delete pending,
2 move source, 3 move receiver. transfer_target_id links the two sides of a move.

Each step runs in its own transaction under the category operation lock, so a crash
leaves a state that the next run continues from. Only database rows are removed:
media files and shared covers stay. A move commits each chunk in the destination
before it removes the chunk from the source. In the source transaction that removes
a book, the move writes a book_transfer_map row, so a reader save that arrives late
can follow the book to its new row.

On MariaDB these transactions run at READ COMMITTED and lock a chunk's books before
reading anything else. A reader save holds its book row in share mode while it
writes, so a chunk never copies an older progress row and then deletes the newer one.

Errors are CategoryOperationError: a code and a translated message that are safe to
show. File paths and settings keys go to the log only.
"""
import hashlib
import json
import logging
import re
import time
from collections import Counter
from contextlib import contextmanager

import database
from repositories.book_transfer_map import moved_to, record_moves
from utils.category_operation_lock import operation_guard
from utils.library_errors import LibraryFormError
from utils.media_types import DEFAULT_LIBRARY_KINDS, UNSPECIFIED_LIBRARY_KIND

_log = logging.getLogger('kiwiki')

KINDS = ('general', 'adult', 'audiobook', 'video')
TRANSFER_KINDS = ('general', 'adult')
TASK_TYPES = ('library_delete', 'library_transfer')
BOOK_DEPENDENTS = ('user_progress', 'user_reading_log', 'book_offsets', 'user_favorites',
                   'tts_progress', 'book_annotations', 'epub_bookmarks', 'gdrive_book_copies',
                   'reading_progress_sync_state', 'image_drawings')
# Rows under an audiobook or video, removed before their parent.
_MEDIA_CHILDREN = (
    ('audiobooks', 'audiobook_id', ('audiobook_progress', 'audiobook_track_progress', 'audiobook_listen_log',
                                    'audiobook_music_lookups', 'audiobook_tracks')),
    ('videos', 'video_id', ('video_episode_progress', 'video_progress', 'video_episodes')),
)
# Queue rows that only exist for one library (services/scanner_queue.py builds these keys).
_LIBRARY_TASK_PREFIXES = ('library_scan', 'cover_scan', 'lazy_scan_library')
# Scan deliveries that the scan listener has not acknowledged (services/scan_delivery.py).
_OPEN_DELIVERY_STATES = ('building', 'ready', 'sending')
_ID_CHUNK = 500  # well under the bound-parameter limits of SQLite and MariaDB
# A failed category step keeps only "<code> [<reference>]" for the queue page; the cause is in the log.
FAILURE_CODE = 'category_operation_failed'
_FAILURE_LINE = re.compile(r'([a-z][a-z0-9_]{0,63}) \[([0-9a-f]{12})\]')
_TASK_OPTIONS = ('db_type', 'library_id', 'to_type', 'target_library_id', 'library_name')


class CategoryOperationError(LibraryFormError):
    """A category step stopped. The code and message are safe to show; details are logged."""


def _error(code, key, detail=None, *args):
    if detail:
        _log.warning('Category operation stopped [%s]: ' + detail, code, *args)
    return CategoryOperationError(code, key)


def _state_changed(detail=None, *args):
    return _error('category_operation_state_changed', 'api.library_operation.state_changed', detail, *args)


def _conflict(detail, *args):
    return _error('category_transfer_conflict', 'api.library_operation.transfer_conflict', detail, *args)


class LibraryNotWritable(LibraryFormError):
    """A scan reached a library that is gone or that a category delete or move owns."""

    def __init__(self):
        super().__init__('library_pending', 'api.library_operation.pending')


def _missing_pending_column(error):
    text = str(error).lower()
    return 'pending_delete' in text and ('no such column' in text or bool(error.args and error.args[0] == 1054))


def _pending_state(cursor, library_id, lock):
    """pending_delete of the library, None when its row is gone.

    A schema without the lifecycle column answers 0: nothing can own the library there.
    The dialect comes from the caller's cursor, as in the scanner engine: MariaDB cursors
    are wrapped (database.MariadbCursorWrapper)."""
    try:
        if lock and hasattr(cursor, '_cursor'):
            cursor.execute('SELECT pending_delete FROM libraries WHERE id=? FOR UPDATE', (library_id,))
        else:
            if lock:
                cursor.execute('UPDATE libraries SET pending_delete=pending_delete WHERE id=?', (library_id,))
            cursor.execute('SELECT pending_delete FROM libraries WHERE id=?', (library_id,))
        row = cursor.fetchone()
    except Exception as error:
        if _missing_pending_column(error):
            return 0
        raise
    return None if row is None else int(row['pending_delete'] or 0)


def library_open(cursor, library_id):
    """A plain read, without a lock: no category delete or move owns the library now."""
    return _pending_state(cursor, library_id, lock=False) == 0


def require_library_writable(cursor, library_id):
    """Refuse, inside a scanner write transaction, a library that is gone or marked.

    Call it just before the commit. On SQLite the no-op UPDATE takes the database write
    lock, so no category step can mark the library before this transaction ends. On
    MariaDB the locking read sees a mark that committed first, and a later mark waits."""
    if _pending_state(cursor, library_id, lock=True) != 0:
        _log.info('Scan stopped: library %s is being deleted or moved', library_id)
        raise LibraryNotWritable()


def require_book_library_writable(cursor, book_id, library_id):
    """require_library_writable for the library that a book is in now. Call it just before the commit.

    A folder-watch move can change the library of a book. When the book row is gone,
    library_id (where the caller found the book) is checked instead, so a write that
    lost its book to a category delete or move is refused, not reported as done."""
    lock = ' FOR UPDATE' if hasattr(cursor, '_cursor') else ''
    cursor.execute('SELECT library_id FROM books WHERE id=?' + lock, (book_id,))
    row = cursor.fetchone()
    require_library_writable(cursor, row['library_id'] if row else library_id)


def assert_book_writable(cursor, book_id):
    """Keep older server scan repositories on the current library write guard."""
    lock = ' FOR UPDATE' if hasattr(cursor, '_cursor') else ''
    cursor.execute('SELECT library_id FROM books WHERE id=? AND COALESCE(is_deleted, 0)=0' + lock,
                   (book_id,))
    row = cursor.fetchone()
    if not row:
        return False
    require_library_writable(cursor, row['library_id'])
    return True


def library_writable(kind, library_id):
    """library_open on a connection of its own, for checks outside a scan transaction."""
    with database.connection(kind) as conn:
        return library_open(conn.cursor(), library_id)


def _mariadb():
    return database.is_mariadb_mode()


def _locking():
    return ' FOR UPDATE' if _mariadb() else ''


def _placeholder():
    return '%s' if _mariadb() else '?'


def _start(conn, write):
    if _mariadb():
        # Plain reads must see the latest commit: a chunk copies the rows it then deletes.
        conn.cursor().execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
    elif write:
        conn.cursor().execute('BEGIN IMMEDIATE')


def _commit(conn):
    """Commit and keep the next MariaDB transaction of this connection at READ COMMITTED."""
    conn.commit()
    if _mariadb():
        conn.cursor().execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')


@contextmanager
def transaction(kind, write=True):
    if kind not in KINDS:
        raise ValueError('unknown media database')
    conn = database.get_connection(kind)
    try:
        _start(conn, write)
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def columns(cursor, table):
    try:
        cursor.execute(f'SELECT * FROM `{table}` WHERE 1=0')
        return {row[0] for row in cursor.description}
    except Exception as error:
        # An optional table may be missing. Any other error stops the step rather
        # than skipping records.
        if 'no such table' in str(error).lower() or (error.args and error.args[0] == 1146):
            return set()
        raise


def insert(cursor, table, row, overrides=None):
    available = columns(cursor, table)
    data = {k: v for k, v in dict(row).items() if k != 'id' and k in available}
    data.update({k: v for k, v in (overrides or {}).items() if k in available})
    if not data:
        raise _conflict('no shared columns for %s', table)
    names = ','.join(f'`{key}`' for key in data)
    cursor.execute(f'INSERT INTO `{table}` ({names}) VALUES ({",".join("?" for _ in data)})', tuple(data.values()))
    return int(cursor.lastrowid)


def _marks(ids):
    return ','.join('?' for _ in ids)


def _chunks(ids):
    ids = list(ids)
    for start in range(0, len(ids), _ID_CHUNK):
        yield ids[start:start + _ID_CHUNK]


def _plugin_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _validate_deferred_plugin_references(cursor, keys, source, library_id, books, *, locking=True):
    """A deferred Rabbit key may only point at a book of the same series that is still here."""
    identities = {}
    for name in {str(book.get('series_name') or '') for book in books}:
        for prefix, identity in (
                ('metadata_hold:', [str(library_id), name]),
                ('publication_dates:', [str(library_id), name]),
                ('collection-history:v1:', [source, library_id, name.casefold()])):
            identities['rabbit_plugins:' + prefix + _plugin_hash(identity)] = name
    current_ids = {int(book['id']) for book in books}
    lock = _locking() if locking else ''
    for key in keys:
        cursor.execute('SELECT `value` FROM settings WHERE `key`=?' + lock, (key,))
        setting = cursor.fetchone()
        value = json.loads(setting['value']) if setting else {}
        anchor = value.get('book_id')
        if (type(anchor) not in (int, str) or not str(anchor).isdigit()
                or int(anchor) <= 0 or str(int(anchor)) != str(anchor)):
            raise _conflict('settings key %s names an invalid book id', key)
        cursor.execute('SELECT id,library_id,series_name FROM books WHERE id=?' + lock, (anchor,))
        book = cursor.fetchone()
        expected_series = identities.get(key)
        if (not book or int(book['id']) in current_ids
                or int(book['library_id'] or 0) != int(library_id)
                or expected_series is None or str(book['series_name'] or '') != expected_series
                or ('series_name' in value and str(value['series_name']) != expected_series)):
            raise _conflict('settings key %s points at a book that is gone or in another series', key)


def _purge_books(cursor, ids):
    for chunk in _chunks(ids):
        marks = _marks(chunk)
        for table in BOOK_DEPENDENTS + ('collection_items',):
            if columns(cursor, table):
                cursor.execute(f'DELETE FROM `{table}` WHERE book_id IN ({marks})', chunk)


def _kosync(cursor, from_type, ids, to_type=None, mapping=None):
    if not ids or not columns(cursor, 'kosync_documents'):
        return
    if to_type is None:
        for chunk in _chunks(ids):
            cursor.execute(f'DELETE FROM kosync_documents WHERE db_type=? AND book_id IN ({_marks(chunk)})',
                           [from_type] + list(chunk))
    else:
        for old, new in mapping.items():
            cursor.execute('UPDATE kosync_documents SET db_type=?,book_id=? WHERE db_type=? AND book_id=?',
                           (to_type, new, from_type, old))


def _drop_summaries(cursor, library_id):
    for table in ('series_summary', 'series'):
        if columns(cursor, table):
            cursor.execute(f'DELETE FROM `{table}` WHERE library_id=?', (library_id,))


def _require_transfer_map(cursor):
    # Without the map a reader save for a moved book would have nowhere to go.
    if not columns(cursor, 'book_transfer_map'):
        raise _state_changed('book_transfer_map is missing; the schema update has not run')


def other_transfer_kind(kind):
    return TRANSFER_KINDS[1] if kind == TRANSFER_KINDS[0] else TRANSFER_KINDS[0]


def pending_operations():
    result = []
    for kind in KINDS:
        with transaction(kind, write=False) as conn:
            q = conn.cursor()
            q.execute('SELECT id,name,pending_delete,transfer_target_id FROM libraries WHERE pending_delete IN (1,2)')
            result.extend({'db_type': kind, **dict(row)} for row in q.fetchall())
    return result


def _receiver_of(target, source_id):
    with transaction(target, write=False) as conn:
        q = conn.cursor()
        q.execute('SELECT id,name FROM libraries WHERE pending_delete=3 AND transfer_target_id=?', (source_id,))
        rows = [dict(row) for row in q.fetchall()]
    return rows[0] if len(rows) == 1 else None


def orphaned_receivers():
    """Receivers (3) whose source library is already gone: only finish_transfer is left."""
    result = []
    for target in TRANSFER_KINDS:
        source = other_transfer_kind(target)
        with transaction(target, write=False) as conn:
            q = conn.cursor()
            q.execute('SELECT id,name,transfer_target_id FROM libraries WHERE pending_delete=3')
            receivers = [dict(row) for row in q.fetchall()]
        for row in receivers:
            with transaction(source, write=False) as conn:
                q = conn.cursor()
                q.execute('SELECT id FROM libraries WHERE id=?', (row['transfer_target_id'],))
                if q.fetchone() is None:
                    result.append({'db_type': source, 'id': row['transfer_target_id'],
                                   'to_type': target, 'target_library_id': row['id'], 'name': row['name']})
    return result


def failure_line(code, reference):
    return f'{code} [{reference}]'


def parse_failure_line(message):
    """(code, reference) of a step's stored failure_line(). Any other text is the general
    failure without a reference, so no cause reaches a page."""
    first_line = str(message or '').strip().split('\n', 1)[0].strip()
    match = _FAILURE_LINE.fullmatch(first_line)
    return (match.group(1), match.group(2)) if match else (FAILURE_CODE, None)


def _task_options(raw):
    try:
        options = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    return options if isinstance(options, dict) else {}


def failed_operations(limit=20):
    """Failed category steps for the admin queue page: a code and a reference, never the cause."""
    with transaction('general', write=False) as conn:
        q = conn.cursor()
        if not columns(q, 'scanner_tasks'):
            return []
        q.execute("SELECT task_type,task_key,kwargs,error_message,finished_at FROM scanner_tasks "
                  "WHERE task_type IN ('library_delete','library_transfer') AND status IN ('failed','cancelled') "
                  "ORDER BY id DESC LIMIT ?", (int(limit),))
        rows = [dict(row) for row in q.fetchall()]
    result = []
    for row in rows:
        options = _task_options(row['kwargs'])
        code, reference = parse_failure_line(row['error_message'])
        result.append({
            'type': row['task_type'], 'key': row['task_key'],
            'kwargs': {name: options[name] for name in _TASK_OPTIONS if name in options},
            'error_code': code,
            'error_id': reference,
            'finished_at': row['finished_at'],
        })
    return result


def category_task(key):
    """The queue row of one category step: task_type, status and options, or None."""
    with transaction('general', write=False) as conn:
        q = conn.cursor()
        q.execute("SELECT task_type,status,kwargs FROM scanner_tasks "
                  "WHERE task_key=? AND task_type IN ('library_delete','library_transfer')", (key,))
        row = q.fetchone()
    if row is None:
        return None
    return {'task_type': row['task_type'], 'status': row['status'], 'options': _task_options(row['kwargs'])}


def forget_failed_task(key):
    with transaction('general') as conn:
        conn.cursor().execute("DELETE FROM scanner_tasks WHERE task_key=? AND status IN ('failed','cancelled')", (key,))


def retry_target(task_type, kind, library_id, to_type=None):
    """Whether a failed category step can still run: ('run', receiver id or None), ('done', None)
    when its work already finished, or ('changed', None) when the library left that state."""
    with transaction(kind, write=False) as conn:
        q = conn.cursor()
        q.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?', (library_id,))
        marker = q.fetchone()
    if task_type == 'library_delete':
        if marker is None:
            return 'done', None
        return ('run', None) if int(marker['pending_delete'] or 0) == 1 else ('changed', None)
    if marker is None:
        # The source is gone: a receiver can still be finished.
        receiver = _receiver_of(to_type, library_id)
        return ('run', int(receiver['id'])) if receiver else ('done', None)
    if int(marker['pending_delete'] or 0) != 2:
        return 'changed', None
    target_id = marker['transfer_target_id']
    return 'run', int(target_id) if target_id else None


def forget_library_tasks(kind, library_id, *, scans=True, task_types=TASK_TYPES):
    """Drop queue rows that only this library used: scan keys and failed category steps.

    Keys match exactly, so library 1 never touches library 11 or another database's
    library 1. A pending or running category step keeps its row."""
    library_id = int(library_id)
    category_keys = [f'{task_type}_{kind}_{library_id}' for task_type in task_types]
    with transaction('general') as conn:
        q = conn.cursor()
        if not columns(q, 'scanner_tasks'):
            return
        if scans:
            scan_keys = [f'{prefix}_{kind}_{library_id}' for prefix in _LIBRARY_TASK_PREFIXES]
            q.execute(f'DELETE FROM scanner_tasks WHERE task_key IN ({_marks(scan_keys)})', scan_keys)
        q.execute(f"DELETE FROM scanner_tasks WHERE task_key IN ({_marks(category_keys)}) "
                  "AND status IN ('failed','cancelled')", category_keys)


@operation_guard()
def mark_delete(kind, library_id):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT pending_delete FROM libraries WHERE id=?' + _locking(), (library_id,))
        row = q.fetchone()
        if not row:
            raise _error('library_not_found', 'api.err_library_not_found')
        if int(row['pending_delete'] or 0) not in (0, 1):
            raise _error('library_pending', 'api.library_operation.pending')
        q.execute('UPDATE libraries SET pending_delete=1 WHERE id=? AND COALESCE(pending_delete,0)=0', (library_id,))
        _drop_summaries(q, library_id)


def _require_target_kind(cursor, code):
    if code in (None, '', UNSPECIFIED_LIBRARY_KIND) or code in DEFAULT_LIBRARY_KINDS:
        return
    # SQLite already holds the write lock (BEGIN IMMEDIATE); MariaDB locks the kind row.
    cursor.execute('SELECT code FROM library_kinds WHERE code=?' + _locking(), (code,))
    if cursor.fetchone() is None:
        raise LibraryFormError('invalid_content_kind', 'api.library_mutation.invalid_content_kind')


def _require_transfer_kinds(source, target):
    if source not in TRANSFER_KINDS or target not in TRANSFER_KINDS or source == target:
        raise _error('library_transfer_types', 'api.library_operation.transfer_types')


def _clear_transfer_marker(sq, src, library_id):
    sq.execute('UPDATE libraries SET pending_delete=0 WHERE id=? AND pending_delete=2 '
               'AND transfer_target_id IS NULL', (library_id,))
    _commit(src)


@operation_guard()
def prepare_transfer(source, target, library_id, content_kind=None, *, resume=False):
    """Mark the source (2) and create or find its receiver (3). Safe to call again.

    A failure before the receiver commits clears a marker that this call set, so the
    caller's error is true and a retry works. Once the receiver may be committed the
    marker stays, and the worker's recovery check finishes the move.

    resume is the worker's call: it continues only a library that is still marked under
    the lock, never one that a failed request has just put back."""
    _require_transfer_kinds(source, target)
    with transaction(source) as src:
        sq = src.cursor()
        _require_transfer_map(sq)
        sq.execute('SELECT * FROM libraries WHERE id=?' + _locking(), (library_id,))
        row = sq.fetchone()
        if not row:
            raise _error('library_not_found', 'api.err_library_not_found')
        if resume and int(row['pending_delete'] or 0) != 2:
            raise _state_changed('%s library %s is no longer marked for its move', source, library_id)
        if int(row['pending_delete'] or 0) not in (0, 2):
            raise _error('library_pending', 'api.library_operation.pending')
        original = dict(row)
        marked_here = int(row['pending_delete'] or 0) == 0
        # The source marker is durable before any receiver row exists.
        sq.execute('UPDATE libraries SET pending_delete=2 WHERE id=? AND COALESCE(pending_delete,0)=0', (library_id,))
        _drop_summaries(sq, library_id)
        _commit(src)
        staged = False
        try:
            with transaction(target) as dst:
                dq = dst.cursor()
                _require_transfer_map(dq)
                dq.execute('SELECT id FROM libraries WHERE pending_delete=3 AND transfer_target_id=?', (library_id,))
                resumed = dq.fetchall()
                if len(resumed) > 1:
                    raise _error('category_transfer_inconsistent', 'api.library_operation.inconsistent',
                                 'two receivers in %s for %s library %s', target, source, library_id)
                if resumed:
                    target_id = int(resumed[0]['id'])
                else:
                    dq.execute('SELECT id FROM libraries WHERE name=?', (original['name'],))
                    if dq.fetchone():
                        raise _error('library_name_exists', 'api.err_library_name_exists')
                    kind_code = original.get('content_kind') if content_kind is None else content_kind
                    _require_target_kind(dq, kind_code)
                    target_id = insert(dq, 'libraries', original, {
                        'pending_delete': 3, 'transfer_target_id': library_id, 'content_kind': kind_code,
                        'group_id': None, 'scan_status': 'ready'})
                    sq.execute('SELECT * FROM user_category_permissions WHERE library_id=?', (library_id,))
                    for permission in sq.fetchall():
                        insert(dq, 'user_category_permissions', permission, {'library_id': target_id})
                staged = True  # only the commit is left
        except LibraryFormError:
            # Nothing was copied: the library goes back to normal.
            _clear_transfer_marker(sq, src, library_id)
            raise
        except Exception:
            # Busy, lost or out of connections. Before the commit nothing exists in the
            # destination, so a marker this call set is cleared. A failed commit may have
            # kept the receiver: then the marker stays and the worker finishes the move.
            if marked_here and not staged:
                try:
                    _clear_transfer_marker(sq, src, library_id)
                except Exception as error:
                    _log.warning('Category move of %s library %s keeps its marker: clearing it failed (%s)',
                                 source, library_id, type(error).__name__)
            raise
        sq.execute('UPDATE libraries SET transfer_target_id=? WHERE id=? AND pending_delete=2', (target_id, library_id))
        return target_id


def _note_personal_favorites(dq):
    """Copied favorites are a personal write: on MariaDB the legacy favorites backfill must not run over them."""
    if _mariadb():
        from repositories.mariadb.favorite_backfill import mark_personal_favorite_write
        mark_personal_favorite_write(dq)


def _copy_books(sq, dq, books, target_id, *, locking):
    ids, new_ids = {}, {}
    for book in books:
        dq.execute('SELECT id,library_id FROM books WHERE file_path=?', (book['file_path'],))
        existing = dq.fetchone()
        if existing:
            if int(existing['library_id'] or 0) != int(target_id):
                raise _conflict('book %s is already in another library of the destination: %s',
                                book['id'], book['file_path'])
            ids[int(book['id'])] = int(existing['id'])
        else:
            new_ids[int(book['id'])] = insert(dq, 'books', book, {'library_id': target_id})
    resumed = list(ids.values())
    ids.update(new_ids)
    if ids:
        _copy_dependents(sq, dq, ids, resumed, target_id, _locking() if locking else '')
    from repositories.category_transfer_collections import copy_collection_memberships
    memberships = copy_collection_memberships(sq, dq, ids, _placeholder(), columns_of=columns, locking=locking)
    return ids, memberships


# Tables with one row per reader and book that KOReader can also write (services/kosync_service.py).
_PER_READER = ('user_progress', 'reading_progress_sync_state')
_READING_LOG = 'user_reading_log'


def _newer_progress(copy_row, source_row):
    if source_row is None:
        return True
    mine, theirs = copy_row.get('last_read_at'), source_row.get('last_read_at')
    return mine is not None and (theirs is None or str(mine) > str(theirs))


def _copy_dependents(sq, dq, ids, resumed, target_id, lock):
    """Copy the reader rows of the books in ids (source id -> copy id).

    A copy in resumed comes from an earlier try whose source step did not commit. Readers kept saving to
    the source book since then, so its rows replace the copy's. KOReader can save to the copy, though:
    an adult-to-general move points its documents at the copies with the destination commit
    (transfer_chunk). Per reader, the newer position stays, and reading-log rows from both sides add up."""
    kept = set()  # (copy id, user id) whose own position is newer than the source's
    for table in BOOK_DEPENDENTS:
        if not columns(sq, table):
            continue
        if not columns(dq, table):
            raise _conflict('destination has no %s table', table)
        rows = []
        for chunk in _chunks(ids):
            sq.execute(f'SELECT * FROM `{table}` WHERE book_id IN ({_marks(chunk)})' + lock, chunk)
            rows.extend(dict(row) for row in sq.fetchall())
        logged = Counter()
        shared = sorted((columns(sq, table) & columns(dq, table)) - {'id', 'book_id'})
        for chunk in _chunks(resumed):
            dq.execute(f'SELECT * FROM `{table}` WHERE book_id IN ({_marks(chunk)})' + lock, chunk)
            mine = [dict(row) for row in dq.fetchall()]
            if table == _READING_LOG:
                logged.update((int(row['book_id']), *(str(row.get(name)) for name in shared)) for row in mine)
                continue
            if table == 'user_progress':
                theirs = {(ids[int(row['book_id'])], row['user_id']): row for row in rows}
                kept.update((int(row['book_id']), row['user_id']) for row in mine
                            if _newer_progress(row, theirs.get((int(row['book_id']), row['user_id']))))
            if table in _PER_READER:
                for row in mine:
                    if (int(row['book_id']), row['user_id']) not in kept:
                        dq.execute(f'DELETE FROM `{table}` WHERE book_id=? AND user_id=?',
                                   (row['book_id'], row['user_id']))
            else:
                dq.execute(f'DELETE FROM `{table}` WHERE book_id IN ({_marks(chunk)})', chunk)
        if rows and table == 'user_favorites':
            _note_personal_favorites(dq)
        for row in rows:
            copy_id = ids[int(row['book_id'])]
            if table in _PER_READER and (copy_id, row['user_id']) in kept:
                continue
            if table == _READING_LOG:
                entry = (copy_id, *(str(row.get(name)) for name in shared))
                if logged[entry]:
                    logged[entry] -= 1
                    continue
            overrides = {'book_id': copy_id}
            if table == 'gdrive_book_copies':
                overrides['library_id'] = target_id
            insert(dq, table, row, overrides)


def _copy_chunk(sq, dq, source, target, library_id, target_id, books, *, trial):
    """Copy one set of books with their collections and Rabbit state, or stop on a conflict.

    A trial copy (preflight_transfer) is always rolled back. It takes no locking reads and
    writes no Rabbit settings, so on MariaDB a rating or Rabbit save never waits for it."""
    from repositories.category_transfer_plugin_state import copy_plugin_state
    try:
        mapping, memberships = _copy_books(sq, dq, books, target_id, locking=not trial)
        plugin_state = copy_plugin_state(sq, dq, mapping, int(library_id), int(target_id),
                                         source, target, books, _placeholder(), dry_run=trial)
        _validate_deferred_plugin_references(sq, plugin_state['deferred_keys'], source, library_id, books,
                                             locking=not trial)
    except LibraryFormError:
        raise
    except ValueError as error:
        # Collection and Rabbit conflicts name settings keys: they stay in the log.
        raise _conflict('%s', error) from error
    if any(warning.get('reason') == 'manual_relation_not_transferred' for warning in plugin_state['warnings']):
        raise _conflict('a manual related-work relation of %s library %s cannot move', source, library_id)
    return mapping, memberships, plugin_state


def _transfer_markers(sq, dq, library_id, target_id):
    sq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?', (library_id,))
    marker = sq.fetchone()
    dq.execute('SELECT pending_delete,transfer_target_id FROM libraries WHERE id=?', (target_id,))
    receiver = dq.fetchone()
    return marker, receiver


def _is_pair(marker, receiver, library_id, target_id):
    return bool(marker and receiver
                and int(marker['pending_delete'] or 0) == 2 and int(marker['transfer_target_id'] or 0) == int(target_id)
                and int(receiver['pending_delete'] or 0) == 3 and int(receiver['transfer_target_id'] or 0) == int(library_id))


@operation_guard()
def rollback_empty_transfer(source, target, library_id, target_id):
    """Put the library back after a conflict found before anything was copied."""
    with transaction(source) as src, transaction(target) as dst:
        sq, dq = src.cursor(), dst.cursor()
        dq.execute('SELECT id FROM books WHERE library_id=? LIMIT 1', (target_id,))
        if dq.fetchone():
            return False
        marker, receiver = _transfer_markers(sq, dq, library_id, target_id)
        if not _is_pair(marker, receiver, library_id, target_id):
            return False
        dq.execute('DELETE FROM user_category_permissions WHERE library_id=?', (target_id,))
        dq.execute('DELETE FROM libraries WHERE id=? AND pending_delete=3', (target_id,))
        _commit(dst)
        sq.execute('UPDATE libraries SET pending_delete=0,transfer_target_id=NULL '
                   'WHERE id=? AND pending_delete=2 AND transfer_target_id=?', (library_id, target_id))
    forget_library_tasks(source, library_id, scans=False, task_types=('library_transfer',))
    return True


class _TrialCarry:
    """What earlier preflight pages wrote that the checks of a later page read.

    Every page is rolled back, but the chunks commit one after another. So each page
    first puts back:
    - the books id sequence. SQLite hands a rolled-back id out again (MariaDB does not),
      and the checks of a new book's Rabbit keys must look at the id its chunk will give it;
    - the collections earlier pages created and the series entries they added, so a second
      source collection of the same owner and name, or a colliding series entry, still stops
      the move. Book entries name earlier pages' copies, which no later page looks up.
    """

    def __init__(self):
        self.book_id = 0
        self.collections = []   # values of each collection a page created, in order
        self.series_items = []  # (index into collections, or None for a collection that was there, id, values)
        self._index = {}        # this page's id of each created collection -> its index

    def replay(self, dq):
        if self.book_id and not _mariadb():
            dq.execute("UPDATE sqlite_sequence SET seq=? WHERE name='books' AND seq<?", (self.book_id, self.book_id))
            dq.execute("INSERT INTO sqlite_sequence (name,seq) SELECT 'books',? "
                       "WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='books')", (self.book_id,))
        ids = [insert(dq, 'collections', values) for values in self.collections]
        self._index = {collection_id: index for index, collection_id in enumerate(ids)}
        for index, collection_id, values in self.series_items:
            if index is not None:
                collection_id = ids[index]
            else:
                # Another writer may have removed that collection or added the entry since.
                dq.execute('SELECT id FROM collections WHERE id=?', (collection_id,))
                if dq.fetchone() is None:
                    continue
                dq.execute('SELECT id FROM collection_items WHERE collection_id=? AND series_name=?',
                           (collection_id, values['series_name']))
                if dq.fetchone():
                    continue
            insert(dq, 'collection_items', values, {'collection_id': collection_id})

    def keep(self, mapping, memberships):
        self.book_id = max([self.book_id, *mapping.values()])
        for row in memberships['created']['collections']:
            self._index[row['id']] = len(self.collections)
            self.collections.append({name: value for name, value in row.items() if name != 'id'})
        for values in memberships['created']['series_items']:
            self.series_items.append((self._index.get(values['collection_id']), values['collection_id'], values))


# A writer that waits for SQLite's write lock retries at least every 100 ms (the busy handler).
_TRIAL_HOLD = 0.25   # after the preflight held the destination this long in total, others write
_WRITER_TURN = 0.15  # longer than that retry interval, so a waiting writer gets in


@operation_guard()
def preflight_transfer(source, target, library_id, target_id, page_size=200):
    """Copy the whole library once, a page at a time, and roll every page back.

    Every check of every chunk runs here first. A conflict leaves nothing committed,
    so rollback_empty_transfer can put the library back; the chunks that follow meet
    no conflict that the data already had. Each page has a destination transaction of
    its own, so no transaction holds the destination for longer than one page, and
    _TrialCarry gives each page what the earlier pages wrote that its checks read. On
    SQLite the preflight also pauses after every _TRIAL_HOLD it held the store's write
    lock, so reader saves and scans write in between instead of waiting for the end."""
    carry = _TrialCarry()
    total, last_id, busy = 0, 0, 0.0
    while True:
        with transaction(source, write=False) as src:
            sq = src.cursor()
            sq.execute('SELECT * FROM books WHERE library_id=? AND id>? ORDER BY id LIMIT ?',
                       (library_id, last_id, int(page_size)))
            books = [dict(row) for row in sq.fetchall()]
            if not books:
                return total
            with transaction(target) as dst:
                started = time.monotonic()  # SQLite holds the write lock from here (BEGIN IMMEDIATE)
                dq = dst.cursor()
                try:
                    carry.replay(dq)
                    mapping, memberships, _ = _copy_chunk(sq, dq, source, target, library_id, target_id,
                                                          books, trial=True)
                    carry.keep(mapping, memberships)
                finally:
                    dst.rollback()
            busy += time.monotonic() - started
        total += len(books)
        if len(books) < int(page_size):
            return total
        last_id = int(books[-1]['id'])
        if busy >= _TRIAL_HOLD and not _mariadb():
            time.sleep(_WRITER_TURN)
            busy = 0.0


@operation_guard()
def transfer_chunk(source, target, library_id, target_id, batch_size=200):
    from repositories.category_transfer_collections import cleanup_transferred_series_memberships
    from repositories.category_transfer_plugin_state import cleanup_plugin_state
    with transaction(source) as src, transaction(target) as dst:
        sq, dq = src.cursor(), dst.cursor()
        marker, receiver = _transfer_markers(sq, dq, library_id, target_id)
        if not marker:
            return 0
        if not _is_pair(marker, receiver, library_id, target_id):
            raise _state_changed('move of %s library %s no longer matches receiver %s', source, library_id, target_id)
        _require_transfer_map(sq)
        sq.execute('SELECT * FROM books WHERE library_id=? ORDER BY id LIMIT ?' + _locking(),
                   (library_id, int(batch_size)))
        books = [dict(row) for row in sq.fetchall()]
        if not books:
            return 0
        mapping, memberships, plugin_state = _copy_chunk(
            sq, dq, source, target, library_id, target_id, books, trial=False)
        _commit(dst)  # never remove source rows before their copies are durable
        old_ids = list(mapping)
        if source == 'general':
            _kosync(sq, source, old_ids, target, mapping)
        else:
            _kosync(dq, source, old_ids, target, mapping)
            _commit(dst)
        _purge_books(sq, old_ids)
        record_moves(sq, mapping, target)
        for chunk in _chunks(old_ids):
            sq.execute(f'DELETE FROM books WHERE id IN ({_marks(chunk)})', chunk)
        try:
            cleanup_transferred_series_memberships(
                sq, memberships['source_series_items'], _placeholder(),
                destination_committed=True, columns_of=columns)
            cleanup_plugin_state(sq, plugin_state['cleanup'], _placeholder())
        except LibraryFormError:
            raise
        except ValueError as error:
            raise _conflict('%s', error) from error
        warnings = memberships['warnings'] + plugin_state['warnings']
        if warnings:
            _log.info('Category move kept existing destination values: %s', warnings)
        return len(books)


@operation_guard()
def carry_new_grants(source, target, library_id, target_id):
    """Give the receiver the grants on the source that it lacks. Returns how many it added.

    prepare_transfer copied the grants that existed then. An account created before the receiver
    was committed holds a grant on the source alone (on MariaDB at READ COMMITTED its creation does
    not wait for the receiver). Run after the last chunk: finalize_delete removes the source grants."""
    with transaction(source) as src, transaction(target) as dst:
        sq, dq = src.cursor(), dst.cursor()
        marker, receiver = _transfer_markers(sq, dq, library_id, target_id)
        if not marker:
            return 0
        if not _is_pair(marker, receiver, library_id, target_id):
            raise _state_changed('move of %s library %s no longer matches receiver %s', source, library_id, target_id)
        # On MariaDB an account creation still running holds its read of this row: wait for its commit.
        sq.execute('SELECT id FROM libraries WHERE id=?' + _locking(), (library_id,))
        sq.fetchall()
        dq.execute('SELECT user_id FROM user_category_permissions WHERE library_id=?', (target_id,))
        present = {int(row['user_id']) for row in dq.fetchall()}
        sq.execute('SELECT * FROM user_category_permissions WHERE library_id=? ORDER BY user_id', (library_id,))
        added = 0
        for grant in sq.fetchall():
            if int(grant['user_id']) not in present:
                insert(dq, 'user_category_permissions', grant, {'library_id': target_id})
                added += 1
        return added


def _drop_scan_deliveries(cursor, library_id):
    if columns(cursor, 'scan_delivery_runs'):
        cursor.execute('DELETE FROM scan_delivery_books WHERE library_id=? OR run_id IN '
                       '(SELECT run_id FROM scan_delivery_runs WHERE library_id=?)', (library_id, library_id))
        cursor.execute('DELETE FROM scan_delivery_runs WHERE library_id=?', (library_id,))


@operation_guard()
def carry_scan_deliveries(source, target, library_id, target_id):
    """Re-point the scan deliveries not yet acknowledged to the receiver and the new book ids.

    The dispatcher holds a marked library's deliveries; sent with the old ids after the move,
    they would name books that are gone. Run after the last chunk, when book_transfer_map knows
    every new id. Returns how many runs it carried."""
    with transaction(source) as src, transaction(target) as dst:
        sq, dq = src.cursor(), dst.cursor()
        marker, receiver = _transfer_markers(sq, dq, library_id, target_id)
        if not marker:
            return 0
        if not _is_pair(marker, receiver, library_id, target_id):
            raise _state_changed('move of %s library %s no longer matches receiver %s', source, library_id, target_id)
        if not columns(sq, 'scan_delivery_runs'):
            return 0
        sq.execute(f'SELECT * FROM scan_delivery_runs WHERE library_id=? AND state IN ({_marks(_OPEN_DELIVERY_STATES)}) '
                   'ORDER BY seq', (library_id, *_OPEN_DELIVERY_STATES))
        runs = [dict(row) for row in sq.fetchall()]
        carried = 0
        for run in runs:
            sq.execute('SELECT book_id,new_book FROM scan_delivery_books WHERE run_id=? AND library_id=? AND delivered=0',
                       (run['run_id'], library_id))
            books = {int(row['book_id']): int(row['new_book'] or 0) for row in sq.fetchall()}
            rows = [(run['run_id'], target_id, new_id, books[old_id])
                    for old_id, (kind, new_id) in sorted(moved_to(sq, books).items()) if kind == target]
            if not rows and not int(run['catalog_only'] or 0):
                continue
            dq.execute('SELECT 1 FROM scan_delivery_runs WHERE run_id=?', (run['run_id'],))
            if dq.fetchone() is None:  # a retry finds the copy that an earlier try committed
                # In run order: the receiver has no runs of its own, and its new seq keeps the order.
                insert(dq, 'scan_delivery_runs', {k: v for k, v in run.items() if k != 'seq'}, {'library_id': target_id})
            if rows:
                dq.executemany('INSERT OR IGNORE INTO scan_delivery_books (run_id,library_id,book_id,new_book) '
                               'VALUES (?,?,?,?)', rows)
            carried += 1
        _commit(dst)  # the copies are durable before the source rows go
        _drop_scan_deliveries(sq, library_id)
        return carried


@operation_guard()
def delete_chunk(kind, library_id, batch_size=200):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT pending_delete FROM libraries WHERE id=?', (library_id,))
        marker = q.fetchone()
        if not marker:
            return 0
        if int(marker['pending_delete'] or 0) not in (1, 2):
            raise _state_changed('%s library %s is not marked for removal', kind, library_id)
        if columns(q, 'books'):
            q.execute('SELECT id FROM books WHERE library_id=? ORDER BY id LIMIT ?' + _locking(),
                      (library_id, int(batch_size)))
            ids = [int(row['id']) for row in q.fetchall()]
            if ids:
                if kind == 'general':
                    _kosync(q, kind, ids)
                else:
                    with transaction('general') as general:
                        _kosync(general.cursor(), kind, ids)
                _purge_books(q, ids)
                q.execute(f'DELETE FROM books WHERE id IN ({_marks(ids)})', ids)
                return len(ids)
        for parent, key, children in _MEDIA_CHILDREN:
            if not columns(q, parent):
                continue
            q.execute(f'SELECT id FROM `{parent}` WHERE library_id=? ORDER BY id LIMIT ?' + _locking(),
                      (library_id, max(1, int(batch_size) // 10)))
            ids = [int(row['id']) for row in q.fetchall()]
            if not ids:
                continue
            marks = _marks(ids)
            # A progress row may point at another parent's track or episode.
            if parent == 'audiobooks' and columns(q, 'audiobook_progress'):
                q.execute('DELETE FROM audiobook_progress WHERE current_track_id IN '
                          f'(SELECT id FROM audiobook_tracks WHERE audiobook_id IN ({marks}))', ids)
            if parent == 'videos' and columns(q, 'video_progress'):
                q.execute('DELETE FROM video_progress WHERE current_episode_id IN '
                          f'(SELECT id FROM video_episodes WHERE video_id IN ({marks}))', ids)
            for child in children:
                if columns(q, child):
                    q.execute(f'DELETE FROM `{child}` WHERE `{key}` IN ({marks})', ids)
            if columns(q, 'collection_items'):
                q.execute(f'DELETE FROM collection_items WHERE `{key}` IN ({marks})', ids)
            q.execute(f'DELETE FROM `{parent}` WHERE id IN ({marks})', ids)
            return len(ids)
        return 0


@operation_guard()
def finalize_delete(kind, library_id):
    """Remove the emptied library row and what only it used. Returns False when it was already gone."""
    removed = _finalize_library_row(kind, library_id)
    # Also after a crash between the two steps: the row may already be gone.
    forget_library_tasks(kind, library_id)
    return removed


def _finalize_library_row(kind, library_id):
    with transaction(kind) as conn:
        q = conn.cursor()
        q.execute('SELECT * FROM libraries WHERE id=?' + _locking(), (library_id,))
        row = q.fetchone()
        if not row:
            return False
        if int(row['pending_delete'] or 0) not in (1, 2):
            raise _state_changed('%s library %s is not marked for removal', kind, library_id)
        for parent in ('books', 'audiobooks', 'videos'):
            if columns(q, parent):
                q.execute(f'SELECT id FROM `{parent}` WHERE library_id=? LIMIT 1', (library_id,))
                if q.fetchone():
                    raise _error('category_operation_incomplete', 'api.library_operation.incomplete',
                                 '%s library %s still has %s', kind, library_id, parent)
        _drop_summaries(q, library_id)
        q.execute('DELETE FROM user_category_permissions WHERE library_id=?', (library_id,))
        # A move carried its open deliveries already; a delete leaves nothing to deliver.
        _drop_scan_deliveries(q, library_id)
        if columns(q, 'scanner_progress'):
            q.execute('DELETE FROM scanner_progress WHERE library_id=?', (str(library_id),))
        if row['physical_path'] and columns(q, 'folder_mtimes'):
            from tools.scanner.path_utils import canonical_path, descendant_like_pattern
            for root in str(row['physical_path']).replace('\r', '').split('\n'):
                if root.strip():
                    q.execute("DELETE FROM folder_mtimes WHERE folder_path=? OR folder_path LIKE ? ESCAPE '!'",
                              (canonical_path(root), descendant_like_pattern(root)))
        q.execute('DELETE FROM libraries WHERE id=?', (library_id,))
        return True


@operation_guard()
def finish_transfer(target, target_id, source_id):
    with transaction(target) as conn:
        conn.cursor().execute('UPDATE libraries SET pending_delete=0,transfer_target_id=NULL '
                              'WHERE id=? AND pending_delete=3 AND transfer_target_id=?', (target_id, source_id))
    # Earlier failed attempts of this move have nothing left to retry.
    forget_library_tasks(other_transfer_kind(target), source_id, scans=False, task_types=('library_transfer',))
