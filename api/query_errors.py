"""Public error responses for failed library queries."""
import sqlite3

from database import DatabasePoolTimeout, is_sqlite_busy_error
from repositories.library_access import LibraryAccessUnavailable
from utils.category_operation_lock import CategoryOperationBusy
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response


def database_busy(error):
    if isinstance(error, (DatabasePoolTimeout, CategoryOperationBusy)):
        return True
    if isinstance(error, sqlite3.OperationalError):
        return is_sqlite_busy_error(error)
    if is_postgresql_mode():
        try:
            from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure, TooManyConnections
            from psycopg_pool import PoolTimeout
        except ImportError:
            pass
        else:
            # QueryCanceled also represents explicitly canceled statements and is not a pool/lock retry.
            if isinstance(error, (PoolTimeout, TooManyConnections, LockNotAvailable, DeadlockDetected, SerializationFailure)):
                return True
    try:
        from pymysql.constants import ER
        from pymysql.err import OperationalError
    except ImportError:
        return False
    return isinstance(error, OperationalError) and bool(error.args) and error.args[0] in (
        ER.LOCK_WAIT_TIMEOUT, ER.LOCK_DEADLOCK, ER.CON_COUNT_ERROR,
    )


def query_failure(error):
    if isinstance(error, LibraryAccessUnavailable):
        status, code, key = 503, 'library_access_unavailable', 'api.library_access_unavailable'
    elif database_busy(error):
        status, code, key = 503, 'library_busy', 'api.err_query_busy'
    else:
        status, code, key = 500, 'library_query_failed', 'api.err_internal'
    return failure_response(error, status, code, key)
