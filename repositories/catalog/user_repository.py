"""Account reads and serialized account mutations on the shared PostgreSQL database."""

from contextlib import contextmanager

from psycopg import sql
from psycopg.errors import UniqueViolation

from repositories.account_errors import AccountConflict, AccountNotFound, EmailInUse, LastAdmin
from repositories.catalog.connection import connection


_ACCOUNT_LOCK = int.from_bytes(b"KiwikiAC", "big")
_ACCOUNT_FIELDS = """
    id, username, displayname, role, is_default_password::integer AS is_default_password,
    has_adult_access::integer AS has_adult_access,
    has_audiobook_access::integer AS has_audiobook_access,
    has_video_access::integer AS has_video_access,
    can_download::integer AS has_download_access,
    content_rating_max, created_at::text AS created_at, session_version
"""
_WRITABLE_COLUMNS = {
    "role": "role",
    "has_adult_access": "has_adult_access",
    "has_audiobook_access": "has_audiobook_access",
    "has_video_access": "has_video_access",
    "has_download_access": "can_download",
    "content_rating_max": "content_rating_max",
}


@contextmanager
def _account_write():
    # Lock the account lifecycle even when the users table has yet to acquire its first row.
    with connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ACCOUNT_LOCK,))
        yield conn


def _active_user(conn, user_id):
    account = conn.execute(
        "SELECT username, role, session_version FROM users WHERE id = %s AND disabled_at IS NULL FOR UPDATE",
        (user_id,),
    ).fetchone()
    if account is None:
        raise AccountNotFound("사용자를 찾을 수 없습니다.")
    return account


def _guard_last_admin(conn, account):
    if account["role"] == "admin" and conn.execute(
        "SELECT count(*) AS total FROM users WHERE role = 'admin' AND disabled_at IS NULL"
    ).fetchone()["total"] <= 1:
        raise LastAdmin("마지막 관리자 계정을 삭제하거나 역할을 낮출 수 없습니다.")


class UserRepository:
    @staticmethod
    def has_accounts():
        with connection() as conn:
            return conn.execute("SELECT EXISTS (SELECT FROM users) AS found").fetchone()["found"]

    @staticmethod
    def _find(column, value, include_password_hash):
        credential = sql.SQL(", password_hash" if include_password_hash else "")
        query = sql.SQL(
            "SELECT {fields}{credential} FROM users WHERE {column} = %s AND disabled_at IS NULL"
        ).format(fields=sql.SQL(_ACCOUNT_FIELDS), credential=credential, column=sql.Identifier(column))
        with connection() as conn:
            return conn.execute(query, (value,)).fetchone()

    @staticmethod
    def find_by_username(db_type, username, *, include_password_hash=False):
        return UserRepository._find("username", username, include_password_hash)

    @staticmethod
    def find_by_id(db_type, user_id, *, include_password_hash=False):
        return UserRepository._find("id", user_id, include_password_hash)

    @staticmethod
    def get_all_users(db_type):
        with connection() as conn:
            # Contact data and credentials stay outside this shared listing.
            return conn.execute(
                f"""SELECT {_ACCOUNT_FIELDS},
                           to_char(last_seen_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS last_seen_at
                    FROM users WHERE disabled_at IS NULL ORDER BY id"""
            ).fetchall()

    @staticmethod
    def touch_last_seen(user_id, timestamp, cutoff):
        with connection(wait_timeout=0.25) as conn:
            conn.execute(
                """UPDATE users SET last_seen_at = %s
                   WHERE id = %s AND disabled_at IS NULL AND (last_seen_at IS NULL OR last_seen_at < %s)""",
                (timestamp, user_id, cutoff),
            )

    @staticmethod
    def create_account(username, password_hash, role, adult, audiobook, video, download, *,
                       email, display_name, initial=False):
        # PostgreSQL constraints are the final word on registration uniqueness.
        try:
            with _account_write() as conn:
                if initial and conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    raise AccountConflict("최초 설정이 이미 완료되었습니다.")
                return conn.execute(
                    """INSERT INTO users (
                           username, email, displayname, password_hash, role, is_default_password,
                           has_adult_access, has_audiobook_access, has_video_access, can_download
                       )
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id""",
                    (username, email, display_name, password_hash, role, not initial,
                     bool(adult), bool(audiobook), bool(video), bool(download)),
                ).fetchone()["id"]
        except UniqueViolation as error:
            if error.diag.constraint_name == "uq_users_email_normalized":
                raise EmailInUse("이미 사용 중인 이메일입니다.") from None
            if error.diag.constraint_name == "users_username_key":
                raise AccountConflict("이미 사용 중인 사용자명입니다.") from None
            raise

    @staticmethod
    def set_account_value(user_id, column, value):
        if column not in _WRITABLE_COLUMNS:
            raise ValueError("지원하지 않는 사용자 속성입니다.")
        with _account_write() as conn:
            account = _active_user(conn, user_id)
            if column == "role":
                if account["role"] == value:
                    return True
                if value == "user":
                    _guard_last_admin(conn, account)
            if column.startswith("has_"):
                value = bool(value)
            conn.execute(
                sql.SQL("UPDATE users SET {} = %s WHERE id = %s").format(sql.Identifier(_WRITABLE_COLUMNS[column])),
                (value, user_id),
            )
        return False

    @staticmethod
    def change_credential(account, new_hash, set_default):
        with _account_write() as conn:
            current = _active_user(conn, account["id"])
            if (current["username"] != account["username"]
                    or current["session_version"] != account.get("session_version", 0)):
                raise AccountConflict("계정 정보가 변경되었습니다.")
            conn.execute(
                """UPDATE users SET password_hash = %s, is_default_password = %s,
                   session_version = session_version + 1 WHERE id = %s""",
                (new_hash, bool(set_default), account["id"]),
            )

    @staticmethod
    def remove_account(user_id):
        with _account_write() as conn:
            _guard_last_admin(conn, _active_user(conn, user_id))
            conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
