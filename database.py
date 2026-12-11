# -*- coding: utf-8 -*-
import os
from utils.db_engine import require_application_backend
from utils.media_types import MEDIA_DB_TYPES, validate_media_db_type
import sqlite3
import threading
import queue
import sys
import re
import weakref
import collections
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic

# DB 파일이 저장될 경로 설정 (media_server/db/ 하위)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_DIR = os.path.join(BASE_DIR, 'db')
os.makedirs(DB_DIR, exist_ok=True)

DB_GENERAL_PATH = os.path.join(DB_DIR, 'media_general.db')
DB_ADULT_PATH = os.path.join(DB_DIR, 'media_adult.db')
DB_AUDIOBOOK_PATH = os.path.join(DB_DIR, 'media_audiobook.db')
DB_VIDEO_PATH = os.path.join(DB_DIR, 'media_video.db')
SQLITE_BUSY_TIMEOUT_MS = int(os.environ.get('SQLITE_BUSY_TIMEOUT_MS', '60000') or '60000')


def is_sqlite_busy_error(error):
    """Recognize lock errors on both Python 3.10 and versions exposing SQLite result codes."""
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None:
        # SQLite's primary result codes are the low byte of an extended code.
        return (code & 0xff) in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED
    reason = str(error).lower().partition(':')[0].partition(';')[0].strip()
    return (reason in ('database is locked', 'database table is locked', 'database schema is locked')
            or reason.startswith('database connection pool exhausted. timeout waiting for connection'))


def is_unique_constraint_error(error):
    """Recognize a duplicate key without classifying unrelated database failures."""
    if isinstance(error, sqlite3.IntegrityError):
        name = getattr(error, 'sqlite_errorname', None)
        return name == 'SQLITE_CONSTRAINT_UNIQUE' or (
            name is None and str(error).startswith('UNIQUE constraint failed:')
        )
    if is_mariadb_mode():
        try:
            from pymysql.err import IntegrityError
        except ImportError:
            return False
        return isinstance(error, IntegrityError) and bool(error.args) and error.args[0] == 1062
    return False


# GC 안전망이 회수할 슬롯 대기열. GC 콜백(weakref.finalize)은 아무 스레드·아무 시점에나 돌 수 있어서, 그 스레드가
# 이미 pool.lock을 쥐고 있으면(threading.Lock은 재진입 불가) 콜백 안에서 락을 잡는 순간 교착된다. 그래서 콜백은
# 여기에 넣기만 하고, 실제 회수(allocated 차감·원본 연결 닫기)는 다음 get_connection()/get_stats()가 락 밖에서 한다(2.9.6).
_pending_reclaims = collections.deque()


def _reclaim_leaked_slot(pool, returned_flag, raw_conn=None):
    """호출부가 conn.close()를 한 번도 못 부르고(예외가 close() 도달 전에 터짐) 커넥션
    객체가 GC되는 경우의 안전망. close()/명시적 폐기 경로를 거쳐 이미 반납·회수된
    커넥션은 returned_flag[0]이 True라 여기서 아무 일도 하지 않는다 - 정상 반납분을
    이중 차감하지 않기 위한 가드. raw_conn은 MariaDB처럼 감싼 원본 연결이 따로 있을 때 닫을 대상."""
    if returned_flag and not returned_flag[0]:
        returned_flag[0] = True
        _pending_reclaims.append((pool, raw_conn))


def _drain_pending_reclaims():
    """GC 안전망이 넣어 둔 누수 슬롯을 회수한다. 반드시 pool.lock을 쥐지 않은 상태에서 부른다."""
    while True:
        try:
            pool, raw_conn = _pending_reclaims.popleft()
        except IndexError:
            return
        if raw_conn is not None:
            try:
                raw_conn.close()
            except Exception:
                pass
        try:
            with pool.lock:
                pool.allocated = max(0, pool.allocated - 1)
            target = getattr(pool, 'db_path', None) or getattr(pool, 'db_type', '')
            print(f"[DBPool] Reclaimed leaked connection slot (GC safety net): {target}")
        except Exception:
            pass

class PooledConnection(sqlite3.Connection):
    def init_pool(self, pool):
        self._pool = pool
        self._is_returned = False
        # close()가 아예 호출되지 못하고(예외로 참조가 끊겨) 이 커넥션이 GC되는 경우를 대비한
        # 최후의 안전망 - conn 자체가 아니라 이 list만 약한참조 콜백에 넘겨 순환참조를 피한다.
        self._returned_flag = [False]
        weakref.finalize(self, _reclaim_leaked_slot, pool, self._returned_flag)

    def close(self):
        """커넥션을 닫지 않고 풀로 반환합니다."""
        if hasattr(self, '_pool') and self._pool:
            if not self._is_returned:
                try:
                    # sqlite3 기본 close()처럼 미완료 트랜잭션을 정리해
                    # 재사용 커넥션이 오래된 읽기 스냅샷을 유지하지 않도록 합니다.
                    self.rollback()
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as err:
                    # OperationalError/DatabaseError 가 터진 커넥션은 오염된 커넥션이므로 풀로 돌려보내지 않고 즉시 폐기
                    self._is_returned = True
                    self._returned_flag[0] = True
                    try:
                        super().close()
                    except Exception:
                        pass
                    if hasattr(self, '_pool') and self._pool:
                        with self._pool.lock:
                            self._pool.allocated = max(0, self._pool.allocated - 1)
                    return
                self._is_returned = True
                self._returned_flag[0] = True
                self._pool.release_connection(self)
        else:
            super().close()

    def force_close(self):
        """물리적으로 커넥션을 닫습니다."""
        super().close()

class SQLiteConnectionPool:
    def __init__(self, db_path, max_size):
        self.db_path = db_path
        self.max_size = max_size
        self.pool = queue.Queue(maxsize=max_size)
        self.allocated = 0
        self.lock = threading.Lock()

    def get_connection(self, wait_timeout=30.0):
        _drain_pending_reclaims()
        # 1. 풀에 유휴 커넥션이 있는지 확인
        while True:
            try:
                conn = self.pool.get_nowait()
                conn._is_returned = False
                conn._returned_flag[0] = False
                # 풀에서 꺼낸 커넥션이 썩었는지(Stale/malformed/disk I/O) 즉시 핑 검사
                try:
                    conn.execute("SELECT 1;")
                    return conn
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as test_err:
                    # 무효화되거나 손상된 썩은 커넥션은 즉시 풀에서 폐기
                    try:
                        conn.force_close()
                    except Exception:
                        pass
                    conn._is_returned = True
                    conn._returned_flag[0] = True  # 여기서 이미 수동으로 allocated를 차감하므로, GC 안전망이 나중에 이중 차감하지 않도록 마킹
                    with self.lock:
                        self.allocated = max(0, self.allocated - 1)
            except queue.Empty:
                break

        # 2. 최대 크기 미만인 경우 새로 연결 생성
        with self.lock:
            if self.allocated < self.max_size:
                conn = sqlite3.connect(self.db_path, timeout=30.0, factory=PooledConnection, check_same_thread=False)
                try:
                    conn.create_function("CONCAT", -1, lambda *args: "".join(str(a) if a is not None else "" for a in args))
                    conn.execute(f"PRAGMA busy_timeout = {max(1000, SQLITE_BUSY_TIMEOUT_MS)};")
                    conn.execute("PRAGMA synchronous = NORMAL;")
                    conn.execute("PRAGMA foreign_keys = ON;")
                except sqlite3.OperationalError:
                    pass
                conn.row_factory = sqlite3.Row
                conn.init_pool(self)
                self.allocated += 1
                return conn

        # 3. 자리가 생길 때까지 대기
        try:
            conn = self.pool.get(block=True, timeout=max(0.01, float(wait_timeout)))
            conn._is_returned = False
            conn._returned_flag[0] = False
            return conn
        except queue.Empty:
            raise sqlite3.OperationalError(f"Database connection pool exhausted. Timeout waiting for connection ({wait_timeout}s).")

    def release_connection(self, conn):
        with self.lock:
            # 리사이징으로 풀 크기가 줄어든 경우 초과분은 물리적으로 닫음
            if self.allocated > self.max_size:
                try:
                    conn.force_close()
                except Exception:
                    pass
                self.allocated -= 1
                return

        try:
            self.pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.force_close()
            except Exception:
                pass
            with self.lock:
                self.allocated -= 1

    def resize(self, new_size):
        with self.lock:
            if new_size == self.max_size:
                return
            print(f"[SQLiteConnectionPool] Pool resizing: {self.max_size} -> {new_size} (Target: {self.db_path})")
            self.max_size = new_size
            new_pool = queue.Queue(maxsize=new_size)
            
            while not self.pool.empty():
                try:
                    conn = self.pool.get_nowait()
                    if new_pool.full():
                        try:
                            conn.force_close()
                        except Exception:
                            pass
                        self.allocated -= 1
                    else:
                        new_pool.put_nowait(conn)
                except queue.Empty:
                    break
            self.pool = new_pool

    def get_stats(self):
        _drain_pending_reclaims()
        with self.lock:
            allocated = self.allocated
            max_size = self.max_size
            idle = self.pool.qsize()

        in_use = max(0, allocated - idle)
        util_pct = (in_use / max_size * 100.0) if max_size > 0 else 0.0
        return {
            'allocated': allocated,
            'idle': idle,
            'in_use': in_use,
            'max_size': max_size,
            'utilization_pct': util_pct,
        }

    def shutdown(self):
        """풀의 모든 유휴 커넥션에 대해 WAL 체크포인트를 수행하고 물리적으로 닫습니다."""
        closed_count = 0
        checkpoint_done = False
        with self.lock:
            while not self.pool.empty():
                try:
                    conn = self.pool.get_nowait()
                    # 첫 번째 커넥션에서만 WAL 체크포인트 수행
                    if not checkpoint_done:
                        try:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                            checkpoint_done = True
                            print(f"[DB-Shutdown] WAL 체크포인트 완료: {self.db_path}")
                        except Exception as ckpt_err:
                            print(f"[DB-Shutdown] WAL 체크포인트 실패 (무시하고 계속): {ckpt_err}")
                    try:
                        conn.force_close()
                        closed_count += 1
                    except Exception:
                        pass
                except queue.Empty:
                    break
            self.allocated = max(0, self.allocated - closed_count)
        print(f"[DB-Shutdown] 커넥션 {closed_count}개 정리 완료: {self.db_path}")

_pools = dict.fromkeys(MEDIA_DB_TYPES)
_pools_lock = threading.Lock()
_shutdown_in_progress = False

MARIADB_DB_PREFIX = 'mariadb:media_'

def is_mariadb_mode():
    """현재 DB 엔진이 MariaDB/MySQL인지 확인"""
    engine = os.environ.get('DB_ENGINE', os.environ.get('DBMS', 'sqlite')).lower()
    return engine in ('mariadb', 'mysql')

def get_db_path(db_type='general'):
    """db_type에 따른 데이터베이스 파일 경로(SQLite) 또는 MariaDB 식별자 문자열 반환"""
    require_application_backend()
    validate_media_db_type(db_type)
    # MariaDB 모드이면 파일 경로 대신 식별자 문자열 반환 (로그/큐 등에서 SQLite 경로 혼선 방지)
    if is_mariadb_mode():
        return f"{MARIADB_DB_PREFIX}{db_type}"
    if db_type == 'adult':
        return DB_ADULT_PATH
    elif db_type == 'audiobook':
        return DB_AUDIOBOOK_PATH
    elif db_type == 'video':
        return DB_VIDEO_PATH
    return DB_GENERAL_PATH

_DEFAULT_POOL_SIZE = 5
_POOL_SIZE_REFRESH_SECONDS = 30
_POOL_SIZE_RETRY_SECONDS = 5
_cached_pool_size = None
_pool_size_cache_lock = threading.Lock()


def invalidate_pool_size_cache():
    """Force the next checkout to read the committed setting."""
    global _cached_pool_size
    with _pool_size_cache_lock:
        if _cached_pool_size is not None:
            mariadb, size, _ = _cached_pool_size
            _cached_pool_size = (mariadb, size, 0.0)


def shutdown_all_pools():
    """서버 종료 시 모든 DB 커넥션 풀을 안전하게 종료합니다. (WAL 체크포인트 포함)"""
    global _shutdown_in_progress
    with _pools_lock:
        if _shutdown_in_progress:
            return
        _shutdown_in_progress = True
        print("[DB-Shutdown] 모든 DB 커넥션 풀 종료 시작...")
        _drain_pending_reclaims()
        for db_type, pool in _pools.items():
            if pool is not None:
                try:
                    pool.shutdown()
                except Exception as e:
                    print(f"[DB-Shutdown] {db_type} SQLite 풀 종료 중 오류: {e}")
        for db_type, pool in _mariadb_pools.items():
            if pool is not None:
                try:
                    pool.shutdown()
                except Exception as e:
                    print(f"[DB-Shutdown] {db_type} MariaDB 풀 종료 중 오류: {e}")
    print("[DB-Shutdown] 모든 DB 커넥션 풀 종료 완료.")

def _read_pool_size(mariadb):
    query = "SELECT `value` FROM settings WHERE `key` = 'DB_POOL_SIZE'"
    if mariadb:
        # A pool checkout depends on this setting, so use a short, unpooled read.
        with closing(_create_raw_mariadb_connection('general', timeout_limit=2)) as conn, conn.cursor() as cursor:
            cursor.execute(query)
            row = cursor.fetchone()
            return row['value'] if row is not None else None

    path = Path(DB_GENERAL_PATH)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2.0)) as conn:
        row = conn.execute(query).fetchone()
        return row[0] if row is not None else None


def _get_pool_size_raw():
    global _cached_pool_size
    mariadb = is_mariadb_mode()
    with _pool_size_cache_lock:
        size = _DEFAULT_POOL_SIZE
        if _cached_pool_size is not None and _cached_pool_size[0] == mariadb:
            _, size, refresh_after = _cached_pool_size
            if monotonic() < refresh_after:
                return size

        # The bounded refresh also reaches other workers that did not handle the settings write.
        try:
            raw_size = _read_pool_size(mariadb)
            size = _DEFAULT_POOL_SIZE if raw_size is None else max(1, min(50, int(raw_size)))
            interval = _POOL_SIZE_REFRESH_SECONDS
        except Exception:
            # Keep the previous limit if a database is starting up or temporarily slow.
            interval = _POOL_SIZE_RETRY_SECONDS
        _cached_pool_size = (mariadb, size, monotonic() + interval)
        return size


class DictRow(dict):
    """sqlite3.Row 호환 딕셔너리 서브클래스 (row['col'], row.get('col'), row[0] 인덱싱 지원)"""
    def __getitem__(self, item):
        if isinstance(item, int):
            return list(self.values())[item]
        return super().__getitem__(item)

class MariadbCursorWrapper:
    def __init__(self, raw_cursor):
        self._cursor = raw_cursor

    def _convert_sql(self, sql):
        if not sql:
            return sql
        # SQLite 전용 PRAGMA 및 raw BEGIN 명령은 MariaDB(PyMySQL)에서 안전 우회 (conn.commit()으로 관리)
        clean_sql = sql.strip().upper()
        if clean_sql.startswith('PRAGMA') or clean_sql in ('BEGIN', 'BEGIN TRANSACTION', 'BEGIN WORK'):
            return "SELECT 1"

        converted = sql

        # 0. SQLite AUTOINCREMENT ➔ MariaDB AUTO_INCREMENT (DDL 전용)
        if 'AUTOINCREMENT' in converted.upper() and 'CREATE' in clean_sql:
            import re
            converted = re.sub(r'\bAUTOINCREMENT\b', 'AUTO_INCREMENT', converted, flags=re.IGNORECASE)

        # 1. ? 바인딩 파라미터를 PyMySQL용 %s로 변환
        if '?' in converted:
            converted = converted.replace('?', '%s')

        # 2. SQLite 전용 구문(INSERT OR IGNORE, INSERT OR REPLACE) 변환
        if 'INSERT OR IGNORE INTO' in converted:
            converted = converted.replace('INSERT OR IGNORE INTO', 'INSERT IGNORE INTO')
        elif 'INSERT OR IGNORE' in converted:
            converted = converted.replace('INSERT OR IGNORE', 'INSERT IGNORE')

        if 'INSERT OR REPLACE INTO' in converted:
            converted = converted.replace('INSERT OR REPLACE INTO', 'REPLACE INTO')
        elif 'INSERT OR REPLACE' in converted:
            converted = converted.replace('INSERT OR REPLACE', 'REPLACE INTO')

        # 3. SQLite ON CONFLICT(file_path) DO UPDATE SET EXCLUDED... ➔ MariaDB ON DUPLICATE KEY UPDATE...
        if 'ON CONFLICT' in converted and 'EXCLUDED' in converted:
            import re
            m = re.search(r'ON\s+CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+SET\s+(.*)', converted, re.DOTALL | re.IGNORECASE)
            if m:
                set_clause = m.group(1)
                set_clause = re.sub(r'EXCLUDED\.([a-zA-Z0-9_]+)', r'VALUES(\1)', set_clause, flags=re.IGNORECASE)
        # 4. SQLite datetime('now', ...) ➔ MariaDB NOW() / DATE_SUB(NOW(), INTERVAL x DAY) 자동 변환
        if 'datetime(' in converted.lower() and 'now' in converted.lower():
            import re
            converted = re.sub(r"datetime\s*\(\s*'now'\s*,\s*'-(\d+)\s+days?'[^)]*\)", r"DATE_SUB(NOW(), INTERVAL \1 DAY)", converted, flags=re.IGNORECASE)
            converted = re.sub(r"datetime\s*\(\s*'now'[^)]*\)", r"NOW()", converted, flags=re.IGNORECASE)

        # 5. MariaDB/MySQL 예약어 key / value 자동 백틱 이스케이프 보안책
        if 'settings' in converted and '`key` ' not in converted:
            import re
            converted = re.sub(r'\bWHERE\s+key\b', 'WHERE `key`', converted, flags=re.IGNORECASE)
            converted = re.sub(r'\bSET\s+key\b', 'SET `key`', converted, flags=re.IGNORECASE)
            converted = re.sub(r'\bSELECT\s+value\b', 'SELECT `value`', converted, flags=re.IGNORECASE)
            converted = re.sub(r'\bSET\s+value\b', 'SET `value`', converted, flags=re.IGNORECASE)

        return converted


    def execute(self, sql, params=None):
        converted_sql = self._convert_sql(sql)
        self._cursor.execute(converted_sql, params)
        return self

    def executemany(self, sql, seq_of_params):
        converted_sql = self._convert_sql(sql)
        self._cursor.executemany(converted_sql, seq_of_params)
        return self

    def executescript(self, script):
        if not script:
            return
        statements = [stmt.strip() for stmt in script.split(';') if stmt.strip()]
        for stmt in statements:
            try:
                self.execute(stmt)
            except Exception as e:
                # 이미 존재/방언 차이로 인한 실패는 흔하므로, 테이블이 끝내 생성되지 못한
                # CREATE TABLE 실패만 원인이 남도록 로그로 알린다.
                m = re.match(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?', stmt, re.IGNORECASE)
                if m:
                    try:
                        self._cursor.execute("SHOW TABLES LIKE %s", (m.group(1),))
                        exists = bool(self._cursor.fetchall())
                    except Exception:
                        exists = False
                    if not exists:
                        print(f"[DB ERROR] executescript CREATE TABLE 실패 ({m.group(1)}): {e}")

    def fetchone(self):
        row = self._cursor.fetchone()
        if not row:
            return None
        if isinstance(row, dict):
            return DictRow(row)
        return DictRow(row)

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        if isinstance(rows[0], dict):
            return [DictRow(row) for row in rows]
        return [DictRow(r) for r in rows]

    def fetchmany(self, size=None):
        rows = self._cursor.fetchmany(size) if size is not None else self._cursor.fetchmany()
        return [DictRow(r) for r in rows] if rows else []

    @property
    def description(self):
        return self._cursor.description

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    def close(self):
        try:
            return self._cursor.close()
        except Exception:
            pass

class MariadbConnectionWrapper:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        return MariadbCursorWrapper(self._conn.cursor())

    def executescript(self, script):
        return self.cursor().executescript(script)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        try:
            return self._conn.rollback()
        except Exception:
            pass

    def close(self):
        try:
            return self._conn.close()
        except Exception:
            pass

class PooledMariaDBConnectionWrapper(MariadbConnectionWrapper):
    def __init__(self, raw_conn, pool):
        super().__init__(raw_conn)
        self._pool = pool
        self._is_closed = False
        # SQLite PooledConnection과 같은 GC 안전망(2.9.6 - 예전엔 SQLite에만 있어서, MariaDB에서 close() 전에
        # 예외가 나면 슬롯이 워커가 재시작될 때까지 영구히 빠졌다). wrapper 자신이 아니라 flag·원본만 넘겨 순환참조를 피한다.
        self._closed_flag = [False]
        if pool is not None:
            weakref.finalize(self, _reclaim_leaked_slot, pool, self._closed_flag, raw_conn)

    def close(self):
        if not self._is_closed:
            self._is_closed = True
            self._closed_flag[0] = True
            if self._pool:
                self._pool.release(self._conn)
            else:
                super().close()

class DatabasePoolTimeout(TimeoutError):
    """The pool did not return a database connection before the caller's deadline."""


def _create_raw_mariadb_connection(db_type, *, timeout_limit=None):
    import pymysql
    import pymysql.cursors
    host = os.environ.get('MARIADB_HOST', '127.0.0.1')
    port = int(os.environ.get('MARIADB_PORT', '3306') or '3306')
    user = os.environ.get('MARIADB_USER', 'root')
    password = os.environ.get('MARIADB_PASSWORD', '')
    prefix = os.environ.get('MARIADB_DATABASE_PREFIX', 'media_')
    dbname = f"{prefix}{db_type}"
    connect_timeout = max(1, int(os.environ.get('MARIADB_CONNECT_TIMEOUT', '10') or '10'))
    read_timeout = max(1, int(os.environ.get('MARIADB_READ_TIMEOUT', '90') or '90'))
    write_timeout = max(1, int(os.environ.get('MARIADB_WRITE_TIMEOUT', '90') or '90'))
    if timeout_limit is not None:
        connect_timeout = min(connect_timeout, timeout_limit)
        read_timeout = min(read_timeout, timeout_limit)
        write_timeout = min(write_timeout, timeout_limit)
    return pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=dbname,
        charset='utf8mb4',
        autocommit=False,
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        write_timeout=write_timeout
    )


class MariaDBConnectionPool:
    """MariaDB 스레드 세이프 커넥션 풀 (DB_POOL_SIZE 연동)"""
    def __init__(self, db_type, max_size=50):
        self.db_type = db_type
        self.max_size = max_size
        self.pool = queue.Queue(maxsize=max_size)
        self.lock = threading.Lock()
        self.allocated = 0


    def get_connection(self, wait_timeout=30.0):
        _drain_pending_reclaims()
        try:
            conn = self.pool.get(block=True, timeout=0.01)
            try:
                conn.ping(reconnect=True)
                return PooledMariaDBConnectionWrapper(conn, self)
            except Exception:
                with self.lock:
                    self.allocated = max(0, self.allocated - 1)
        except queue.Empty:
            pass

        with self.lock:
            if self.allocated < self.max_size:
                raw_conn = _create_raw_mariadb_connection(self.db_type)
                self.allocated += 1
                return PooledMariaDBConnectionWrapper(raw_conn, self)

        try:
            conn = self.pool.get(block=True, timeout=wait_timeout)
            try:
                conn.ping(reconnect=True)
                return PooledMariaDBConnectionWrapper(conn, self)
            except Exception:
                with self.lock:
                    self.allocated = max(0, self.allocated - 1)
                raw_conn = _create_raw_mariadb_connection(self.db_type)
                with self.lock:
                    self.allocated += 1
                return PooledMariaDBConnectionWrapper(raw_conn, self)
        except queue.Empty:
            raise DatabasePoolTimeout(f"MariaDB 커넥션 풀 선점 시간 초과 ({wait_timeout}초)")

    def release(self, raw_conn):
        if raw_conn is None:
            return
        try:
            if not _shutdown_in_progress:
                raw_conn.rollback()
                with self.lock:
                    if not _shutdown_in_progress:
                        self.pool.put_nowait(raw_conn)
                        return
        except Exception:
            pass
        # Shutdown may finish while a database operation is still unwinding.
        with self.lock:
            self.allocated = max(0, self.allocated - 1)
        try:
            raw_conn.close()
        except Exception:
            pass

    def resize(self, new_size):
        with self.lock:
            self.max_size = new_size
            old_queue = self.pool
            self.pool = queue.Queue(maxsize=new_size)
            while not old_queue.empty():
                try:
                    conn = old_queue.get_nowait()
                    if self.pool.full():
                        try:
                            conn.close()
                        except Exception:
                            pass
                        self.allocated = max(0, self.allocated - 1)
                    else:
                        self.pool.put_nowait(conn)
                except queue.Empty:
                    break

    def get_stats(self):
        _drain_pending_reclaims()
        with self.lock:
            allocated = self.allocated
            max_size = self.max_size
            idle = self.pool.qsize()
        in_use = max(0, allocated - idle)
        util_pct = (in_use / max_size * 100.0) if max_size > 0 else 0.0
        return {
            'allocated': allocated,
            'idle': idle,
            'in_use': in_use,
            'max_size': max_size,
            'utilization_pct': util_pct,
        }

    def shutdown(self):
        with self.lock:
            while not self.pool.empty():
                try:
                    conn = self.pool.get_nowait()
                    try:
                        conn.close()
                    except Exception:
                        pass
                except queue.Empty:
                    break
            self.allocated = 0

_mariadb_pools = dict.fromkeys(MEDIA_DB_TYPES)

def get_mariadb_connection(db_type='general'):
    validate_media_db_type(db_type)
    pool_size = _get_pool_size_raw()
    global _mariadb_pools
    with _pools_lock:
        if _shutdown_in_progress:
            raise RuntimeError('Database connection pools are shutting down')
        pool = _mariadb_pools.get(db_type)
        if pool is None:
            pool = MariaDBConnectionPool(db_type, pool_size)
            _mariadb_pools[db_type] = pool
        elif pool.max_size != pool_size:
            pool.resize(pool_size)
    return pool.get_connection()

def get_connection(db_type='general', wait_timeout=30.0):
    """데이터베이스 연결 반환 (SQLite 커넥션 풀 또는 MariaDB 커넥션 풀 지원)"""
    engine = os.environ.get('DB_ENGINE', os.environ.get('DBMS', 'sqlite')).lower()
    if engine in ('mariadb', 'mysql'):
        return get_mariadb_connection(db_type)

    global _pools
    db_path = get_db_path(db_type)
    
    pool_size = _get_pool_size_raw()
    
    with _pools_lock:
        pool = _pools.get(db_type)
        if pool is None:
            pool = SQLiteConnectionPool(db_path, pool_size)
            _pools[db_type] = pool
        elif pool.max_size != pool_size:
            pool.resize(pool_size)
            
    return pool.get_connection(wait_timeout=wait_timeout)

@contextmanager
def connection(db_type='general', wait_timeout=30.0):
    """`conn = get_connection(...)` + 수동 close() 대신 쓰는 컨텍스트 매니저 버전.
    호출부 코드에서 예외가 터져도 finally에서 conn.close()(=풀 반납)가 보장되므로,
    conn.close()를 빼먹어 allocated 슬롯이 영구히 새는 문제를 구조적으로 막는다
    (읽기 전용 리포지터리 함수들이 try/finally 없이 conn.close()를 마지막 평문으로
    호출하던 패턴에서 이 문제가 실제로 발생했다)."""
    conn = get_connection(db_type, wait_timeout=wait_timeout)
    try:
        yield conn
    finally:
        conn.close()

@contextmanager
def account_read_connection(db_type='general'):
    """Bound SQLite lock waits while reading login and account data."""
    if is_mariadb_mode():
        with connection(db_type) as conn:
            yield conn
        return
    with connection(db_type, wait_timeout=2.0) as conn:
        original = int(conn.execute('PRAGMA busy_timeout').fetchone()[0])
        if original <= 2000:
            yield conn
            return
        conn.execute('PRAGMA busy_timeout=2000')
        try:
            yield conn
        finally:
            conn.execute(f'PRAGMA busy_timeout={original}')


def get_pool_stats(db_type='general'):
    """현재 커넥션 풀 상태 스냅샷을 반환합니다."""
    engine = os.environ.get('DB_ENGINE', os.environ.get('DBMS', 'sqlite')).lower()
    with _pools_lock:
        if engine in ('mariadb', 'mysql'):
            pool = _mariadb_pools.get(db_type)
        else:
            pool = _pools.get(db_type)

    if pool is None:
        return {
            'initialized': False,
            'allocated': 0,
            'idle': 0,
            'in_use': 0,
            'max_size': _get_pool_size_raw(),
            'utilization_pct': 0.0,
        }

    stats = pool.get_stats()
    stats['initialized'] = True
    return stats

def init_databases(*, boot_receipt=None, require_all_databases=False):
    """4개 미디어 세션(general/adult/audiobook/video)의 테이블 스키마 초기화 (마이그레이션 레이어에 위임).

    실제 컬럼/인덱스 diff + 백필 로직은 services/db_migration_service.py의
    run_full_migration()에 있다 - 예전엔 이 파일에 커넥션 풀링과 함께 섞여 있었고,
    tools/db_schema_updater.py에도 MariaDB 전용으로 따로 구현돼 있어 새 컬럼을 추가할
    때마다 두 곳을 손으로 동기화해야 했다. 지금은 이 함수와 db_schema_updater.py
    둘 다 run_full_migration() 하나만 호출한다.

    유지보수 도구는 require_all_databases=True로 초기화 오류를 식별한다.
    """
    require_application_backend()
    if boot_receipt:
        from services.schema_startup import matches_boot_receipt

        if matches_boot_receipt(boot_receipt):
            print("[DB-Startup] Launcher migration verified for all four databases.")
            return
        print("[DB-Startup] Launcher result could not be verified. Checking the databases again.")
    from services.schema_migration_lock import SchemaMigrationLockError, migration_lock

    try:
        with migration_lock():
            run_full_migration(require_all_databases=require_all_databases)
    except SchemaMigrationLockError as error:
        if require_all_databases:
            raise
        print(f"[DB-Startup] Schema update deferred: {error}")


# DB 튜닝 레이어 서비스 위임 (하위 호환성 유지)
from services.db_tuning_service import is_db_tuning, optimize_database
# DB 스키마 마이그레이션/백필 레이어 서비스 위임 (하위 호환성 유지)
from services.db_migration_service import run_full_migration

if __name__ == '__main__':
    init_databases()
    print("Databases initialized successfully.")
