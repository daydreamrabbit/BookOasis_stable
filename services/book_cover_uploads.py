"""Persist manual book covers and identify their owning series on both database engines."""
from contextlib import contextmanager, nullcontext
import hashlib
import os
import re
import time
import uuid
from pathlib import Path

from PIL import Image, UnidentifiedImageError
import database
from utils import file_lock
from utils.i18n import _t
from repositories.rated_series_page import _directory_expression
from services.cover_storage_service import get_covers_dir

KINDS = ('general', 'adult')
HIDDEN_DIR = '.bookoasis-series-uploads'
NEW_REF = re.compile(r'book-uploads/(general|adult)/([1-9][0-9]*)/([1-9][0-9]*)-((?:[0-9a-f]{32}|[0-9a-f]{64})\.(?:jpg|png|webp|gif))')
OLD_REF = re.compile(r'([1-9][0-9]*)/(series_[0-9a-f]{32}\.jpg)')
FORMATS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif'}


class MetadataValidationError(ValueError):
    """A form validation error that can be returned to the reader."""


def upload_generation():
    root = Path(get_covers_dir()) / HIDDEN_DIR
    if root.is_symlink():
        return None
    try:
        token = (root / '.generation').read_text('ascii')
    except FileNotFoundError:
        # UUID-based releases may already have a store but no generation marker.
        return 'pre-generation' if root.is_dir() else None
    except (OSError, UnicodeError):
        return None
    return token if re.fullmatch(r'[a-f0-9]{32}', token) else None


@contextmanager
def _upload_lock(root):
    if root.is_symlink():
        raise OSError('Invalid upload directory')
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a+b') as lock:
        file_lock.flock(lock, file_lock.LOCK_EX)
        yield


def cleanup_replaced_uploads(references, generation, min_age=86400):
    """Only retire aged, unreferenced objects in the private manual-upload store."""
    if not generation:
        return []
    root = Path(get_covers_dir()) / HIDDEN_DIR
    cutoff = time.time() - min_age
    retired = []
    with _upload_lock(root):
        # The reference snapshot was read across four databases. A publication
        # that overlapped it makes it unsuitable for deletion until another pass.
        if upload_generation() != generation:
            return []
        for kind in KINDS:
            tree = root / kind
            if tree.is_symlink() or not tree.is_dir():
                continue
            for shelf in tree.iterdir():
                if not shelf.name.isascii() or not shelf.name.isdecimal() or shelf.is_symlink() or not shelf.is_dir():
                    continue
                for item in shelf.iterdir():
                    ref = f'book-uploads/{kind}/{shelf.name}/{item.name}'
                    pending = re.fullmatch(r'[a-f0-9]{32}\.pending', item.name)
                    if (not pending and not NEW_REF.fullmatch(ref)) or ref in references or item.is_symlink():
                        continue
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        try:
                            item.unlink()
                        except FileNotFoundError:
                            continue
                        retired.append(ref)
    return retired


def _series_target(conn, series, library_id, anchor):
    directory = _directory_expression(conn)
    where = ['b.series_name=?', 'COALESCE(b.is_deleted,0)=0']
    params = [series]
    if library_id is not None:
        where.append('b.library_id=?')
        params.append(library_id)
    if anchor is not None:
        where.append('b.id=?')
        params.append(anchor)
    cur = conn.cursor()
    cur.execute(f"SELECT MIN(b.id) AS anchor,b.library_id,{directory} AS folder FROM books b "
                f"WHERE {' AND '.join(where)} GROUP BY b.library_id,{directory} LIMIT 2", params)
    rows = cur.fetchall()
    if not rows:
        raise MetadataValidationError(_t('api.err_edit_work_missing'))
    if len(rows) != 1:
        raise MetadataValidationError(_t('api.err_edit_work_ambiguous'))
    target = dict(rows[0])
    if anchor is not None:
        # Different volumes of the same card should deduplicate the same upload.
        cur.execute(f'SELECT MIN(b.id) AS anchor FROM books b WHERE b.library_id=? AND b.series_name=? '
                    f'AND COALESCE(b.is_deleted,0)=0 AND {directory}=?',
                    (target['library_id'], series, target['folder']))
        target['anchor'] = cur.fetchone()['anchor']
    return target


def resolve_book_metadata_anchor(kind, series, library_id):
    with database.connection(kind) as conn:
        return _series_target(conn, series, library_id, None)['anchor']


def write_book_metadata(kind, series, fields, *, cover, library_id, anchor):
    """Use the same library, series and directory boundary as the displayed card."""
    if kind not in KINDS:
        raise MetadataValidationError(_t('api.err_edit_kind'))
    root = Path(get_covers_dir()) / HIDDEN_DIR if cover else None
    guard = _upload_lock(root) if cover else nullcontext()
    with guard, database.connection(kind) as conn:
        owner = _series_target(conn, series, library_id, anchor)
        editable = ('author', 'isbn', 'publisher', 'summary', 'link', 'genre', 'tags', 'books_lv', 'series_alias')
        columns = [column for column in editable if column in fields]
        assignments = [f'{column}=?' for column in columns]
        params = [fields[column] for column in columns]
        if 'publication_status' in fields:
            assignments.append('publication_status=COALESCE(?,publication_status)')
            params.append(fields['publication_status'])
        if cover:
            try:
                with Image.open(cover.stream) as image:
                    extension = FORMATS.get(image.format)
                    image.verify()
            except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                raise MetadataValidationError(_t('api.err_cover_image')) from None
            if not extension:
                raise MetadataValidationError(_t('api.err_cover_image_format'))
            cover.stream.seek(0)
            digest = hashlib.sha256()
            for chunk in iter(lambda: cover.stream.read(1024 * 1024), b''):
                digest.update(chunk)
            filename = f"{owner['anchor']}-{digest.hexdigest()}.{extension}"
            dirname = root / kind / str(owner['library_id'])
            if dirname.parent.is_symlink() or dirname.is_symlink():
                raise OSError('Invalid upload directory')
            dirname.mkdir(parents=True, exist_ok=True)
            destination = dirname / filename
            # Mark the write before publishing bytes or committing a reference.
            (root / '.generation').write_text(uuid.uuid4().hex, 'ascii')
            if destination.exists():
                if destination.is_symlink() or not destination.is_file():
                    raise OSError('Invalid stored cover')
                destination.touch()
            else:
                temporary = dirname / (uuid.uuid4().hex + '.pending')
                try:
                    cover.stream.seek(0)
                    with temporary.open('xb') as output:
                        cover.save(output)
                    os.replace(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
            assignments.append('cover_image=?')
            params.append(f"book-uploads/{kind}/{owner['library_id']}/{filename}")
        assignments.extend(('metadata_locked=1', 'cover_updated_at=CURRENT_TIMESTAMP'))
        cur = conn.cursor()
        cur.execute(f"UPDATE books AS b SET {', '.join(assignments)} WHERE b.library_id=? "
                    f"AND b.series_name=? AND COALESCE(b.is_deleted,0)=0 AND {_directory_expression(conn)}=?",
                    (*params, owner['library_id'], series, owner['folder']))
        conn.commit()
        return owner['library_id']


def new_cover_owner(ref):
    match = NEW_REF.fullmatch(ref)
    if not match:
        return None
    kind, library, anchor, suffix = match.groups()
    with database.connection(kind) as conn:
        cur = conn.cursor()
        cur.execute('SELECT id FROM books WHERE id=? AND library_id=? AND cover_image=? '
                    'AND COALESCE(is_deleted,0)=0', (int(anchor), int(library), ref))
        row = cur.fetchone()
        if not row:
            # A series can outlive the volume that was selected during upload.
            cur.execute('SELECT id FROM books WHERE library_id=? AND cover_image=? '
                        'AND COALESCE(is_deleted,0)=0 ORDER BY id LIMIT 1', (int(library), ref))
            row = cur.fetchone()
    if not row:
        return None
    relative_file = Path(HIDDEN_DIR, kind, library, f'{anchor}-{suffix}')
    return kind, row['id'], relative_file


def old_cover_owner(ref):
    match = OLD_REF.fullmatch(ref)
    if not match:
        return None
    library, _ = match.groups()
    found = []
    for kind in KINDS:
        with database.connection(kind) as conn:
            directory = _directory_expression(conn)
            cur = conn.cursor()
            cur.execute(f"SELECT MIN(b.id) AS id,b.series_name FROM books b WHERE b.library_id=? AND b.cover_image "
                        f"IN (?,?,?) AND COALESCE(b.is_deleted,0)=0 GROUP BY b.series_name,{directory} LIMIT 2",
                        (int(library), ref, '/covers/'+ref, '/api/media/covers/'+ref))
            rows = cur.fetchall()
            for row in rows:
                # Historical edits assigned the same reference to every matching
                # title in the database. Look up those titles via the series index.
                cur.execute('SELECT id FROM books WHERE series_name=? AND library_id<>? '
                            'AND cover_image IN (?,?,?) AND COALESCE(is_deleted,0)=0 LIMIT 1',
                            (row['series_name'], int(library), ref, '/covers/'+ref, '/api/media/covers/'+ref))
                if cur.fetchone():
                    return None
                found.append((kind, row['id'], Path(ref)))
        if len(found) > 1:
            # The same physical file once served distinct series. Its original
            # owner cannot be inferred, and the operator may still recover it.
            return None
    return found[0] if found else None
