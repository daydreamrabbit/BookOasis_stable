"""Cross-process serialization for category moves and image reference cleanup."""
from contextlib import contextmanager
import os
import threading
import time

import database

_local = threading.local()


def operation_guard_held():
    return bool(getattr(_local, 'depth', 0))


@contextmanager
def operation_guard(timeout=5):
    if operation_guard_held():
        _local.depth += 1
        try:
            yield
        finally:
            _local.depth -= 1
        return
    conn = handle = None
    acquired = False
    try:
        if database.is_mariadb_mode():
            conn = database.get_connection('general')
            q = conn.cursor()
            q.execute('SELECT GET_LOCK(?,?) AS acquired', ('bookoasis:category_operations:v1', timeout))
            row = q.fetchone()
            acquired = bool(row and int(row['acquired'] or 0) == 1)
        else:
            import fcntl
            root = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'cache')
            os.makedirs(root, exist_ok=True)
            handle = open(os.path.join(root, 'category_operations.lock'), 'a')
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(.025)
        if not acquired:
            raise TimeoutError('카테고리 정리 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요.')
        _local.depth = 1
        yield
    finally:
        _local.depth = 0
        if conn is not None:
            try:
                if acquired:
                    conn.cursor().execute('SELECT RELEASE_LOCK(?)', ('bookoasis:category_operations:v1',))
            finally:
                conn.close()
        if handle is not None:
            handle.close()
