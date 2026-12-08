"""Where a book went when its library moved to the other media database.

A category move copies each book to the receiving library and then removes it from
the source. In the source transaction that removes it, the move also writes one
book_transfer_map row: old book id -> (target database, new book id). Book ids are
never reused (AUTOINCREMENT), so a row stays true for as long as it exists.

Reader saves use this in two places. The request follows the map before it checks
the reader's access (repositories/opds_visibility.progress_target). The write holds
its books first (hold_books) and sends a save whose book has just moved to the new
row, so a save that raced a move is neither lost nor written to a removed book.

Other personal writes (favorites, notes, bookmarks, drawings, read marks, TTS positions)
go through write_books and write_book: they follow a moved book the same way, and a book
that a category delete removed, or is removing, takes no write (BookGone).
"""
import logging

_log = logging.getLogger('kiwiki')
MAX_HOPS = 4
MOVABLE_KINDS = ('general', 'adult')
_ID_CHUNK = 500


def record_moves(cursor, mapping, target_kind):
    """Remember {old book id: new book id} for books that leave this database."""
    rows = [(int(old_id), target_kind, int(new_id)) for old_id, new_id in mapping.items()]
    if rows:
        cursor.executemany(
            'INSERT OR REPLACE INTO book_transfer_map (book_id, target_db_type, target_book_id) VALUES (?, ?, ?)',
            rows,
        )


def _chunks(book_ids):
    ids = sorted({int(book_id) for book_id in book_ids})
    for start in range(0, len(ids), _ID_CHUNK):
        yield ids[start:start + _ID_CHUNK]


def _missing_table(error):
    return 'no such table' in str(error).lower() or bool(error.args and error.args[0] == 1146)


def _missing_schema(error):
    return _missing_table(error) or 'no such column' in str(error).lower() or bool(error.args and error.args[0] == 1054)


class BookGone(LookupError):
    """A write found its book, audiobook or video gone: a category delete removed it or is
    removing it, and no category move took it to the other database."""


def hold_books(cursor, book_ids, *, maria=False, exclusive=False, table='books'):
    """Open the write transaction holding these books; return the ids still in this database.

    SQLite takes the write lock first (BEGIN IMMEDIATE), so no category step can remove a
    book between this check and the write. MariaDB locks the book rows in share mode in id
    order; a chunk locks its books FOR UPDATE and waits for this transaction to end.
    exclusive locks them FOR UPDATE instead, for writes that must also wait for each other."""
    if not maria:
        cursor.execute('BEGIN IMMEDIATE')
    lock = (' FOR UPDATE' if exclusive else ' LOCK IN SHARE MODE') if maria else ''
    present = set()
    for chunk in _chunks(book_ids):
        cursor.execute(f"SELECT id FROM {table} WHERE id IN ({','.join('?' * len(chunk))}) ORDER BY id" + lock, chunk)
        present.update(int(row['id']) for row in cursor.fetchall())
    return present


def being_deleted(cursor, ids, table='books'):
    """Ids among these rows whose library a category delete is emptying (pending_delete 1)."""
    found = set()
    for chunk in _chunks(ids):
        try:
            cursor.execute(f"SELECT t.id FROM {table} t JOIN libraries l ON l.id=t.library_id "
                           f"WHERE t.id IN ({','.join('?' * len(chunk))}) AND l.pending_delete=1", chunk)
        except Exception as error:
            if _missing_schema(error):
                return set()
            raise
        found.update(int(row['id']) for row in cursor.fetchall())
    return found


def hold_playback_item(cursor, table, media_id, *, maria=False, exclusive=False):
    """Hold the title until its progress commits and refuse titles in a deleting library."""
    present = hold_books(cursor, (media_id,), maria=maria, exclusive=exclusive, table=table)
    if not present or being_deleted(cursor, present, table=table):
        raise BookGone(media_id)


def moved_to(cursor, book_ids, *, maria=False):
    """{old id: (database, new id)} for books that left this database in a category move."""
    lock = ' LOCK IN SHARE MODE' if maria else ''
    found = {}
    for chunk in _chunks(book_ids):
        try:
            cursor.execute('SELECT book_id, target_db_type, target_book_id FROM book_transfer_map '
                           f"WHERE book_id IN ({','.join('?' * len(chunk))})" + lock, chunk)
        except Exception as error:
            if _missing_table(error):
                return {}
            raise
        for row in cursor.fetchall():
            if row['target_db_type'] in MOVABLE_KINDS:
                found[int(row['book_id'])] = (row['target_db_type'], int(row['target_book_id']))
    return found


def hold_items(cursor, items, *, maria=False):
    """Hold the books these progress items write to, in the write transaction.

    Returns the items whose book is still here and {database: items rewritten to the row
    their book moved to}. Items whose book a category delete removed are dropped."""
    ids = {int(item['book_id']) for item in items}
    present = hold_books(cursor, ids, maria=maria)
    moved = moved_to(cursor, ids - present, maria=maria) if len(present) < len(ids) else {}
    kept, redirected, dropped = [], {}, 0
    for item in items:
        book = int(item['book_id'])
        if book in present:
            kept.append(item)
        elif book in moved:
            kind, new_id = moved[book]
            redirected.setdefault(kind, []).append({**item, 'book_id': new_id})
        else:
            dropped += 1
    if dropped:
        _log.info('Dropped %s reader progress saves for removed books', dropped)
    return kept, redirected


def write_books(kind, book_ids, write, *, exclusive=False, maria=None):
    """Run write(cursor, database, ids) for these books in the database each lives in now.

    Each database gets one transaction that holds its books (hold_books) while write runs
    and commits before the books that moved are written in theirs. A book whose library is
    being deleted is skipped like a removed one: the delete step would remove the row.
    maria is the caller's engine; without it the configured engine decides.
    Returns {asked id: (database, id written)}; the books missing from it are gone."""
    import database

    if maria is None:
        maria = database.is_mariadb_mode()
    written = {}
    pending = {kind: {int(book_id): int(book_id) for book_id in book_ids}}
    for _ in range(MAX_HOPS + 1):
        following = {}
        for db, asked in pending.items():
            conn = database.get_connection(db)
            try:
                cursor = conn.cursor()
                present = hold_books(cursor, asked, maria=maria, exclusive=exclusive)
                moved = moved_to(cursor, set(asked) - present, maria=maria) if len(present) < len(asked) else {}
                here = sorted(present - being_deleted(cursor, present))
                if here:
                    write(cursor, db, here)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
            written.update((asked[book], (db, book)) for book in here)
            for book, (target, new_id) in moved.items():
                following.setdefault(target, {})[new_id] = asked[book]
        if not following:
            break
        pending = following
    return written


def write_book(kind, book_id, write, *, exclusive=False, maria=None):
    """write(cursor, database, id) for one book where it lives now; returns its result.

    Raises BookGone when a category delete removed the book or is removing it."""
    result = []
    if not write_books(kind, [book_id], lambda cursor, db, ids: result.append(write(cursor, db, ids[0])),
                       exclusive=exclusive, maria=maria):
        raise BookGone(book_id)
    return result[0]


def locate(kind, book_id):
    """(database, book id) of the row this book lives in now, or None when it is gone."""
    import database

    for _ in range(MAX_HOPS + 1):
        with database.connection(kind) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT id FROM books WHERE id=?', (book_id,))
            if cursor.fetchone():
                return kind, int(book_id)
            moved = moved_to(cursor, [book_id]).get(int(book_id))
        if moved is None:
            return None
        kind, book_id = moved
    return None
