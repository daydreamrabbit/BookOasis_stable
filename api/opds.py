# -*- coding: utf-8 -*-
"""
opds.py – OPDS (외부 뷰어 앱 연동) 라우터
  - /opds               : 일반 OPDS 최상위 피드 (Basic Auth 필수)
  - /opds-adult         : 성인 전용 OPDS 피드 (Basic Auth 필수, admin 권한 검사)
  - /opds/library/<id>  : 라이브러리 하위 시리즈 목록
  - /opds/series/…      : 시리즈 단행본 다운로드 링크
  - /opds/download/…    : 개별 도서 파일 전송
"""
import hmac
import time
import hashlib

from flask import Blueprint, current_app, has_app_context, jsonify, make_response, request  # type: ignore[reportMissingImports]
from itsdangerous import BadData, URLSafeTimedSerializer

from api.opds_common.auth import current_opds_account as _get_authenticated_user, unauthorized_response
from api.opds_common.book_access import SignedEpubDownload, authorize_book
from api.opds_common.favorites import favorite_books_feed
from api.opds_common.download import send_acquisition, send_reader_page
from api.opds_common.xml import private_atom_response, build_external_request_url, opensearch_description, get_page_params
from api.opds_common.xml_opds import build_opds_standard_xml
from services.opds_service import (
    get_book_entries,
    resolve_series_feed,
    get_favorite_entries,
    get_library_list,
    get_recently_added_entries,
    get_recently_read_entries,
    get_series_entries,
    search_books_entries,
)
from utils.i18n import _t
from utils.signing_keys import opds_signing_key, session_signing_key

opds_bp = Blueprint('media_opds', __name__)


# ─── 인증 헬퍼 ───────────────────────────────────────────────

def _unauthorized():
    return unauthorized_response('BookOasis OPDS Catalog')


# ─── Signed URL (다운로드 토큰) ────────────────────────────────
# Moon+ Reader가 다운로드 확인 후 재요청 시 인증 없이 요청하는 문제 해결
# HMAC 서명 토큰을 URL에 포함하여 Basic Auth 없이도 파일 접근 허용

_SIGN_TTL = 3600
_EPUB_TOKEN_PREFIX = "epub-v1:"


def _download_signing_key():
    session_key = current_app.secret_key if has_app_context() else None
    return opds_signing_key(session_key or session_signing_key())


def _make_download_token(db_type: str, book_id: int, user_id: int) -> str:
    """HMAC-SHA256 서명 토큰 생성 (db_type:book_id:user_id:expires)"""
    expires = int(time.time()) + _SIGN_TTL
    msg = f"{db_type}:{book_id}:{user_id}:{expires}"
    sig = hmac.new(_download_signing_key(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{sig}:{expires}:{user_id}"


def _verify_download_token(db_type: str, book_id: int, token: str) -> bool:
    """다운로드 토큰 검증 (만료 및 HMAC 검증)"""
    try:
        sig, expires_str, uid_str = token.split(':')
        expires = int(expires_str)
        user_id = int(uid_str)
    except (ValueError, TypeError, AttributeError):
        return False
    now = int(time.time())
    if not (now < expires <= now + _SIGN_TTL) or user_id <= 0 or not sig.isascii():
        return False
    msg = f"{db_type}:{book_id}:{user_id}:{expires}"
    expected = hmac.new(_download_signing_key(), msg.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _epub_download_serializer():
    return URLSafeTimedSerializer(
        _download_signing_key(), salt='bookoasis:opds:general-epub-download:v1',
        signer_kwargs={'key_derivation': 'hmac', 'digest_method': hashlib.sha256},
    )


def _read_epub_download(db_type, book_id, token):
    if db_type != 'general' or not token.startswith(_EPUB_TOKEN_PREFIX):
        return None
    try:
        user_id, session_version, signed_book_id = _epub_download_serializer().loads(
            token[len(_EPUB_TOKEN_PREFIX):], max_age=_SIGN_TTL,
        )
    except (BadData, TypeError, ValueError):
        return None
    if signed_book_id != book_id:
        return None
    return SignedEpubDownload(user_id, session_version)


def _sign_general_acquisitions(entries, account, *, sign_other_formats=False):
    """Keep existing series links and give EPUB search and series the same download contract."""
    for entry in entries:
        if entry['type'] != 'acquisition':
            continue
        if entry['mime'] == 'application/epub+zip':
            if not account.get('has_download_access'):
                continue
            payload = [account['id'], account.get('session_version', 0), entry['book_id']]
            token = _EPUB_TOKEN_PREFIX + _epub_download_serializer().dumps(payload)
        elif sign_other_formats:
            token = _make_download_token('general', entry['book_id'], account['id'])
            if entry.get('pse_href'):
                entry['pse_href'] += f'?token={token}'
        else:
            continue
        entry['href'] += f'?token={token}'


# ─── Atom XML 생성 ────────────────────────────────────────────

OPDS_DEFAULT_PAGE_SIZE = 100
OPDS_MAX_PAGE_SIZE = 200


def _get_page_params():
    return get_page_params(request.args, OPDS_DEFAULT_PAGE_SIZE, OPDS_MAX_PAGE_SIZE)


def _opds_xml(db_type: str, title: str, entries: list, is_adult: bool = False, next_link: str = None) -> str:
    search_href = '/opds/search' if not is_adult else '/opds-adult/search'
    start_href = '/opds' if not is_adult else '/opds-adult'
    return build_opds_standard_xml(
        request,
        title=title,
        entries=entries,
        start_path=start_href,
        search_path=search_href,
        next_link=next_link,
    )


def _atom_response(xml: str):
    response = private_atom_response(xml, request.path)
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


# ─── 라우터 ──────────────────────────────────────────────────

@opds_bp.route('/opds', methods=['GET'])
def opds_root():
    """일반 OPDS 최상위 피드"""
    user = _get_authenticated_user(is_adult=False)
    if not user:
        return _unauthorized()


    libs = get_library_list('general', account=user)
    entries = [
        {'id': f"urn:library:{l['id']}", 'title': l['name'],
         'type': 'navigation', 'href': f"/opds/library/{l['id']}"}
        for l in libs
    ]
    # 신규 추가, 최근 읽은 섹션 추가
    entries.extend([
        {'id': 'urn:recently-added', 'title': '신규 추가',
         'type': 'navigation', 'href': '/opds/recently-added'},
        {'id': 'urn:recently-read', 'title': '최근 읽은 도서',
         'type': 'navigation', 'href': '/opds/recently-read'},
        {'id': 'urn:favorite', 'title': '즐겨찾기',
         'type': 'navigation', 'href': '/opds/favorite/books'},
    ])
    xml = _opds_xml('general', "BookOasis OPDS Catalog", entries)
    return _atom_response(xml)


@opds_bp.route('/opds-adult', methods=['GET'])
def opds_adult_root():
    """성인 전용 OPDS 최상위 피드"""
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()


    libs = get_library_list('adult', account=user)
    entries = [
        {'id': f"urn:adult:library:{l['id']}", 'title': l['name'],
         'type': 'navigation', 'href': f"/opds-adult/library/{l['id']}"}
        for l in libs
    ]
    # 신규 추가, 최근 읽은 섹션 추가
    entries.extend([
        {'id': 'urn:adult:recently-added', 'title': '신규 추가',
         'type': 'navigation', 'href': '/opds-adult/recently-added'},
        {'id': 'urn:adult:recently-read', 'title': '최근 읽은 도서',
         'type': 'navigation', 'href': '/opds-adult/recently-read'},
        {'id': 'urn:adult:favorite', 'title': '즐겨찾기',
         'type': 'navigation', 'href': '/opds-adult/favorite/books'},
    ])
    xml = _opds_xml('adult', "BookOasis Adult OPDS Catalog", entries, is_adult=True)
    return _atom_response(xml)


@opds_bp.route('/opds/library/<int:lib_id>', methods=['GET'])
def opds_library(lib_id: int):
    user = _get_authenticated_user(is_adult=False)
    if not user:
        return _unauthorized()

    entries = get_series_entries('general', lib_id, '/opds/series', 'general', account=user)
    xml = _opds_xml('general', "Library Series", entries)
    return _atom_response(xml)


@opds_bp.route('/opds/adult/library/<int:lib_id>', methods=['GET'])
@opds_bp.route('/opds-adult/library/<int:lib_id>', methods=['GET'])
def opds_adult_library(lib_id: int):
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()

    entries = get_series_entries('adult', lib_id, '/opds-adult/series', 'adult', account=user)
    xml = _opds_xml('adult', "Adult Library Series", entries, is_adult=True)
    return _atom_response(xml)


@opds_bp.route('/opds/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@opds_bp.route('/opds/series/<path:series_name>', methods=['GET'])
def opds_series_books(series_name: str, lib_id: str = 'all'):
    auth_user = _get_authenticated_user(is_adult=False)
    if not auth_user:
        return _unauthorized()

    # Flask decodes the path once; decoding it again breaks names such as '100%AB'.
    resolved_series_name, title_query = resolve_series_feed(series_name, request.args)
    page, page_size, offset = _get_page_params()

    entries, total = get_book_entries('general', lib_id, resolved_series_name, '/opds/download/general', 'general', limit=page_size, offset=offset, account=auth_user)
    next_link = None
    if offset + page_size < total:
        next_link = build_external_request_url(request, {**title_query, 'page': page + 1, 'page_size': page_size})

    _sign_general_acquisitions(entries, auth_user, sign_other_formats=True)
    xml = _opds_xml('general', f"Series: {resolved_series_name}", entries, next_link=next_link)
    return _atom_response(xml)



@opds_bp.route('/opds/adult/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@opds_bp.route('/opds-adult/series/<string:lib_id>/<path:series_name>', methods=['GET'])
@opds_bp.route('/opds/adult/series/<path:series_name>', methods=['GET'])
@opds_bp.route('/opds-adult/series/<path:series_name>', methods=['GET'])
def opds_adult_series_books(series_name: str, lib_id: str = 'all'):
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()

    # Flask decodes the path once; decoding it again breaks names such as '100%AB'.
    resolved_series_name, title_query = resolve_series_feed(series_name, request.args)
    page, page_size, offset = _get_page_params()

    entries, total = get_book_entries('adult', lib_id, resolved_series_name, '/opds/download/adult', 'adult', limit=page_size, offset=offset, account=user)
    next_link = None
    if offset + page_size < total:
        next_link = build_external_request_url(request, {**title_query, 'page': page + 1, 'page_size': page_size})
    xml = _opds_xml('adult', f"Adult Series: {resolved_series_name}", entries, is_adult=True, next_link=next_link)
    return _atom_response(xml)


@opds_bp.route('/opds/recently-added', methods=['GET'])
def opds_recently_added():
    """신규 추가 도서 목록 (일반)"""
    user = _get_authenticated_user(is_adult=False)
    if not user:
        return _unauthorized()

    entries = get_recently_added_entries('general', '/opds/download/general', 'general', account=user)
    xml = _opds_xml('general', "신규 추가", entries)
    return _atom_response(xml)


@opds_bp.route('/opds/recently-read', methods=['GET'])
def opds_recently_read():
    """최근 읽은 도서 목록 (일반)"""
    user = _get_authenticated_user(is_adult=False)
    if not user:
        return _unauthorized()

    entries = get_recently_read_entries('general', '/opds/download/general', 'general', user_id=user['id'], account=user)
    xml = _opds_xml('general', "최근 읽은 도서", entries)
    return _atom_response(xml)


@opds_bp.get('/opds/favorite/books', defaults={'is_adult': False})
@opds_bp.get('/opds-adult/favorite/books', defaults={'is_adult': True})
def opds_favorite_books(is_adult):
    return favorite_books_feed(is_adult, app_catalog=False)


@opds_bp.route('/opds/favorite', methods=['GET'])
def opds_favorite():
    """즐겨찾기 도서 목록 (일반)"""
    user = _get_authenticated_user(is_adult=False)
    if not user:
        return _unauthorized()

    entries = get_favorite_entries('general', '/opds/download/general', 'general', user_id=user['id'], account=user)
    xml = _opds_xml('general', "즐겨찾기", entries)
    return _atom_response(xml)


@opds_bp.route('/opds/adult/recently-added', methods=['GET'])
@opds_bp.route('/opds-adult/recently-added', methods=['GET'])
def opds_adult_recently_added():
    """신규 추가 도서 목록 (성인)"""
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()

    entries = get_recently_added_entries('adult', '/opds/download/adult', 'adult', account=user)
    xml = _opds_xml('adult', "신규 추가", entries, is_adult=True)
    return _atom_response(xml)


@opds_bp.route('/opds/adult/recently-read', methods=['GET'])
@opds_bp.route('/opds-adult/recently-read', methods=['GET'])
def opds_adult_recently_read():
    """최근 읽은 도서 목록 (성인)"""
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()

    entries = get_recently_read_entries('adult', '/opds/download/adult', 'adult', user_id=user['id'], account=user)
    xml = _opds_xml('adult', "최근 읽은 도서", entries, is_adult=True)
    return _atom_response(xml)


@opds_bp.route('/opds/adult/favorite', methods=['GET'])
@opds_bp.route('/opds-adult/favorite', methods=['GET'])
def opds_adult_favorite():
    """즐겨찾기 도서 목록 (성인)"""
    user = _get_authenticated_user(is_adult=True)
    if not user:
        return _unauthorized()

    entries = get_favorite_entries('adult', '/opds/download/adult', 'adult', user_id=user['id'], account=user)
    xml = _opds_xml('adult', "즐겨찾기", entries, is_adult=True)
    return _atom_response(xml)


def _download_token_user_id(db_type: str, book_id: int, token: str):
    """검증된 다운로드 토큰에 든 사용자 id (실패하면 None)."""
    if not token or not _verify_download_token(db_type, book_id, token):
        return None
    try:
        return int(token.rsplit(':', 1)[-1])
    except (TypeError, ValueError):
        return None


@opds_bp.route('/opds/pse/<string:db_type>/<int:book_id>/<int:page>', methods=['GET'])
def opds_pse_page(db_type: str, book_id: int, page: int):
    """OPDS-PSE 페이지 스트리밍: 만화 한 페이지 이미지 (page는 0부터). KOReader 등이 내려받지 않고 볼 때 쓴다.
    웹 뷰어와 같은 추출 경로를 쓰며, 페이지를 보면 그 사용자의 읽은 위치도 기록된다."""
    uid = _download_token_user_id(db_type, book_id, request.args.get('token', ''))
    account, _, error = authorize_book(db_type, book_id, _unauthorized, signed_user_id=uid)
    if error is not None:
        return error

    from services.app_opds_viewer_service import get_stream_page
    result = get_stream_page(db_type, book_id, page, user_id=account['id'], role=account['role'])
    if result['status'] == 'book_not_found':
        return jsonify({'error': _t('api.err_book_not_found')}), 404
    if result['status'] != 'ok':
        return jsonify({'error': _t('api.err_extract_page')}), 400
    return send_reader_page(result, db_type, book_id, page, account['id'], jpeg=True)


@opds_bp.route('/opds/download/<string:db_type>/<int:book_id>', methods=['GET'])
def opds_download_book(db_type: str, book_id: int):
    token = request.args.get('token', '')
    epub = _read_epub_download(db_type, book_id, token)
    uid = _download_token_user_id(db_type, book_id, token) if epub is None else None
    _, row, error = authorize_book(db_type, book_id, _unauthorized, signed_user_id=uid,
                                   signed_epub=epub, download=True)
    if error is not None:
        return error

    response = make_response(send_acquisition(db_type, book_id, row))
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@opds_bp.route('/opds/search', methods=['GET'])
def opds_search():
    query = request.args.get('q') or request.args.get('query') or request.args.get('searchTerm') or request.args.get('searchTerms') or request.args.get('keywords') or ''

    if not query:
        return opensearch_description(request, 'BookOasis')

    # 실제 검색 요청: 인증 필요
    auth_user = _get_authenticated_user(is_adult=False)
    if not auth_user:
        return _unauthorized()

    page, page_size, offset = _get_page_params()
    entries, total = search_books_entries(
        'general', query, '/opds/download/general', 'general',
        limit=page_size, offset=offset,
        user_id=auth_user['id'], role=auth_user['role'], account=auth_user
    )
    
    next_link = None
    if offset + page_size < total:
        next_link = build_external_request_url(request, {'q': query, 'page': page + 1, 'page_size': page_size})
        
    _sign_general_acquisitions(entries, auth_user)
    xml = _opds_xml('general', f"검색 결과: {query}", entries, next_link=next_link)
    return _atom_response(xml)


@opds_bp.route('/opds-adult/search', methods=['GET'])
def opds_adult_search():
    query = request.args.get('q') or request.args.get('query') or request.args.get('searchTerm') or request.args.get('searchTerms') or request.args.get('keywords') or ''

    if not query:
        return opensearch_description(request, 'BookOasis Adult')

    # 실제 검색 요청: 인증 필요 (성인 admin 권한)
    auth_user = _get_authenticated_user(is_adult=True)
    if not auth_user:
        return _unauthorized()

    page, page_size, offset = _get_page_params()
    entries, total = search_books_entries(
        'adult', query, '/opds/download/adult', 'adult',
        limit=page_size, offset=offset,
        user_id=auth_user['id'], role=auth_user['role'], account=auth_user
    )
    
    next_link = None
    if offset + page_size < total:
        next_link = build_external_request_url(request, {'q': query, 'page': page + 1, 'page_size': page_size})
        
    xml = _opds_xml('adult', f"성인 검색 결과: {query}", entries, is_adult=True, next_link=next_link)
    return _atom_response(xml)
