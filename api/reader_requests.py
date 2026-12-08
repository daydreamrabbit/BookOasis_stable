"""Request validation and book selection shared by reader progress endpoints."""

from functools import wraps
import math

from flask import after_this_request, jsonify, request, session

import database
from api.auth import check_adult_permission, check_book_rating_permission
from repositories.book_transfer_map import BookGone
from repositories.opds_visibility import book_file, progress_target
from repositories.series_progress_scope import book_ids as edition_book_ids
from utils.http_errors import failure_response
from utils.i18n import _t

BOOK_KINDS = ('general', 'adult')
MEDIA_KINDS = BOOK_KINDS + ('audiobook', 'video')


class ReaderInput(Exception):
    def __init__(self, key='api.err_missing_params', status=400):
        self.key = key
        self.status = status

    def response(self):
        return jsonify(success=False, error=_t(self.key)), self.status


def integer(value, *, minimum=1, key='api.err_book_id_required'):
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdigit() or len(value) > 19:
            raise ReaderInput(key)
        value = int(value)
    if type(value) is not int or not minimum <= value <= 9223372036854775807:
        raise ReaderInput(key)
    return value


def json_object(*, beacon=False):
    text_json = beacon and request.mimetype in ('text/plain', '')
    data = request.get_json(force=text_json, silent=True)
    if not isinstance(data, dict):
        raise ReaderInput()
    return data


def progress_values(data):
    key = 'api.err_book_id_page_idx_required'
    page = integer(data.get('page_idx'), minimum=0, key=key)
    raw_total = data.get('total_pages')
    total = integer(1 if raw_total is None else raw_total, key=key)
    epub = data.get('epub_session')
    if epub is not None and not isinstance(epub, dict):
        raise ReaderInput()
    if epub:
        if any(
            epub.get(k) is not None and not isinstance(epub[k], str) for k in ('cfi', 'href', 'fingerprint')
        ):
            raise ReaderInput()
        if epub.get('index') is not None:
            integer(epub['index'], minimum=0, key=key)
        if epub.get('percent') is not None:
            try:
                if type(epub['percent']) is bool or not math.isfinite(float(epub['percent'])):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise ReaderInput(key)
    urgent = data.get('flush_immediately', False)
    if urgent is not None and type(urgent) not in (str, int, bool):
        raise ReaderInput()
    if isinstance(urgent, str):
        urgent = urgent.strip().lower()
    if urgent in (True, 1, '1', 'true', 'on', 'yes'):
        urgent = True
    elif urgent in (False, 0, '0', 'false', 'off', 'no', '', None):
        urgent = False
    else:
        raise ReaderInput()
    return page, total, epub or None, urgent


def unavailable(error):
    return failure_response(error, 503, 'reader_unavailable', 'api.err_query_busy')


def web_reader(kinds=BOOK_KINDS, *, beacon=False):
    def decorate(view):
        @wraps(view)
        def wrapped():
            @after_this_request
            def personal(response):
                response.cache_control.private = True
                response.cache_control.no_store = True
                response.vary.add('Cookie')
                return response

            try:
                data = request.args if request.method in ('GET', 'HEAD') else json_object(beacon=beacon)
                kind = data.get('db_type', 'general')
                if kind not in kinds:
                    raise ReaderInput('api.err_edition_context')
                if not check_adult_permission(kind):
                    raise ReaderInput('api.err_no_adult_access', 403)
                return view(kind, session['user_id'], data)
            except ReaderInput as error:
                return error.response()
            except BookGone:
                # A category delete removed the book after the request found it.
                return ReaderInput('api.err_book_not_found', 404).response()
            except Exception as error:
                return unavailable(error)

        return wrapped

    return decorate


def selected_book(kind, user_id, raw_id):
    book_id = integer(raw_id)
    if kind in BOOK_KINDS:
        row = book_file(kind, book_id, user_id)
        if row and not check_book_rating_permission(kind, book_id):
            raise ReaderInput('api.err_no_rating_access', 403)
    else:
        from api.media_poster_access import current_media_poster

        row = current_media_poster(kind, book_id)
    if not row:
        raise ReaderInput('api.err_book_not_found', 404)
    return book_id, row


def progress_book(kind, user_id, raw_id):
    """(database, book id) a progress save writes to.

    A save for a book that a category move took to the other database lands on its new
    row, after the same adult and rating checks there."""
    book_id = integer(raw_id)
    target = progress_target(kind, book_id, user_id)
    if target is None:
        raise ReaderInput('api.err_book_not_found', 404)
    target_kind, target_id = target
    if not check_adult_permission(target_kind):
        raise ReaderInput('api.err_no_adult_access', 403)
    if not check_book_rating_permission(target_kind, target_id):
        raise ReaderInput('api.err_no_rating_access', 403)
    return target_kind, target_id


def selected_scope(kind, book_id, row, data):
    scope = data.get('scope', 'book')
    if scope == 'book':
        return scope
    if (
        scope != 'series'
        or integer(data.get('library_id'), key='api.err_edition_context') != row['library_id']
    ):
        raise ReaderInput('api.err_edition_context')
    if not data.get('series_name') or data['series_name'] != row.get('series_name', row.get('title')):
        raise ReaderInput('api.err_edition_context')
    return scope


def edition_ids(kind, book_id, row):
    with database.connection(kind) as conn:
        return edition_book_ids(conn.cursor(), row['series_name'], row['library_id'], book_id)


def id_list(raw, *, empty=False):
    if not isinstance(raw, list) or (not empty and not raw):
        raise ReaderInput()
    return list(dict.fromkeys(integer(item) for item in raw))
