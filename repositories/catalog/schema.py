"""Bootstrap Kiwiki's canonical PostgreSQL schema in an explicit, fresh database."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import sys

from repositories.catalog.connection import PostgresConfigurationError, close_pool, connection


_MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_NAME = re.compile(r"\d{4}_[a-z][a-z0-9_]*\.sql")
_INITIAL_VERSION = "0001_initial"
_INITIAL_CHECKSUM = "2fd08884bb25b1af5428652350cbdf68dcb9456662fbe547a7e6104203996325"
_SCHEMA_LOCK = int.from_bytes(b"KiwikiPG", "big")


class SchemaMigrationError(RuntimeError):
    """The requested PostgreSQL database cannot be initialized safely."""


@dataclass(frozen=True)
class Migration:
    version: str
    checksum: str
    sql: str


def _initial_statements(sql: str) -> str:
    # The packaged baseline is preserved byte-for-byte. Use the runner's
    # transaction so its schema, checksum, and advisory lock commit together.
    begin = re.search(r"(?m)^BEGIN;[ \t]*\r?\n", sql)
    commit = re.search(r"(?m)^COMMIT;[ \t]*(?:\r?\n)?\Z", sql)
    if begin is None or commit is None or begin.end() >= commit.start():
        raise SchemaMigrationError("The initial PostgreSQL migration must have BEGIN and COMMIT")
    return sql[:begin.start()] + sql[begin.end():commit.start()]


def _load_migrations() -> tuple[Migration, ...]:
    files = sorted(_MIGRATIONS_DIR.glob("*.sql"))
    if not files or files[0].stem != _INITIAL_VERSION:
        raise SchemaMigrationError("The initial PostgreSQL migration is missing")

    migrations = []
    for number, path in enumerate(files, start=1):
        if not _MIGRATION_NAME.fullmatch(path.name) or not path.name.startswith(f"{number:04d}_"):
            raise SchemaMigrationError("PostgreSQL migrations must have consecutive numbered filenames")
        try:
            contents = path.read_bytes()
            sql = contents.decode("utf-8")
        except (OSError, UnicodeError):
            raise SchemaMigrationError("A PostgreSQL migration could not be read as UTF-8") from None
        checksum = sha256(contents).hexdigest()
        if number == 1:
            if checksum != _INITIAL_CHECKSUM:
                raise SchemaMigrationError("The packaged initial PostgreSQL migration checksum does not match")
            sql = _initial_statements(sql)
        migrations.append(Migration(path.stem, checksum, sql))
    return tuple(migrations)


def _existing_app_objects(conn) -> bool:
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class AS relation
            JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE namespace.nspname = 'public' AND relation.relkind IN ('r','p','v','m','f','S')
        ) AS has_relations
        """
    ).fetchone()
    return row["has_relations"]


def _applied_count(conn, migrations: tuple[Migration, ...]) -> int:
    ledger = conn.execute("SELECT to_regclass('public.schema_migrations') AS ledger").fetchone()["ledger"]
    if ledger is None:
        if _existing_app_objects(conn):
            raise SchemaMigrationError("PostgreSQL schema setup requires an empty database")
        return 0

    checksum_column = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'schema_migrations' AND column_name = 'sha256'
        ) AS has_checksum
        """
    ).fetchone()["has_checksum"]
    if not checksum_column:
        raise SchemaMigrationError("The PostgreSQL migration ledger has no checksums")

    recorded = conn.execute("SELECT version, sha256 FROM public.schema_migrations ORDER BY version").fetchall()
    expected = [{"version": migration.version, "sha256": migration.checksum} for migration in migrations[:len(recorded)]]
    if not recorded or recorded != expected:
        raise SchemaMigrationError("The applied PostgreSQL migrations do not match the packaged versions")
    return len(recorded)


def initialize_schema() -> tuple[str, ...]:
    """Apply pending migrations atomically and return the versions applied by this process."""
    migrations = _load_migrations()
    with connection() as conn:
        if conn.info.server_version < 150000:
            raise SchemaMigrationError("PostgreSQL 15 or later is required")
        # A process waiting for the migration lock must see the first process's
        # commits even if its connection default uses repeatable read.
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SET LOCAL search_path = public, pg_temp")
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK,))
        applied_count = _applied_count(conn, migrations)
        pending = migrations[applied_count:]
        for migration in pending:
            conn.execute(migration.sql, prepare=False)
            if migration.version == _INITIAL_VERSION:
                conn.execute(
                    """
                    ALTER TABLE public.schema_migrations
                    ADD COLUMN sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$')
                    """
                )
            conn.execute(
                "INSERT INTO public.schema_migrations (version, sha256) VALUES (%s, %s)",
                (migration.version, migration.checksum),
            )
        return tuple(migration.version for migration in pending)


def main() -> int:
    try:
        applied = initialize_schema()
    except (PostgresConfigurationError, SchemaMigrationError) as exc:
        print(f"PostgreSQL schema setup failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Driver errors may include server diagnostics. Keep connection
        # credentials and SQL data out of CLI logs.
        print(f"PostgreSQL schema setup failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        close_pool()
    if applied:
        print(f"Applied PostgreSQL migrations: {', '.join(applied)}")
    else:
        print("PostgreSQL schema is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
