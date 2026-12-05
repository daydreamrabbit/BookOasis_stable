"""Order background progress and explicit reader actions in the same DB transaction."""
import hashlib
import database


BARRIER = 'bookoasis-barrier:'
ACTIVITY = 'bookoasis-pages:'


def history_revision(kind, user):
    with database.connection(kind) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) AS entries,COALESCE(SUM(issued_version+applied_version),0) AS revision '
                       'FROM reading_progress_sync_state WHERE user_id=?', (user,))
        row = cursor.fetchone()
        return f"{row['entries']}-{row['revision']}"


def number(token, prefix):
    if isinstance(token, str) and token.startswith(prefix):
        try:
            return int(token[len(prefix):])
        except ValueError:
            pass
    return 0


def newer(data, row):
    if 'queue_sequence' in data:
        return (data['queue_epoch'] == number(row.get('reserved_token'), BARRIER)
                and data['queue_sequence'] > (row.get('applied_version') or 0))
    # Old releases stored the full JSON in Redis, including after a successful flush.
    return not row.get('applied_token') and not row.get('applied_version')


def _locked(cursor, user, book, maria):
    if maria:
        cursor.execute('INSERT INTO reading_progress_sync_state (user_id,book_id) VALUES (?,?) '
                       'ON DUPLICATE KEY UPDATE book_id=VALUES(book_id)', (user, book))
    else:
        cursor.execute('INSERT OR IGNORE INTO reading_progress_sync_state (user_id,book_id) VALUES (?,?)',
                       (user, book))
    cursor.execute('SELECT issued_version,reserved_token,applied_version,applied_token,payload_hash '
                   'FROM reading_progress_sync_state WHERE user_id=? AND book_id=?'
                   + (' FOR UPDATE' if maria else ''), (user, book))
    return dict(cursor.fetchone())


def _barrier(cursor, user, book, row):
    version = max(row['issued_version'], row['applied_version']) + 1
    cursor.execute('UPDATE reading_progress_sync_state SET issued_version=?,reserved_token=?,'
                   'applied_version=?,applied_token=?,payload_hash=NULL WHERE user_id=? AND book_id=?',
                   (version, BARRIER + str(version), version, ACTIVITY + '0', user, book))


def reserve(kind, user, book, epoch):
    """Allocate a disjoint block on a cache miss, expiry, restart or exhausted block."""
    with database.connection(kind) as conn:
        try:
            cursor = conn.cursor()
            row = _locked(cursor, user, book, database.is_mariadb_mode())
            if number(row['reserved_token'], BARRIER) != epoch:
                conn.rollback()
                return None
            first = max(row['issued_version'], row['applied_version']) + 1
            last = first + 255
            cursor.execute('UPDATE reading_progress_sync_state SET issued_version=? WHERE user_id=? AND book_id=?',
                           (last, user, book))
            cursor.execute('SELECT pages_read,is_completed FROM user_progress WHERE user_id=? AND book_id=?'
                           + (' FOR UPDATE' if database.is_mariadb_mode() else ''), (user, book))
            progress = cursor.fetchone()
            if progress:
                row.update(dict(progress))
            conn.commit()
            return (first, last), row
        except Exception:
            conn.rollback()
            raise


def mark_unread(cursor, user, book_ids, maria):
    for book in sorted(set(book_ids)):
        _barrier(cursor, user, book, _locked(cursor, user, book, maria))


def prepare(cursor, data, maria):
    """Return the changes to write, or None if this exact change is already obsolete."""
    user, book = data['user_id'], data['book_id']
    row = _locked(cursor, user, book, maria)
    if '_publish_epoch' in data and data['_publish_epoch'] != number(row['reserved_token'], BARRIER):
        # The Redis reply was lost while an explicit action already committed.
        # Its successful DB transaction takes precedence over this stale retry.
        return None
    if 'queue_sequence' in data:
        if not newer(data, row):
            return None
        seq = data['queue_sequence']
        total = data['queue_activity']
        delta = max(0, total - number(row['applied_token'], ACTIVITY))
        cursor.execute('UPDATE reading_progress_sync_state SET issued_version=?,applied_version=?,'
                       'applied_token=?,payload_hash=NULL WHERE user_id=? AND book_id=?',
                       (max(seq, row['issued_version']), seq, ACTIVITY + str(total), user, book))
        return {**data, 'delta': delta}
    if '_legacy_raw' in data:
        signature = hashlib.sha256(data['_legacy_raw'].encode()).hexdigest()
        if (row['applied_version'] or row['applied_token'] not in (None, 'bookoasis-legacy')
                or row['payload_hash'] == signature):
            return None
        if not data['_legacy_current']():
            return None
        cursor.execute("UPDATE reading_progress_sync_state SET issued_version=issued_version+1,applied_token='bookoasis-legacy',"
                       "payload_hash=? WHERE user_id=? AND book_id=?", (signature, user, book))
        return data

    # An explicit save may replace a not-yet-flushed Redis position.
    pending = data.get('_previous_pending') or {}
    if data.get('_reader_direct') and 'queue_sequence' in pending and newer(pending, row):
        data = {**data,
                '_carry_activity': max(0, pending['queue_activity'] - number(row['applied_token'], ACTIVITY)),
                '_previous_page': pending['pages_read']}
    _barrier(cursor, user, book, row)
    return data
