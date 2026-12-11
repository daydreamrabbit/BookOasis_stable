"""Bounded, process-local connections to the explicitly configured PostgreSQL server."""

from __future__ import annotations

import atexit
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from stat import S_ISREG
from threading import Lock


_MAX_DSN_FILE_BYTES = 16 * 1024


class PostgresConfigurationError(RuntimeError):
    """PostgreSQL is unavailable or its required configuration is invalid."""


@dataclass(frozen=True)
class PostgresConfig:
    dsn: str = field(repr=False)
    pool_size: int
    pool_timeout: int


def _read_integer(name: str, default: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = 0
    if not 1 <= value <= maximum:
        raise PostgresConfigurationError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _read_dsn_file(path: str) -> str:
    # Check the opened descriptor and avoid blocking on pipes on POSIX.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            if not S_ISREG(os.fstat(descriptor).st_mode):
                raise PostgresConfigurationError("DATABASE_URL_FILE must point to a regular file")
            with os.fdopen(descriptor, "rb", closefd=False) as secret:
                value = secret.read(_MAX_DSN_FILE_BYTES + 1)
        finally:
            os.close(descriptor)
    except (OSError, ValueError):
        raise PostgresConfigurationError("Could not read DATABASE_URL_FILE") from None

    if len(value) > _MAX_DSN_FILE_BYTES:
        raise PostgresConfigurationError(f"DATABASE_URL_FILE must be at most {_MAX_DSN_FILE_BYTES} bytes")
    try:
        dsn = value.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise PostgresConfigurationError("DATABASE_URL_FILE must contain UTF-8 text") from None
    if not dsn:
        raise PostgresConfigurationError("DATABASE_URL_FILE is empty")
    return dsn


def get_config() -> PostgresConfig:
    """Read a single DSN source and validate it without exposing credentials."""
    dsn = os.environ.get("DATABASE_URL", "").strip()
    dsn_file = os.environ.get("DATABASE_URL_FILE", "")
    if dsn and dsn_file:
        raise PostgresConfigurationError("Set only one of DATABASE_URL or DATABASE_URL_FILE")
    source = "DATABASE_URL"
    if dsn_file:
        source = "DATABASE_URL_FILE"
        dsn = _read_dsn_file(dsn_file)
    elif not dsn:
        raise PostgresConfigurationError("DATABASE_URL is required for PostgreSQL unless DATABASE_URL_FILE is set")

    try:
        from psycopg import ProgrammingError
        from psycopg.conninfo import conninfo_to_dict
    except ImportError:
        raise PostgresConfigurationError("Install deploy/requirements.txt for PostgreSQL") from None

    invalid_dsn = f"{source} is not valid PostgreSQL connection information"
    if "\x00" in dsn:
        raise PostgresConfigurationError(invalid_dsn)
    try:
        options = conninfo_to_dict(dsn)
    except (ProgrammingError, ValueError):
        raise PostgresConfigurationError(invalid_dsn) from None
    if not options.get("dbname") or not options.get("user") or not (options.get("host") or options.get("hostaddr")):
        raise PostgresConfigurationError(f"{source} must specify the PostgreSQL host, database and user")

    return PostgresConfig(
        dsn=dsn,
        pool_size=_read_integer("KIWIKI_POSTGRES_POOL_SIZE", 4, 64),
        pool_timeout=_read_integer("KIWIKI_POSTGRES_POOL_TIMEOUT", 10, 300),
    )


_pool = None
_lock = Lock()


def _reset_after_fork() -> None:
    global _lock, _pool
    # Psycopg connections and pool workers belong to the process that opened them.
    _lock = Lock()
    _pool = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def get_pool():
    """Open the pool once on demand in each web or worker process."""
    global _pool
    with _lock:
        if _pool is None:
            config = get_config()
            try:
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool
            except ImportError:
                raise PostgresConfigurationError("Install deploy/requirements.txt for PostgreSQL") from None

            pool = ConnectionPool(
                conninfo=config.dsn,
                kwargs={"row_factory": dict_row, "connect_timeout": min(5, config.pool_timeout)},
                min_size=0,
                max_size=config.pool_size,
                timeout=config.pool_timeout,
                max_waiting=config.pool_size * 8,
                num_workers=1,
                check=ConnectionPool.check_connection,
                open=False,
                name="kiwiki-postgresql",
            )
            pool.open()
            _pool = pool
        return _pool


@contextmanager
def connection(*, wait_timeout: float | None = None):
    """Return a dict-row connection. Commit on success, roll back on error."""
    with get_pool().connection(timeout=wait_timeout) as conn:
        yield conn


def close_pool() -> None:
    """Release pool resources during process shutdown."""
    global _pool
    with _lock:
        pool = _pool
        _pool = None
    if pool is not None:
        pool.close()


atexit.register(close_pool)
