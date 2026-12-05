"""Metadata and reading suggestions drawn from visible book editions."""
import database
from repositories.opds_visibility import book_query, reader_keywords


def find_metadata_recommendations(db_type, series_name, account):
    if not account or not account.get('id'):
        return []
    keywords = reader_keywords(account)
    pattern = f'%{series_name}%'
    # Preserve the candidate granularity of existing databases. MariaDB also
    # offers alternate descriptions for the same title when their metadata differs.
    group_fields = 'series_name, author, publisher, summary' if database.is_mariadb_mode() else 'series_name'
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        select = book_query(conn, cursor, db_type, account, keywords, series_pattern=pattern)
        select(f"""
            SELECT b.id, b.series_name, b.author, b.publisher, b.summary, b.cover_image
            FROM (
                SELECT MIN(id) AS id FROM opds_books
                WHERE series_name LIKE ? AND summary IS NOT NULL
                    AND summary != '' AND summary != '등록된 설명이 없습니다.'
                GROUP BY {group_fields}
                ORDER BY MIN(id) LIMIT 3
            ) candidates JOIN books b ON b.id=candidates.id
            ORDER BY b.id
        """, (pattern,))
        return [dict(row) for row in cursor.fetchall()]


def find_reading_recommendation_series(db_type, account):
    """Group the titles that may contribute to this reader's recommendations."""
    if db_type not in ('general', 'adult'):
        account = {**account, 'content_rating_max': 20}
    keywords = reader_keywords(account)
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        columns = ('b.id,b.library_id,b.series_name,b.genre,b.tags,b.author,b.score,b.created_at,'
                   'b.cover_image')
        select = book_query(conn, cursor, db_type, account, keywords, columns=columns)
        select("""
            SELECT series.id, series.series_name, series.library_id,
                   book.file_format, cover.cover_image, cover.cover_updated_at,
                   series.genre, series.tags, series.author, series.score,
                   series.created_at, series.has_read
            FROM (
                SELECT MIN(b.id) AS id, COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS series_name,
                       b.library_id, MAX(b.genre) AS genre, MAX(b.tags) AS tags, MAX(b.author) AS author,
                       MAX(b.score) AS score, MAX(b.created_at) AS created_at,
                       MAX(CASE WHEN p.book_id IS NOT NULL THEN 1 ELSE 0 END) AS has_read,
                       MIN(CASE WHEN b.cover_image IS NOT NULL AND b.cover_image!='' THEN b.id END) AS cover_id
                FROM opds_books b
                LEFT JOIN user_progress p ON p.book_id=b.id AND p.user_id=? AND p.last_read_at IS NOT NULL
                GROUP BY COALESCE(NULLIF(b.series_name,''),'기타 단행본'), b.library_id
            ) series
            JOIN books book ON book.id=series.id
            LEFT JOIN books cover ON cover.id=series.cover_id
        """, (account['id'],))
        return [dict(row) for row in cursor.fetchall()]

def copy_recommended_metadata(db_type, target_series, target_lib_id, source_book_id):
    """Copy fields within one library while keeping retired rows out of the operation."""
    is_mariadb = database.is_mariadb_mode()
    lock = ' FOR UPDATE' if is_mariadb else ''
    target = 'series_name = ? AND library_id = ? AND COALESCE(is_deleted, 0) = 0'
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        try:
            if not is_mariadb:
                cursor.execute('BEGIN IMMEDIATE')
            cursor.execute(
                'SELECT author, isbn, publisher, summary, link, score FROM books '
                f'WHERE id = ? AND COALESCE(is_deleted, 0) = 0{lock}',
                (source_book_id,),
            )
            source = cursor.fetchone()
            if source is None:
                conn.rollback()
                return 'source'
            # A resubmission can leave all values equal. Verify an active target
            # separately so that its availability does not depend on rowcount.
            cursor.execute(
                f'SELECT id FROM books WHERE {target} ORDER BY id LIMIT 1{lock}',
                (target_series, target_lib_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return 'target'

            fields = ('author', 'isbn', 'publisher', 'summary', 'link', 'score')
            cursor.execute(
                'UPDATE books SET author = ?, isbn = ?, publisher = ?, summary = ?, '
                f'link = ?, score = ?, metadata_locked = 1 WHERE {target}',
                tuple(source[field] for field in fields) + (target_series, target_lib_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return None
