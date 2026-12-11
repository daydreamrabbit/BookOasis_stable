"""Resolve a permitted catalog file under the mounted book roots."""

import os
from pathlib import Path, PurePosixPath
import stat

from repositories.catalog.browsing_repository import BrowsingRepository


def local_book_path(user_id, db_type, book_id, *, file_format):
    book = BrowsingRepository.get_local_book_file(user_id, db_type, book_id)
    formats = (file_format,) if isinstance(file_format, str) else file_format
    if not book or book["file_format"] not in formats:
        return None
    return resolve_local_book_path(book)


def resolve_local_book_path(book, *, directory=False):
    """Resolve filesystem coordinates from an already authorized catalog row."""
    configured_roots = os.environ.get("KIWIKI_BOOK_MOUNTS")
    mounts = configured_roots.split(os.pathsep) if configured_roots is not None else ("/book", "/data/comics")
    source_path = Path(book["source_root"])
    relative = PurePosixPath(book["relative_path"])
    if not source_path.is_absolute() or relative.is_absolute() or ".." in relative.parts:
        return None
    try:
        source = source_path.resolve(strict=True)
        allowed = (Path(root).resolve() for root in mounts if root and Path(root).is_absolute())
        if not any(source.is_relative_to(root) for root in allowed):
            return None
        candidate = source.joinpath(*relative.parts).resolve(strict=True)
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if candidate.is_relative_to(source) and expected_type(candidate.stat().st_mode):
            return str(candidate)
    except OSError:
        return None
    return None
