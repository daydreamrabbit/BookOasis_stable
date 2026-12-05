"""Bind scanner images to current book references, including pre-directory installations."""
from functools import lru_cache
import hashlib
import re

import database
from repositories.rated_series_page import _directory_expression
from services.book_cover_uploads import KINDS, OLD_REF


IMAGE = re.compile(r'[^/\\]+\.(?:jpe?g|png|webp|gif|avif|bmp)', re.IGNORECASE)
SERIES = re.compile(r'(?:([1-9][0-9]*)/)?series_([a-f0-9]{32})\.jpg')
COLUMNS = {'cover': 'cover_image', 'banner': 'banner_image'}


def reference(value):
    if not isinstance(value, str):
        return None
    value = value.removeprefix('/covers/')
    parts = value.split('/')
    if (value == 'fake_screen.png' or len(parts) > 2 or not IMAGE.fullmatch(parts[-1])
            or (len(parts) == 2 and not re.fullmatch('[1-9][0-9]*', parts[0]))):
        return None
    return value


def scoped_reference(kind, book_id, role, value):
    ref = reference(value)
    if kind in KINDS and book_id and ref and not OLD_REF.fullmatch(ref):
        return f'scanned/{kind}/{int(book_id)}/{role}/{ref}'
    return value


def _title_for_hash(digest):
    # Only a cold, old URL without a stored reference or book ID needs a
    # title-hash search. Cache the *name*, never owners or permissions.
    for kind in KINDS:
        with database.connection(kind) as conn:
            cur = conn.cursor()
            if database.is_mariadb_mode():
                expr = 'MD5(series_name)'
            else:
                conn.create_function('bo_artwork_digest', 1, lambda value: hashlib.md5(value.encode()).hexdigest())
                expr = 'bo_artwork_digest(series_name)'
            # Keep the result bounded even with a buffered MariaDB cursor.
            cur.execute(f'SELECT series_name FROM books WHERE series_name IS NOT NULL AND {expr}=? LIMIT 1',(digest,))
            row = cur.fetchone()
            if row:
                return row['series_name']
    return None


@lru_cache(maxsize=256)
def _existing_title(digest):
    title = _title_for_hash(digest)
    if title is None:
        # A future scan may create the series; negative results must not live in this cache.
        raise LookupError
    return title


def _groups(kind, ref, title=None, library=None):
    """Return one active candidate per rating group, including deleted rows as collision evidence."""
    with database.connection(kind) as conn:
        cur = conn.cursor()
        directory = _directory_expression(conn)
        mariadb = database.is_mariadb_mode()
        folder = f'BINARY ({directory})' if mariadb else directory
        series = 'BINARY b.series_name' if mariadb else 'b.series_name'
        active = 'COALESCE(b.is_deleted,0)=0'
        if title is not None:
            active += " AND COALESCE(b.cover_image,'') IN ('','NO_COVER')"
        fields = f"""SELECT b.library_id,{folder} AS folder,
                     MIN(CASE WHEN {active} THEN b.id END) AS candidate
                     FROM books b WHERE """
        group = f' GROUP BY b.library_id,{series},{folder}'
        if title is not None:
            where = 'b.series_name=?'
            params = (title,)
            if mariadb:
                where += ' AND BINARY b.series_name=?'
                params += (title,)
            if library:
                where += ' AND b.library_id=?'
                params += (library,)
            cur.execute(fields + where + group, params)
            return [dict(r) for r in cur.fetchall()]
        result = []
        values = (ref, '/covers/' + ref, '/api/media/covers/' + ref)
        for column in COLUMNS.values():
            where = f'b.{column} IN (?,?,?)'
            params = values
            if mariadb:
                # The prefix index narrows candidates; the stored filesystem
                # path must also match byte-for-byte under ordinary CI collations.
                where += f' AND BINARY b.{column} IN (?,?,?)'
                params += values
            cur.execute(fields + where + group, params)
            result.extend(dict(r) for r in cur.fetchall())
        return result


def _allowed(kind, book_id, account):
    from repositories.opds_visibility import book_file
    from services.content_rating_service import ContentRatingService, get_user_content_rating_max

    return (book_file(kind, book_id, account['id']) is not None
            and ContentRatingService.can_view_book(kind, book_id, get_user_content_rating_max(account)))


def allowed_scanned_ref(ref, account, *, kind=None, book_id=None, role=None, basic=False, unbound_only=False):
    """True permits original bytes; None permits only the neutral image for a verified typed link."""
    if reference(ref) != ref or not ref:
        return False
    match = SERIES.fullmatch(ref)
    title = None
    if kind is not None:
        if kind not in KINDS or role not in COLUMNS or not book_id:
            return False
        if kind == 'adult' and (not account['has_adult_access'] or (basic and account['role'] != 'admin')):
            return False
        if not _allowed(kind, book_id, account):
            return False
        with database.connection(kind) as conn:
            cur = conn.cursor()
            cur.execute(f'SELECT library_id,series_name,{COLUMNS[role]} AS image FROM books '
                        'WHERE id=? AND COALESCE(is_deleted,0)=0', (book_id,))
            row = cur.fetchone()
        if not row:
            return False
        if reference(row['image']) != ref:
            title = row['series_name']
            if (role != 'cover' or not match or not title or row['image'] not in (None, '', 'NO_COVER')
                    or hashlib.md5(title.encode()).hexdigest() != match[2]
                    or (match[1] and int(match[1]) != row['library_id'])):
                return False

    groups = [(db, row) for db in KINDS for row in _groups(db, ref)]
    if unbound_only and groups:
        return False
    if match and (title or not groups):
        if title is None:
            try:
                title = _existing_title(match[2])
            except LookupError:
                return False
        groups.extend((db, row) for db in KINDS for row in _groups(db, ref, title, match[1]))
    # One physical file may intentionally be shared by many volumes in the
    # same folder. Distinct shelves, databases or source folders cannot prove
    # which group produced the bytes, even when a legacy URL names one group.
    sources = {(db,row['library_id'],row['folder']) for db,row in groups}
    if len(sources) != 1:
        return None if sources and kind is not None else False
    owner, library, _ = next(iter(sources))
    numbered = ref.split('/', 1)
    if len(numbered) == 2 and int(numbered[0]) != library:
        return False
    if owner == 'adult' and (not account['has_adult_access'] or (basic and account['role'] != 'admin')):
        return False
    if kind is not None:
        return kind == owner
    return any(row['candidate'] is not None and _allowed(owner, row['candidate'], account) for _,row in groups)
