# -*- coding: utf-8 -*-
"""
app_opds.py – 타치요미(Tachiyomi/Mihon) 등 비표준 OPDS 클라이언트 전용 라우터

  기존 표준 OPDS(/opds/*)와 완전히 분리된 엔드포인트를 제공합니다.
  차이점: Basic Auth 결과를 TTL 캐시(5분)로 보관하여 페이지별 반복 인증 연산 방지.

  엔드포인트 목록:
  - /app-opds               : 일반 카탈로그 최상위 피드
  - /app-opds-adult         : 성인 전용 최상위 피드 (admin 권한 필요)
  - /app-opds/library/<id>  : 라이브러리 하위 시리즈 목록
  - /app-opds/series/…      : 시리즈 단행본 목록
  - /app-opds/download/…    : 개별 도서 파일 전송
  - /app-opds/recently-added: 신규 추가 도서
  - /app-opds/recently-read : 최근 읽은 도서
"""
import os
from functools import wraps
from http import HTTPStatus
import urllib.parse

from flask import Blueprint, jsonify, redirect, request, send_file
import database
from werkzeug.exceptions import HTTPException
from api.opds_common.download import reader_bytes, send_reader_page
from api.opds_common.favorites import favorite_books_feed
from services.book_info_service import BookInfoService
from api.opds_common.auth import current_opds_account as _get_authenticated_user_cached, unauthorized_response
from api.opds_common.xml import private_atom_response, get_page_params
from api.opds_common.xml_app_opds import build_app_opds_xml
from api.app_opds_handlers import AppOpdsHandlers
from api.reader_requests import ReaderInput, integer, json_object, progress_values, unavailable
from repositories.book_transfer_map import BookGone
from services.opds_service import (
    EMPTY_SERIES_TOKEN,
)
from services.app_opds_viewer_service import (
    get_pdf_source as viewer_get_pdf_source,
    get_progress_state as viewer_get_progress_state,
    get_stream_page as viewer_get_stream_page,
    get_txt_content as viewer_get_txt_content,
    mark_unread as viewer_mark_unread,
    preload_next_book as viewer_preload_next_book,
    save_progress as viewer_save_progress,
)
from services.opds_compat_service import (
    enrich_books_for_app_opds,
    filter_supported_books_for_app_opds,
)
from utils.i18n import _t

app_opds_bp = Blueprint('media_app_opds', __name__)


def _check_auth_cached(is_adult: bool = False) -> bool:
    return _get_authenticated_user_cached(is_adult=is_adult) is not None


def _unauthorized():
    return unauthorized_response('Kiwiki App OPDS')


# ─── Atom XML 생성 ────────────────────────────────────────────

APP_OPDS_DEFAULT_PAGE_SIZE = 100
APP_OPDS_MAX_PAGE_SIZE = 200


def _get_page_params():
    return get_page_params(request.args, APP_OPDS_DEFAULT_PAGE_SIZE, APP_OPDS_MAX_PAGE_SIZE)


def _opds_xml(db_type: str, title: str, entries: list,
              is_adult: bool = False, next_link: str = None) -> str:
    """Atom XML 규격의 OPDS 피드 생성 (start 링크는 is_adult 여부에 따라 설정)"""
    search_href = '/app-opds/search' if not is_adult else '/app-opds-adult/search'
    start_href = '/app-opds' if not is_adult else '/app-opds-adult'
    return build_app_opds_xml(
        request,
        title=title,
        entries=entries,
        start_path=start_href,
        search_path=search_href,
        next_link=next_link,
    )


def _atom_response(xml: str):
    return private_atom_response(xml, request.path)


def _parse_paging_args(default_limit: int = 30):
    try:
        page = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', default_limit))
    except ValueError:
        page, limit = 1, default_limit
    return max(page, 1), max(limit, 1)

def _redirect_cover_compat(filename: str):
    from api.opds_common.xml import get_external_base_url
    encoded_filename = urllib.parse.quote(filename, safe='/')
    mount = urllib.parse.urlsplit(get_external_base_url(request)).path
    target_path = f"{mount}/covers/{encoded_filename}"
    query = request.query_string.decode('utf-8')
    if query:
        target_path = f"{target_path}?{query}"
    return redirect(target_path, code=307)


def reader_book(view):
    """Authorize the requested book before reading files or touching personal state."""
    @wraps(view)
    def wrapped(book_id=None):
        from api.opds_common.book_access import authorize_book
        adult_prefix = request.path.startswith('/app-opds-adult/')
        try:
            data = json_object(beacon=view.__name__ == 'app_opds_progress_compat') if request.method == 'POST' else request.args
        except ReaderInput as error:
            return error.response()
        if data is None or not hasattr(data, 'get'):
            return jsonify(success=False, error='Invalid request'), 400
        kind = data.get('type' if book_id is not None else 'db_type', 'adult' if adult_prefix else 'general')
        if kind not in ('general', 'adult'):
            return jsonify(success=False, error='Unsupported library type'), 400
        if adult_prefix and kind == 'general' and not _check_auth_cached(is_adult=True):
            return _unauthorized()
        try:
            book_id = integer(book_id if book_id is not None else data.get('book_id'))
        except ReaderInput:
            return jsonify(success=False, error=_t('api.err_book_id_required')), 400
        saves_progress = view.__name__ in ('app_opds_progress_compat', 'app_opds_unread_compat')
        account, row, error = authorize_book(kind, book_id, _unauthorized, progress=saves_progress)
        if error is not None:
            return error
        if saves_progress:
            # A save or reset for a book that a category move took to the other database lands there.
            kind, book_id = row['db_type'], row['book_id']
        try:
            return view(kind, book_id, account, data)
        except ReaderInput as error:
            return error.response()
        except HTTPException:
            raise
        except FileNotFoundError:
            return jsonify(success=False, error=_t('api.err_file_not_found')), 404
        except BookGone:
            # A category delete removed the book after the request found it.
            return jsonify(success=False, error=_t('api.err_book_not_found')), 404
        except Exception as error:
            return unavailable(error)
    return wrapped


@app_opds_bp.after_request
def private_reader_response(response):
    if not (request.path.startswith(('/app-opds/api/media/', '/app-opds-adult/api/media/'))
            or request.path in ('/app-opds/login', '/app-opds-adult/login')):
        return response
    if response.status_code >= 400 and not response.is_json:
        status = response.status_code
        original = response
        response = jsonify(success=False, error=HTTPStatus(status).phrase)
        response.status_code = status
        for header in ('WWW-Authenticate', 'Content-Range'):
            if header in original.headers:
                response.headers[header] = original.headers[header]
        original.close()
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    response.vary.add('Cookie')
    return response




def _enrich_books_for_app_opds(books_list, db_type: str, is_adult_prefix: bool):
    return enrich_books_for_app_opds(books_list, db_type, is_adult_prefix)


def _filter_supported_books_for_app_opds(books_list):
    return filter_supported_books_for_app_opds(books_list)

_handlers = AppOpdsHandlers(
    check_auth_cached=_check_auth_cached,
    get_current_user=_get_authenticated_user_cached,
    unauthorized=_unauthorized,
    opds_xml=_opds_xml,
    atom_response=_atom_response,
    parse_paging_args=_parse_paging_args,
    get_page_params=_get_page_params,
    filter_supported_books=_filter_supported_books_for_app_opds,
    enrich_books=_enrich_books_for_app_opds,
)

# ─── 라우터 ──────────────────────────────────────────────────

@app_opds_bp.route('/app-opds', methods=['GET'])
def app_opds_root():
    return _handlers.handle_root_feed(is_adult=False)


@app_opds_bp.route('/app-opds/api/media/list', methods=['GET'])
@app_opds_bp.route('/app-opds/api/media/all-list', methods=['GET'])
def app_opds_media_api_compat():
    return _handlers.handle_media_api_compat(is_adult=False)


@app_opds_bp.route('/app-opds/api/media/libraries', methods=['GET'])
def app_opds_media_libraries_compat():
    return _handlers.handle_media_libraries_compat(is_adult=False)


@app_opds_bp.route('/app-opds/api/media/detail', methods=['GET'])
def app_opds_media_detail_compat():
    return _handlers.handle_media_detail_compat(is_adult=False)


@app_opds_bp.route('/app-opds/api/media/books/<int:book_id>/info', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/books/<int:book_id>/info', methods=['GET'])
@reader_book
def app_opds_book_info_compat(kind, book_id, account, data):
    info = BookInfoService.get_viewer_info(kind, book_id)
    if info is None:
        return jsonify(success=False, error=_t('api.err_book_not_found')), 404
    return jsonify(success=True, total_pages=info.get('total_pages', 0), cover_image=info.get('cover_image'))


@app_opds_bp.route('/app-opds/api/media/stream', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/stream', methods=['GET'])
@reader_book
def app_opds_stream_compat(kind, book_id, account, data):
    try:
        page = int(data.get('page_idx', 0))
        if page < 0:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify(success=False, error=_t('api.err_book_id_page_idx_required')), 400
    result = viewer_get_stream_page(kind, book_id, page, user_id=account['id'], role=account['role'])
    if result['status'] == 'book_not_found':
        return jsonify(success=False, error=_t('api.err_book_not_found')), 404
    if result['status'] != 'ok':
        return jsonify(success=False, error=_t('api.err_extract_page')), 400
    return send_reader_page(result, kind, book_id, page, account['id'], jpeg=data.get('format') == 'jpeg')


@app_opds_bp.route('/app-opds/api/media/txt', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/txt', methods=['GET'])
@reader_book
def app_opds_txt_compat(kind, book_id, account, data):
    result = viewer_get_txt_content(kind, book_id, user_id=account['id'], role=account['role'])
    if result['status'] in ('book_not_found', 'file_not_found'):
        return jsonify(success=False, error=_t('api.err_file_not_found')), 404
    if result['status'] != 'ok':
        return jsonify(success=False, error='Text unavailable'), 503
    return reader_bytes(result['content'].encode('utf-8'), 'text/plain')


@app_opds_bp.route('/app-opds/api/media/pdf', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/pdf', methods=['GET'])
@reader_book
def app_opds_pdf_compat(kind, book_id, account, data):
    source = viewer_get_pdf_source(kind, book_id, user_id=account['id'], role=account['role'])
    if source['status'] != 'ok':
        return jsonify(success=False, error=_t('api.err_file_not_found')), 404
    return send_file(source['file_path'], mimetype=source['mime'], conditional=True)


@app_opds_bp.route('/app-opds/api/media/progress-state', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/progress-state', methods=['GET'])
@reader_book
def app_opds_progress_state_compat(kind, book_id, account, data):
    result = viewer_get_progress_state(kind, book_id, user_id=account['id'])
    if result['status'] != 'ok':
        return jsonify(success=False, error=_t('api.err_book_not_found')), 404
    return jsonify(success=True, state=result['state'])


@app_opds_bp.route('/app-opds/api/media/progress', methods=['POST'])
@app_opds_bp.route('/app-opds-adult/api/media/progress', methods=['POST'])
@reader_book
def app_opds_progress_compat(kind, book_id, account, data):
    page, total, epub, urgent = progress_values(data)
    persisted = viewer_save_progress(kind, book_id, page, total, epub_session=epub, user_id=account['id'],
                                     flush_immediately=urgent)
    if persisted is None:
        return jsonify(success=False, error=_t('api.err_book_not_found')), 404
    if urgent and not persisted:
        return unavailable(RuntimeError('progress flush'))
    return jsonify(success=True)


@app_opds_bp.route('/app-opds/api/media/unread', methods=['POST'])
@app_opds_bp.route('/app-opds-adult/api/media/unread', methods=['POST'])
@reader_book
def app_opds_unread_compat(kind, book_id, account, data):
    viewer_mark_unread(kind, book_id, user_id=account['id'])
    return jsonify(success=True)


@app_opds_bp.route('/app-opds/api/media/preload-next-book', methods=['POST'])
@app_opds_bp.route('/app-opds-adult/api/media/preload-next-book', methods=['POST'])
@reader_book
def app_opds_preload_next_book_compat(kind, book_id, account, data):
    result = viewer_preload_next_book(kind, book_id, account)
    if result['status'] == 'no_next':
        return jsonify(success=True, message=_t('api.msg_no_next_book'))
    if result['status'] == 'next_not_exist':
        return jsonify(success=False, error=_t('api.err_next_book_not_exist')), 404
    return jsonify(success=True, preloaded_book_id=result['preloaded_book_id'])




@app_opds_bp.route('/app-opds/login', methods=['POST', 'GET'])
def app_opds_login_compat():
    return _handlers.handle_login_compat(is_adult=False)

@app_opds_bp.route('/app-opds/covers/<path:filename>', methods=['GET'])
def app_opds_cover_compat(filename: str):
    return _redirect_cover_compat(filename)

@app_opds_bp.route('/app-opds-adult', methods=['GET'])
def app_opds_adult_root():
    return _handlers.handle_root_feed(is_adult=True)


@app_opds_bp.route('/app-opds-adult/api/media/list', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/api/media/all-list', methods=['GET'])
def app_opds_adult_media_api_compat():
    return _handlers.handle_media_api_compat(is_adult=True)


@app_opds_bp.route('/app-opds-adult/api/media/libraries', methods=['GET'])
def app_opds_adult_media_libraries_compat():
    return _handlers.handle_media_libraries_compat(is_adult=True)


@app_opds_bp.route('/app-opds-adult/api/media/detail', methods=['GET'])
def app_opds_adult_media_detail_compat():
    return _handlers.handle_media_detail_compat(is_adult=True)


@app_opds_bp.route('/app-opds-adult/login', methods=['POST', 'GET'])
def app_opds_adult_login_compat():
    return _handlers.handle_login_compat(is_adult=True)

@app_opds_bp.route('/app-opds-adult/covers/<path:filename>', methods=['GET'])
def app_opds_adult_cover_compat(filename: str):
    return _redirect_cover_compat(filename)

@app_opds_bp.route('/app-opds/library/<int:lib_id>', methods=['GET'])
def app_opds_library(lib_id: int):
    return _handlers.handle_library_feed(is_adult=False, lib_id=lib_id)


@app_opds_bp.route('/app-opds/adult/library/<int:lib_id>', methods=['GET'])
def app_opds_adult_library(lib_id: int):
    return _handlers.handle_library_feed(is_adult=True, lib_id=lib_id)


@app_opds_bp.route('/app-opds/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@app_opds_bp.route('/app-opds/series/<path:series_name>', methods=['GET'])
def app_opds_series_books(series_name: str, lib_id: str = 'all'):
    return _handlers.handle_series_feed(is_adult=False, lib_id=lib_id, series_name=series_name)


@app_opds_bp.route('/app-opds/adult/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@app_opds_bp.route('/app-opds/adult/series/<path:series_name>', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/series/<path:series_name>', methods=['GET'])
def app_opds_adult_series_books(series_name: str, lib_id: str = 'all'):
    return _handlers.handle_series_feed(is_adult=True, lib_id=lib_id, series_name=series_name)


@app_opds_bp.route('/app-opds/recently-added', methods=['GET'])
def app_opds_recently_added():
    return _handlers.handle_recently_feed(is_adult=False, kind='added')


@app_opds_bp.route('/app-opds/recently-read', methods=['GET'])
def app_opds_recently_read():
    return _handlers.handle_recently_feed(is_adult=False, kind='read')


@app_opds_bp.get('/app-opds/favorite/books', defaults={'is_adult': False})
@app_opds_bp.get('/app-opds-adult/favorite/books', defaults={'is_adult': True})
def app_opds_favorite_books(is_adult):
    return favorite_books_feed(is_adult, app_catalog=True)


@app_opds_bp.route('/app-opds/favorite', methods=['GET'])
def app_opds_favorite():
    return _handlers.handle_recently_feed(is_adult=False, kind='favorite')


@app_opds_bp.route('/app-opds/adult/recently-added', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/recently-added', methods=['GET'])
def app_opds_adult_recently_added():
    return _handlers.handle_recently_feed(is_adult=True, kind='added')


@app_opds_bp.route('/app-opds/adult/recently-read', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/recently-read', methods=['GET'])
def app_opds_adult_recently_read():
    return _handlers.handle_recently_feed(is_adult=True, kind='read')


@app_opds_bp.route('/app-opds/adult/favorite', methods=['GET'])
@app_opds_bp.route('/app-opds-adult/favorite', methods=['GET'])
def app_opds_adult_favorite():
    return _handlers.handle_recently_feed(is_adult=True, kind='favorite')


@app_opds_bp.route('/app-opds/download/<string:db_type>/<int:book_id>', methods=['GET'])
def app_opds_download_book(db_type: str, book_id: int):
    """타치요미/미혼이 파일을 직접 다운로드하는 엔드포인트"""
    from api.opds_common.book_access import authorize_book
    from api.opds_common.download import send_acquisition
    _, row, error = authorize_book(db_type, book_id, _unauthorized, download=True)
    if error is not None:
        return error
    return send_acquisition(db_type, book_id, row, attachment=True)


@app_opds_bp.route('/app-opds/search', methods=['GET'])
def app_opds_search():
    return _handlers.handle_search_feed(is_adult=False)


@app_opds_bp.route('/app-opds-adult/search', methods=['GET'])
def app_opds_adult_search():
    return _handlers.handle_search_feed(is_adult=True)


