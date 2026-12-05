"""Verify and record the deployed database schema, including managed boot receipts."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import quote

import database
from services import db_migration_service as migration
from utils.media_types import MEDIA_DB_TYPES

_ROOT = Path(__file__).resolve().parents[1]
_REVISION_FILES = (
    "database.py",
    "services/db_migration_service.py",
    "services/scan_delivery.py",
    "services/schema_migration_lock.py",
    "services/schema_startup.py",
    "repositories/mariadb/favorite_backfill.py",
    "tools/db_schema_updater.py",
    "tools/migrator_sqlite_to_mariadb.py",
)
_RECEIPT_PATTERN = re.compile(r"v1:([0-9a-f]{32}):[0-9a-f]{64}")
_VERSION_PREFIX = "verified_schema_v1_"


def _check_required_data(cursor, kind, mariadb, version):
    markers = ["user_favorites_v1"]
    if version is not None:
        markers.append(version)
    if kind == "video":
        markers.append(migration.VIDEO_ENTITIES_MIGRATION)
    for marker in markers:
        cursor.execute("SELECT 1 FROM app_migrations WHERE name = ?", (marker,))
        if not cursor.fetchone():
            raise RuntimeError(f"{kind}: migration {marker} has not completed")
    if not migration._progress_pair_is_unique(cursor, mariadb):
        raise RuntimeError(f"{kind}: missing unique reading progress key")


def _required_schema(kind, mariadb):
    from services.scan_delivery import KINDS as DELIVERY_KINDS, table_definitions

    if mariadb:
        from tools.db_schema_updater import MARIADB_CENTRAL_SCHEMA, MARIADB_SCHEDULE_WATERMARK_SCHEMA

        ddl = MARIADB_CENTRAL_SCHEMA
        watermark = MARIADB_SCHEDULE_WATERMARK_SCHEMA
    else:
        ddl = migration._SCHEMA_SQL
        watermark = migration._SQLITE_SCHEDULE_WATERMARK_SCHEMA

    extra = table_definitions(mariadb) if kind in DELIVERY_KINDS else ()
    if kind == "general":
        extra = (*extra, watermark)
    ddl += "\n".join(definition.strip() + ";\n" for definition in extra)
    if mariadb:
        ddl = re.sub(r"\) ENGINE=[^;]+;", ");", ddl)
        # Inline index definitions are distinct from quoted column names.
        ddl = re.sub(r"(?mi)^[ \t]*(?:INDEX|KEY)[ \t]+\w+[ \t]*\([^\r\n]*", "", ddl)
        ddl = re.sub(r"(?m)^([ \t]*)`(\w+)`", r"\1\2", ddl)
    return {table: {name.casefold() for name, _ in columns}
            for table, columns in migration.parse_schema_columns(ddl, include_primary_key=True).items()}


def _check_schema(kind, columns, required):
    present = {}
    for table, column in columns:
        present.setdefault(table, set()).add(column.casefold())
    for table, names in required.items():
        if table not in present or not names.issubset(present[table]):
            missing = ', '.join(sorted(names - present.get(table, set())))
            raise RuntimeError(f"{kind}: incomplete schema for {table} ({missing})")


def _sqlite_state(kind, required, version):
    path = Path(database.get_db_path(kind)).resolve(strict=True)
    info = path.stat()
    # Match SQLite URI semantics for Unix and Windows, including UNC paths.
    filename = path.as_posix()
    if not filename.startswith("/"):
        filename = "/" + filename
    uri = f"file://{quote(filename, safe='/:')}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("PRAGMA schema_version")
        revision = cursor.fetchone()[0]
        _check_required_data(cursor, kind, False, version)
        if required:
            columns = cursor.execute("""
                SELECT m.name, p.name FROM sqlite_master m
                JOIN pragma_table_info(m.name) p WHERE m.type = 'table'
            """)
            _check_schema(kind, columns, required)
    return [kind, str(path), info.st_dev, info.st_ino, revision]


def _mariadb_state(kind, required, version):
    with database.connection(kind) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DATABASE() AS db, @@hostname AS server, @@server_id AS server_id")
        target = dict(cursor.fetchone())
        cursor.execute("""
            SELECT c.TABLE_NAME, c.COLUMN_NAME, c.COLUMN_TYPE, c.IS_NULLABLE, c.COLLATION_NAME
            FROM information_schema.COLUMNS c
            JOIN information_schema.TABLES t
                ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
            WHERE c.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE'
            ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
        """)
        columns = [dict(row) for row in cursor.fetchall()]
        cursor.execute("""
            SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, SUB_PART, INDEX_TYPE
            FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE()
            ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
        """)
        indexes = [dict(row) for row in cursor.fetchall()]
        _check_required_data(cursor, kind, True, version)
        if required:
            _check_schema(kind, ((row['TABLE_NAME'], row['COLUMN_NAME']) for row in columns), required)
    return [kind, target, columns, indexes]


def _code_fingerprint():
    digest = hashlib.sha256()
    for name in _REVISION_FILES:
        content = (_ROOT / name).read_bytes().replace(b"\r\n", b"\n")
        digest.update(hashlib.sha256(content).digest())
    return digest.digest()


def _schema_version(mariadb, code_fingerprint):
    engine = b"mariadb" if mariadb else b"sqlite"
    # The original app_migrations.name accepts 64 characters in MariaDB.
    version = hashlib.sha256(engine + code_fingerprint).hexdigest()[:40]
    return _VERSION_PREFIX + version


def _snapshot(mariadb, *, verify_schema, version):
    state = _mariadb_state if mariadb else _sqlite_state
    return [state(kind, _required_schema(kind, mariadb) if verify_schema else None, version)
            for kind in MEDIA_DB_TYPES]


def record_verified_schema():
    """Check all media databases before writing a version to their existing ledgers."""
    mariadb = database.is_mariadb_mode()
    version = _schema_version(mariadb, _code_fingerprint())
    _snapshot(mariadb, verify_schema=True, version=None)
    for kind in MEDIA_DB_TYPES:
        with database.connection(kind) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("INSERT OR IGNORE INTO app_migrations (name) VALUES (?)", (version,))
                cursor.execute("SELECT 1 FROM app_migrations WHERE name = ?", (version,))
                if not cursor.fetchone():
                    raise RuntimeError(f"{kind}: could not record the verified schema version")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    return version


def verify_current_schema():
    """Read the current schema and its recorded version without applying migrations."""
    mariadb = database.is_mariadb_mode()
    version = _schema_version(mariadb, _code_fingerprint())
    _snapshot(mariadb, verify_schema=True, version=version)
    return version


def _receipt(nonce, *, verify_schema=False):
    digest = hashlib.sha256(nonce.encode("ascii"))
    code_fingerprint = _code_fingerprint()
    digest.update(code_fingerprint)
    mariadb = database.is_mariadb_mode()
    snapshot = ["mariadb", os.getenv("MARIADB_HOST", "127.0.0.1"),
                os.getenv("MARIADB_PORT", "3306") or "3306",
                os.getenv("MARIADB_USER", "root")] if mariadb else ["sqlite"]
    version = _schema_version(mariadb, code_fingerprint)
    snapshot.extend(_snapshot(mariadb, verify_schema=verify_schema, version=version))
    digest.update(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return f"v1:{nonce}:{digest.hexdigest()}"


def issue_boot_receipt():
    return _receipt(secrets.token_hex(16), verify_schema=True)


def matches_boot_receipt(receipt):
    match = _RECEIPT_PATTERN.fullmatch(receipt)
    if not match:
        return False
    try:
        return receipt == _receipt(match.group(1))
    except Exception:
        return False
