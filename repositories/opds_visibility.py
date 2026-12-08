"""Apply reader grants and series ratings before OPDS grouping, totals and pagination."""
from repositories.library_access import active_library_grant


def reader_keywords(account):
    from services.content_rating_service import ContentRatingService, get_user_content_rating_max

    if account is not None and get_user_content_rating_max(account) < 20:
        return ContentRatingService.get_adult_keywords()
    return []


def library_list(conn, kind, account, keywords, *, include_counts=False):
    from repositories.rated_series_page import _has_pending_delete_column

    conditions, args = [], []
    if account is not None:
        conditions.append('EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.library_id=l.id '
                          'AND p.user_id=? AND p.has_access=1)')
        args.append(account['id'])
    if _has_pending_delete_column(conn, kind):
        conditions.append('COALESCE(l.pending_delete,0)=0')
    cursor = conn.cursor()
    where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
    fields, totals_join = 'l.id,l.name', ''
    if include_counts:
        from repositories.rated_series_page import _reader_library_totals_sql
        from services.content_rating_service import get_user_content_rating_max

        totals, count_args = _reader_library_totals_sql(conn, kind, account['id'], get_user_content_rating_max(account), keywords)
        totals_join = f' LEFT JOIN ({totals}) c ON c.library_id=l.id'
        fields += ', COALESCE(c.series_count,0) AS series_count, COALESCE(c.book_count,0) AS book_count'
        args = [*count_args, *args]
    cursor.execute(f'SELECT {fields} FROM libraries l{totals_join}{where} ORDER BY l.id', args)
    rows = [dict(row) for row in cursor.fetchall()]
    if include_counts:
        for row in rows:
            row['series_count'] = int(row['series_count'])
            row['book_count'] = int(row['book_count'])
    return rows


def book_file(kind, book_id, user_id, *, reader_info=False):
    """Resolve a single volume on an assigned open shelf, optionally with personal reader state."""
    import database

    if not user_id:
        return None
    fields = 'b.file_path,b.file_format,b.library_id,b.series_name'
    join, args = '', []
    if reader_info:
        fields += ',b.id,b.title,b.total_pages,b.cover_image,p.pages_read'
        join = ' LEFT JOIN user_progress p ON p.book_id=b.id AND p.user_id=?'
        args.append(user_id)
    with database.connection(kind) as conn:
        cursor = conn.cursor()
        clause, params = active_library_grant(conn, kind, user_id)
        cursor.execute(f'SELECT {fields} FROM books b{join} '
                       'WHERE b.id=? AND COALESCE(b.is_deleted,0)=0' + clause, (*args, book_id, *params))
        row = cursor.fetchone()
        return dict(row) if row else None


def progress_target(kind, book_id, user_id):
    """(database, book id) a reader's progress save writes to now, or None if it must not.

    An open shelf answers like book_file. While a library is being moved (2) or receives
    a move (3), a reader who already has one of its books open keeps saving, if the grant
    exists. A book that a move already took to the other database is followed through
    book_transfer_map and checked again there. A library being deleted (1) and a trashed
    book take no saves."""
    import database
    from repositories.book_transfer_map import MAX_HOPS, moved_to
    from repositories.rated_series_page import _has_pending_delete_column
    from utils.permission_clause import build_library_permission_clause

    if not user_id:
        return None
    book_id = int(book_id)
    for _ in range(MAX_HOPS + 1):
        if book_file(kind, book_id, user_id):
            return kind, book_id
        with database.connection(kind) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT library_id FROM books WHERE id=?', (book_id,))
            if cursor.fetchone():
                if not _has_pending_delete_column(conn, kind):
                    return None
                clause, params = build_library_permission_clause(user_id, alias='b')
                cursor.execute('SELECT 1 FROM books b JOIN libraries l ON l.id=b.library_id '
                               'WHERE b.id=? AND COALESCE(b.is_deleted,0)=0 AND l.pending_delete IN (2,3)'
                               + clause, (book_id, *params))
                return (kind, book_id) if cursor.fetchone() else None
            moved = moved_to(cursor, [book_id]).get(book_id)
        if moved is None:
            return None
        kind, book_id = moved
    return None


def book_query(conn, cursor, kind, account, keywords, *, library_id=None, series_name=None,
               series_group=None, series_pattern=None, columns='b.*'):
    from repositories.rated_series_page import _rating_expressions
    from services.content_rating_service import get_user_content_rating_max

    active = 'COALESCE(b.is_deleted,0)=0'
    args = []
    if account is not None:
        grants, args = active_library_grant(conn, kind, account['id'])
        active += grants
    if library_id and str(library_id).lower() not in ('all', 'general', 'adult', '0'):
        active += ' AND b.library_id=?'
        args.append(library_id)
    group = "COALESCE(NULLIF(b.series_name,''),'기타 단행본')"
    if series_pattern is not None:
        # Filter on the edition's group, keeping every sibling for the rating window.
        active += ' AND ' + group + ' LIKE ?'
        args.append(series_pattern)
    if series_group is not None:
        # The web shelf groups unnamed books and the literal fallback title together.
        column = group if series_group == '기타 단행본' else 'b.series_name'
        active += ' AND ' + column + '=?'
        args.append(series_group)
    if series_name is not None:
        active += ' AND ' + group + '=?'
        args.append(series_name or '기타 단행본')
    limit = get_user_content_rating_max(account) if account is not None else 20
    if limit < 20:
        level, directory, level_args = _rating_expressions(conn, keywords)
        source = (f'SELECT * FROM (SELECT {columns}, MAX({level}) OVER '
                  f'(PARTITION BY b.library_id,{group},{directory}) AS opds_rating '
                  f'FROM books b WHERE {active}) rated WHERE opds_rating<=?')
        args = [*level_args, *args, limit]
    else:
        source = f'SELECT {columns} FROM books b WHERE ' + active

    if series_name is not None:
        source = "SELECT * FROM (" + source + ") visible WHERE COALESCE(series_name,'')=?"
        args.append(series_name)

    def select(sql, params=()):
        cursor.execute('WITH opds_books AS (' + source + ') ' + sql, (*args, *params))

    return select


def favorite_books(kind, account, limit, offset):
    """Read each favorited volume after applying shelf and whole-series rating rules."""
    from database import connection

    keywords = reader_keywords(account)
    with connection(kind) as conn:
        cursor = conn.cursor()
        select = book_query(conn, cursor, kind, account, keywords)
        select("""
            SELECT b.id, b.title, b.author, b.file_path, b.cover_image
            FROM opds_books b JOIN user_favorites f ON f.book_id=b.id
            WHERE f.user_id=?
            ORDER BY COALESCE(NULLIF(b.series_name,''), b.title), b.title, b.id
            LIMIT ? OFFSET ?
        """, (account['id'], limit, offset))
        return [dict(row) for row in cursor.fetchall()]


def visible_series_book_ids(kind, account, library_id, series_name):
    """Use the same grant, active shelf and whole-series rating as the catalog."""
    from database import connection
    if not series_name:
        return []
    if library_id in ('history', 'favorite', 'home'):
        library_id = None
    keywords = reader_keywords(account)
    with connection(kind) as conn:
        cur = conn.cursor()
        select = book_query(conn, cur, kind, account, keywords, library_id=library_id, series_name=series_name)
        select('SELECT id FROM opds_books')
        return [row['id'] for row in cur.fetchall()]
