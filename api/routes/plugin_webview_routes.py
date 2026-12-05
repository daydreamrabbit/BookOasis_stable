# -*- coding: utf-8 -*-
"""
plugin_webview_routes.py – 플러그인용 외부 도메인 웹뷰/다운로드 API

화이트리스트는 관리자가 관리하는 전역 단일 목록이다(도메인 추가/삭제는 admin_required).
웹뷰/다운로드/프록시는 로그인 및 콘텐츠 등급 제한 검사를 거친다.
admin_bp가 아니라 api_bp에 직접 등록한다 (api/__init__.py 참고).

앱은 어떤 외부 도메인도 기본 제공/추천하지 않는다 — 관리자가 직접 등록한 도메인에
대해서만 웹뷰 표시/다운로드를 허용한다. 실제 네트워크 요청은 services/ssrf_guard.py의
SSRF 방어 로직을 통해서만 이루어진다.
"""
import os
import re
import time
from html import escape
from html.parser import HTMLParser
from itertools import count
from urllib.parse import quote, urljoin, urlsplit

from flask import Blueprint, current_app, request, jsonify, session, Response, stream_with_context, url_for

from api.auth import login_required, admin_required
from api.reader_requests import ReaderInput, integer
from repositories.library_access import LibraryAccessUnavailable
from repositories.category_repository import CategoryRepository
from services.domain_whitelist_service import DomainWhitelistService, extract_host_from_url
from services.content_rating_service import LEVEL_PORN
from services.ssrf_guard import (
    DownloadDestinationExists,
    SSRFBlockedError,
    fetch_with_redirect_revalidation,
    read_capped,
    write_capped_to_file,
)
from utils.drive_helper import is_gdrive_url
from utils.http_errors import failure_details, failure_response, protect_reference, request_rejection
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES
from utils.request_reference import request_reference

plugin_webview_bp = Blueprint('plugin_webview', __name__)


@plugin_webview_bp.after_request
def isolate_external_document(response):
    endpoint = request.endpoint.rsplit('.', 1)[-1]
    if endpoint in ('get_whitelist', 'add_whitelist_domain', 'remove_whitelist_domain', 'check_external_url'):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    if endpoint in ('webview_proxy', 'hls_proxy'):
        # Fetched documents can run their own scripts in an opaque browser origin.
        response.headers['Content-Security-Policy'] = 'sandbox allow-scripts allow-forms'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.cache_control.no_store = True
    return response


@plugin_webview_bp.before_request
def enforce_external_content_rating():
    # External pages have no per-work rating metadata. A domain whitelist is
    # not an age approval; restricted accounts cannot use this proxy as a bypass.
    if request.path == '/api/webview/whitelist' or not session.get('user_id'):
        return None
    try:
        unrestricted = int(session.get('content_rating_max', 18)) >= LEVEL_PORN
    except (TypeError, ValueError):
        unrestricted = False
    if not unrestricted:
        return _error_response('content_rating_restricted')

WEBVIEW_MAX_BYTES = 15 * 1024 * 1024       # 15MB — 웹뷰로 표시할 페이지 캡
DOWNLOAD_MAX_BYTES = 500 * 1024 * 1024     # 500MB — 도서 다운로드 캡

# POST 바디 릴레이(DRM 라이선스 요청 등) 전용 캡. 앱 전역 MAX_CONTENT_LENGTH(기본 100MB,
# core.py)는 일반 업로드 기준이라 이 용도로는 지나치게 넉넉하다 - 실제로 릴레이할 요청/응답은
# 보통 수 KB~수백 KB 수준이므로 훨씬 타이트하게 별도로 캡한다.
PROXY_POST_BODY_MAX_BYTES = 256 * 1024       # 256KB — 릴레이할 요청 본문
PROXY_POST_RESPONSE_MAX_BYTES = 1024 * 1024  # 1MB — 릴레이 응답 본문

_EXTERNAL_ERROR_CODES = frozenset({
    'content_rating_restricted', 'dns_resolve_failed', 'fetch_failed', 'invalid_scheme', 'invalid_url',
    'not_whitelisted', 'private_ip_resolved', 'redirect_without_location', 'request_body_too_large',
    'requests_unavailable', 'response_too_large', 'too_many_redirects', 'download_upstream_status',
})


def _error_response(code, status=403, host=None, *, cause=None, message_key=None):
    code = code if code in _EXTERNAL_ERROR_CODES else 'fetch_failed'
    key = message_key or f'api.webview.{code}'
    if code == 'not_whitelisted' and host:
        key = 'api.webview.not_whitelisted_host'
    if cause is None:
        message = _t(key, host=host)
        reference = request_reference()
        if status >= 500:
            current_app.logger.warning('external_content_%s [%s] at %s', code, reference, request.endpoint)
    else:
        details = failure_details(cause, code, key)
        message, reference = details['error'], details['error_id']
    response = jsonify(success=False, error=code, message=message, error_code=code, error_id=reference)
    return protect_reference(response, reference), status


def _input_error(code, status=400):
    return request_rejection(status, code, f'api.webview.{code}')


def _allowlist_unavailable(error):
    return failure_response(error, 503, 'webview_allowlist_unavailable', 'api.webview.domains_unavailable')


def _relay_post_body(url, patterns):
    """POST 바디를 그대로 화이트리스트된 외부 URL로 릴레이하고 응답을 그대로 돌려준다.
    DRM 라이선스 요청처럼 CORS 때문에 브라우저에서 직접 POST할 수 없는 외부 API를
    우회하기 위한 용도 - 캐시/플레이리스트 재작성 없이 응답을 그대로 통과시킨다."""
    limit = PROXY_POST_BODY_MAX_BYTES
    if request.content_length is not None and request.content_length > limit:
        return _error_response('request_body_too_large', 413)
    body = request.stream.read(limit + 1)
    if len(body) > limit:
        return _error_response('request_body_too_large', 413)

    extra_headers = {}
    content_type = request.headers.get('Content-Type')
    if content_type:
        extra_headers['Content-Type'] = content_type

    try:
        upstream = fetch_with_redirect_revalidation(
            url, patterns, method='POST', extra_headers=extra_headers, data=body,
        )
    except SSRFBlockedError as e:
        return _error_response(e.reason, host=e.host)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)

    try:
        resp_body = read_capped(upstream, PROXY_POST_RESPONSE_MAX_BYTES)
        status_code = upstream.status_code
        resp_content_type = upstream.headers.get('Content-Type', 'application/octet-stream')
    except SSRFBlockedError as error:
        return _error_response(error.reason, 413)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)
    finally:
        upstream.close()

    resp = Response(resp_body, status=status_code, content_type=resp_content_type)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# ─────────────────────────────── 화이트리스트 CRUD ───────────────────────────────

@plugin_webview_bp.route('/api/webview/whitelist', methods=['GET'])
@admin_required
def get_whitelist():
    try:
        domains = DomainWhitelistService.get_whitelist()
    except Exception as error:
        return _allowlist_unavailable(error)
    return jsonify(success=True, domains=domains)


@plugin_webview_bp.route('/api/webview/check', methods=['GET'])
@login_required
def check_external_url():
    host = extract_host_from_url(request.args.get('url', ''))
    if not host:
        return _error_response('invalid_url', 400)
    try:
        allowed = DomainWhitelistService.is_host_whitelisted(host)
    except Exception as error:
        return _allowlist_unavailable(error)
    response = jsonify(success=True, allowed=allowed)
    response.headers['Cache-Control'] = 'no-store'
    return response


def _domain_parameter(fallback):
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return None, request_rejection(400, 'expected_json_object', 'api.expected_json_object')
        domain = payload.get('domain') or fallback
    else:
        domain = fallback
    if not isinstance(domain, str) or not domain.strip():
        return None, _input_error('domain_required')
    return domain.strip(), None


@plugin_webview_bp.route('/api/webview/whitelist', methods=['POST'])
@admin_required
def add_whitelist_domain():
    domain, rejection = _domain_parameter(request.form.get('domain'))
    if rejection is not None:
        return rejection
    try:
        ok, reason = DomainWhitelistService.add_domain(domain)
        if not ok:
            return _input_error(reason)
        return jsonify(success=True, domains=DomainWhitelistService.get_whitelist())
    except Exception as error:
        return _allowlist_unavailable(error)


@plugin_webview_bp.route('/api/webview/whitelist', methods=['DELETE'])
@admin_required
def remove_whitelist_domain():
    domain, rejection = _domain_parameter(request.args.get('domain'))
    if rejection is not None:
        return rejection
    try:
        DomainWhitelistService.remove_domain(domain)
        return jsonify(success=True, domains=DomainWhitelistService.get_whitelist())
    except Exception as error:
        return _allowlist_unavailable(error)


# ─────────────────────────────── 웹뷰 프록시 ───────────────────────────────

@plugin_webview_bp.route('/api/webview/proxy', methods=['GET', 'POST'])
@login_required
def webview_proxy():
    url = request.args.get('url')
    if not url:
        return _input_error('url_required')

    try:
        patterns = DomainWhitelistService.get_patterns()
    except Exception as error:
        return _allowlist_unavailable(error)
    host = extract_host_from_url(url)
    if not host:
        return _error_response('invalid_url', 400)

    # DRM 라이선스 요청 등 바디가 있는 POST는 웹뷰 페이지 렌더링(HTML <base> 태그 주입 등)과
    # 성격이 완전히 달라서 별도 분기로 처리한다 - 캡/에러코드도 전용으로 분리(_relay_post_body).
    if request.method == 'POST':
        return _relay_post_body(url, patterns)

    try:
        upstream = fetch_with_redirect_revalidation(url, patterns, method='GET')
    except SSRFBlockedError as e:
        return _error_response(e.reason, host=e.host)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)

    try:
        body = read_capped(upstream, WEBVIEW_MAX_BYTES)
        status_code = upstream.status_code
        content_type = upstream.headers.get('Content-Type', 'text/html; charset=utf-8')
        final_url = upstream.url
        encoding = upstream.encoding
    except SSRFBlockedError as error:
        return _error_response(error.reason, 413)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)
    finally:
        upstream.close()

    if content_type.split(';')[0].strip().lower() == 'text/html':
        body = _inject_base_tag(body, encoding, final_url or url)
        content_type = 'text/html; charset=utf-8'

    response = Response(body, status=status_code, content_type=content_type)
    # 업스트림 헤더는 content_type 외에는 넘기지 않는다 (임베드를 막는 헤더/쿠키 차단이 목적).
    return response


# ─────────────────────────────── HLS(라이브 스트림) 프록시 ───────────────────────────────
# webview_proxy는 응답 전체를 메모리에 캡(15MB)해서 읽는 방식이라 실시간 방송 스트림에는
# 못 쓴다. HLS는 플레이리스트(.m3u8) 안에 세그먼트(.ts) URL이 나열되어 있고, 플레이어(hls.js
# 등)가 그 URL들을 직접 다시 요청하는 구조라, mixed-content(https 페이지 → http 스트림)를
# 피하려면 플레이리스트 자체를 원본 fetch 후 안의 URL들을 전부 이 프록시 경유로 재작성하고,
# 세그먼트 요청은 버퍼링 없이 그대로 스트리밍 pass-through 해야 한다.

HLS_PLAYLIST_MAX_BYTES = 2 * 1024 * 1024  # 2MB — 플레이리스트 텍스트 캡 (세그먼트는 미적용)
HLS_STREAM_CHUNK_SIZE = 65536

_HLS_PLAYLIST_CONTENT_TYPES = {
    'application/vnd.apple.mpegurl', 'application/x-mpegurl',
    'audio/mpegurl', 'audio/x-mpegurl',
}
_HLS_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def _rewrite_hls_playlist(text, base_url, proxy_path):
    def to_proxy(raw_url):
        abs_url = urljoin(base_url, raw_url.strip())
        return f"{proxy_path}?url={quote(abs_url, safe='')}"

    def replace_uri_attr(m):
        return f'URI="{to_proxy(m.group(1))}"'

    out_lines = []
    for line in text.splitlines():
        if line.startswith('#'):
            # EXT-X-KEY / EXT-X-MAP / EXT-X-MEDIA 등에 실린 URI="..." 속성도 프록시로 재작성
            out_lines.append(_HLS_URI_ATTR_RE.sub(replace_uri_attr, line))
        elif line.strip():
            # 주석이 아닌 줄은 세그먼트 또는 하위 플레이리스트(멀티 화질) URL
            out_lines.append(to_proxy(line))
        else:
            out_lines.append(line)
    return '\n'.join(out_lines)


@plugin_webview_bp.route('/api/webview/hls-proxy', methods=['GET', 'POST'])
@login_required
def hls_proxy():
    url = request.args.get('url')
    if not url:
        return _input_error('url_required')

    try:
        patterns = DomainWhitelistService.get_patterns()
    except Exception as error:
        return _allowlist_unavailable(error)
    host = extract_host_from_url(url)
    if not host:
        return _error_response('invalid_url', 400)

    # DRM 라이선스 요청 등 바디가 있는 POST는 세그먼트 스트리밍/플레이리스트 재작성과
    # 성격이 완전히 달라서 별도 분기로 처리한다 - 응답을 그대로(캐시/재작성 없이) 릴레이한다.
    if request.method == 'POST':
        return _relay_post_body(url, patterns)

    extra_headers = {}
    range_header = request.headers.get('Range')
    if range_header:
        extra_headers['Range'] = range_header

    try:
        upstream = fetch_with_redirect_revalidation(url, patterns, method='GET', extra_headers=extra_headers)
    except SSRFBlockedError as e:
        return _error_response(e.reason, host=e.host)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)

    content_type = (upstream.headers.get('Content-Type') or '').split(';')[0].strip().lower()
    final_url = upstream.url or url
    is_playlist = (
        content_type in _HLS_PLAYLIST_CONTENT_TYPES
        or final_url.lower().split('?')[0].endswith('.m3u8')
    )

    if is_playlist:
        try:
            body = read_capped(upstream, HLS_PLAYLIST_MAX_BYTES)
            status_code = upstream.status_code
        except SSRFBlockedError as error:
            return _error_response(error.reason, 413)
        except Exception as error:
            return _error_response('fetch_failed', 502, cause=error)
        finally:
            upstream.close()

        text = body.decode('utf-8', errors='replace')
        rewritten = _rewrite_hls_playlist(text, final_url, url_for(request.endpoint))
        resp = Response(rewritten, status=status_code, content_type='application/vnd.apple.mpegurl')
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=HLS_STREAM_CHUNK_SIZE):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    resp = Response(
        stream_with_context(generate()),
        status=upstream.status_code,
        content_type=upstream.headers.get('Content-Type', 'application/octet-stream'),
    )
    resp.headers['Cache-Control'] = 'no-store'
    for hop_header in ('Content-Range', 'Accept-Ranges', 'Content-Length'):
        value = upstream.headers.get(hop_header)
        if value:
            resp.headers[hop_header] = value
    return resp


# ─────────────────────────────── 외부 이미지(로고/아이콘) 캐시 프록시 ───────────────────────────────
# 방송사 로고처럼 소스마다 도메인이 제각각인 외부 이미지는 화이트리스트 등록을 요구하면
# 실사용이 불가능하다. 대신 매 요청마다 원본을 다시 받아오지 않도록 최초 1회만 WebP로
# 로컬 캐싱하고(services/ssrf_guard.py로 사설 IP만 차단), 이후에는 로컬 파일을 그대로 서빙한다.

@plugin_webview_bp.route('/api/webview/logo-cache', methods=['GET'])
@login_required
def logo_cache_proxy():
    url = request.args.get('url')
    if not url:
        return _input_error('url_required')

    from utils.cover_helper import get_or_cache_external_image_webp
    cache_path = get_or_cache_external_image_webp(url, 'plugin_logo')
    if not cache_path:
        return _error_response('fetch_failed', 502, message_key='api.webview.logo_fetch_failed')

    from api.stream import send_cached_cover_file
    return send_cached_cover_file(cache_path)


class _DocumentBase(HTMLParser):
    """Locate the head and the first declared base URL without reserializing the document."""

    def __init__(self):
        super().__init__()
        self.insertion = ((1, 0), 0)
        self.href = None
        self.finished = False

    def handle_decl(self, decl):
        if not self.finished and decl.lower().startswith('doctype '):
            self.insertion = (self.getpos(), len(decl) + 3)

    def handle_starttag(self, tag, attrs):
        if self.finished:
            return
        if tag in ('html', 'head'):
            self.insertion = (self.getpos(), len(self.get_starttag_text()))
        elif tag == 'base':
            self.href = next((value for name, value in attrs if name == 'href'), None)
            self.finished = self.href is not None
        elif tag == 'body':
            self.finished = True

    def handle_endtag(self, tag):
        if tag == 'head':
            self.finished = True


def _inject_base_tag(body, encoding, base_url):
    """Resolve relative resources as a browser would at the final upstream URL."""
    try:
        html_text = body.decode(encoding or 'utf-8', errors='replace')
    except LookupError:
        html_text = body.decode('utf-8', errors='replace')

    head = _DocumentBase()
    try:
        for start in range(0, len(html_text), 16384):
            head.feed(html_text[start:start + 16384])
            if head.finished:
                break
    except (AssertionError, ValueError):
        # Keep displaying imperfect HTML with its original response URL.
        pass

    href = urlsplit(base_url)._replace(fragment='').geturl()
    if head.href:
        try:
            declared = urljoin(href, head.href.strip())
            if urlsplit(declared).scheme in ('http', 'https'):
                href = declared
        except ValueError:
            pass

    (line, column), tag_length = head.insertion
    offset = 0
    for _ in range(line - 1):
        offset = html_text.index('\\n', offset) + 1
    offset += column + tag_length
    tag = f'<base href="{escape(href, quote=True)}">'
    return (html_text[:offset] + tag + html_text[offset:]).encode('utf-8')


# ─────────────────────────────── 라이브러리로 다운로드 ───────────────────────────────

_FILENAME_UNSAFE_RE = re.compile(r'[\\/\x00-\x1f:*?"<>|]')


def _sanitize_filename(name, fallback='download'):
    name = os.path.basename(str(name or '').strip())
    name = _FILENAME_UNSAFE_RE.sub('_', name).strip(' .')
    if not name:
        name = fallback
    return name[:200]


def _filename_from_content_disposition(header_value):
    if not header_value:
        return None
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', header_value, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return None


def _save_download(upstream, directory, filename):
    base, extension = os.path.splitext(filename)
    for attempt in count():
        name = filename if attempt == 0 else f'{base}_{attempt}{extension}'
        destination = os.path.join(directory, name)
        try:
            write_capped_to_file(upstream, destination, DOWNLOAD_MAX_BYTES)
        except DownloadDestinationExists:
            continue
        return destination


def _first_local_root(physical_path):
    roots = [p.strip() for p in str(physical_path or '').replace('\r', '').split('\n') if p.strip()]
    for root in roots:
        if not is_gdrive_url(root) and os.path.isdir(root):
            return root
    return None


@plugin_webview_bp.route('/api/webview/download', methods=['POST'])
@login_required
def download_to_library():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    url = data.get('url')
    if not isinstance(url, str) or not url.strip() or data.get('library_id') is None:
        return _input_error('download_request_required')
    url = url.strip()
    db_type = data.get('db_type', 'general')
    if db_type is None or db_type == '':
        db_type = 'general'
    if not isinstance(db_type, str) or db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    try:
        library_id = integer(data['library_id'])
    except ReaderInput:
        return _input_error('download_library_invalid')

    try:
        lib_info = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib_info:
            return _input_error('download_library_missing', 404)
        permitted = CategoryRepository.check_user_category_access(db_type, session['user_id'], library_id)
    except LibraryAccessUnavailable:
        raise
    except Exception as error:
        return failure_response(error, 503, 'download_library_unavailable', 'api.webview.download_library_unavailable')
    if not permitted:
        return _input_error('download_library_forbidden', 403)

    try:
        patterns = DomainWhitelistService.get_patterns()
    except Exception as error:
        return _allowlist_unavailable(error)
    host = extract_host_from_url(url)
    if not host:
        return _error_response('invalid_url', 400)

    dest_dir = _first_local_root(lib_info.get('physical_path'))
    if not dest_dir:
        return _input_error('download_library_not_local')

    try:
        upstream = fetch_with_redirect_revalidation(url, patterns, method='GET')
    except SSRFBlockedError as e:
        return _error_response(e.reason, host=e.host)
    except Exception as error:
        return _error_response('fetch_failed', 502, cause=error)

    try:
        if not 200 <= upstream.status_code < 300:
            return _error_response('download_upstream_status', 502)
        cd_name = _filename_from_content_disposition(upstream.headers.get('Content-Disposition'))
        final_name = os.path.basename(urlsplit(getattr(upstream, 'url', None) or '').path)
        url_name = final_name or os.path.basename(urlsplit(url).path)
        raw_name = cd_name or url_name or f"download_{int(time.time())}"
        filename = _sanitize_filename(raw_name)
        if not os.path.splitext(filename)[1] and cd_name is None and url_name and '.' in url_name:
            filename = _sanitize_filename(url_name)

        dest_path = _save_download(upstream, dest_dir, filename)
    except SSRFBlockedError as error:
        return _error_response(error.reason, 413)
    except Exception as error:
        return failure_response(error, 500, 'download_write_failed', 'api.webview.download_write_failed')
    finally:
        upstream.close()

    from tools.scanner.tasks import SUPPORTED_FORMATS
    ext = os.path.splitext(dest_path)[1].lower()
    imported_as_book = ext in SUPPORTED_FORMATS

    result = {
        'success': True,
        'filename': os.path.basename(dest_path),
        'imported_as_book': imported_as_book,
    }
    if not imported_as_book:
        result['warning'] = 'unsupported_format'
        return jsonify(result)

    try:
        from database import get_db_path
        from tools.scanner.core import scan_library_path
        from services.scan_refresh_service import track_direct_scan
        # dest_path is always a unique newly downloaded file; keep existing files incremental.
        with track_direct_scan(db_type, library_id, dest_path):
            scan_library_path(get_db_path(db_type), library_id, dest_path, force=False)
    except Exception as error:
        warning = failure_details(error, 'download_scan_failed', 'api.webview.download_scan_failed')
        result.update(scan_error=warning['error'], scan_error_id=warning['error_id'])
        return protect_reference(jsonify(result), warning['error_id'])

    return jsonify(result)
