"""Native PostgreSQL handlers for the existing browser reading-position URLs."""

from datetime import datetime
from urllib.parse import urlsplit

from flask import jsonify, request

from api.auth import login_required
from api.reader_requests import ReaderInput, integer, progress_values, unavailable, web_reader
from repositories.catalog.browsing_repository import BrowsingRepository
from repositories.catalog.reading_progress_repository import BookPosition, ReadingProgressRepository
from repositories.progress_write_order import ProgressBookGone


_MAX_PAGE = 2**31 - 1
_MAX_POINTER_LENGTH = 4096


def _check_write_origin():
    # The legacy client supports both JSON fetch and sendBeacon. Reject browser
    # cross-origin requests before writing an authenticated position.
    if request.headers.get("Sec-Fetch-Site") in ("same-site", "cross-site"):
        raise ReaderInput("api.err_edition_context", 403)
    origin = request.headers.get("Origin")
    if origin:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            raise ReaderInput("api.err_edition_context", 403) from None
        if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != request.host.lower():
            raise ReaderInput("api.err_edition_context", 403)


def _visible_book(kind, user_id, data):
    book_id = integer(data.get("book_id"))
    book = BrowsingRepository.get_local_book_file(user_id, kind, book_id)
    if book is None:
        raise ReaderInput("api.err_book_not_found", 404)
    return book_id, book


def _postgresql_state(user_id, book_id):
    state = ReadingProgressRepository.get_state(user_id, book_id)
    if state is None:
        raise ReaderInput("api.err_book_not_found", 404)
    return state


def _pointer_text(session_data, field):
    value = session_data.get(field)
    if value is not None and (len(value) > _MAX_POINTER_LENGTH or "\x00" in value):
        raise ReaderInput("api.err_book_id_page_idx_required")
    return value


def _book_position(book, page, total, session_data, now):
    if total > _MAX_PAGE or page >= _MAX_PAGE:
        raise ReaderInput("api.err_book_id_page_idx_required")
    file_format = book["file_format"].lower()
    is_epub = file_format == "epub"
    # Preserve the TXT flow anchor. The browser uses the existing epub_session
    # envelope for both TXT and EPUB and expects the original stored location.
    session_data = (session_data or {}) if file_format in {"epub", "txt"} else {}
    index = session_data.get("index")
    if index is not None:
        index = integer(index, minimum=0, key="api.err_book_id_page_idx_required")
        if index > _MAX_PAGE:
            raise ReaderInput("api.err_book_id_page_idx_required")

    if file_format not in {"epub", "txt"} and book.get("total_pages"):
        total = book["total_pages"]
    pages_read = min(total, page + 1)
    percent = (pages_read / total) * 100
    epub_percent = None
    if is_epub:
        value = session_data.get("percent")
        epub_percent = min(100, max(0, round(float(value) if value is not None else percent)))
        pages_read = percent = epub_percent

    cfi = _pointer_text(session_data, "cfi")
    href = _pointer_text(session_data, "href")
    fingerprint = _pointer_text(session_data, "fingerprint")
    has_pointer = any(value is not None for value in (cfi, href, fingerprint, index, epub_percent))
    return BookPosition(
        pages_read=pages_read, is_completed=percent >= 95, last_activity_at=now,
        progress_percent=percent, epub_cfi=cfi, epub_href=href, epub_spine_index=index,
        epub_percent=epub_percent, epub_fingerprint=fingerprint,
        epub_updated_at=now if has_pointer else None,
    )


def _serialized_time(value):
    return value.isoformat() if value is not None else None


@login_required
@web_reader(beacon=True)
def save_viewer_progress(kind, user_id, data):
    return save_reader_position(kind, user_id, data)


def save_reader_position(kind, user_id, data):
    _check_write_origin()
    book_id, book = _visible_book(kind, user_id, data)
    page, total, pointer, _ = progress_values(data)
    now = datetime.now().astimezone()
    position = _book_position(book, page, total, pointer, now)
    state = _postgresql_state(user_id, book_id)
    try:
        saved = ReadingProgressRepository.save_direct(
            user_id, book_id, position, activity_date=now.date(), expected_epoch=state["epoch"],
        )
    except ProgressBookGone as error:
        raise ReaderInput("api.err_book_not_found", 404) from error
    if not saved:
        return unavailable(RuntimeError("Reading position changed during save"))
    return jsonify(success=True)


@login_required
@web_reader()
def get_viewer_progress_state(kind, user_id, data):
    return reader_progress_state(kind, user_id, data)


def reader_progress_state(kind, user_id, data):
    book_id, _ = _visible_book(kind, user_id, data)
    position = _postgresql_state(user_id, book_id)
    total = 100 if position["file_format"].lower() == "epub" else (position["total_pages"] or 0)
    return jsonify(success=True, state={
        "total_pages": total,
        "pages_read": position["pages_read"] or 0,
        "last_read_at": _serialized_time(position["last_activity_at"]),
        "reset_to_start": not position["has_position"] and position["epoch"] > 0,
        "epub_session": {
            "cfi": position["epub_cfi"],
            "href": position["epub_href"],
            "index": position["epub_spine_index"],
            "percent": position["epub_percent"] or 0,
            "fingerprint": position["epub_fingerprint"],
            "updatedAt": _serialized_time(position["epub_updated_at"]),
        },
    })


def _reader_book_action(kind, user_id, data, *, complete):
    _check_write_origin()
    if data.get("scope", "book") != "book":
        raise ReaderInput("api.err_edition_context")
    book_id, _ = _visible_book(kind, user_id, data)
    try:
        if complete:
            ReadingProgressRepository.mark_read(user_id, book_id, when=datetime.now().astimezone())
            return jsonify(success=True, affected_count=1, scope="book")
        ReadingProgressRepository.mark_unread(user_id, book_id)
    except ProgressBookGone as error:
        raise ReaderInput("api.err_book_not_found", 404) from error
    return jsonify(success=True, affected_count=1, affected_book_ids=[book_id], scope="book")


@login_required
@web_reader()
def mark_book_as_read(kind, user_id, data):
    return _reader_book_action(kind, user_id, data, complete=True)


@login_required
@web_reader()
def mark_book_as_unread(kind, user_id, data):
    return reset_reader_position(kind, user_id, data)


def reset_reader_position(kind, user_id, data):
    return _reader_book_action(kind, user_id, data, complete=False)


def record_delivered_page(user_id, book, page):
    total = book["total_pages"]
    if not total:
        return
    state = _postgresql_state(user_id, book["id"])
    now = datetime.now().astimezone()
    position = _book_position(book, page, total, None, now)
    ReadingProgressRepository.save_direct(
        user_id, book["id"], position, activity_date=now.date(), expected_epoch=state["epoch"],
    )
