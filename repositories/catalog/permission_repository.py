"""Manage user-library grants under PostgreSQL's independent group and media policies."""

from repositories.account_errors import AccountConflict
from repositories.catalog.connection import connection
from utils.media_types import validate_media_db_type


_SCOPE_ALLOW = "(scope.open_to_authenticated OR membership.user_id IS NOT NULL)"


def _tab(db_type):
    validate_media_db_type(db_type)
    return ("book" if db_type in ("general", "adult") else db_type, db_type == "adult")


class PermissionRepository:
    @staticmethod
    def list_library_matrix(db_type):
        """Return active libraries and unchecked cells; the UI defaults omitted cells to checked."""
        tab = _tab(db_type)
        with connection() as conn:
            categories = conn.execute("""
                SELECT id, name
                FROM libraries
                WHERE media_type = %s AND is_adult = %s AND status = 'active'
                ORDER BY sort_order, name, id
                """, tab).fetchall()
            denials = conn.execute(f"""
                SELECT account.id AS user_id, library.id AS library_id, FALSE AS has_access
                FROM libraries AS library
                JOIN access_groups AS scope ON scope.id = library.access_group_id
                CROSS JOIN users AS account
                LEFT JOIN user_access_groups AS membership
                       ON membership.user_id = account.id AND membership.access_group_id = scope.id
                LEFT JOIN library_user_grants AS grant_row
                       ON grant_row.user_id = account.id AND grant_row.library_id = library.id
                WHERE library.media_type = %s AND library.is_adult = %s AND library.status = 'active'
                  AND account.disabled_at IS NULL
                  AND (
                      NOT {_SCOPE_ALLOW}
                      OR grant_row.allow IS FALSE
                      OR (library.requires_explicit_grant AND grant_row.allow IS NOT TRUE)
                  )
                """, tab).fetchall()
        return categories, denials

    @staticmethod
    def set_library_grant(db_type, user_id, library_id, allow):
        media_type, is_adult = _tab(db_type)
        with connection() as conn:
            saved = conn.execute(f"""
                INSERT INTO library_user_grants (user_id, library_id, allow)
                SELECT account.id, library.id, %(allow)s
                FROM users AS account
                CROSS JOIN libraries AS library
                JOIN access_groups AS scope ON scope.id = library.access_group_id
                LEFT JOIN user_access_groups AS membership
                       ON membership.user_id = account.id AND membership.access_group_id = scope.id
                WHERE account.id = %(user_id)s AND account.disabled_at IS NULL
                  AND library.id = %(library_id)s AND library.status = 'active'
                  AND library.media_type = %(media_type)s AND library.is_adult = %(is_adult)s
                  AND (NOT %(allow)s OR {_SCOPE_ALLOW})
                FOR SHARE OF account, library
                ON CONFLICT (user_id, library_id) DO UPDATE SET allow = EXCLUDED.allow
                RETURNING library_id
                """, {
                    "allow": allow, "user_id": user_id, "library_id": library_id,
                    "media_type": media_type, "is_adult": is_adult,
                }).fetchone()
            if saved is None:
                raise AccountConflict("사용자와 활성 서재 유형을 확인하고, 비공개 서재는 접근 그룹에 사용자를 추가해 주세요.")
