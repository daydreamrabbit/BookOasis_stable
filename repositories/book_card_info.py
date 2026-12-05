"""File counts and sizes for a book or the visible edition represented by a shelf card."""
import database
from repositories.series_metadata_utils import epub_volume_sql


_SERIES_GROUP = "COALESCE(NULLIF(b.series_name,''),'기타 단행본')"


def visible_card_epub_counts(kind, account, book_ids):
    """Count the whole visible edition for a page of representative book IDs."""
    from repositories.library_access import active_library_grant
    from repositories.opds_visibility import reader_keywords
    from repositories.rated_series_page import _rating_expressions
    from services.content_rating_service import get_user_content_rating_max

    result = {}
    cap = get_user_content_rating_max(account)
    with database.connection(kind) as conn:
        level, directory, level_args = _rating_expressions(conn, reader_keywords(account))
        grant, grant_args = active_library_grant(conn, kind, account['id'])
        cur = conn.cursor()
        # Work on bounded, permission-checked batches even on an unpaged request.
        for start in range(0, len(book_ids), 100):
            batch = book_ids[start:start + 100]
            placeholders = ','.join('?' for _ in batch)
            cur.execute(f"""
                WITH anchors AS (
                    SELECT b.id,b.library_id,{_SERIES_GROUP} AS group_name,{directory} AS group_dir
                    FROM books b
                    WHERE b.id IN ({placeholders}) AND COALESCE(b.is_deleted,0)=0 {grant}
                )
                SELECT a.id, SUM({epub_volume_sql('b')}) AS epub_count
                FROM anchors a JOIN books b ON b.library_id=a.library_id
                    AND (b.series_name=a.group_name OR
                         (a.group_name='기타 단행본' AND (b.series_name IS NULL OR b.series_name='')))
                    AND {directory}=a.group_dir
                WHERE COALESCE(b.is_deleted,0)=0
                GROUP BY a.id HAVING MAX({level})<=?
            """, (*batch, *grant_args, *level_args, cap))
            result.update((int(row['id']), int(row['epub_count'])) for row in cur.fetchall())
    return result


def visible_card_summary(kind, account, book_id, series_name, library_id):
    from repositories.opds_visibility import book_query, reader_keywords
    from repositories.rated_series_page import _directory_expression

    if not series_name and not book_id:
        return None
    include_path = account.get('role') == 'admin'
    keywords = reader_keywords(account)
    with database.connection(kind) as conn:
        cur = conn.cursor()
        group = series_name
        if book_id is not None:
            directory = _directory_expression(conn)
            cur.execute(f"SELECT b.library_id, {_SERIES_GROUP} AS group_name, "
                        f"{directory} AS group_dir FROM books b WHERE b.id=? AND COALESCE(b.is_deleted,0)=0",
                        (book_id,))
            anchor = cur.fetchone()
            if not anchor or (library_id is not None and library_id != anchor['library_id']):
                return None
            if series_name and series_name != anchor['group_name']:
                return None
            group, library_id = anchor['group_name'], anchor['library_id']

        select = book_query(conn, cur, kind, account, keywords, library_id=library_id, series_group=group)
        if series_name:
            path = ',MIN(b.file_path) AS physical_path' if include_path else ''
            sql = (f"SELECT COUNT(*) AS book_count,COALESCE(SUM(b.file_size),0) AS total_size,"
                   f"SUM({epub_volume_sql('b')}) AS epub_count{path} FROM opds_books b")
            params = ()
            if book_id is not None:
                # Recheck the representative inside the authorized aggregation, including after a concurrent move.
                sql += f' WHERE {directory}=? HAVING MAX(CASE WHEN b.id=? THEN 1 ELSE 0 END)=1'
                params = (anchor['group_dir'], book_id)
            select(sql, params)
        else:
            path = ',file_path AS physical_path' if include_path else ''
            select(f"SELECT b.title,1 AS book_count,b.file_size AS total_size,"
                   f"{epub_volume_sql('b')} AS epub_count{path} FROM opds_books b WHERE b.id=?",
                   (book_id,))
        row = cur.fetchone()
        if not row or not row['book_count']:
            return None
        info = {'title': series_name or row['title'] or '', 'book_count': int(row['book_count']),
                'total_size': int(row['total_size'] or 0), 'epub_count': int(row['epub_count'])}
        if include_path:
            info['physical_path'] = row['physical_path'] or ''
        return info
