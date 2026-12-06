# -*- coding: utf-8 -*-
"""
stream.py – 만화/TXT/PDF 스트리밍 및 커버 이미지 서빙 라우터 (Controller Layer)
"""
import os
import re
import mimetypes
import urllib.parse
from pathlib import Path
from flask import Blueprint, request, Response, jsonify, send_file, session, g
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from services.reading_progress_service import ReadingProgressService
from services.stream_service import StreamService
from api.reader_requests import (BOOK_KINDS, MEDIA_KINDS, ReaderInput, edition_ids, id_list, integer, progress_values,
                                 selected_book, selected_scope, unavailable, web_reader)
from api.auth import login_required, check_adult_permission, check_book_rating_permission, admin_required
from utils.http_errors import failure_response, request_rejection
from utils.safe_file_response import stream_file_safely
from utils.i18n import _t
import database
import hashlib

stream_bp = Blueprint('media_stream', __name__)


@stream_bp.before_app_request
def _guard_progress_mutations():
    """Serialize progress writes with category moves and deletion cleanup."""
    if request.method != 'POST' or 'user_id' not in session:
        return
    blueprint = (request.blueprint or '').rsplit('.', 1)[-1]
    handler = (request.endpoint or '').rsplit('.', 1)[-1]
    media_handlers = {
        'save_viewer_progress', 'mark_book_as_read',
        'mark_book_as_unread', 'mark_series_as_completed',
    }
    audiovisual = {
        ('audiobook_api', 'audiobook_progress_api'),
        ('video_api', 'video_progress_api'),
    }
    if not ((blueprint == 'media_stream' and handler in media_handlers)
            or (blueprint, handler) in audiovisual):
        return

    from utils.category_operation_lock import operation_guard
    guard = operation_guard()
    try:
        guard.__enter__()
    except TimeoutError:
        return jsonify(success=False, error='카테고리 정리 작업 중입니다. 잠시 후 다시 시도해 주세요.'), 503
    g.category_progress_guard = guard


@stream_bp.teardown_app_request
def _release_progress_mutation_guard(error):
    guard = g.pop('category_progress_guard', None)
    if guard is not None:
        guard.__exit__(type(error) if error else None, error,
                       error.__traceback__ if error else None)


BASE_DIR  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from services.cover_storage_service import get_covers_dir


def _seed_default_boss_key_image():
    """보스키(Alt+Q) 위장 화면 이미지를 covers/ 아래로 최초 1회 복사한다.
    covers/ 는 사용자 볼륨(git 비추적)이라, 이후 사용자가 같은 파일명으로
    직접 덮어쓰면 UI 없이도 위장 화면 이미지를 임의로 교체할 수 있다."""
    dest = os.path.join(get_covers_dir(), 'fake_screen.png')
    if os.path.exists(dest):
        return
    src = os.path.join(BASE_DIR, 'static', 'images', 'fake_screen.png')
    if not os.path.exists(src):
        return
    try:
        import shutil
        shutil.copyfile(src, dest)
    except Exception as e:
        print(f"[Boss-Key] Failed to seed default fake_screen.png: {e}")


_seed_default_boss_key_image()


def _hash_string(value):
    text = str(value or '')
    h = 2166136261
    for ch in text:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def _escape_xml(value):
    return str(value or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;').replace("'", '&apos;')


def _split_title_lines(title, max_chars=9, max_lines=3):
    chars = list(str(title or '').strip() or 'Untitled')
    lines = []
    idx = 0
    while idx < len(chars) and len(lines) < max_lines:
        lines.append(''.join(chars[idx:idx + max_chars]))
        idx += max_chars
    if idx < len(chars) and lines:
        last = lines[-1]
        lines[-1] = f"{last[:-1]}…" if len(last) > 1 else '…'
    return lines


def _format_cover_label(file_format):
    key = str(file_format or 'text').lower()
    if key in ('zip', 'cbz', 'comic'):
        return 'COMIC'
    if key in ('imgdir', 'img'):
        return 'IMG'
    if key == 'epub':
        return 'EPUB'
    if key == 'pdf':
        return 'PDF'
    if key in ('audiobook', 'audio'):
        return 'AUDIO'
    if key == 'video':
        return 'VIDEO'
    return 'TEXT'


def _build_landscape_video_fallback_svg(title, bg_start, bg_end, border, line, accent):
    lines = _split_title_lines(title, max_chars=13, max_lines=2)
    y_start = 214 if len(lines) == 1 else 196
    line_gap = 40
    lines_svg = ''.join(
        f'<text x="320" y="{y_start + i * line_gap}" text-anchor="middle" fill="#f8fafc" font-family="Noto Sans KR, Pretendard, sans-serif" font-size="32" font-weight="700">{_escape_xml(line)}</text>'
        for i, line in enumerate(lines)
    )
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360" role="img" aria-label="{_escape_xml(title)}">
  <defs><linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="{bg_start}" /><stop offset="100%" stop-color="{bg_end}" /></linearGradient></defs>
  <rect width="640" height="360" rx="18" fill="url(#bg)" />
  <polygon points="572,0 640,0 640,40" fill="{accent}" opacity="0.9" />
  <rect x="22" y="20" width="596" height="320" rx="12" fill="none" stroke="{border}" stroke-width="3" opacity="0.95" />
  <circle cx="320" cy="128" r="38" fill="none" stroke="{line}" stroke-width="3" opacity="0.92" />
  <polygon points="308,110 308,146 340,128" fill="{line}" opacity="0.95" />
  {lines_svg}
  <text x="320" y="308" text-anchor="middle" fill="#dbe3ea" font-family="monospace" font-size="22" letter-spacing="4" opacity="0.88">VIDEO</text>
</svg>'''


def _build_fallback_svg(title, file_format='text', seed=''):
    themes = [
        ('#13253a', '#0b1828', '#79c2ff', '#a7dcff', '#82d9b1'),
        ('#2b1f3a', '#15142a', '#b79bff', '#cab9ff', '#ffd06e'),
        ('#3a231e', '#1f1516', '#ffaf8f', '#ffc5ab', '#ffd66e'),
        ('#1b2f3a', '#101924', '#8dd3ff', '#b7e6ff', '#f8d878'),
        ('#3a311d', '#1f1a12', '#dfc37e', '#f1dcab', '#8cd0ff'),
        ('#22263a', '#121625', '#9ea8ff', '#c0c7ff', '#a4e3b0'),
    ]
    ref = seed or title or 'Untitled'
    h = _hash_string(ref)
    bg_start, bg_end, border, line, accent = themes[h % len(themes)]
    label = _format_cover_label(file_format)

    # 영상 강좌 그리드는 CSS에서 16:9(object-fit: cover)로 표시되므로, 세로 420x600
    # 책 템플릿을 그대로 쓰면 위아래가 잘려나가 텅 빈 조각만 보인다 - 가로 전용 템플릿 사용
    if label == 'VIDEO':
        return _build_landscape_video_fallback_svg(title, bg_start, bg_end, border, line, accent)

    lines = _split_title_lines(title)
    y_start = 250 if len(lines) == 1 else 222 if len(lines) == 2 else 202
    line_gap = 48
    lines_svg = ''.join(
        f'<text x="210" y="{y_start + i * line_gap}" text-anchor="middle" fill="#f8fafc" font-family="Noto Sans KR, Pretendard, sans-serif" font-size="42" font-weight="700">{_escape_xml(line)}</text>'
        for i, line in enumerate(lines)
    )
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="420" height="600" viewBox="0 0 420 600" role="img" aria-label="{_escape_xml(title)}">
  <defs><linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="{bg_start}" /><stop offset="100%" stop-color="{bg_end}" /></linearGradient></defs>
  <rect width="420" height="600" rx="20" fill="url(#bg)" />
  <polygon points="366,0 420,0 420,54" fill="{accent}" opacity="0.9" />
  <rect x="28" y="22" width="364" height="556" rx="14" fill="none" stroke="{border}" stroke-width="3.2" opacity="0.95" />
  <rect x="48" y="52" width="324" height="4" rx="2" fill="{line}" opacity="0.92" />
  {lines_svg}
  <text x="210" y="500" text-anchor="middle" fill="#dbe3ea" font-family="monospace" font-size="28" letter-spacing="4" opacity="0.88">{label}</text>
</svg>'''

@stream_bp.route('/api/media/stream', methods=['GET'])
@login_required
def stream_comic_page():
    """만화책 ZIP/CBZ 실시간 이미지 추출 (RAM 캐시 + Prefetch 적용, 읽기 전용)"""
    db_type  = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id  = session.get('user_id', 1)
    role     = session.get('role')
    book_id  = request.args.get('book_id')
    page_idx = int(request.args.get('page_idx', 0))

    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    try:
        book_id = int(book_id)
    except (ValueError, TypeError):
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path, file_format = StreamService.get_book_file_info(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    # Browser viewers own their rolling cache window. Avoid starting a second
    # server-side prefetch fan-out for every page requested by that window.
    client_buffered = request.args.get('viewer_buffer') == '1'
    result = StreamService.extract_page(file_path, page_idx, db_type=db_type,
                                        book_id=book_id, is_prefetch=client_buffered)
    if result is None:
        return jsonify({'error': _t('api.err_extract_page')}), 400

    img_data, mime_type = result

    res = Response(img_data, mimetype=mime_type)
    res.headers['Cache-Control'] = 'private, no-store'
    return res

def _reader_content_error(error):
    if isinstance(error, FileNotFoundError) or error == 'File not found':
        return request_rejection(404, 'reader_file_not_found', 'api.err_file_not_found')
    if error == 'Resource not found':
        return request_rejection(404, 'epub_resource_not_found', 'api.err_epub_resource_not_found')
    if error == 'Chapter index out of range':
        return request_rejection(400, 'epub_chapter_invalid', 'api.err_epub_chapter_invalid')
    # Older service adapters return diagnostic strings that may contain storage details.
    cause = error if isinstance(error, Exception) else RuntimeError()
    return failure_response(cause, 500, 'reader_content_failed', 'api.err_reader_content_failed')


@stream_bp.route('/api/media/txt', methods=['GET'])
@login_required
def get_txt_content():
    """소설·TXT 파일 UTF-8 서빙 (CP949/EUC-KR 자동 변환)"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    try:
        content, error = StreamService.get_txt_content(file_path)
    except OSError as error:
        return _reader_content_error(error)
    if error:
        return _reader_content_error(error)

    return Response(content, mimetype='text/plain; charset=utf-8')

@stream_bp.route('/api/media/epub', methods=['GET'])
@login_required
def get_epub_content():
    """EPUB 파일 파싱 후 정제된 텍스트/HTML 반환"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    data, error = StreamService.get_epub_content(file_path, book_id, db_type)
    if error:
        return _reader_content_error(error)

    return jsonify(data)

@stream_bp.route('/api/media/epub/meta', methods=['GET'])
@login_required
def get_epub_meta_api():
    """EPUB 초고속 메타데이터(제목, TOC 목차, total_chapters) 반환"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    data, error = StreamService.get_epub_meta(file_path, book_id, db_type)
    if error:
        return _reader_content_error(error)

    return jsonify(data)

@stream_bp.route('/api/media/epub/chapter', methods=['GET'])
@login_required
def get_epub_chapter_api():
    """EPUB 단일 챕터(chapter_idx) 텍스트/HTML 전용 스트리밍 반환"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400
    try:
        chapter_idx = integer(request.args.get('chapter_idx', 0), minimum=0, key='api.err_epub_chapter_invalid')
    except ReaderInput as error:
        return request_rejection(error.status, 'epub_chapter_invalid', error.key)

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    data, error = StreamService.get_epub_chapter(file_path, book_id, db_type, chapter_idx)
    if error:
        return _reader_content_error(error)

    return jsonify(data)

@stream_bp.route('/api/media/epub/chapters', methods=['GET'])
@login_required
def get_epub_chapters_batch_api():
    """EPUB 여러 챕터를 한 번의 zip open으로 묶어서 반환 (뷰어 프리페치 전용).
    개별 챕터 엔드포인트를 프리페치 반경만큼 동시 호출하면 서버에서 같은 zip 파일을
    그만큼 반복해서 여는 문제가 있어, 반경 전체를 한 요청으로 묶기 위해 추가."""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    raw_indices = request.args.get('chapter_idx', '')
    try:
        indices = [int(x) for x in raw_indices.split(',') if x.strip() != '']
    except ValueError:
        return request_rejection(400, 'epub_chapter_list_invalid', 'api.err_epub_chapter_list_invalid')
    if not indices:
        return request_rejection(400, 'epub_chapter_list_invalid', 'api.err_epub_chapter_list_invalid')

    # 프리페치 반경 기준으로 넉넉한 상한을 두어 과도한 배치 요청 남용을 방지
    MAX_BATCH_SIZE = 40
    if len(indices) > MAX_BATCH_SIZE:
        indices = indices[:MAX_BATCH_SIZE]

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    chapters, error = StreamService.get_epub_chapters_batch(file_path, book_id, db_type, indices)
    if error:
        return _reader_content_error(error)

    return jsonify({'success': True, 'chapters': chapters})

@stream_bp.route('/api/media/epub-image', methods=['GET'])
@login_required
def get_epub_image():
    """EPUB 파일 내부의 특정 이미지 서빙"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    resource_path = request.args.get('path')
    if not book_id or not resource_path:
        return jsonify({'error': 'book_id and path are required'}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    try:
        data, mime, error = StreamService.extract_epub_resource(file_path, resource_path)
    except OSError as error:
        return _reader_content_error(error)
    if error:
        return _reader_content_error(error)

    from utils.safe_media import book_resource_response
    return book_resource_response(data, mime)

@stream_bp.route('/api/media/pdf', methods=['GET'])
@login_required
def get_pdf_range():
    """대용량 PDF HTTP Range Requests 지원"""
    db_type = request.args.get('db_type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    role = session.get('role')
    book_id = request.args.get('book_id')
    if not book_id:
        return jsonify({'error': _t('api.err_book_id_required')}), 400

    if not check_book_rating_permission(db_type, book_id):
        return jsonify({'success': False, 'error': _t('api.err_no_rating_access')}), 403

    file_path = StreamService.get_file_path(db_type, book_id, user_id=user_id, role=role)
    if not file_path:
        return jsonify({'error': _t('api.err_book_not_found')}), 404

    if not os.path.exists(file_path):
        return _reader_content_error(FileNotFoundError())

    # 파일 확장자에 맞는 mime-type 결정 (OS별 mimetypes 모듈 누락 대비 하드코딩 매핑 우선 적용)
    _, ext = os.path.splitext(file_path)
    ext = ext.lower()
    if ext == '.epub':
        mime = 'application/epub+zip'
    elif ext == '.pdf':
        mime = 'application/pdf'
    elif ext == '.txt':
        mime = 'text/plain'
    else:
        mime, _ = mimetypes.guess_type(file_path)
        mime = mime or 'application/octet-stream'

    try:
        response = stream_file_safely(file_path, mimetype=mime, range_header=request.headers.get('Range'))
    except RequestedRangeNotSatisfiable as error:
        response = request_rejection(416, 'pdf_range_invalid', 'api.err_pdf_range')
        if error.length is not None:
            response.headers['Content-Range'] = f'bytes */{error.length}'
        return response
    except OSError as error:
        return _reader_content_error(error)

    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _opds_uploaded_thumbnail(path):
    """Called after owner checks. Only a requested cover is decoded, never an entire feed."""
    from utils.opds_thumbnail import jpeg_thumbnail

    default = Path(BASE_DIR) / 'static/images/default_cover.jpg'
    with path.open('rb') as source:
        stat = os.fstat(source.fileno())
        # Couple the validator to the opened file and recipe, independent of the web original.
        key = f"opds-jpeg-384-v1:{path}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"
        tag = hashlib.sha256(key.encode()).hexdigest()
        if request.if_none_match.contains_weak(tag):
            response = Response(status=304)
            response.set_etag(tag, weak=True)
            return response
        image = jpeg_thumbnail(source, stat.st_size)
        if image is not None:
            response = Response(image, mimetype='image/jpeg')
            response.set_etag(tag, weak=True)
            return response
    # Too large, unsupported or damaged: provide the packaged cover using its own validator.
    return send_file(default, mimetype='image/jpeg', conditional=True)


def _read_uploaded_cover(ref, resolve_owner=None, *, thumbnail=False, scanned=None):
    from api.opds_common.auth import current_opds_account, unauthorized_response
    from repositories.opds_visibility import book_file
    from services.content_rating_service import ContentRatingService, get_user_content_rating_max
    from flask import after_this_request

    @after_this_request
    def private_cover(response):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        response.vary.add('Authorization')
        return response

    def missing():
        return jsonify(error=_t('api.err_cover_not_found')), 404

    account = current_opds_account()
    if not account:
        return unauthorized_response('BookOasis')
    try:
        owner = resolve_owner(ref) if resolve_owner else None
        if owner:
            kind, book_id, relative = owner
            if kind == 'adult' and (not account['has_adult_access'] or
                                    (request.authorization and account['role'] != 'admin')):
                return missing()
            if not book_file(kind, book_id, account['id']):
                return missing()
            if not ContentRatingService.can_view_book(kind, book_id, get_user_content_rating_max(account)):
                return missing()
        elif scanned is not None:
            from services.scanned_artwork import allowed_scanned_ref, reference
            if not reference(ref):
                return missing()
            relative = Path(ref)
            root = Path(get_covers_dir()).resolve()
            candidate = root / relative
            if candidate.resolve() != candidate or not candidate.is_file():
                return missing()
            allowed = allowed_scanned_ref(ref, account, basic=bool(request.authorization), **scanned)
            if allowed is None:
                return send_file(Path(BASE_DIR) / 'static/images/default_cover.jpg', mimetype='image/jpeg', conditional=True)
            if not allowed:
                return missing()
        else:
            return missing()
    except Exception:
        from api.auth import _auth_read_unavailable
        return _auth_read_unavailable()
    root = Path(get_covers_dir()).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return missing()
    if thumbnail:
        try:
            return _opds_uploaded_thumbnail(path)
        except FileNotFoundError:
            return missing()
    mime = None
    if relative.suffix.lower() in ('.jpg', '.jpeg') and (scanned is not None or relative.parts[0].isdigit()):
        # Older versions saved original bytes under a .jpg extension, including PNGs.
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(path) as image:
                mime = Image.MIME.get(image.format)
        except (OSError, UnidentifiedImageError, ValueError):
            return missing()
        if mime not in ('image/jpeg', 'image/png', 'image/webp', 'image/gif'):
            return missing()
    return send_cached_cover_file(path, mimetype=mime)


@stream_bp.route('/api/media/covers/<int:library_id>/<filename>')
def legacy_uploaded_cover(library_id, filename):
    from services.book_cover_uploads import old_cover_owner
    return _read_uploaded_cover(f'{library_id}/{filename}', old_cover_owner, scanned={'unbound_only': True})


@stream_bp.route('/opds/artwork/<path:ref>/thumbnail.jpg')
def opds_uploaded_artwork(ref):
    from services.book_cover_uploads import NEW_REF, new_cover_owner, old_cover_owner
    if ref.startswith('scanned/'):
        parts = ref.split('/', 4)
        if len(parts) == 5 and re.fullmatch('[1-9][0-9]*', parts[2]):
            _, kind, book_id, role, image = parts
            return _read_uploaded_cover(image, thumbnail=True,
                                        scanned={'kind':kind,'book_id':int(book_id),'role':role})
    resolver = new_cover_owner if NEW_REF.fullmatch(ref) else old_cover_owner
    return _read_uploaded_cover(ref, resolver, thumbnail=True)


@stream_bp.route('/covers/scanned/<kind>/<int:book_id>/<role>/<path:ref>')
def scanned_book_artwork(kind, book_id, role, ref):
    return _read_uploaded_cover(ref, scanned={'kind':kind,'book_id':book_id,'role':role})


@stream_bp.route('/covers/<path:filename>', methods=['GET'])
def get_cover_image(filename):
    from services.book_cover_uploads import HIDDEN_DIR, NEW_REF, OLD_REF, new_cover_owner, old_cover_owner
    from services.scanned_artwork import reference
    from utils.cover_helper import is_poster_cache_marker

    root = Path(get_covers_dir()).resolve()
    names = tuple(dict.fromkeys((filename, urllib.parse.unquote(filename))))
    for name in names:
        path = (root / name.lstrip('/\\')).resolve()
        if not path.is_relative_to(root):
            continue
        ref = path.relative_to(root).as_posix()
        if ref.split('/', 1)[0] == HIDDEN_DIR:
            break
        if NEW_REF.fullmatch(ref):
            return _read_uploaded_cover(ref, new_cover_owner)
        if OLD_REF.fullmatch(ref):
            return _read_uploaded_cover(ref, old_cover_owner, scanned={'unbound_only': True})
        if reference(ref):
            if len(names) > 1 and name == names[0] and not path.is_file():
                continue
            return _read_uploaded_cover(ref, scanned={})
        if is_poster_cache_marker(path.relative_to(root)):
            continue
        if path.is_file():
            return send_cached_cover_file(path)
    return jsonify(error=_t('api.err_cover_not_found')), 404


def send_cached_cover_file(path, mimetype=None):
    """로컬 커버 파일을 ETag/Cache-Control(1일)과 함께 서빙 (304 빠른 반환 지원).
    /covers/<filename> 라우트뿐 아니라 오디오북/영상 강좌 포스터 캐시 서빙에도 공용으로 쓰인다."""
    from utils.cover_helper import cached_cover_mime
    path = Path(path)
    stat = path.stat()
    etag_source = f"{path}:{stat.st_mtime_ns}:{stat.st_size}"
    etag_val = hashlib.md5(etag_source.encode('utf-8')).hexdigest()[:16]
    if_none_match = request.headers.get('If-None-Match')
    if if_none_match and (if_none_match == etag_val or if_none_match == f'"{etag_val}"'):
        res = Response(status=304)
        res.headers['Cache-Control'] = 'private, no-cache'
        res.headers['ETag'] = f'"{etag_val}"'
        return res

    res = send_file(path, mimetype=mimetype or cached_cover_mime(path), conditional=False)
    res.headers['Cache-Control'] = 'private, no-cache'
    res.headers['ETag'] = f'"{etag_val}"'
    return res



@stream_bp.route('/covers/fallback', methods=['GET'])
def get_fallback_cover_image():
    """커버 누락 시 제목 기반 SVG 커버를 동적으로 생성하여 반환"""
    title = (request.args.get('title') or 'Untitled').strip()
    file_format = (request.args.get('format') or 'text').strip()
    seed = (request.args.get('seed') or '').strip()

    svg = _build_fallback_svg(title, file_format, seed)
    res = Response(svg, mimetype='image/svg+xml')
    res.headers['Cache-Control'] = 'public, max-age=86400'
    res.set_etag(str(_hash_string(f"{title}|{file_format}|{seed}")))
    return res



@stream_bp.route('/api/media/cache/stats', methods=['GET'])
@admin_required
def cache_stats():
    """RAM 캐시 사용량 모니터링"""
    from utils.stream_cache import image_cache, zip_cache, namelist_cache
    from services import series_service
    return jsonify({
        'success'              : True,
        'worker_pid'           : os.getpid(),
        'list_caches'          : {
            name: getattr(series_service, attr).stats()
            for name, attr in [('list', '_LIST_QUERY_CACHE'), ('jump', '_JUMP_INDEX_CACHE'),
                               ('all_books', '_ALL_BOOKS_CACHE'), ('totals', '_TOTALS_CACHE')]
        },
        'image_cache'          : image_cache.stats(),
        'zip_cache_count'      : len(zip_cache.cache),
        'namelist_cache_count' : len(namelist_cache.cache),
    })

@stream_bp.route('/api/media/fonts', methods=['GET'])
@login_required
def list_custom_fonts():
    """사용자 정의 폰트 디렉터리 스캔 및 목록 조회"""
    custom_fonts_dir = os.path.join(BASE_DIR, 'static', 'fonts', 'custom')
    if not os.path.exists(custom_fonts_dir):
        try:
            os.makedirs(custom_fonts_dir, exist_ok=True)
        except Exception as e:
            print(f"[Fonts API] Failed to create directory: {e}")
    
    fonts = []
    allowed_exts = {'.woff2', '.woff', '.ttf', '.otf'}
    if os.path.exists(custom_fonts_dir):
        for f in os.listdir(custom_fonts_dir):
            name, ext = os.path.splitext(f)
            if ext.lower() in allowed_exts:
                fonts.append({
                    'name': name,
                    'filename': f,
                    'url': f'/static/fonts/custom/{f}'
                })
    return jsonify({
        'success': True,
        'fonts': fonts
    })

@stream_bp.route('/api/media/progress', methods=['POST'])
@login_required
@web_reader(beacon=True)
def save_viewer_progress(kind, user_id, data):
    book_id, _ = selected_book(kind, user_id, data.get('book_id'))
    page, total, epub, urgent = progress_values(data)
    persisted = StreamService.record_progress(kind, book_id, page, total, user_id=user_id,
                                               epub_session=epub, flush_immediately=urgent)
    if urgent and not persisted:
        return unavailable(RuntimeError('progress flush'))
    return jsonify(success=True)


@stream_bp.route('/api/media/progress-state', methods=['GET'])
@login_required
@web_reader()
def get_viewer_progress_state(kind, user_id, data):
    book_id, _ = selected_book(kind, user_id, data.get('book_id'))
    state = StreamService.get_progress_state(kind, book_id, user_id=user_id)
    if not state:
        raise ReaderInput('api.err_book_not_found', 404)
    return jsonify(success=True, state=state)


@stream_bp.route('/api/media/unread', methods=['POST'])
@login_required
@web_reader(MEDIA_KINDS)
def mark_book_as_unread(kind, user_id, data):
    book_id, row = selected_book(kind, user_id, data.get('book_id'))
    scope = selected_scope(kind, book_id, row, data)
    # A media title identifies a single audiobook/video. Its tracks/episodes
    # share this parent. Equal titles in the same library are distinct items.
    context = {}
    if scope == 'series' and kind in BOOK_KINDS:
        context = dict(series_name=row['series_name'], library_id=row['library_id'])
    affected_book_ids = ReadingProgressService.mark_unread(
        kind, book_id, user_id=user_id, return_book_ids=True, **context
    )
    return jsonify(success=True, affected_count=len(affected_book_ids),
                   affected_book_ids=affected_book_ids, scope=scope)


@stream_bp.route('/api/media/read', methods=['POST'])
@login_required
@web_reader(BOOK_KINDS + ('audiobook',))
def mark_book_as_read(kind, user_id, data):
    book_id, row = selected_book(kind, user_id, data.get('book_id'))
    scope = selected_scope(kind, book_id, row, data)
    if scope == 'series' and kind in BOOK_KINDS:
        ids = edition_ids(kind, book_id, row)
        count = ReadingProgressService.mark_books_completed(kind, ids, user_id=user_id)
    else:
        count = ReadingProgressService.mark_read(kind, book_id, user_id=user_id)
    return jsonify(success=True, affected_count=count, scope=scope)


@stream_bp.route('/api/media/series/complete', methods=['POST'])
@login_required
@web_reader(BOOK_KINDS + ('audiobook',))
def mark_series_as_completed(kind, user_id, data):
    if kind == 'audiobook':
        from repositories.audiobook_repository import AudiobookRepository
        audiobook_id, _ = selected_book(kind, user_id, data.get('audiobook_id'))
        tracks = id_list(data.get('track_ids', []), empty=True)
        if tracks:
            owned = {r['id'] for r in AudiobookRepository.get_audiobook_tracks(audiobook_id)}
            if not owned.issuperset(tracks):
                raise ReaderInput('api.err_edition_context')
        count = ReadingProgressService.mark_audiobook_completed(audiobook_id, user_id=user_id, track_ids=tracks)
    else:
        ids = id_list(data.get('book_ids'))
        anchor, row = selected_book(kind, user_id, ids[0])
        if len(ids) > 1 and not set(edition_ids(kind, anchor, row)).issuperset(ids):
            raise ReaderInput('api.err_edition_context')
        count = ReadingProgressService.mark_books_completed(kind, ids, user_id=user_id)
    return jsonify(success=True, updated_count=int(count))


@stream_bp.route('/api/media/preload-next-book', methods=['POST'])
@login_required
@web_reader()
def preload_next_book_api(kind, user_id, data):
    from services.app_opds_viewer_service import preload_next_book
    book_id, _ = selected_book(kind, user_id, data.get('book_id'))
    result = preload_next_book(kind, book_id, {'id': user_id, 'content_rating_max': session.get('content_rating_max', 18)})
    if result['status'] == 'no_next':
        return jsonify(success=True, message=_t('api.msg_no_next_book'))
    if result['status'] == 'next_not_exist':
        raise ReaderInput('api.err_next_book_not_exist', 404)
    return jsonify(success=True, preloaded_book_id=result['preloaded_book_id'])
