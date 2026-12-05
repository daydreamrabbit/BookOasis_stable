"""Library grants shared by the SQLite and MariaDB category repositories."""
from database import connection
from utils.permission_clause import build_library_permission_clause


class LibraryAccessUnavailable(RuntimeError):
    """The current grant could not be read."""


def active_library_grant(conn, kind, user_id):
    """Limit media rows (alias b) to assigned shelves that still exist and are open."""
    from repositories.rated_series_page import _has_pending_delete_column

    clause, params = build_library_permission_clause(user_id, alias='b')
    active = ' AND COALESCE(l.pending_delete,0)=0' if _has_pending_delete_column(conn, kind) else ''
    return clause + ' AND EXISTS (SELECT 1 FROM libraries l WHERE l.id=b.library_id' + active + ')', params


def has_library_access(db_type, user_id, library_id):
    try:
        with connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM user_category_permissions WHERE user_id=? AND library_id=? AND has_access=1",
                (user_id, library_id),
            )
            return cursor.fetchone() is not None
    except Exception as error:
        raise LibraryAccessUnavailable() from error
