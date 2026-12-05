"""Serialize schema writers targeting a shared BookOasis database set."""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import time

from utils import file_lock

_LOCK_TIMEOUT_SECONDS = 60


class SchemaMigrationLockError(RuntimeError):
    """A migration may not write until it owns the database set's lock."""


@contextmanager
def migration_lock():
    import database

    if database.is_mariadb_mode():
        with _mariadb_lock():
            yield
    else:
        with _sqlite_lock(Path(database.get_db_path("general")).resolve()):
            yield


@contextmanager
def _sqlite_lock(db_path):
    lock_path = db_path.with_name(f".{db_path.name}.migration.lock")
    descriptor = None
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            descriptor = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o664)
        except FileExistsError:
            descriptor = os.open(lock_path, flags)
        else:
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                owner = lock_path.parent.stat()
                os.fchown(descriptor, owner.st_uid, owner.st_gid)

        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                file_lock.flock(descriptor, file_lock.LOCK_EX | file_lock.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for another SQLite schema migration") from None
                time.sleep(min(remaining, 0.1))
    except OSError as error:
        if descriptor is not None:
            os.close(descriptor)
        raise SchemaMigrationLockError(f"SQLite schema migration lock unavailable: {error}") from error

    try:
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _mariadb_lock():
    from tools.migrator_sqlite_to_mariadb import connect_mariadb

    prefix = os.environ.get("MARIADB_DATABASE_PREFIX", "media_").casefold()
    digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:32]
    lock_name = f"bookoasis:schema:{digest}"
    try:
        connection = connect_mariadb()
    except Exception as error:
        raise SchemaMigrationLockError("Could not connect to MariaDB for the schema migration lock") from error

    # Keep this dedicated session open until all migration connections have finished.
    # Closing it releases the named lock even when migration raises an exception.
    with closing(connection):
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT GET_LOCK(%s, %s) AS acquired", (lock_name, _LOCK_TIMEOUT_SECONDS))
            row = cursor.fetchone()
        except Exception as error:
            raise SchemaMigrationLockError("Could not acquire the MariaDB schema migration lock") from error
        if not row or row["acquired"] != 1:
            raise SchemaMigrationLockError("MariaDB schema migration lock unavailable")
        yield
