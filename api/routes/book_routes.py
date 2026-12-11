# -*- coding: utf-8 -*-
import os
import mimetypes
from flask import Blueprint, current_app, request, jsonify, session, send_file

from services.book_service import BookService
from services.book_detail_service import BookDetailService
from services.metadata_service import MetadataService
from services.book_info_service import BookInfoService
from services.series_delete_service import SeriesDeleteBusy, SeriesDeleteInputError, SeriesDeleteService
from api.auth import login_required, check_adult_permission, check_download_permission, check_book_rating_permission, admin_required
from api.helpers.validation import parse_media_id
from api.query_errors import database_busy, query_failure
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, protect_reference, request_rejection
from repositories.book_transfer_map import BookGone
from repositories.category_repository import CategoryRepository
from repositories.opds_visibility import book_file
from repositories.series_delete_repository_shared import SeriesDeleteSelectionError
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES
from utils.request_reference import request_reference
from werkzeug.exceptions import RequestedRangeNotSatisfiable

book_routes_bp = Blueprint('media_book_routes', __name__)


@book_routes_bp.route('/api/media/series/cover-ratios', methods=['GET', 'POST'])
@login_required
def series_cover_ratios():
    """Personal, persistent display preferences, isolated by user and DB type."""
    import hashlib
    import database
    reading = request.method in ('GET', 'HEAD')
    payload = {} if reading else request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = request.args.get('type') if reading else payload.get('type')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    user_id = session['user_id']
    prefix = f'series-cover-ratio:{int(user_id)}:'
    if is_postgresql_mode():
        return _native_series_cover_ratios(db_type, user_id, reading, payload)
    if reading:
        try:
            with database.connection(db_type) as conn:
                cur = conn.cursor()
                cur.execute('SELECT `key`,value FROM settings WHERE `key` LIKE ?', (prefix + '%',))
                ratios = {row['key'][len(prefix):]: row['value'] for row in cur.fetchall()}
            data = {'success': True, 'ratios': ratios}
            if request.args.get('include_library_defaults') == '1':
                libraries = CategoryRepository.get_libraries_by_user_permissions(db_type, user_id)
                data['library_defaults'] = [
                    {
                        'id': library['id'],
                        'cover_aspect_ratio': library.get('cover_aspect_ratio') or '4:3',
                        'content_kind': library.get('content_kind') or 'unspecified',
                    }
                    for library in libraries if not int(library.get('pending_delete') or 0)
                ]
        except Exception as error:
            return query_failure(error)
        response = jsonify(data)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response

    ratio = payload.get('ratio')
    if ratio not in ('inherit', '16:9'):
        return request_rejection(400, 'series_cover_ratio_invalid', 'api.series_cover_ratio_invalid')
    book_id = parse_media_id(payload.get('book_id'))
    if book_id is None:
        return request_rejection(400, 'series_cover_book_invalid', 'api.card_book_invalid')
    try:
        from services.category_service import CategoryService
        allowed = {
            int(library['id']) for library in CategoryService.get_libraries(
                db_type, user_id=user_id, role=session.get('role')
            )
        }
        with database.connection(db_type) as conn:
            cur = conn.cursor()
            cur.execute('SELECT library_id,series_name FROM books WHERE id=? AND COALESCE(is_deleted,0)=0', (book_id,))
            book = cur.fetchone()
            if not book or book['library_id'] not in allowed or not check_book_rating_permission(db_type, book_id):
                return request_rejection(403, 'series_cover_forbidden', 'api.series_cover_forbidden')
            identity = str(book['library_id']) + '\n' + (str(book['series_name'] or '').strip() or f'book:{book_id}')
            digest = hashlib.sha256(identity.encode()).hexdigest()
            key = prefix + digest
            if ratio == 'inherit':
                cur.execute('DELETE FROM settings WHERE `key`=?', (key,))
            elif database.is_mariadb_mode():
                cur.execute('INSERT INTO settings (`key`,value) VALUES (?,?) ON DUPLICATE KEY UPDATE value=VALUES(value)', (key, ratio))
            else:
                cur.execute('INSERT INTO settings (`key`,value) VALUES (?,?) ON CONFLICT(`key`) DO UPDATE SET value=excluded.value', (key, ratio))
            conn.commit()
    except Exception as error:
        return query_failure(error)
    return jsonify(success=True, key=digest, ratio=ratio)


def _native_series_cover_ratios(db_type, user_id, reading, payload):
    from hashlib import sha256
    from api.catalog.playable_media import private, title_name
    from repositories.catalog.category_repository import CategoryRepository as NativeCategoryRepository
    from repositories.catalog.settings_repository import SettingsRepository

    prefix = f'series-cover-ratio:{db_type}:'
    try:
        if reading:
            values = SettingsRepository.get_all_user_settings(user_id)
            data = {'success': True, 'ratios': {
                key[len(prefix):]: value for key, value in values.items() if key.startswith(prefix)
            }}
            if request.args.get('include_library_defaults') == '1':
                data['library_defaults'] = [
                    {'id': library['id'], 'cover_aspect_ratio': library.get('cover_aspect_ratio') or '4:3',
                     'content_kind': library.get('content_kind') or 'unspecified'}
                    for library in NativeCategoryRepository.get_libraries_by_user_permissions(db_type, user_id)
                ]
            return private(jsonify(data))
        ratio = payload.get('ratio')
        if ratio not in ('inherit', '16:9'):
            return request_rejection(400, 'series_cover_ratio_invalid', 'api.series_cover_ratio_invalid')
        book_id = parse_media_id(payload.get('book_id'))
        if book_id is None:
            return request_rejection(400, 'series_cover_book_invalid', 'api.card_book_invalid')
        if db_type in ('general', 'adult'):
            from repositories.catalog.browsing_repository import BrowsingRepository

            row = BrowsingRepository.get_book(user_id, db_type, book_id)
            name = row['series_name'] if row else ''
        else:
            from repositories.catalog.playable_media_repository import get_title

            row = get_title(user_id, db_type, item_id=book_id)
            name = title_name(row) if row else ''
        if row is None:
            return request_rejection(403, 'series_cover_forbidden', 'api.series_cover_forbidden')
        identity = str(row['library_id']) + '\n' + (name.strip() or f'book:{book_id}')
        digest = sha256(identity.encode()).hexdigest()
        key = prefix + digest
        if ratio == 'inherit':
            SettingsRepository.delete_user_value(user_id, key)
        else:
            SettingsRepository.set_user_value(user_id, key, ratio)
        return private(jsonify(success=True, key=digest, ratio=ratio))
    except Exception as error:
        return query_failure(error)


def _series_delete_rejection(code, status=400):
    return request_rejection(status, f'series_delete_{code}', f'api.series_delete.{code}')


def _series_delete_failure(error):
    if isinstance(error, SeriesDeleteInputError):
        return _series_delete_rejection(error.code)
    if isinstance(error, SeriesDeleteSelectionError):
        return _series_delete_rejection('selection_changed')
    if isinstance(error, SeriesDeleteBusy) or database_busy(error):
        return failure_response(error, 503, 'series_delete_busy', 'api.err_query_busy')
    return failure_response(error, 500, 'series_delete_failed', 'api.series_delete.failed')


@book_routes_bp.route('/api/media/series/delete-data-batch', methods=['POST'])
@admin_required
def delete_series_data_batch():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    try:
        result = SeriesDeleteService.delete_series_batch(data.get('type', 'general'), data.get('targets'))
    except Exception as error:
        return _series_delete_failure(error)
    for item in result['results']:
        if not item['success']:
            item.update(error=_t('api.series_delete.not_found'), error_code='series_delete_not_found')
    return protect_reference(jsonify(success=True, **result), request_reference())


@book_routes_bp.route('/api/media/series/delete-data', methods=['POST'])
@admin_required
def delete_series_data():
    """원본 도서 파일은 유지하고 시리즈의 DB 데이터와 생성 이미지 파일만 삭제한다."""
    data = request.get_json(silent=True) if request.is_json else request.form
    if request.is_json and not isinstance(data, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = str(data.get('type', 'general') or '').strip().lower()
    book_id = parse_media_id(data.get('book_id'))
    library_id = parse_media_id(data.get('library_id'))
    if book_id is None or library_id is None:
        return _series_delete_rejection('invalid_target')

    try:
        result = SeriesDeleteService.delete_series_data(db_type, book_id, library_id)
    except Exception as error:
        return _series_delete_failure(error)
    if not result:
        return _series_delete_rejection('not_found', 404)
    message = _t('api.series_delete.deleted', name=result['series_name'],
                 books=result['deleted_count'], images=result['deleted_media_count'])
    return protect_reference(jsonify(success=True, message=message, result=result), request_reference())

def _metadata_edit_form_rejection(code, key, field):
    response = request_rejection(400, code, key, invalid_field=field)
    current_app.logger.warning('%s [%s] at %s', code, response.headers['X-Request-ID'], request.endpoint)
    return response


@book_routes_bp.route('/api/media/detail/edit', methods=['POST'])
@admin_required
def edit_media_detail():
    """시리즈 메타정보 수동 수정 및 표지 업로드"""
    db_type     = request.form.get('type', 'general')
    series_name  = request.form.get('series', '').strip()
    series_alias = request.form.get('series_alias', '').strip()
    author      = request.form.get('author', '').strip()
    isbn        = request.form.get('isbn', '').strip()
    publisher   = request.form.get('publisher', '').strip()
    summary     = request.form.get('summary', '').strip()
    link        = request.form.get('link', '').strip()
    genre       = request.form.get('genre', '').strip()
    tags        = request.form.get('tags', '').strip()
    books_lv    = request.form.get('books_lv', '').strip()
    cover_file  = request.files.get('cover_image')
    audiobook_id = None
    selected_audio = request.form.get('audiobook_id')
    if db_type == 'audiobook' and selected_audio is not None:
        audiobook_id = parse_media_id(selected_audio)
        if audiobook_id is None:
            return _metadata_edit_form_rejection('invalid_audiobook_id', 'api.err_edition_context', 'audiobook_id')

    if not series_name:
        return _metadata_edit_form_rejection('series_required', 'api.err_series_name_required', 'series')

    from services.content_rating_service import ALLOWED_BOOKS_LV_VALUES
    if books_lv and books_lv not in ALLOWED_BOOKS_LV_VALUES:
        return _metadata_edit_form_rejection('metadata_edit_invalid_rating', 'api.err_invalid_books_lv', 'books_lv')

    scope = {}
    for name in ('library_id', 'representative_book_id'):
        value = request.form.get(name, '').strip()
        if value:
            if not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) < 1:
                return _metadata_edit_form_rejection('metadata_edit_invalid_edition', 'api.err_edition_context', name)
            scope[name] = int(value)

    try:
        success, message = BookDetailService.update_media_detail(
            db_type=db_type,
            series_name=series_name,
            author=author,
            isbn=isbn,
            publisher=publisher,
            summary=summary,
            link=link,
            genre=genre,
            tags=tags,
            cover_file=cover_file,
            series_alias=series_alias,
            books_lv=books_lv or None,
            audiobook_id=audiobook_id,
            **scope,
        )
        if not success:
            reference = request_reference()
            code = 'metadata_edit_rejected'
            current_app.logger.warning('%s [%s] at %s', code, reference, request.endpoint)
            response = jsonify(success=False, message=None, error=message, error_code=code, error_id=reference)
            return protect_reference(response, reference)

        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:*")
            redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
        except Exception:
            pass
        return jsonify(success=True, message=message, error=None)
    except Exception as e:
        return query_failure(e)

@book_routes_bp.route('/api/media/series/alias', methods=['POST', 'PATCH'])
@admin_required
def update_series_alias():
    """시리즈 전용 표시 별칭(series_alias) 수정 API"""
    data = request.get_json(silent=True)
    if data is None:
        data = request.form
    if not isinstance(data, dict):
        return request_rejection(400, 'invalid_alias_fields', 'api.book_mutation_request.invalid_alias_fields')
    db_type = data.get('type', 'general')
    series_name = data.get('series', '')
    series_alias = data.get('series_alias', '')
    if db_type not in MEDIA_DB_TYPES or not isinstance(series_name, str) or not isinstance(series_alias, str):
        return request_rejection(400, 'invalid_alias_fields', 'api.book_mutation_request.invalid_alias_fields')
    series_name, series_alias = series_name.strip(), series_alias.strip()

    if not series_name:
        return jsonify({'success': False, 'error': _t('api.err_series_name_required')}), 400

    try:
        from repositories.book_repository import BookRepository
        BookRepository.update_series_alias(db_type, series_name, series_alias)
        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:*")
            redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
        except Exception:
            pass
        return jsonify({'success': True, 'message': f'"{series_name}" 시리즈 별칭이 수정되었습니다.', 'series_alias': series_alias})
    except Exception as error:
        return failure_response(error, 500, 'series_alias_save_failed', 'api.book_mutation_request.series_alias_failed')

@book_routes_bp.route('/api/media/books/<int:book_id>/alias', methods=['POST', 'PATCH'])
@admin_required
def update_book_alias(book_id):
    """단일 권수/도서 전용 표시 별칭(title_alias) 수정 API"""
    data = request.get_json(silent=True)
    if data is None:
        data = request.form
    if not isinstance(data, dict):
        return request_rejection(400, 'invalid_alias_fields', 'api.book_mutation_request.invalid_alias_fields')
    db_type = data.get('type', 'general')
    title_alias = data.get('title_alias', '')
    if db_type not in MEDIA_DB_TYPES or not isinstance(title_alias, str):
        return request_rejection(400, 'invalid_alias_fields', 'api.book_mutation_request.invalid_alias_fields')
    title_alias = title_alias.strip()

    try:
        from repositories.book_repository import BookRepository
        BookRepository.update_book_alias(db_type, book_id, title_alias)
        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:*")
            redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
        except Exception:
            pass
        return jsonify({'success': True, 'message': f'도서(ID: {book_id}) 별칭이 수정되었습니다.', 'title_alias': title_alias})
    except Exception as error:
        return failure_response(error, 500, 'book_alias_save_failed', 'api.book_mutation_request.book_alias_failed')

@book_routes_bp.route('/api/media/meta/recommend', methods=['GET'])
@login_required
def get_media_meta_recommend():
    """상세 설명이 비어있을 때, 유사한 시리즈 이름을 가진 메타데이터 추천"""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return jsonify(success=False, error=_t('api.err_invalid_media_type')), 400
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    series_name = request.args.get('series', '')
    
    if not series_name:
        return jsonify({'success': False, 'error': _t('api.err_series_name_missing')}), 400
        
    try:
        account = {'id': session['user_id'], 'content_rating_max': session.get('content_rating_max', 18)}
        if is_postgresql_mode():
            from services.catalog.metadata_previews import get_previews

            if len(series_name) > 1024 or '\x00' in series_name:
                return request_rejection(400, 'invalid_series_name', 'api.err_series_name_required')
            recommends = get_previews(account['id'], db_type, series_name)
        else:
            recommends = MetadataService.get_meta_recommend(db_type, series_name, account)
        return jsonify({'success': True, 'recommends': recommends})
    except Exception as error:
        return failure_response(error, 500, 'library_query_failed', 'api.err_internal')

@book_routes_bp.route('/api/media/meta/copy', methods=['POST'])
@admin_required
def copy_media_metadata():
    """Copy recommended metadata to the selected active series."""
    db_type = request.form.get('type', 'general')
    if db_type not in ('general', 'adult'):
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type', invalid_field='type')

    target_series = request.form.get('target_series', '').strip()
    if not target_series:
        return request_rejection(400, 'series_required', 'api.err_series_name_required', invalid_field='target_series')
    target_lib_id = parse_media_id(request.form.get('target_library_id'))
    if target_lib_id is None:
        return request_rejection(400, 'invalid_library_id', 'api.err_edition_context', invalid_field='target_library_id')
    source_book_id = parse_media_id(request.form.get('source_book_id'))
    if source_book_id is None:
        return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required', invalid_field='source_book_id')

    try:
        if is_postgresql_mode():
            from services.catalog.metadata_previews import copy_metadata

            if not check_adult_permission(db_type):
                return request_rejection(403, 'media_access_denied', 'api.err_no_adult_access')
            if len(target_series) > 1024 or '\x00' in target_series:
                return request_rejection(400, 'invalid_series_name', 'api.err_series_name_required')
            missing = copy_metadata(session['user_id'], db_type, target_series, target_lib_id, source_book_id)
        else:
            missing = MetadataService.copy_metadata(db_type, target_series, target_lib_id, source_book_id)
        if missing:
            code = f'metadata_copy_{missing}_missing'
            return request_rejection(404, code, f'api.book_mutation_request.{code}')
        return jsonify(success=True, message=_t('api.book_mutation_request.metadata_copy_saved', series=target_series))
    except Exception as error:
        if database_busy(error):
            return query_failure(error)
        return failure_response(error, 500, 'book_metadata_copy_failed', 'api.book_mutation_request.metadata_copy_failed')


_BOOK_READ_ENDPOINTS = {'get_next_book_api', 'get_book_info', 'get_book_reader_info', 'download_book',
                        'get_media_meta_recommend'}


@book_routes_bp.after_request
def private_book_read(response):
    if request.endpoint and request.endpoint.rsplit('.', 1)[-1] in _BOOK_READ_ENDPOINTS:
        response.cache_control.public = False
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


def _lookup_reader_book(db_type, book_id, *, download=False, reader_info=False):
    """Return a live book on an assigned, open shelf with this session's media and rating limits."""
    if db_type not in ('general', 'adult'):
        return None, request_rejection(404, 'book_not_found', 'api.err_book_not_found')
    book_id = parse_media_id(book_id)
    if book_id is None:
        return None, request_rejection(400, 'invalid_book_id', 'api.err_book_id_required', invalid_field='book_id')
    if not check_adult_permission(db_type):
        return None, request_rejection(403, 'media_access_denied', 'api.err_no_adult_access')
    if download and not check_download_permission():
        return None, request_rejection(403, 'book_download_forbidden', 'api.err_no_download_access')
    if download and is_postgresql_mode():
        from repositories.catalog.browsing_repository import BrowsingRepository
        from services.catalog.book_files import resolve_local_book_path

        book = BrowsingRepository.get_local_book_file(
            session['user_id'], db_type, book_id, allow_mounted_remote=True,
        )
        path = resolve_local_book_path(book) if book else None
        return ({**book, 'file_path': path}, None) if path else (None, None)
    book = book_file(db_type, book_id, session['user_id'], reader_info=reader_info)
    if book and not check_book_rating_permission(db_type, book_id):
        return None, request_rejection(403, 'book_rating_forbidden', 'api.err_no_rating_access')
    return book, None


@book_routes_bp.route('/api/media/next-book', methods=['GET'])
@login_required
def get_next_book_api():
    """시리즈 내 다음 도서 권 정보 조회 API"""
    db_type = request.args.get('type', 'general')
    book_id = request.args.get('book_id')
    if not book_id:
        return request_rejection(400, 'invalid_book_id', 'api.err_book_id_missing', invalid_field='book_id')
    try:
        if is_postgresql_mode() and db_type in ('general', 'adult') and check_adult_permission(db_type):
            from repositories.catalog.browsing_repository import BrowsingRepository

            identifier = parse_media_id(book_id)
            if identifier is None:
                return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required', invalid_field='book_id')
            detail = BrowsingRepository.get_series_detail(
                session['user_id'], db_type, representative_book_id=identifier,
            )
            books = detail['books'] if detail else []
            position = next((index for index, book in enumerate(books) if book['id'] == identifier), None)
            following = books[position + 1] if position is not None and position + 1 < len(books) else None
            return jsonify(success=True, next_book=following)

        current, error = _lookup_reader_book(db_type, book_id)
        if error:
            return error
        next_book = None
        if current:
            next_book = BookService.get_next_book(db_type, book_id, user_id=session['user_id'], current_book=current)
        if next_book:
            # The next item can use a different rating group (e.g. an image directory).
            visible, denied = _lookup_reader_book(db_type, next_book['id'])
            if (denied or not visible or visible['library_id'] != current['library_id']
                    or visible['series_name'] != current['series_name'] or visible['file_path'] != next_book['file_path']):
                next_book = None
        return jsonify(success=True, next_book=next_book)
    except Exception as error:
        return query_failure(error)


def _postgresql_reader_summary(db_type, book_id):
    from repositories.catalog.browsing_repository import BrowsingRepository

    if db_type not in ('general', 'adult') or not check_adult_permission(db_type):
        return None
    identifier = parse_media_id(book_id)
    return BrowsingRepository.get_book(session['user_id'], db_type, identifier) if identifier is not None else None


@book_routes_bp.route('/api/media/books/<int:book_id>/info', methods=['GET'])
@login_required
def get_book_info(book_id):
    """단일 도서의 메타정보 조회 (Viewer에서 total_pages=0일 때 동적 계산용)"""
    db_type = request.args.get('type', 'general')
    try:
        if is_postgresql_mode():
            book = _postgresql_reader_summary(db_type, book_id)
            if book is None:
                return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
            return jsonify(success=True, total_pages=book['total_pages'], cover_image=book['cover_image'])
        book, error = _lookup_reader_book(db_type, book_id, reader_info=True)
        if error:
            return error
        info = BookInfoService.get_viewer_info(db_type, book_id, book=book) if book else None
        if info is None:
            return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
        return jsonify(success=True, total_pages=info.get('total_pages', 0), cover_image=info.get('cover_image'))
    except Exception as error:
        return query_failure(error)


@book_routes_bp.route('/api/media/books/<int:book_id>/reader-info', methods=['GET'])
@login_required
def get_book_reader_info(book_id):
    """book_id만으로 openReader()를 즉시 호출할 수 있도록 제목/포맷/읽기 진척도를 반환 (킷오스크 모드 등 외부 딥링크용)"""
    db_type = request.args.get('type', 'general')
    try:
        if is_postgresql_mode():
            book = _postgresql_reader_summary(db_type, book_id)
            if book is None:
                return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
            public_fields = ('id', 'title', 'file_format', 'total_pages', 'pages_read')
            return jsonify(success=True, book={key: book[key] for key in public_fields})
        book, error = _lookup_reader_book(db_type, book_id, reader_info=True)
        if error:
            return error
        info = BookInfoService.get_reader_info(db_type, book_id, book=book) if book else None
        if info is None:
            return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
        return jsonify(success=True, book=info)
    except Exception as error:
        return query_failure(error)


def _save_favorite(update, message_key, *, book_id=None, name_field=None, name_error_key=None):
    """Apply the requested state using the same validation for every favorite endpoint."""
    values = request.get_json(silent=True) if request.is_json else request.form
    if request.is_json and not isinstance(values, dict):
        return jsonify(success=False, error_code='invalid_request',
                       error=_t('api.favorite_json_object_required')), 400

    db_type = values.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return jsonify(success=False, error_code='invalid_media_type',
                       error=_t('api.favorite_invalid_media_type')), 400
    if not check_adult_permission(db_type):
        return jsonify(success=False, error_code='media_access_denied',
                       error=_t('api.err_no_adult_access')), 403

    target = book_id
    if name_field:
        supplied = values.get(name_field)
        target = supplied.strip() if isinstance(supplied, str) else ''
        if not target:
            return jsonify(success=False, error_code=f'{name_field}_required',
                           error=_t(name_error_key)), 400

    flag = values.get('is_favorite')
    if type(flag) not in (bool, int, str) or flag not in (0, 1, '0', '1'):
        return jsonify(success=False, error_code='invalid_favorite_state',
                       error=_t('api.favorite_state_required')), 400

    if is_postgresql_mode():
        if name_field is None and parse_media_id(book_id) is None:
            return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required')
        if name_field and (len(target) > 1024 or '\x00' in target):
            return request_rejection(400, 'invalid_favorite_target', name_error_key)
        from repositories.catalog import favorites_repository
        update = getattr(favorites_repository, update.__name__)

    try:
        update(db_type, target, int(flag), user_id=session['user_id'])
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache()
        return jsonify(success=True, message=_t(message_key))
    except BookGone:
        # A category delete removed the book or is removing it.
        return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
    except Exception as error:
        if database_busy(error):
            return query_failure(error)
        return failure_response(error, 500, 'favorite_write_failed', 'modal.fav_fail')


@book_routes_bp.route('/api/media/books/<int:book_id>/favorite', methods=['POST', 'PATCH'])
@login_required
def toggle_book_favorite(book_id):
    """특정 도서의 즐겨찾기 상태 변경"""
    return _save_favorite(BookService.update_favorite, 'api.msg_favorite_updated', book_id=book_id)


@book_routes_bp.route('/api/media/books/<int:book_id>/cover-align', methods=['POST', 'PATCH'])
@admin_required
def update_book_cover_align(book_id):
    """도서 1권의 커버 썸네일 정렬(왼쪽/중앙/오른쪽) 변경 — 이중 페이지 스캔본 대응"""
    values = request.get_json(silent=True) if request.is_json else request.form
    if request.is_json and not isinstance(values, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = values.get('type', 'general')
    if db_type not in ('general', 'adult'):
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type', invalid_field='type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_denied', 'api.err_no_adult_access')
    if parse_media_id(book_id) is None:
        return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required')
    align = values.get('align')
    align = align.strip().lower() if isinstance(align, str) else None
    if align not in ('left', 'center', 'right'):
        return request_rejection(400, 'invalid_cover_alignment', 'api.book_mutation_request.cover_alignment_invalid',
                                 invalid_field='align')

    try:
        updated = BookService.update_cover_align(db_type, book_id, align)
        if not updated:
            return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache(db_type=db_type)
        return jsonify({'success': True})
    except Exception as error:
        if database_busy(error):
            return failure_response(error, 503, 'book_cover_alignment_busy', 'api.err_query_busy')
        return failure_response(error, 500, 'book_cover_alignment_save_failed', 'api.book_mutation_request.cover_alignment_failed')

@book_routes_bp.route('/api/media/series/favorite', methods=['POST', 'PATCH'])
@login_required
def toggle_series_favorite_api():
    """특정 시리즈 전체의 즐겨찾기 상태 변경"""
    return _save_favorite(BookService.update_series_favorite, 'api.msg_series_favorite_updated',
                          name_field='series_name', name_error_key='api.err_series_name_required')


@book_routes_bp.route('/api/media/author/favorite', methods=['POST', 'PATCH'])
@login_required
def toggle_author_favorite_api():
    """작가별 모음 카드의 즐겨찾기 상태 변경"""
    return _save_favorite(BookService.update_author_favorite, 'api.msg_author_favorite_updated',
                          name_field='author_key', name_error_key='api.favorite_author_required')


@book_routes_bp.route('/api/media/books/<int:book_id>/download', methods=['GET'])
@login_required
def download_book(book_id):
    """다운로드 권한이 있는 사용자가 원본 도서 파일을 내려받습니다."""
    db_type = request.args.get('type', 'general')
    try:
        row, error = _lookup_reader_book(db_type, book_id, download=True)
        if error:
            return error
        if not row:
            return request_rejection(404, 'book_not_found', 'api.err_book_not_found')

        file_path = row['file_path']
        file_format = (row['file_format'] or '').lower()

        if not os.path.isfile(file_path):
            return request_rejection(404, 'book_file_not_found', 'api.err_file_not_found')

        filename = os.path.basename(file_path)
        mime_type, _ = mimetypes.guess_type(file_path)
        if not mime_type:
            mime_map = {
                'epub': 'application/epub+zip',
                'pdf': 'application/pdf',
                'txt': 'text/plain',
                'text': 'text/plain',
                'zip': 'application/zip',
                'cbz': 'application/vnd.comicbook+zip',
                'rar': 'application/vnd.rar',
                'cbr': 'application/vnd.comicbook-rar',
            }
            mime_type = mime_map.get(file_format, 'application/octet-stream')

        return send_file(
            file_path,
            as_attachment=True,
            download_name=f'book_{book_id}{os.path.splitext(filename)[1]}' if row.get('hide_title') else filename,
            mimetype=mime_type,
            conditional=True,
        )
    except FileNotFoundError:
        return request_rejection(404, 'book_file_not_found', 'api.err_file_not_found')
    except RequestedRangeNotSatisfiable as error:
        response = request_rejection(416, 'book_range_invalid', 'api.err_pdf_range')
        if error.length is not None:
            response.headers['Content-Range'] = f'bytes */{error.length}'
        return response
    except Exception as error:
        return query_failure(error)


@book_routes_bp.route('/api/media/lock-metadata', methods=['POST'])
@admin_required
def lock_media_metadata():
    from api.query_errors import query_failure
    from repositories.book_metadata_lock import set_metadata_lock

    kind = request.form.get('type', 'general')
    library_id = parse_media_id(request.form.get('library_id'))
    name = request.form.get('series_name') or ''
    book_id = parse_media_id(request.form.get('book_id'))
    raw_anchor = request.form.get('representative_book_id')
    anchor = parse_media_id(raw_anchor)
    if (kind not in ('general', 'adult') or not library_id or not (name or book_id)
            or (raw_anchor is not None and (anchor is None or not name))):
        return request_rejection(400, 'metadata_lock_target_required', 'api.book_mutation_request.metadata_lock_target_required')
    if not check_adult_permission(kind):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    try:
        if not set_metadata_lock(kind, library_id, name, book_id, locked=True, representative_book_id=anchor):
            return request_rejection(404, 'metadata_lock_target_missing', 'api.err_book_not_found')
    except Exception as error:
        return query_failure(error)
    _invalidate_metadata_lock_cache(kind)
    return jsonify(success=True)


def _invalidate_metadata_lock_cache(kind):
    from services.series_service import SeriesService
    from utils.redis_helper import redis_delete_pattern
    try:
        SeriesService.invalidate_all_books_cache(kind)
        redis_delete_pattern(f"cache:history*:{kind}:*")
        redis_delete_pattern(f"cache:recent_added*:{kind}:*")
    except Exception:
        pass


@book_routes_bp.route('/api/media/unlock-metadata', methods=['POST'])
@admin_required
def unlock_media_metadata():
    """도서 및 시리즈 메타데이터 잠금 해제 (metadata_locked = 0)"""
    db_type = request.form.get('type', 'general')
    series_name = request.form.get('series_name')
    library_id = request.form.get('library_id')
    book_id = request.form.get('book_id')
    raw_anchor = request.form.get('representative_book_id')
    anchor = parse_media_id(raw_anchor)

    if db_type not in ('general', 'adult', 'audiobook'):
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')

    if raw_anchor is not None and (anchor is None or not series_name or not parse_media_id(library_id)
                                   or db_type == 'audiobook'):
        return request_rejection(400, 'metadata_unlock_target_invalid', 'api.book_mutation_request.metadata_unlock_target_invalid')

    try:
        if db_type == 'audiobook':
            from repositories.audiobook_repository import AudiobookRepository

            audiobook_id = parse_media_id(book_id)
            if audiobook_id is not None and AudiobookRepository.unlock_metadata(audiobook_id):
                return jsonify(success=True, message=_t('api.book_mutation_request.metadata_unlocked'))
            return request_rejection(404, 'metadata_unlock_audio_missing', 'api.book_mutation_request.metadata_unlock_audio_missing')

        from repositories.book_repository import BookRepository
        success = BookRepository.unlock_media_metadata(
            db_type=db_type,
            series_name=series_name,
            library_id=library_id,
            book_id=book_id,
            representative_book_id=anchor,
        )
        if success:
            _invalidate_metadata_lock_cache(db_type)
            return jsonify(success=True, message=_t('api.book_mutation_request.metadata_unlocked'))
        return request_rejection(404, 'metadata_unlock_target_missing', 'api.book_mutation_request.metadata_unlock_target_missing')
    except Exception as error:
        return failure_response(error, 500, 'book_metadata_unlock_failed', 'api.book_mutation_request.metadata_unlock_failed')
