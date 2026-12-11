"""Coordinated writes to the four account tables on one SQLite host or MariaDB server."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3

import database
from repositories.account_errors import AccountConflict, AccountNotFound, EmailInUse, LastAdmin
from utils.db_engine import is_postgresql_mode
from utils.media_types import MEDIA_DB_TYPES


@contextmanager
def _account_transaction():
    if database.is_mariadb_mode():
        prefix = os.environ.get('MARIADB_DATABASE_PREFIX', 'media_')
        schemas = {kind: '`' + (prefix + kind).replace('`', '``') + '`' for kind in MEDIA_DB_TYPES}
        with database.connection('general') as conn:
            cursor = conn.cursor()
            try:
                # A legacy nontransactional table cannot safely participate in a rollback.
                names = [prefix + kind for kind in MEDIA_DB_TYPES]
                slots = ','.join('?' for _ in names)
                cursor.execute(f'SELECT ENGINE AS engine FROM information_schema.tables WHERE table_schema IN ({slots}) '
                               "AND table_name IN ('users','user_category_permissions')", tuple(names))
                tables = cursor.fetchall()
                if len(tables) != len(names) * 2 or any(row['engine'] != 'InnoDB' for row in tables):
                    raise RuntimeError('Account synchronization requires the four InnoDB account stores')
                # Serialize account administration, including two initial setups or last-admin edits.
                cursor.execute(f"SELECT id FROM {schemas['general']}.users ORDER BY id FOR UPDATE")
                cursor.fetchall()
                yield cursor, schemas
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return

    # Resolve the same on-disk stores the app's connection pool is actually serving.
    paths = {}
    for kind in MEDIA_DB_TYPES:
        with database.connection(kind) as probe:
            row = probe.cursor().execute('PRAGMA database_list').fetchone()
            if not row['file']:
                raise RuntimeError('Account synchronization requires file-backed SQLite databases')
            paths[kind] = Path(row['file']).resolve().as_uri() + '?mode=rw'
    if len(set(paths.values())) != len(MEDIA_DB_TYPES):
        raise RuntimeError('Account stores must use separate SQLite files')
    schemas = {kind: ('main' if kind == 'general' else kind) for kind in MEDIA_DB_TYPES}
    with closing(sqlite3.connect(paths['general'], uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        for kind in MEDIA_DB_TYPES:
            if kind != 'general':
                conn.execute(f'ATTACH DATABASE ? AS {schemas[kind]}', (paths[kind],))
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn.cursor(), schemas


def _lookup(cur, schemas, user_id, *, missing_mirrors=False):
    cur.execute(f"SELECT id, username, role, session_version FROM {schemas['general']}.users WHERE id=?", (user_id,))
    primary = cur.fetchone()
    if primary is None:
        raise AccountNotFound('사용자를 찾을 수 없습니다.')
    rows = {'general': primary}
    for kind in MEDIA_DB_TYPES:
        if kind == 'general':
            continue
        cur.execute(f'SELECT id, username, role FROM {schemas[kind]}.users WHERE username=?', (primary['username'],))
        row = cur.fetchone()
        if row is None:
            if missing_mirrors:
                continue
            raise AccountConflict('일부 보관함의 사용자 정보가 일치하지 않습니다.')
        if row['username'] != primary['username']:
            raise AccountConflict('일부 보관함의 사용자 이름이 일치하지 않습니다.')
        rows[kind] = row
    return rows


def _next_id(cur, schemas):
    # A deleted reader may still own history. Never recycle numbers from another store.
    next_id = 1
    for kind, schema in schemas.items():
        if database.is_mariadb_mode():
            cur.execute("SELECT AUTO_INCREMENT AS next_id FROM information_schema.tables "
                        "WHERE table_schema=? AND table_name='users'",
                        (os.environ.get('MARIADB_DATABASE_PREFIX', 'media_') + kind,))
        else:
            cur.execute(f"SELECT seq+1 AS next_id FROM {schema}.sqlite_sequence WHERE name='users'")
        row = cur.fetchone()
        if row and row['next_id']:
            next_id = max(next_id, int(row['next_id']))
        cur.execute(f'SELECT MAX(id) AS highest FROM {schema}.users')
        next_id = max(next_id, int(cur.fetchone()['highest'] or 0) + 1)
    return next_id


def create_account(username, password_hash, role, adult, audiobook, video, download, *,
                   initial=False, email=None, display_name=None):
    if is_postgresql_mode():
        from repositories.catalog.user_repository import UserRepository

        return UserRepository.create_account(
            username, password_hash, role, adult, audiobook, video, download,
            initial=initial, email=email, display_name=display_name,
        )
    with _account_transaction() as (cur, schemas):
        for schema in schemas.values():
            if initial:
                cur.execute(f'SELECT id FROM {schema}.users LIMIT 1')
            else:
                cur.execute(f'SELECT id FROM {schema}.users WHERE username=?', (username,))
            if cur.fetchone():
                raise AccountConflict('최초 설정이 이미 완료되었습니다.' if initial else '이미 사용 중인 사용자명입니다.')
        user_id = _next_id(cur, schemas)
        for schema in schemas.values():
            cur.execute(f'INSERT INTO {schema}.users (id, username, password_hash, role, is_default_password, '
                        'has_adult_access, has_audiobook_access, has_video_access, has_download_access) '
                        'VALUES (?,?,?,?,?,?,?,?,?)',
                        (user_id, username, password_hash, role, int(not initial), adult, audiobook, video, download))
            # A move's receiver (3) opens with the grants it holds, and the move carries grants on
            # its source (2) over before the source goes, so an account created during a move keeps
            # the access it would have had before or after it. A library being deleted (1) gets none.
            cur.execute(f'INSERT INTO {schema}.user_category_permissions (user_id,library_id,has_access) '
                        f'SELECT ?, id, 1 FROM {schema}.libraries WHERE COALESCE(pending_delete,0)<>1', (user_id,))
        return user_id


def _guard_last_admin(cur, primary_schema, primary):
    if primary['role'] == 'admin':
        cur.execute(f"SELECT COUNT(*) AS total FROM {primary_schema}.users WHERE role='admin'")
        if cur.fetchone()['total'] <= 1:
            raise LastAdmin('마지막 관리자 계정을 삭제하거나 역할을 낮출 수 없습니다.')


def set_account_value(user_id, column, value):
    if is_postgresql_mode():
        from repositories.catalog.user_repository import UserRepository

        return UserRepository.set_account_value(user_id, column, value)
    if column not in ('role', 'has_adult_access', 'has_audiobook_access', 'has_video_access',
                      'has_download_access', 'content_rating_max'):
        raise ValueError('지원하지 않는 사용자 속성입니다.')
    with _account_transaction() as (cur, schemas):
        rows = _lookup(cur, schemas, user_id)
        primary = rows['general']
        if column == 'role' and value == 'user':
            _guard_last_admin(cur, schemas['general'], primary)
        for kind, row in rows.items():
            cur.execute(f'UPDATE {schemas[kind]}.users SET {column}=? WHERE id=? AND username=?',
                        (value, row['id'], primary['username']))
        return column == 'role' and all(row['role'] == value for row in rows.values())


def change_credential(account, new_hash, set_default):
    if is_postgresql_mode():
        from repositories.catalog.user_repository import UserRepository

        return UserRepository.change_credential(account, new_hash, set_default)
    with _account_transaction() as (cur, schemas):
        rows = _lookup(cur, schemas, account['id'])
        primary = rows['general']
        version = account.get('session_version', 0)
        if primary['username'] != account['username'] or primary['session_version'] != version:
            raise AccountConflict('계정 정보가 변경되었습니다.')
        for kind, row in rows.items():
            cur.execute(f'UPDATE {schemas[kind]}.users SET password_hash=?, is_default_password=?, '
                        'session_version=? WHERE id=? AND username=?',
                        (new_hash, set_default, version + 1, row['id'], primary['username']))


def remove_account(user_id):
    if is_postgresql_mode():
        from repositories.catalog.user_repository import UserRepository

        return UserRepository.remove_account(user_id)
    with _account_transaction() as (cur, schemas):
        rows = _lookup(cur, schemas, user_id, missing_mirrors=True)
        primary = rows['general']
        _guard_last_admin(cur, schemas['general'], primary)
        for kind, row in rows.items():
            schema = schemas[kind]
            cur.execute(f'DELETE FROM {schema}.user_category_permissions WHERE user_id=?', (row['id'],))
            cur.execute(f'DELETE FROM {schema}.users WHERE id=? AND username=?', (row['id'], primary['username']))
