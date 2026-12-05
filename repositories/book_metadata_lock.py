"""Set the lock field for one entry of the administrator's book table."""
import database
from repositories.rated_series_page import _directory_expression


def set_metadata_lock(db_type, library_id, series_name, book_id, *, locked, representative_book_id=None):
    if series_name:
        target, value = 'series_name = ?', series_name
    elif str(book_id or '').isdecimal() and int(book_id) > 0:
        target, value = 'id = ?', int(book_id)
    else:
        return False

    where = f'{target} AND COALESCE(is_deleted, 0) = 0'
    params = [value]
    if library_id is not None and str(library_id).strip():
        if not str(library_id).strip().isdecimal():
            return False
        where += ' AND library_id = ?'
        params.append(int(library_id))
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        if representative_book_id is not None:
            if not series_name or library_id is None:
                return False
            directory = _directory_expression(conn)
            cursor.execute(
                f'SELECT {directory} AS folder FROM books b WHERE b.id=? AND {where}',
                [representative_book_id, *params],
            )
            edition = cursor.fetchone()
            if edition is None:
                return False
            where += f' AND {directory} = ?'
            params.append(edition['folder'])
        try:
            cursor.execute(f'UPDATE books AS b SET metadata_locked = ? WHERE {where}', [int(locked), *params])
            matched = cursor.rowcount > 0
            if not matched:
                # MariaDB counts changed rows. A repeated request for the same state still succeeds.
                cursor.execute(f'SELECT 1 FROM books b WHERE {where} LIMIT 1', params)
                matched = cursor.fetchone() is not None
            conn.commit()
            return matched
        except Exception:
            conn.rollback()
            raise
