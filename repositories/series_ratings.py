"""Per-reader series ratings kept as rows of a library database's `settings` table.

Each row is `<prefix><sha256>:<user_id>` -> "0.5" .. "5.0". The queries are plain
SQL that the SQLite connection and the MariaDB cursor wrapper both accept
(`?` placeholders, backticked `key`/`value`, INSERT OR REPLACE -> REPLACE INTO).

Rows are found by key range, `prefix <= key < key_upper(prefix)`, so both
databases read them through the primary key index (SQLite's LIKE ignores ASCII
case and cannot use the binary-collated key index).
"""
from database import connection

# General-library ratings. Adult keeps the Rabbit keys (services/rating_service.py).
GENERAL_PREFIX = 'series_rating:'
ADULT_PREFIX = 'rabbit_plugins:adult_rating:'
KEY_PREFIXES = {'general': GENERAL_PREFIX, 'adult': ADULT_PREFIX}


def key_upper(prefix):
    """The smallest key above every key that starts with `prefix` (binary order)."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _like_literal(text):
    return text.replace('!', '!!').replace('%', '!%').replace('_', '!_')


def find_book(db_type, book_id):
    """The book a rating request names, unless it was deleted."""
    with connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT id, library_id, series_name FROM books '
                       'WHERE id = ? AND COALESCE(is_deleted, 0) = 0', (book_id,))
        row = cursor.fetchone()
    return dict(row) if row else None


def series_ratings(db_type, prefix):
    """Every reader's stored value for one series: [(key, value)]."""
    with connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT `key`, `value` FROM settings WHERE `key` >= ? AND `key` < ?',
                       (prefix, key_upper(prefix)))
        rows = cursor.fetchall()
    # A case-insensitive MariaDB collation would widen the range; keep exact prefixes only.
    return [(row['key'], row['value']) for row in rows if str(row['key']).startswith(prefix)]


def reader_ratings(db_type, prefix, user_id):
    """One reader's stored values across all series: [(key, value)]."""
    suffix = ':' + str(int(user_id))
    with connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT `key`, `value` FROM settings WHERE `key` >= ? AND `key` < ? "
                       "AND `key` LIKE ? ESCAPE '!'",
                       (prefix, key_upper(prefix), '%' + _like_literal(suffix)))
        rows = cursor.fetchall()
    return [(row['key'], row['value']) for row in rows
            if str(row['key']).startswith(prefix) and str(row['key']).endswith(suffix)]


def save_rating(db_type, key, value):
    with connection(db_type) as conn:
        try:
            conn.cursor().execute('INSERT OR REPLACE INTO settings (`key`, `value`) VALUES (?, ?)', (key, value))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def delete_rating(db_type, key):
    with connection(db_type) as conn:
        try:
            conn.cursor().execute('DELETE FROM settings WHERE `key` = ?', (key,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
