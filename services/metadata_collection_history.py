"""Bounded, durable admin-only metadata collection history (not book metadata)."""
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


def _history_path():
    import database
    from utils.env_compat import env
    return Path(env('METADATA_HISTORY_DB') or os.path.join(database.DB_DIR, 'metadata_collection_history.db'))


@contextmanager
def connection():
    db = sqlite3.connect(_history_path(), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, db_type TEXT, library_id INTEGER, library_name TEXT,
                started REAL, updated REAL, status TEXT, total INTEGER DEFAULT 0,
                processed INTEGER DEFAULT 0, matched INTEGER DEFAULT 0, applied INTEGER DEFAULT 0,
                current_title TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS runs_started ON runs(started);
            CREATE TABLE IF NOT EXISTS deleted_runs (id TEXT PRIMARY KEY, deleted_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS entries (
                run_id TEXT, book_id INTEGER, title TEXT, status TEXT, sources TEXT,
                reason TEXT, updated REAL, PRIMARY KEY(run_id,book_id));
        ''')
        # 30 days and at most 1,000 finished runs. Never prune a live run.
        now = time.time()
        db.execute("UPDATE runs SET status='interrupted',current_title='' WHERE status='running' AND updated<?", (now-86400,))
        db.execute("UPDATE entries SET status='interrupted',reason='수집이 중단되어 결과를 확인할 수 없습니다.' WHERE status='searching' AND run_id IN (SELECT id FROM runs WHERE status='interrupted')")
        db.execute("DELETE FROM runs WHERE status!='running' AND (started<? OR id IN (SELECT id FROM runs WHERE status!='running' ORDER BY started DESC LIMIT -1 OFFSET 1000))", (now-30*86400,))
        db.execute('DELETE FROM entries WHERE run_id NOT IN (SELECT id FROM runs)')
        db.execute('DELETE FROM deleted_runs WHERE deleted_at<?', (now-30*86400,))
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def record_event(run_id, db_type, library_id, library_name, event, details):
    with connection() as db:
        now = time.time()
        if db.execute('SELECT 1 FROM deleted_runs WHERE id=?', (run_id,)).fetchone():
            return
        if event == 'clear':
            db.execute('DELETE FROM entries WHERE run_id=?', (run_id,))
            db.execute('DELETE FROM runs WHERE id=?', (run_id,))
            return
        db.execute("INSERT OR IGNORE INTO runs(id,db_type,library_id,library_name,started,updated,status) VALUES(?,?,?,?,?,?,'running')",
                   (run_id, db_type, library_id, str(library_name or '')[:200], now, now))
        if event in ('item_started', 'item_result'):
            status = 'searching' if event == 'item_started' else details.get('status', 'failed')
            if status not in ('searching', 'applied', 'not_matched', 'skipped', 'failed'):
                status = 'failed'
            title = str(details.get('title') or '')[:500]
            db.execute('INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?,?)',
                       (run_id, int(details['book_id']), title, status,
                        str(details.get('sources') or '')[:300], str(details.get('reason') or '')[:1000], now))
            db.execute('UPDATE runs SET updated=?,current_title=? WHERE id=?',
                       (now, title if event == 'item_started' else '', run_id))
        elif event in ('completed', 'failed', 'retry_pending'):
            db.execute("UPDATE runs SET status=?,updated=?,current_title='',processed=COALESCE(?,processed),matched=COALESCE(?,matched),applied=COALESCE(?,applied) WHERE id=?",
                       (event, now, details.get('processed', details.get('completed')),
                        details.get('matched'), details.get('updated'), run_id))
            db.execute("UPDATE entries SET status=?,reason=? WHERE run_id=? AND status='searching'",
                       ('failed' if event == 'failed' else 'interrupted', '수집이 종료되어 결과를 확인할 수 없습니다.', run_id))
        elif event == 'progress':
            db.execute('UPDATE runs SET updated=?,total=?,processed=?,matched=?,applied=? WHERE id=?',
                       (now, int(details.get('total',0)), int(details.get('completed',0)),
                        int(details.get('matched',0)), int(details.get('updated',0)), run_id))


def delete_history(run_id=None):
    # Delete the display history without changing the separate retry queue.
    where = "status IN ('completed','failed','interrupted')"
    args = ()
    if run_id is not None:
        where = "status IN ('completed','failed','interrupted','retry_pending') AND id=?"
        args = (run_id,)
    with connection() as db:
        db.execute('INSERT OR IGNORE INTO deleted_runs SELECT id,? FROM runs WHERE '+where,
                   (time.time(), *args))
        db.execute('DELETE FROM entries WHERE run_id IN (SELECT id FROM runs WHERE '+where+')', args)
        return db.execute('DELETE FROM runs WHERE '+where, args).rowcount


@contextmanager
def _read_connection():
    path = _history_path()
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runs','entries')")}
        if tables and tables != {'runs', 'entries'}:
            raise sqlite3.DatabaseError('Incomplete collection history schema')
        yield db if tables else None


# Apply the same retention and interrupted-run rules as the writer as a read
# projection. An administrator opening settings cannot initialize or prune storage.
_READ_VIEW = """
WITH cutoff(stale,expired) AS (VALUES (?,?)),
normalized AS (
    SELECT id,db_type,library_id,library_name,started,updated,
           CASE WHEN status='running' AND updated<stale THEN 'interrupted' ELSE status END status,
           total,processed,matched,applied,
           CASE WHEN status='running' AND updated<stale THEN '' ELSE current_title END current_title
    FROM main.runs JOIN cutoff
),
runs AS (
    SELECT n.* FROM normalized n JOIN cutoff
    WHERE status='running' OR (started>=expired AND id IN
        (SELECT id FROM normalized WHERE status!='running' ORDER BY started DESC LIMIT 1000))
),
entries AS (
    SELECT e.run_id,e.book_id,e.title,
           CASE WHEN e.status='searching' AND r.status='interrupted' THEN 'interrupted' ELSE e.status END status,
           e.sources,
           CASE WHEN e.status='searching' AND r.status='interrupted' THEN '수집이 중단되어 결과를 확인할 수 없습니다.'
                ELSE e.reason END reason,e.updated
    FROM main.entries e JOIN runs r ON r.id=e.run_id
)
"""


def get_history(run_id='', page=1, query='', status='', library_id=None, db_type='', *, scope_type=False):
    """Read a retained snapshot and optionally scope details and options by type."""
    page = max(1, int(page)); query = str(query)[:200]; status = str(status)[:32]
    with _read_connection() as db:
        if db is None:
            return None if run_id else dict(items=[], total=0, page=page, page_size=50, libraries=[])
        now = time.time()
        def select(query, params=()):
            return db.execute(_READ_VIEW + query, (now - 86400, now - 30*86400, *params))
        if run_id:
            if scope_type and db_type:
                run = select('SELECT * FROM runs WHERE id=? AND db_type=?', (run_id, db_type)).fetchone()
            else:
                run = select('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            if not run:
                return None
            clauses, args = ['run_id=?'], [run_id]
            if query:
                clauses.append('instr(lower(title),lower(?))>0'); args.append(query)
            if status:
                clauses.append('status=?'); args.append(status)
            where = ' AND '.join(clauses)
            count = select('SELECT count(*) FROM entries WHERE '+where, args).fetchone()[0]
            rows = select('SELECT * FROM entries WHERE '+where+' ORDER BY updated DESC,book_id LIMIT 50 OFFSET ?', args+[(page-1)*50]).fetchall()
            return dict(run=dict(run), items=[dict(r) for r in rows], total=count, page=page, page_size=50)
        clauses, args = ['1=1'], []
        if query:
            clauses.append('EXISTS(SELECT 1 FROM entries e WHERE e.run_id=r.id AND instr(lower(e.title),lower(?))>0)'); args.append(query)
        if status:
            clauses.append('r.status=?'); args.append(status)
        if library_id is not None:
            clauses.append('r.library_id=?'); args.append(int(library_id))
        if db_type:
            clauses.append('r.db_type=?'); args.append(db_type)
        where = ' AND '.join(clauses)
        count = select('SELECT count(*) FROM runs r WHERE '+where, args).fetchone()[0]
        rows = select('SELECT r.* FROM runs r WHERE '+where+' ORDER BY started DESC,id LIMIT 50 OFFSET ?', args+[(page-1)*50]).fetchall()
        libraries = select("""
            SELECT db_type, library_id, library_name
            FROM (
                SELECT db_type, library_id, library_name,
                       ROW_NUMBER() OVER (
                           PARTITION BY db_type, library_id ORDER BY started DESC, id DESC
                       ) AS newest
                FROM runs WHERE library_id IS NOT NULL
            )
            WHERE newest = 1 AND (?='' OR db_type=?) ORDER BY db_type, library_id
        """, (db_type if scope_type else '', db_type)).fetchall()
        return dict(items=[dict(r) for r in rows], total=count, page=page, page_size=50,
                    libraries=[dict(r) for r in libraries])
