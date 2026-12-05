"""Serialize the legacy favorites backfill with MariaDB personal writes."""

_COMPLETE = 'user_favorites_v1'
_PENDING = 'user_favorites_v1_pending'


def _claim_backfill(cursor):
    cursor.execute('INSERT IGNORE INTO app_migrations (name) VALUES (%s)', (_COMPLETE,))
    return bool(cursor.rowcount)


def _empty_list(cursor):
    cursor.execute('SELECT 1 FROM user_favorites LIMIT 1 FOR UPDATE')
    return cursor.fetchone() is None


def _clear_pending(cursor):
    cursor.execute('DELETE FROM app_migrations WHERE name = %s', (_PENDING,))


def _claim_if_unfinished(cursor):
    cursor.execute('SELECT 1 FROM app_migrations WHERE name = %s', (_COMPLETE,))
    return cursor.fetchone() is None and _claim_backfill(cursor)


def mark_personal_favorite_write(cursor):
    """Use the caller's transaction to prefer the explicit operation over a pending copy."""
    if _claim_if_unfinished(cursor):
        _clear_pending(cursor)


def begin_personal_favorite_import(cursor):
    """Coordinate before the importer writes books, without cancelling an empty import."""
    if not _claim_if_unfinished(cursor):
        return False
    cursor.execute('SAVEPOINT bookoasis_favorite_import')
    return True


def finish_personal_favorite_import(cursor, applied):
    # If a deadlock already rolled back the whole transaction, the savepoint no
    # longer exists. Do not drop another connection's completion row in that case.
    cursor.execute('RELEASE SAVEPOINT bookoasis_favorite_import')
    if applied:
        _clear_pending(cursor)
    else:
        cursor.execute('DELETE FROM app_migrations WHERE name = %s', (_COMPLETE,))


def migrate_legacy_favorites(conn, cursor):
    """Backfill only with proof the personal table was unused before our first attempt."""
    if not _claim_backfill(cursor):
        return

    cursor.execute('SELECT 1 FROM app_migrations WHERE name = %s FOR UPDATE', (_PENDING,))
    pending = cursor.fetchone() is not None
    if not _empty_list(cursor):
        if pending:
            _clear_pending(cursor)
        return

    if not pending:
        cursor.execute(
            "SELECT AUTO_INCREMENT FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_favorites'"
        )
        row = cursor.fetchone()
        if row and (row[0] or 1) > 1:
            # An older DB may have a legitimately empty personal list. There is
            # no evidence to distinguish it from a pre-protocol aborted attempt.
            return

        cursor.execute(
            'SELECT 1 FROM users u JOIN books b ON COALESCE(b.is_favorite, 0) = 1 LIMIT 1'
        )
        if cursor.fetchone() is None:
            return

        # A failed INSERT may move AUTO_INCREMENT even after rollback. Save
        # proof of the initial state before the first statement that consumes it.
        cursor.execute('INSERT INTO app_migrations (name) VALUES (%s)', (_PENDING,))
        cursor.execute('DELETE FROM app_migrations WHERE name = %s', (_COMPLETE,))
        conn.commit()

        # The commit releases the claim. A favorite writer or another migration
        # can finish first. A locking read checks actual rows in the new transaction.
        if not _claim_backfill(cursor):
            return
        if not _empty_list(cursor):
            _clear_pending(cursor)
            return

    # An actual insertion failure must abort the claim and the copy, while the
    # pending proof remains for the next attempt.
    cursor.execute("""
        INSERT INTO user_favorites (user_id, book_id, created_at)
        SELECT u.id, b.id, CURRENT_TIMESTAMP
        FROM users u
        JOIN books b ON COALESCE(b.is_favorite, 0) = 1
    """)
    _clear_pending(cursor)
