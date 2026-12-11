"""App OPDS JSON views backed by the native PostgreSQL catalog and reader."""

from functools import wraps

from flask import current_app, jsonify, make_response, request

from api.opds_common.auth import current_opds_account, unauthorized_response
from api.opds_common.download import reader_bytes, reader_jpeg_page, send_acquisition
from api.catalog.reader_progress import (
    reader_progress_state, record_delivered_page, reset_reader_position, save_reader_position,
)
from api.reader_requests import ReaderInput, integer, json_object
from repositories.catalog.browsing_repository import BrowsingRepository
from repositories.catalog.catalog_repository import CatalogRepository
from repositories.catalog.library_overview import library_counts
from services.opds_compat_service import (
    APP_OPDS_SUPPORTED_FORMATS, enrich_books_for_app_opds, filter_supported_books_for_app_opds,
)
from services.catalog.book_files import resolve_local_book_path
from services.stream_service import StreamService


def _unauthorized():
    return unauthorized_response("Kiwiki App OPDS")


def _account(data, type_field="type"):
    adult_path = request.path.startswith("/app-opds-adult/")
    kind = data.get(type_field, "adult" if adult_path else "general")
    if kind not in ("general", "adult"):
        raise ReaderInput("api.err_book_not_found")
    return kind, current_opds_account(adult_path or kind == "adult")


def _login():
    _, account = _account({})
    return jsonify(success=True) if account else _unauthorized()


def _libraries():
    kind, account = _account(request.args)
    if not account:
        return _unauthorized()
    user_id = account["id"]
    counts = library_counts(user_id, kind)
    libraries = CatalogRepository.list_libraries(user_id, db_type=kind)
    return jsonify(success=True, libraries=[
        {**library, **counts.get(library["id"], {"book_count": 0, "series_count": 0})}
        for library in libraries
    ])


def _library_id():
    value = request.args.get("library_id", "all")
    return None if value == "all" else integer(value)


def _list():
    kind, account = _account(request.args)
    if not account:
        return _unauthorized()
    library_id = _library_id()
    if request.path.endswith("/all-list"):
        cards, _ = BrowsingRepository.list_series(account["id"], kind, library_id, limit=None, comic_only=True)
        return jsonify(success=True, series=cards)
    from api.app_opds import _parse_paging_args

    page, limit = _parse_paging_args()
    cards, more = BrowsingRepository.list_series(
        account["id"], kind, library_id, page=page, limit=min(120, limit),
        search=request.args.get("search", "").strip(),
        sort=request.args.get("sort", "asc").strip().lower(), comic_only=True,
    )
    return jsonify(success=True, series=cards, has_more=more)


def _detail():
    kind, account = _account(request.args)
    if not account:
        return _unauthorized()
    detail = BrowsingRepository.get_series_detail(
        account["id"], kind, series_name=request.args.get("series", ""), library_id=_library_id(),
    )
    if detail is None:
        raise ReaderInput("api.err_book_not_found", 404)
    books = filter_supported_books_for_app_opds(detail["books"])
    books = enrich_books_for_app_opds(books, kind, request.path.startswith("/app-opds-adult/"))
    return jsonify(success=True, meta=detail["meta"], books=books)


def _reader(view, *, beacon=False):
    @wraps(view)
    def handle(book_id=None):
        data = json_object(beacon=beacon) if request.method == "POST" else request.args
        kind, account = _account(data, "type" if book_id is not None else "db_type")
        if not account:
            return _unauthorized()
        if book_id is None:
            book_id = integer(data.get("book_id"))
        return view(kind, account["id"], book_id, data)

    return handle


def _info(kind, user_id, book_id, _data):
    book = BrowsingRepository.get_book(user_id, kind, book_id)
    if book is None:
        raise ReaderInput("api.err_book_not_found", 404)
    return jsonify(success=True, total_pages=book["total_pages"], cover_image=book.get("cover_image"))


def _resolve_file(kind, user_id, book_id, formats):
    book = BrowsingRepository.get_local_book_file(user_id, kind, book_id)
    path = resolve_local_book_path(book) if book and book["file_format"] in formats else None
    if not path:
        raise ReaderInput("api.err_book_not_found", 404)
    return book, path


def send_native_comic_page(kind, user_id, book_id, page, *, jpeg):
    book, path = _resolve_file(kind, user_id, book_id, APP_OPDS_SUPPORTED_FORMATS)
    extracted = StreamService.extract_page(path, page, is_prefetch=True)
    if extracted is None:
        raise ReaderInput("api.err_extract_page")
    image, mime = extracted
    response = make_response(reader_jpeg_page(image)) if jpeg else reader_bytes(image, mime)
    if request.method == "GET" and response.status_code in (200, 206):
        try:
            record_delivered_page(user_id, book, page)
        except Exception as error:
            current_app.logger.warning("PostgreSQL OPDS reading position unavailable (%s)", type(error).__name__)
    return response


def _comic(kind, user_id, book_id, data):
    page = integer(data.get("page_idx", 0), minimum=0, key="api.err_book_id_page_idx_required")
    return send_native_comic_page(kind, user_id, book_id, page, jpeg=data.get("format") == "jpeg")


def _txt(kind, user_id, book_id, _data):
    _, path = _resolve_file(kind, user_id, book_id, ("txt",))
    content, error = StreamService.get_txt_content(path)
    if error == "File not found":
        raise ReaderInput("api.err_file_not_found", 404)
    if error:
        return jsonify(success=False, error="Text unavailable"), 503
    return reader_bytes(content.encode("utf-8"), "text/plain")


def _document(kind, user_id, book_id, _data):
    book, path = _resolve_file(kind, user_id, book_id, ("epub", "pdf"))
    response = make_response(send_acquisition(
        kind, book_id, {"file_path": path, "library_id": book["library_id"]}, record_document=False,
    ))
    if book["hide_title"] and "Content-Disposition" in response.headers:
        response.headers["Content-Disposition"] = f'inline; filename="book_{book_id}.{book["file_format"]}"'
    return response


def _progress(kind, user_id, _book_id, data):
    return save_reader_position(kind, user_id, data)


def _progress_state(kind, user_id, _book_id, data):
    return reader_progress_state(kind, user_id, data)


def _unread(kind, user_id, _book_id, data):
    reset_reader_position(kind, user_id, data)
    return jsonify(success=True)


APP_OPDS_JSON = {
    "app_opds_login_compat": _login,
    "app_opds_adult_login_compat": _login,
    "app_opds_media_libraries_compat": _libraries,
    "app_opds_adult_media_libraries_compat": _libraries,
    "app_opds_media_api_compat": _list,
    "app_opds_adult_media_api_compat": _list,
    "app_opds_media_detail_compat": _detail,
    "app_opds_adult_media_detail_compat": _detail,
    "app_opds_book_info_compat": _reader(_info),
    "app_opds_stream_compat": _reader(_comic),
    "app_opds_txt_compat": _reader(_txt),
    "app_opds_pdf_compat": _reader(_document),
    "app_opds_progress_state_compat": _reader(_progress_state),
    "app_opds_progress_compat": _reader(_progress, beacon=True),
    "app_opds_unread_compat": _reader(_unread),
}
