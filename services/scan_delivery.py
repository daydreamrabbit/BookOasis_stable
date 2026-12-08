"""Committed media IDs awaiting the bundled scan listener, local to each media DB."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import os
import logging
import math
import threading
import time
import uuid

import database
from utils.env_compat import env

LOG = logging.getLogger(__name__)
KINDS = ('general', 'adult')
CHUNK = 40
LEASE = 120
IDLE_WAIT = 3
SHUTDOWN_WAIT = 0.5
_current = ContextVar('kiwiki_scan_delivery', default=None)
_source = ContextVar('kiwiki_scan_origin', default=None)


@dataclass(frozen=True)
class RetryAt:
    timestamp: float


def source(task_id, task_key, generation):
    return _source.set((int(task_id), str(task_key), str(generation)))


def reset_source(token):
    _source.reset(token)


def child_environment():
    origin = _source.get()
    return {'env': {**os.environ, 'KIWIKI_SCAN_ORIGIN': json.dumps(origin)}} if origin else {}


def _generation(task, kwargs):
    return kwargs.get('_scan_generation') or 'legacy:' + str(task.get('enqueue_at') or '')


def queue_source(task, kwargs):
    # Queue rows written by older versions have no generation. Their enqueue
    # timestamp is stable when resumed; newly enqueued requests get a UUID.
    generation = _generation(task, kwargs)
    kwargs.pop('_scan_generation', None)
    return source(task['id'], task['task_key'], generation)


def cancelled_source(origin, cursor):
    if not origin:
        return False
    task_id, key, generation = origin
    cursor.execute('SELECT kwargs,enqueue_at,cancel_requested,status FROM scanner_tasks WHERE id=? AND task_key=?',
                   (task_id, key))
    row = cursor.fetchone()
    if row:
        current_generation = json.loads(row['kwargs'] or '{}').get('_scan_generation')
        if (current_generation or 'legacy:' + str(row['enqueue_at'] or '')) == generation:
            return bool(row['cancel_requested'] or row['status'] == 'cancelled')
    if not generation:
        return False
    if generation.startswith('legacy:'):
        cursor.execute("SELECT kwargs FROM scan_history WHERE task_key=? AND status='cancelled' AND enqueue_at=?",
                       (key, generation[len('legacy:'):]))
        return any(not json.loads(row['kwargs'] or '{}').get('_scan_generation') for row in cursor.fetchall())
    cursor.execute("SELECT 1 FROM scan_history WHERE task_key=? AND status='cancelled' AND kwargs LIKE ? LIMIT 1",
                   (key, '%' + generation + '%'))
    return cursor.fetchone() is not None


def table_definitions(mariadb):
    serial = 'BIGINT PRIMARY KEY AUTO_INCREMENT' if mariadb else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    return (f"""CREATE TABLE IF NOT EXISTS scan_delivery_runs (
        seq {serial},
        run_id VARCHAR(32) NOT NULL UNIQUE,
        library_id BIGINT NOT NULL,
        scope VARCHAR(16) NOT NULL,
        source_json TEXT NOT NULL,
        force_scan INTEGER NOT NULL,
        state VARCHAR(16) NOT NULL,
        catalog_only INTEGER NOT NULL DEFAULT 0,
        interrupted INTEGER NOT NULL DEFAULT 0,
        wake_at BIGINT NOT NULL,
        token VARCHAR(32) NOT NULL DEFAULT '',
        attempt INTEGER NOT NULL DEFAULT 0,
        created_at BIGINT NOT NULL
    )""", """CREATE TABLE IF NOT EXISTS scan_delivery_books (
        run_id VARCHAR(32) NOT NULL,
        library_id BIGINT NOT NULL,
        book_id BIGINT NOT NULL,
        new_book INTEGER NOT NULL DEFAULT 0,
        delivered INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(run_id,library_id,book_id)
    )""")


def install(conn):
    # Keep this outside book transactions: MariaDB DDL commits implicitly.
    cur = conn.cursor()
    for definition in table_definitions(database.is_mariadb_mode()):
        cur.execute(definition)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_delivery_due ON scan_delivery_runs(state,wake_at,created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_delivery_shelf ON scan_delivery_runs(library_id,seq)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_delivery_batch "
                "ON scan_delivery_books(run_id,delivered,library_id,book_id)")
    conn.commit()


def _clock():
    return 'UNIX_TIMESTAMP()' if database.is_mariadb_mode() else "CAST(strftime('%s','now') AS INTEGER)"


@contextmanager
def _write(kind):
    with database.connection(kind) as conn:
        try:
            yield conn.cursor()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _pulse(kind, key, state, token, stop):
    while not stop.wait(LEASE / 4):
        try:
            with _write(kind) as cur:
                cur.execute(f'UPDATE scan_delivery_runs SET wake_at={_clock()}+? '
                            'WHERE run_id=? AND state=? AND token=?', (LEASE, key, state, token))
        except Exception:
            LOG.warning('Could not renew the scan delivery lease', exc_info=True)


def _heartbeat(kind, key, state, token):
    stop = threading.Event()
    threading.Thread(target=_pulse, args=(kind, key, state, token, stop),
                     name='scan-delivery-renew', daemon=True).start()
    return stop


class Producer:
    def __init__(self, kind, scope, force):
        self.kind = kind
        self.scope = scope
        self.force = int(bool(force))
        self.key = uuid.uuid4().hex
        self.stop = None
        self.finished = False
        self.origin = _source.get()

    def add(self, cur, library_id, book_ids, *, new=False, complete=False):
        ids = sorted(set(int(i) for i in book_ids if i))
        if not ids:
            return
        if self.scope == 'selected' and self.origin and self.origin[2]:
            self.key = uuid.uuid5(uuid.NAMESPACE_OID, f'{tuple(self.origin)}:{self.kind}:{library_id}:{ids[0]}').hex
        clock = _clock()
        cur.execute(f"""INSERT OR IGNORE INTO scan_delivery_runs
                        (run_id,library_id,scope,source_json,force_scan,state,wake_at,created_at)
                        VALUES (?,?,?,?,?,'building',{clock}+?,{clock})""",
                    (self.key, library_id, self.scope, json.dumps(self.origin), self.force, LEASE))
        cur.execute('SELECT state FROM scan_delivery_runs WHERE run_id=?'
                    + (' FOR UPDATE' if database.is_mariadb_mode() else ''), (self.key,))
        if cur.fetchone()['state'] != 'building':
            if self.scope == 'selected' and self.origin and self.origin[2]:
                # The same queued selection may restart after its earlier
                # receipt already left the producer or was acknowledged.
                return
            raise RuntimeError('Scan no longer owns its pending delivery')
        cur.executemany('INSERT OR IGNORE INTO scan_delivery_books(run_id,library_id,book_id,new_book) '
                        'VALUES(?,?,?,?)', [(self.key, library_id, i, int(new)) for i in ids])
        if complete:
            cur.execute("UPDATE scan_delivery_runs SET state='ready',wake_at=0 WHERE run_id=?", (self.key,))
        elif self.stop is None:
            self.stop = _heartbeat(self.kind, self.key, 'building', '')

    def completed_library(self, cur, library_id):
        # Only the last transaction of a successful full-library scan may
        # publish a completion without explicit IDs (legacy catalog repair).
        cur.execute(f"""INSERT OR IGNORE INTO scan_delivery_runs
                        (run_id,library_id,scope,source_json,force_scan,state,catalog_only,wake_at,created_at)
                        SELECT ?,?,?,?,?,'ready',1,0,{_clock()} WHERE NOT EXISTS (
                            SELECT 1 FROM scan_delivery_runs WHERE library_id=? AND scope='library'
                            AND source_json=? AND ?<>0)""",
                    (self.key, library_id, self.scope, json.dumps(self.origin), self.force,
                     library_id, json.dumps(self.origin), int(bool(self.origin and self.origin[2]))))

    def finish(self, cur, *, cancelled=False):
        if self.stop is None:
            return
        if cancelled:
            cur.execute(f"UPDATE scan_delivery_runs SET state='cancelled',wake_at={_clock()}+86400 "
                        "WHERE run_id=? AND state='building'", (self.key,))
            if cur.rowcount:
                cur.execute('DELETE FROM scan_delivery_books WHERE run_id=?', (self.key,))
        else:
            if self.scope == 'series':
                _restrict_series_to_new(cur, self.key)
            cur.execute("UPDATE scan_delivery_runs SET state='ready',wake_at=0 "
                        "WHERE run_id=? AND state='building'", (self.key,))


def _restrict_series_to_new(cur, key):
    cur.execute('SELECT 1 FROM scan_delivery_books WHERE run_id=? AND new_book=1 LIMIT 1', (key,))
    if cur.fetchone():
        cur.execute('DELETE FROM scan_delivery_books WHERE run_id=? AND new_book=0', (key,))


def current():
    return _current.get()


@contextmanager
def producing(kind, scope, force=False):
    if kind not in KINDS or current() is not None:
        yield current()
        return
    run = Producer(kind, scope, force)
    ctx = _current.set(run)
    try:
        yield run
    finally:
        try:
            # Unknown interruption may leave committed batches. A dead process
            # releases them via the deadline; a live unwinding process can do it now.
            if run.stop is not None and not run.finished:
                with _write(kind) as cur:
                    run.finish(cur)
        finally:
            if run.stop is not None:
                run.stop.set()
            _current.reset(ctx)


def selected_scan(fn):
    @wraps(fn)
    def wrapped(db_type, *args, **kwargs):
        with producing(db_type, 'selected') as run:
            result = fn(db_type, *args, **kwargs)
            if run is not None and run.stop is not None and not result[0]:
                with _write(db_type) as cur:
                    run.finish(cur, cancelled=True)
                run.finished = True
            return result
    return wrapped


def record_selected(cur, book_id):
    run = current()
    if run is None or run.scope != 'selected':
        return
    cur.execute('SELECT library_id FROM books WHERE id=? AND COALESCE(is_deleted,0)=0', (book_id,))
    row = cur.fetchone()
    if row and row['library_id']:
        run.add(cur, row['library_id'], [book_id])


def record_document(cur, kind, book_id):
    # Read current ownership in the transaction that confirmed the cover.
    cur.execute('SELECT library_id FROM books WHERE id=? AND COALESCE(is_deleted,0)=0', (book_id,))
    row = cur.fetchone()
    if row and row['library_id']:
        run = Producer(kind, 'selected', False)
        run.origin = json.loads(env('SCAN_ORIGIN', 'null'))
        run.add(cur, row['library_id'], [book_id], complete=True)


def _open_library(cur):
    """Condition that leaves out runs (table {runs}) of a library that a category delete or move
    owns. The move re-points them to its receiver and the delete removes them
    (repositories/category_lifecycle.py)."""
    from repositories.category_lifecycle import columns
    if 'pending_delete' not in columns(cur, 'libraries'):
        return ''
    return (' AND NOT EXISTS (SELECT 1 FROM libraries held WHERE held.id={runs}.library_id'
            ' AND COALESCE(held.pending_delete,0)<>0)')


def _claim(kind):
    clock = _clock()
    with database.connection(kind) as conn:
        cur = conn.cursor()
        open_library = _open_library(cur)
        held = open_library.format(runs='r')
        # Expired producers held committed IDs but did not announce completion.
        # Restrict recovery to their persisted IDs, never the entire library.
        cur.execute(f"""SELECT r.run_id,r.state,r.source_json FROM scan_delivery_runs r
                        WHERE r.state IN ('building','ready','sending') AND r.wake_at<={clock}
                          AND NOT EXISTS (SELECT 1 FROM scan_delivery_runs previous
                                          WHERE previous.library_id=r.library_id AND previous.seq<r.seq
                                            AND previous.state IN ('building','ready','sending')){held}
                        ORDER BY r.seq LIMIT 1""")
        candidate = cur.fetchone()
    if not candidate:
        return None
    cancelled = False
    if candidate['state'] == 'building':
        origin = json.loads(candidate['source_json'])
        if origin:
            # No shelf connection is held while consulting the central queue.
            with database.connection('general') as conn:
                cancelled = cancelled_source(origin, conn.cursor())
    key, token = candidate['run_id'], uuid.uuid4().hex
    with _write(kind) as cur:
        # Checked again by the claim itself: a mark may have committed since the read above.
        cur.execute(f"""UPDATE scan_delivery_runs SET state='sending',token=?,wake_at={clock}+?,
                        interrupted=CASE WHEN ?=1 THEN 1 ELSE interrupted END,
                        attempt=attempt+1 WHERE run_id=? AND state=? AND wake_at<={clock}"""
                    + open_library.format(runs='scan_delivery_runs'),
                    (token, LEASE, int(candidate['state']=='building'), key, candidate['state']))
        if cur.rowcount != 1:
            return None
        if cancelled:
            cur.execute(f"UPDATE scan_delivery_runs SET state='cancelled',wake_at={clock}+86400 "
                        "WHERE run_id=? AND token=?", (key, token))
            cur.execute("DELETE FROM scan_delivery_books WHERE run_id=?", (key,))
            return None
        cur.execute('SELECT scope,force_scan,attempt,library_id,catalog_only,interrupted FROM scan_delivery_runs WHERE run_id=?', (key,))
        run = cur.fetchone()
        # Legacy series scans with new books target only those additions; when
        # no new book exists they target the explicitly scanned existing volumes.
        if run['scope'] == 'series' and candidate['state'] == 'building':
            _restrict_series_to_new(cur, key)
        library_id = run['library_id']
        cur.execute('SELECT name FROM libraries WHERE id=?', (library_id,))
        library = cur.fetchone()
        if not library:
            cur.execute(f"UPDATE scan_delivery_runs SET state='done',token='',wake_at={_clock()}+86400 "
                        "WHERE run_id=? AND token=?", (key, token))
            cur.execute('DELETE FROM scan_delivery_books WHERE run_id=?', (key,))
            return None
        cur.execute('SELECT library_id,book_id,new_book FROM scan_delivery_books WHERE run_id=? AND delivered=0 '
                    'ORDER BY library_id,book_id LIMIT ?', (key, CHUNK))
        rows = cur.fetchall()
        if not rows and not run['catalog_only']:
            cur.execute('DELETE FROM scan_delivery_runs WHERE run_id=? AND token=?', (key, token))
            return None
        batch = [row for row in rows if row['library_id'] == library_id]
        ids = [row['book_id'] for row in batch]
        digest = hashlib.sha256(f'{key}:{library_id}:{ids}'.encode('ascii')).hexdigest()
        payload = dict(db_type=kind, library_id=library_id, library_name=library['name'],
                       book_ids=ids, sample_titles=[],
                       new_books_count=sum(row['new_book'] for row in batch), scan_scope=run['scope'],
                       force_rescan=bool(run['force_scan']), scan_delivery_id=digest,
                       scan_delivery_run_id=key, scan_delivery_attempt=run['attempt'])
        if run['catalog_only']:
            payload.pop('book_ids')
        if run['interrupted']:
            payload['scan_delivery_interrupted'] = True
        return key, token, payload


def drain_once(db_type, deliver=None, *, worker=None):
    """Deliver up to 40 confirmed IDs; exact chunk and ID survive a retry."""
    if db_type not in KINDS or (worker and worker.stopped.is_set()):
        return False
    claimed = _claim(db_type)
    if not claimed or (worker and worker.stopped.is_set()):
        return False
    key, token, payload = claimed
    stop = _heartbeat(db_type, key, 'sending', token)
    try:
        if worker:
            worker.renewing = stop
            if worker.stopped.is_set():
                return False
        try:
            if deliver is None:
                from services.rabbit_scan_delivery import deliver
            result = deliver(db_type, payload)
            ok = result is True
        except Exception:
            LOG.warning('Scan delivery failed; retaining its pending IDs', exc_info=True)
            result = None
            ok = False
        if worker and worker.stopped.is_set():
            # A slow callback outlived its scanner. Let a new owner decide
            # completion from the same stable ID after the existing lease.
            return False
        with _write(db_type) as cur:
            # The conditional UPDATE fences acknowledgement from an old owner.
            delay = 0 if ok else min(300, 5 * 2 ** min(6, payload['scan_delivery_attempt'] - 1))
            if isinstance(result, RetryAt) and math.isfinite(result.timestamp):
                delay = max(delay, math.ceil(result.timestamp - time.time()))
            cur.execute(f"UPDATE scan_delivery_runs SET state='ready',token='',wake_at={_clock()}+?,attempt=? "
                        "WHERE run_id=? AND state='sending' AND token=?",
                        (delay, 0 if ok else payload['scan_delivery_attempt'], key, token))
            if ok and cur.rowcount == 1:
                ids = payload.get('book_ids', ())
                if ids:
                    marks = ','.join('?' for _ in ids)
                    cur.execute(f'UPDATE scan_delivery_books SET delivered=1 WHERE run_id=? AND library_id=? AND book_id IN ({marks})',
                                (key, payload['library_id'], *ids))
                cur.execute(f"UPDATE scan_delivery_runs SET state='done',wake_at={_clock()}+86400 "
                            "WHERE run_id=? AND NOT EXISTS "
                            "(SELECT 1 FROM scan_delivery_books WHERE run_id=? AND delivered=0)", (key, key))
                if cur.rowcount:
                    cur.execute("DELETE FROM scan_delivery_books WHERE run_id=?", (key,))
    finally:
        stop.set()
        if worker:
            worker.renewing = None
    return True

def _cleanup(kind):
    # An old queue item may resume after days. Keep acknowledged receipts
    # while its original request is still pending/running, including on MariaDB
    # installations where the task queue and a shelf have separate servers.
    with database.connection('general') as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id,task_key,kwargs,enqueue_at FROM scanner_tasks "
                       "WHERE status IN ('pending','running','exit_pending')")
        active = {json.dumps((row['id'], row['task_key'], _generation(dict(row), json.loads(row['kwargs'] or '{}'))))
                  for row in cursor.fetchall()}
    clock = _clock()
    terminal = f"state IN ('done','cancelled') AND wake_at<={clock}"
    with _write(kind) as cur:
        cur.execute('SELECT DISTINCT source_json FROM scan_delivery_runs WHERE ' + terminal + ' LIMIT 200')
        for row in cur.fetchall():
            source_json = row['source_json']
            if source_json in active:
                cur.execute(f'UPDATE scan_delivery_runs SET wake_at={clock}+86400 WHERE ' + terminal
                            + ' AND source_json=?', (source_json,))
            else:
                cur.execute('DELETE FROM scan_delivery_runs WHERE ' + terminal + ' AND source_json=?', (source_json,))


class _Dispatcher:
    def __init__(self):
        self.stopped = threading.Event()
        self.renewing = None

    def run(self):
        next_cleanup = 0
        while not self.stopped.is_set():
            processed = False
            cleanup_due = time.monotonic() >= next_cleanup
            for kind in KINDS:
                if self.stopped.is_set():
                    return
                try:
                    if cleanup_due:
                        _cleanup(kind)
                    processed = drain_once(kind, worker=self) or processed
                except Exception:
                    LOG.warning('Could not fetch pending scan delivery', exc_info=True)
            if cleanup_due:
                next_cleanup = time.monotonic() + 3600
            if not processed:
                self.stopped.wait(IDLE_WAIT)

    def stop(self):
        self.stopped.set()
        renewing = self.renewing
        if renewing is not None:
            renewing.set()


@contextmanager
def running_dispatcher():
    """One listener belongs to one invocation of the scanner worker loop."""
    worker = _Dispatcher()
    thread = threading.Thread(target=worker.run, daemon=True, name='scan-delivery')
    thread.start()
    try:
        yield
    finally:
        worker.stop()
        # A blocked remote provider cannot indefinitely delay a shutdown.
        thread.join(SHUTDOWN_WAIT)
