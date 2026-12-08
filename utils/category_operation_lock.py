"""One category delete or move step at a time, across every Kiwiki process.

Only category work takes this lock. Reader saves and scans never wait for it:
they check the category's marker inside their own write transaction instead,
so a busy delete or move cannot slow down page turns.
"""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import threading
import time

import database
from utils import file_lock

_local = threading.local()


class CategoryOperationBusy(TimeoutError):
    """Another category delete or move step holds the lock. The request may be retried."""


def operation_guard_held():
    return bool(getattr(_local, 'depth', 0))


def _lock_name():
    # GET_LOCK names are global to the MariaDB server, which several installs may share.
    prefix = os.environ.get('MARIADB_DATABASE_PREFIX', 'media_').casefold()
    return 'kiwiki:category_operations:' + hashlib.sha256(prefix.encode('utf-8')).hexdigest()[:32]


def _lock_path():
    general = Path(database.get_db_path('general')).resolve()
    return general.with_name(f'.{general.name}.category-operations.lock')


def _acquire_mariadb(timeout):
    # GET_LOCK belongs to a session. A connection of its own keeps the lock out of the
    # pool, and closing it releases the lock even if RELEASE_LOCK cannot be sent.
    connection = database._create_raw_mariadb_connection('general')
    try:
        with closing(connection.cursor()) as cursor:
            cursor.execute('SELECT GET_LOCK(%s, %s) AS acquired', (_lock_name(), float(timeout)))
            row = cursor.fetchone()
    except Exception:
        connection.close()
        raise
    if not row or row['acquired'] != 1:
        connection.close()
        raise CategoryOperationBusy('category operation lock is held')

    def release():
        try:
            with closing(connection.cursor()) as cursor:
                cursor.execute('SELECT RELEASE_LOCK(%s)', (_lock_name(),))
        except Exception:
            pass
        finally:
            connection.close()
    return release


def _acquire_file(timeout):
    path = _lock_path()
    handle = open(path, 'a+b')
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                file_lock.flock(handle, file_lock.LOCK_EX | file_lock.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CategoryOperationBusy('category operation lock is held') from None
                time.sleep(0.025)
    except BaseException:
        handle.close()
        raise
    # Closing the descriptor releases the lock.
    return handle.close


@contextmanager
def operation_guard(timeout=5):
    """Hold the category lock; nested use in the same thread does not lock again."""
    if operation_guard_held():
        _local.depth += 1
        try:
            yield
        finally:
            _local.depth -= 1
        return
    release = _acquire_mariadb(timeout) if database.is_mariadb_mode() else _acquire_file(timeout)
    _local.depth = 1
    try:
        yield
    finally:
        _local.depth = 0
        release()
