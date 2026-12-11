"""Native local-book handlers for the existing standard OPDS endpoints."""

from functools import partial, wraps

from flask import after_this_request, current_app, g, jsonify, make_response, request, session
from werkzeug.exceptions import HTTPException

from api.opds import (
    _atom_response, _get_page_params, _opds_xml, _read_epub_download, _sign_general_acquisitions,
    _unauthorized,
)
from api.opds_common.auth import current_opds_account
from api.opds_common.download import send_acquisition
from api.opds_common.xml import build_external_request_url, get_page_params, opensearch_description
from api.catalog.app_opds import APP_OPDS_JSON, send_native_comic_page
from api.reader_requests import ReaderInput
from repositories.catalog.browsing_repository import BrowsingRepository
from repositories.catalog.catalog_repository import CatalogRepository
from repositories.catalog.library_overview import recently_added
from repositories.catalog.opds_repository import ACQUISITION_FORMATS, favorite_books, search_books
from repositories.catalog.reading_history_repository import recent_history
from repositories.catalog.user_repository import UserRepository
from services.opds_service import _get_search_format_info, _guess_mime_type, _series_feed_href, resolve_series_feed
from services.catalog.book_files import resolve_local_book_path
from utils.i18n import _t


def _private(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.update(("Authorization", "Cookie"))
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _opds_view(view):
    @wraps(view)
    def handle(*args, **kwargs):
        after_this_request(_private)
        try:
            return view(*args, **kwargs)
        except ReaderInput as error:
            return error.response()
        except HTTPException:
            raise
        except ValueError:
            return jsonify(error_code="invalid_opds_request"), 400
        except Exception as error:
            current_app.logger.warning("PostgreSQL OPDS request failed (%s)", type(error).__name__)
            return jsonify(error_code="opds_unavailable"), 503

    return handle


def _prefix(db_type, app=False):
    catalog = "/app-opds" if app else "/opds"
    return f"{catalog}-adult" if db_type == "adult" else catalog


def _feed(db_type, title, entries, next_link=None, *, app=False):
    if app:
        from api.app_opds import _atom_response as app_response, _opds_xml as app_xml

        return app_response(app_xml(db_type, title, entries, db_type == "adult", next_link))
    return _atom_response(_opds_xml(db_type, title, entries, db_type == "adult", next_link))


def _page_link(page, page_size, more, **query):
    if more:
        return build_external_request_url(request, {**query, "page": page + 1, "page_size": page_size})
    return None


def _acquisitions(db_type, books, account, *, search=False, app=False):
    entries = []
    for book in books:
        fmt = book["file_format"]
        title = (
            "" if book.get("hide_title")
            else book.get("title_alias") or book.get("metadata_title") or book["title"]
        ) or "Untitled"
        label, term = _get_search_format_info("", fmt)
        summary = "" if book.get("hide_title") else book.get("description") or ""
        entry = {
            "id": f"urn:{db_type}:book:{book['id']}",
            "title": f"[{label}] {title}" if search else title,
            "type": "acquisition",
            "book_id": book["id"],
            "mime": _guess_mime_type(f"book.{fmt}"),
            "href": f"{_prefix('general', app)}/download/{db_type}/{book['id']}",
            "summary": f"형식: {label} · {summary}" if search and summary else summary,
            "author": "" if book.get("hide_title") else book.get("author"),
        }
        if fmt in ("cbz", "zip") and (pages := book.get("total_pages", 0)) > 0:
            entry.update(pse_href=f"/opds/pse/{db_type}/{book['id']}/{{pageNumber}}", pse_count=pages)
        if search:
            entry.update(format_label=label, format_term=term)
        if not book.get("hide_cover"):
            entry["cover_url"] = "/static/images/default_cover.jpg"
            entry["cover_mime"] = "image/jpeg"
        entries.append(entry)
    if db_type == "general" and not app:
        _sign_general_acquisitions(entries, account)
    return entries


def _root(db_type, *, app=False):
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    libraries = CatalogRepository.list_libraries(account["id"], db_type=db_type)
    prefix = _prefix(db_type, app)
    entries = [
        {
            "id": f"urn:{db_type}:library:{library['id']}",
            "title": library["name"],
            "type": "navigation",
            "href": f"{'/app-opds/adult' if app and db_type == 'adult' else prefix}/library/{library['id']}",
        }
        for library in libraries
    ]
    entries.extend({
        "id": f"urn:{db_type}:{path}",
        "title": label,
        "type": "navigation",
        "href": f"{prefix}/{path}",
    } for path, label in (("recently-added", "신규 추가"), ("recently-read", "최근 읽은 도서"),
                          ("favorite", "즐겨찾기")))
    title = "Kiwiki Adult OPDS Catalog" if db_type == "adult" else "Kiwiki OPDS Catalog"
    return _feed(db_type, title, entries, app=app)


def _library(db_type, lib_id, *, app=False):
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    page, page_size, _ = get_page_params(request.args, 100, 100)
    cards, more = BrowsingRepository.list_series(account["id"], db_type, lib_id, page=page, limit=page_size)
    prefix = f"{_prefix(db_type, app)}/series"
    entries = []
    for card in cards:
        title = card["series_name"]
        book_id = card["representative_book_id"]
        href = _series_feed_href(prefix, lib_id, title)
        href += ("&" if "?" in href else "?") + f"book_id={book_id}"
        entries.append({
            "id": f"urn:{db_type}:series:{lib_id}:book:{book_id}",
            "title": title or "Untitled",
            "type": "navigation",
            "href": href,
        })
    return _feed(db_type, "Library Series", entries, _page_link(page, page_size, more), app=app)


def _series(db_type, series_name, lib_id="all", *, app=False):
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    title, preserved = resolve_series_feed(series_name, request.args)
    anchor = request.args.get("book_id")
    if anchor is not None:
        anchor = int(anchor)
        preserved["book_id"] = anchor
    library_id = None if lib_id == "all" else int(lib_id)
    edition = BrowsingRepository.get_series_detail(
        account["id"], db_type, series_name=title, library_id=library_id, representative_book_id=anchor,
    )
    books = [book for book in edition["books"] if book["file_format"] in ACQUISITION_FORMATS] if edition else []
    page, page_size, offset = _get_page_params()
    if edition and edition["meta"]["hide_title"]:
        title = ""
    entries = _acquisitions(db_type, books[offset:offset + page_size], account, app=app)
    return _feed(
        db_type, f"Series: {title or 'Untitled'}", entries,
        _page_link(page, page_size, offset + page_size < len(books), **preserved), app=app,
    )


def _search(db_type, *, app=False):
    query = next((request.args[key] for key in ("q", "query", "searchTerm", "searchTerms", "keywords")
                  if request.args.get(key)), "")
    if not query.strip():
        return opensearch_description(request, "Kiwiki")
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    page, page_size, offset = _get_page_params()
    books, more = search_books(account["id"], db_type, query, limit=page_size, offset=offset)
    entries = _acquisitions(db_type, books, account, search=True, app=app)
    return _feed(db_type, f"검색 결과: {query}", entries, _page_link(page, page_size, more, q=query), app=app)


def _download(db_type, book_id, *, app=False):
    if db_type not in {"general", "adult"}:
        return jsonify(error=_t("api.err_book_not_found")), 404

    account = current_opds_account() or g.get("opds_account")
    signed = None
    if not app and account is None and request.authorization is None and not session.get("user_id"):
        signed = _read_epub_download(db_type, book_id, request.args.get("token", ""))
        if signed:
            account = UserRepository.find_by_id("general", signed.user_id)
            if account and account.get("session_version", 0) != signed.session_version:
                return _unauthorized()
    if not account:
        return _unauthorized()
    if account["is_default_password"]:
        return jsonify(error=_t("api.default_pw_change_required")), 403
    if db_type == "adult" and (account["role"] != "admin" or not account["has_adult_access"]):
        return jsonify(error=_t("api.err_no_adult_access")), 403
    if not account["has_download_access"]:
        return jsonify(error=_t("api.err_no_download_access")), 403

    book = BrowsingRepository.get_local_book_file(
        account["id"], db_type, book_id, allow_mounted_remote=True,
    )
    formats = ("epub",) if signed else ACQUISITION_FORMATS
    path = resolve_local_book_path(book) if book and book["file_format"] in formats else None
    if not path or (signed and _guess_mime_type(path) != "application/epub+zip"):
        return jsonify(error=_t("api.err_book_not_found")), 404
    response = make_response(send_acquisition(
        db_type, book_id, {"file_path": path, "library_id": book["library_id"]},
        attachment=app, record_document=book["file_format"] in {"zip", "cbz", "pdf"},
    ))
    if book["hide_title"] and "Content-Disposition" in response.headers:
        suffix = "cbz" if book["file_format"] == "zip" else book["file_format"]
        disposition = "attachment" if app else "inline"
        response.headers["Content-Disposition"] = f'{disposition}; filename="book_{book_id}.{suffix}"'
    return response


def _recent(db_type, kind, *, app=False):
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    next_link = None
    if kind == "favorite":
        title = "즐겨찾기"
        page, page_size, offset = _get_page_params()
        books, more = favorite_books(account["id"], db_type, limit=page_size, offset=offset)
        next_link = _page_link(page, page_size, more)
    elif kind == "read":
        title = "최근 읽은 도서"
        books = recent_history(account["id"], db_type)
    else:
        title = "신규 추가"
        books = recently_added(account["id"], db_type)
    entries = _acquisitions(db_type, (book for book in books if book["file_format"] in ACQUISITION_FORMATS),
                            account, app=app)
    return _feed(db_type, title, entries, next_link, app=app)


def _favorite_books(is_adult, *, app=False):
    return _recent("adult" if is_adult else "general", "favorite", app=app)


def _pse(db_type, book_id, page):
    if db_type not in {"general", "adult"}:
        return jsonify(error=_t("api.err_book_not_found")), 404
    account = current_opds_account(db_type == "adult")
    if not account:
        return _unauthorized()
    return send_native_comic_page(db_type, account["id"], book_id, page, jpeg=True)


# Replace these already-registered legacy views only in the PostgreSQL app.
POSTGRESQL_OPDS_VIEWS = {
    f"media_api.media_opds.{name}": _opds_view(view)
    for name, view in {
        "opds_root": partial(_root, "general"),
        "opds_adult_root": partial(_root, "adult"),
        "opds_library": partial(_library, "general"),
        "opds_adult_library": partial(_library, "adult"),
        "opds_series_books": partial(_series, "general"),
        "opds_adult_series_books": partial(_series, "adult"),
        "opds_search": partial(_search, "general"),
        "opds_adult_search": partial(_search, "adult"),
        "opds_download_book": _download,
        "opds_recently_added": partial(_recent, "general", "added"),
        "opds_recently_read": partial(_recent, "general", "read"),
        "opds_favorite": partial(_recent, "general", "favorite"),
        "opds_adult_recently_added": partial(_recent, "adult", "added"),
        "opds_adult_recently_read": partial(_recent, "adult", "read"),
        "opds_adult_favorite": partial(_recent, "adult", "favorite"),
        "opds_favorite_books": _favorite_books,
        "opds_pse_page": _pse,
    }.items()
}

POSTGRESQL_OPDS_VIEWS.update({
    f"media_api.media_app_opds.{name}": _opds_view(view)
    for name, view in {
        "app_opds_root": partial(_root, "general", app=True),
        "app_opds_adult_root": partial(_root, "adult", app=True),
        "app_opds_library": partial(_library, "general", app=True),
        "app_opds_adult_library": partial(_library, "adult", app=True),
        "app_opds_series_books": partial(_series, "general", app=True),
        "app_opds_adult_series_books": partial(_series, "adult", app=True),
        "app_opds_search": partial(_search, "general", app=True),
        "app_opds_adult_search": partial(_search, "adult", app=True),
        "app_opds_recently_added": partial(_recent, "general", "added", app=True),
        "app_opds_recently_read": partial(_recent, "general", "read", app=True),
        "app_opds_favorite": partial(_recent, "general", "favorite", app=True),
        "app_opds_adult_recently_added": partial(_recent, "adult", "added", app=True),
        "app_opds_adult_recently_read": partial(_recent, "adult", "read", app=True),
        "app_opds_adult_favorite": partial(_recent, "adult", "favorite", app=True),
        "app_opds_favorite_books": partial(_favorite_books, app=True),
        "app_opds_download_book": partial(_download, app=True),
    }.items()
})


POSTGRESQL_OPDS_VIEWS.update({
    f"media_api.media_app_opds.{name}": _opds_view(view)
    for name, view in APP_OPDS_JSON.items()
})
POSTGRESQL_APP_OPDS_WRITES = frozenset(
    f"media_api.media_app_opds.{name}" for name in (
        "app_opds_login_compat", "app_opds_adult_login_compat",
        "app_opds_progress_compat", "app_opds_unread_compat",
    )
)
