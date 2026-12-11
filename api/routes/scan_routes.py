# -*- coding: utf-8 -*-
"""
scan_routes.py – 스캔 관리 라우터 (도서 스캔, 표지 스캔 등)
"""
import os
from flask import Blueprint, request, jsonify, session
from services.book_scan_service import BookScanRequestError, BookScanService
from services.content_rating_service import ContentRatingService
from api.auth import admin_required, check_adult_permission
from api.helpers.validation import parse_media_id
from api.query_errors import database_busy
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, protect_reference, request_rejection
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES
from utils.request_reference import request_reference
import database
from services.batch_book_scan_targets import BatchScanTargetsNotFound, resolve_permitted_book_menu_targets

scan_bp = Blueprint('scan', __name__)
LAZY_SCAN_DB_TYPES = {'general', 'adult', 'audiobook'}

def _operation_rejected(code, message_key, status=400, **data):
    reference = request_reference()
    response = jsonify(success=False, error=_t(message_key), error_code=code, error_id=reference, **data)
    response.status_code = status
    return protect_reference(response, reference)


def _scan_rejected(code, status=400, **data):
    return _operation_rejected(code, f'api.scan_request.{code}', status, **data)


def _scan_duplicate():
    return _scan_rejected('scan_already_queued', 409, already_queued=True, scan_queued=False)


def _scan_failed(error, code, *, message_key='api.scan_request.failed', **data):
    from repositories.category_lifecycle import LibraryNotWritable
    from services.scanner_queue import ScannerQueueWriteError

    if isinstance(error, LibraryNotWritable):
        return _operation_rejected(error.code, error.key, 409, **data)
    if isinstance(error, ScannerQueueWriteError) or database.is_sqlite_busy_error(error):
        return failure_response(error, 503, 'scan_queue_unavailable', 'api.scan_request.queue_unavailable', **data)
    return failure_response(error, 500, code, message_key, **data)


def _lazy_scan_response(state, message_key, **message_args):
    if not state:
        return _scan_duplicate()
    message = _t(message_key, **message_args) if state is True else _t('api.scan_request.already_handled')
    return jsonify(success=True, scan_queued=state is True, already_queued=state is not True, message=message)


@scan_bp.route('/api/media/books/embedded-metadata-refresh', methods=['POST'])
@admin_required
def refresh_embedded_metadata_api():
    from services import embedded_metadata_refresh as refresh

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _operation_rejected('invalid_request', 'api.epub_refresh.invalid_request')
    action = payload.get('action')
    if action not in ('preview', 'apply'):
        return _operation_rejected('invalid_action', 'api.epub_refresh.invalid_action')
    if payload.get('type') == 'adult' and not check_adult_permission('adult'):
        return _operation_rejected('adult_access_required', 'api.err_no_adult_access', 403)
    try:
        operation = refresh.apply if action == 'apply' else refresh.preview
        result = operation(payload, account=(session['user_id'], session.get('content_rating_max', 18)))
        return jsonify(result)
    except refresh.RefreshValidationError as error:
        return _operation_rejected(error.code, f'api.epub_refresh.{error.code}')
    except Exception as error:
        return failure_response(error, 500, 'epub_refresh_failed', 'api.epub_refresh.failed')

def get_db_path_for_scan(db_type):
    """db_type에 대응하는 스캔 대상 데이터베이스 경로/식별자 반환 (MariaDB 모드 대응)"""
    return database.get_db_path(db_type)


def _gdrive_virtual_parts(path):
    """저장된 gdrive:/ 가상 경로에서 공유 폴더 ID와 상대 경로를 분리한다."""
    from utils.drive_helper import split_gdrive_file_id

    base_path, _file_id = split_gdrive_file_id(str(path or '').strip())
    normalized = base_path.replace('\\', '/')
    if not normalized.lower().startswith('gdrive:'):
        return None
    components = [part for part in normalized.split(':', 1)[1].strip('/').split('/') if part]
    if not components:
        return None
    return components[0], components[1:]


def _resolve_series_scan_target(file_path, physical_path):
    """로컬 라이브러리 또는 Google Drive 공유 루트 아래의 시리즈 폴더를 확인한다."""
    from utils.drive_helper import extract_gdrive_folder_id, is_gdrive_url

    file_path = str(file_path or '').strip()
    roots = [path.strip() for path in str(physical_path or '').replace('\r', '').split('\n') if path.strip()]
    if not file_path or not roots:
        return None

    if is_gdrive_url(file_path):
        file_parts = _gdrive_virtual_parts(file_path)
        if not file_parts:
            return None
        file_root_id, file_relative_parts = file_parts
        if not file_relative_parts:
            return None
        folder_relative_parts = file_relative_parts[:-1]

        for root in roots:
            if not is_gdrive_url(root):
                continue
            root_parts = _gdrive_virtual_parts(root)
            if root_parts:
                root_id, root_relative_parts = root_parts
            else:
                root_id = extract_gdrive_folder_id(root)
                root_relative_parts = []
            if root_id != file_root_id:
                continue
            if folder_relative_parts[:len(root_relative_parts)] != root_relative_parts:
                continue

            gdrive_subpath = '/'.join(folder_relative_parts)
            path_scope = f"gdrive:/{file_root_id}"
            if folder_relative_parts:
                path_scope += '/' + '/'.join(folder_relative_parts)
            return {
                'target_path': root,
                'path_scope': path_scope,
                'gdrive_subpath': gdrive_subpath,
            }
        return None

    if not os.path.isabs(file_path):
        return None
    target_path = os.path.realpath(os.path.dirname(file_path))
    if not os.path.isdir(target_path):
        return None

    for root in roots:
        if is_gdrive_url(root) or not os.path.isabs(root):
            continue
        root_path = os.path.realpath(root)
        try:
            if os.path.commonpath((target_path, root_path)) == root_path:
                return {'target_path': target_path}
        except (OSError, ValueError):
            continue
    return None


def _enqueue_targeted_lazy_scan(db_type, auto_followup=False, **target):
    from services.scanner_queue import scanner_queue
    from repositories.scanner_queue_repository import ScannerQueueRepository
    # Repeated requests attach to the existing task instead of logging/requeueing.
    key = scanner_queue._get_task_key('lazy_scan', dict(db_type=db_type, **target))
    existing = ScannerQueueRepository.get_task_by_key(key)
    if existing and existing['status'] in ('pending', 'running', 'exit_pending'):
        return 'existing'
    if auto_followup:
        full = ScannerQueueRepository.get_task_by_key('lazy_scan')
        # A resumed/running scan may already have visited this series. Never
        # swallow an explicit request, or a request behind such a snapshot.
        if full and full['status'] == 'pending' and 'started_at' in full and not full['started_at']:
            return 'covered'
    return scanner_queue.enqueue('lazy_scan', raise_on_error=True, db_type=db_type, **target)


@scan_bp.route('/api/media/books/lazy-scan', methods=['POST'])
@admin_required
def trigger_books_lazy_scan():
    """선택 도서 또는 특정 라이브러리의 전체 시리즈를 Lazy-Scanner로 보완한다."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    db_type = str(payload.get('type') or request.form.get('type') or 'general').strip().lower()
    if db_type not in LAZY_SCAN_DB_TYPES:
        return _scan_rejected('invalid_book_store')

    raw_book_ids = payload.get('book_ids')
    if raw_book_ids is None:
        raw_book_ids = request.form.getlist('book_ids')

    raw_series_name = payload.get('series_name')
    raw_library_id = payload.get('library_id')
    if raw_series_name is not None or raw_library_id is not None:
        if raw_book_ids:
            return _scan_rejected('mixed_targets')
        if not isinstance(raw_series_name, str) or not raw_series_name.strip():
            return _scan_rejected('series_required')
        library_id = parse_media_id(raw_library_id)
        if library_id is None:
            return _scan_rejected('invalid_library_id')
        series_name = raw_series_name.strip()
        if len(series_name) > 512:
            return _scan_rejected('series_too_long')

        try:
            with database.connection(db_type) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'SELECT COUNT(*) AS book_count FROM books WHERE library_id = ? AND series_name = ?',
                    (library_id, series_name),
                )
                row = cursor.fetchone()
                book_count = int(row['book_count'] or 0) if row else 0
            if not book_count:
                return _scan_rejected('series_not_found', 404)
            state = _enqueue_targeted_lazy_scan(
                db_type, library_id=library_id, series_name=series_name,
                auto_followup=payload.get('auto_followup') is True,
            )
            return _lazy_scan_response(state, 'api.scan_request.series_queued', series=series_name, count=book_count)
        except Exception as error:
            return _scan_failed(error, 'lazy_scan_failed')

    if not isinstance(raw_book_ids, list) or not raw_book_ids:
        return _scan_rejected('books_required')
    if len(raw_book_ids) > 500:
        return _scan_rejected('too_many_books')

    book_ids = list(dict.fromkeys(parse_media_id(raw_id) for raw_id in raw_book_ids))
    if None in book_ids:
        return _scan_rejected('invalid_book_id')

    try:
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            placeholders = ', '.join('?' for _ in book_ids)
            cursor.execute(f"SELECT id FROM books WHERE id IN ({placeholders})", tuple(book_ids))
            found_ids = {int(row['id']) for row in cursor.fetchall()}
        if found_ids != set(book_ids):
            return _scan_rejected('books_not_found', 404)
        state = _enqueue_targeted_lazy_scan(db_type, book_ids=book_ids)
        return _lazy_scan_response(state, 'api.scan_request.books_queued', count=len(book_ids))
    except Exception as error:
        return _scan_failed(error, 'lazy_scan_failed')


@scan_bp.route('/api/media/books/<int:book_id>/scan', methods=['POST'])
@admin_required
def scan_single_book_api(book_id):
    """특정 개별 도서 즉시 부분 재스캔 실행"""
    db_type = request.form.get('type', 'general')
    if db_type not in LAZY_SCAN_DB_TYPES:
        return _scan_rejected('invalid_book_store')
    if not parse_media_id(book_id):
        return _scan_rejected('invalid_book_id')
    if not check_adult_permission(db_type):
        return _scan_rejected('media_access_required', 403)

    try:
        success, message, cover_image = BookScanService.scan_single_book(db_type, book_id, raise_on_error=True)
        if not success:
            return _scan_rejected('book_scan_incomplete')
        if db_type != 'audiobook':
            try:
                from repositories.book_scan_repository import BookScanRepository
                from services.scanner_queue import queue_scanned_books_metadata_hooks

                book = BookScanRepository.get_book_basic_info_raw(db_type, book_id) or {}
                library_id = book.get('library_id')
                if library_id is not None:
                    queue_scanned_books_metadata_hooks(db_type, {library_id: [book_id]})
            except Exception as error:
                print(f"[ScanAPI] Could not queue metadata collection after book scan: {type(error).__name__}")
        return jsonify(success=True, message=message, cover_image=cover_image)
    except BookScanRequestError as error:
        return _scan_rejected(error.code)
    except Exception as error:
        return _scan_failed(error, 'book_scan_failed')


@scan_bp.route('/api/media/books/scan-batch', methods=['POST'])
@admin_required
def enqueue_batch_book_scan():
    """선택한 여러 도서의 부분 재스캔을 백그라운드 큐에 등록한다."""
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        payload = {}
    db_type = str(payload.get('type') or 'general').strip().lower()
    if db_type not in ('general', 'adult'):
        return _operation_rejected('invalid_type', 'api.scan_batch.invalid_type')
    if not check_adult_permission(db_type):
        return _operation_rejected('adult_access_required', 'api.err_no_adult_access', 403)
    # scope는 요청이 명시한다(기본 book) - 시리즈 카드는 대표 권 ID만 보내므로 서버가 같은 시리즈의
    # 모든 권으로 확장한다. ID 개수로 스코프를 추정하지 않는다(상세 화면의 단일 권과 구분이 안 됨).
    scan_scope = str(payload.get('scope') or 'book').strip().lower()
    if scan_scope not in ('book', 'series'):
        return _operation_rejected('invalid_scope', 'api.scan_batch.invalid_scope')
    force_value = payload.get('force', False)
    force_scan = force_value is True or str(force_value).strip().lower() in ('true', '1', 'yes', 'on')

    raw_book_ids = payload.get('book_ids')
    if not isinstance(raw_book_ids, list) or not raw_book_ids:
        return _operation_rejected('book_ids_required', 'api.scan_batch.book_ids_required')
    if len(raw_book_ids) > 500:
        return _operation_rejected('too_many_book_ids', 'api.scan_batch.too_many_book_ids')

    book_ids = list(dict.fromkeys(parse_media_id(raw_id) for raw_id in raw_book_ids))
    if None in book_ids:
        return _operation_rejected('invalid_book_ids', 'api.scan_batch.invalid_book_ids')
    # Scope is an explicit part of the request. A one-book anchor with scope=series
    # must expand to every active volume, while scope=book must remain one book.
    # Do not infer scope from the number of IDs: that used to silently downgrade
    # a series scan to missing-cover-only work.
    target_scope = scan_scope

    conn = None
    try:
        keywords = ContentRatingService.get_adult_keywords()
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            rows = resolve_permitted_book_menu_targets(
                conn, db_type, book_ids, scan_scope, session['user_id'], session.get('content_rating_max', 18), keywords,
            )
        except BatchScanTargetsNotFound:
            return _operation_rejected('books_not_found', 'api.scan_batch.books_not_found', 404)
        if len(rows) > 500:
            return _operation_rejected('too_many_targets', 'api.scan_batch.too_many_targets')
        book_ids = [int(row['id']) for row in rows]

        library_ids = {row['library_id'] for row in rows if row['library_id'] is not None}
        task_kwargs = {'db_type': db_type, 'book_ids': book_ids, 'scope': scan_scope}
        if len(library_ids) == 1 and all(row['library_id'] is not None for row in rows):
            task_kwargs['library_id'] = next(iter(library_ids))
        if len(book_ids) == 1:
            task_kwargs['book_title'] = str(rows[0]['title'] or '').strip()

        if force_scan:
            task_kwargs['force'] = True
            if target_scope == 'series':
                if len(raw_book_ids) != 1:
                    return _operation_rejected('series_requires_one_anchor', 'api.scan_batch.series_requires_one_anchor')

                anchor_id = book_ids[0] if len(book_ids) == 1 else int(raw_book_ids[0])
                cursor.execute(
                    "SELECT id, library_id, title, series_name, file_path FROM books "
                    "WHERE id = ? AND COALESCE(is_deleted, 0) = 0",
                    (anchor_id,),
                )
                anchor = cursor.fetchone()
                if not anchor or anchor['library_id'] is None:
                    return _operation_rejected('series_library_not_found', 'api.scan_batch.series_library_not_found', 404)
                if not str(anchor['series_name'] or '').strip():
                    return _operation_rejected('series_name_required', 'api.scan_batch.series_name_required')

                from repositories.category_repository import CategoryRepository
                library = CategoryRepository.get_library_by_id(db_type, anchor['library_id'])
                scan_target = _resolve_series_scan_target(
                    anchor['file_path'], library.get('physical_path') if library else None
                )
                if not scan_target:
                    return _operation_rejected('series_folder_not_found', 'api.scan_batch.series_folder_not_found')

                task_kwargs.update({
                    'scan_mode': 'force_series_path',
                    **scan_target,
                    'db_path': get_db_path_for_scan(db_type),
                    'library_id': int(anchor['library_id']),
                    'series_name': str(anchor['series_name']).strip(),
                    'book_title': str(anchor['series_name']).strip(),
                })

        from services.scanner_queue import scanner_queue
        if not scanner_queue.enqueue('batch_book_scan', raise_on_error=True, **task_kwargs):
            return _operation_rejected('scan_already_queued', 'api.scan_batch.already_queued', 409,
                                       already_queued=True, scan_queued=False)

        if force_scan and scan_scope == 'series':
            message = _t('api.scan_batch.series_folder_queued', series=task_kwargs['series_name'])
        elif force_scan and scan_scope == 'book':
            message = _t('api.scan_batch.force_book_queued', count=len(book_ids))
        elif scan_scope == 'series':
            message = _t('api.scan_batch.series_queued', count=len(book_ids))
        elif len(book_ids) == 1:
            message = _t('api.scan_batch.single_queued')
        else:
            message = _t('api.scan_batch.selected_queued', count=len(book_ids))
        return jsonify({
            'success': True,
            'message': f"{message} {_t('api.scan_batch.check_activity')}",
            'scope': scan_scope,
            'scan_queued': True,
            # Folder discovery can find new volumes; count resolved catalog records at enqueue.
            'book_count': len(book_ids),
        }), 202
    except Exception as error:
        return _scan_failed(error, 'scan_batch_failed', message_key='api.scan_batch.failed')
    finally:
        if conn:
            conn.close()

@scan_bp.route('/api/media/libraries/<int:library_id>/scan', methods=['POST'])
@admin_required
def trigger_library_scan(library_id):
    """지정된 라이브러리 카테고리 즉시 비동기 스캔 실행"""
    db_type = request.form.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return _scan_rejected('invalid_library_store')
    force = request.form.get('force', 'false').lower() in ('true', '1')
    try:
        if is_postgresql_mode():
            from repositories.catalog.category_repository import CategoryRepository

            if db_type in ('general', 'adult') and force:
                return _scan_rejected('queue_unavailable', 503)
            if not check_adult_permission(db_type):
                return _operation_rejected('adult_access_required', 'api.err_no_adult_access', 403)
            queued = CategoryRepository.queue_local_scan(
                db_type, library_id, session['user_id'], force=force,
            )
            if queued is None:
                return _operation_rejected('library_not_found', 'api.err_library_not_found', 404)
            if not queued:
                return _scan_duplicate()
            return jsonify(success=True, scan_queued=True, message=_t('api.msg_scan_started'))

        from repositories.category_repository import CategoryRepository
        lib_info = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib_info:
            return _operation_rejected('library_not_found', 'api.err_library_not_found', 404)

        from services.scanner_queue import scanner_queue
        enqueued = scanner_queue.enqueue(
            'library_scan', raise_on_error=True, db_type=db_type, db_path=get_db_path_for_scan(db_type),
            library_id=library_id, physical_path=lib_info['physical_path'], force=force,
            force_requeue=True, trigger_type='manual', is_cron=False,
        )
        if not enqueued:
            return _scan_duplicate()
        return jsonify(success=True, scan_queued=True, message=_t('api.msg_scan_started'))
    except Exception as error:
        return _scan_failed(error, 'library_scan_failed')


def _resolve_library_scoped_path(physical_path, rel_path):
    """라이브러리 physical_path(복수 루트 가능) 기준 상대경로를 절대경로로 해석하고,
    경로 탈출(디렉터리 트래버설) 여부를 검증해서 반환한다. 유효하지 않으면 None."""
    from utils.drive_helper import is_gdrive_url

    roots = [p.strip() for p in str(physical_path or '').splitlines() if p.strip()]
    for root in roots:
        if is_gdrive_url(root):
            continue
        root_path = os.path.abspath(root)
        target = os.path.abspath(os.path.join(root_path, rel_path))
        try:
            if os.path.commonpath((root_path, target)) != root_path:
                continue
            actual_root, actual_target = os.path.realpath(root_path), os.path.realpath(target)
            if os.path.commonpath((actual_root, actual_target)) == actual_root and os.path.exists(target):
                return target
        except (OSError, ValueError):
            continue
    return None


@scan_bp.route('/api/media/libraries/<int:library_id>/scan-path', methods=['POST'])
@admin_required
def trigger_library_path_scan(library_id):
    """새로 추가한 특정 도서/시리즈 폴더 하나만 즉시 동기 스캔하여 등록 (주기 전체 스캔과 별개)"""
    db_type = request.form.get('type', 'general')
    rel_path = (request.form.get('path') or '').strip()
    force_val = request.form.get('force', 'false').lower()
    force = force_val in ('true', '1')

    if db_type not in MEDIA_DB_TYPES:
        return _scan_rejected('invalid_library_store')
    if not parse_media_id(library_id):
        return _scan_rejected('invalid_library_id')
    if not check_adult_permission(db_type):
        return _scan_rejected('media_access_required', 403)
    if not rel_path:
        return _scan_rejected('path_required')

    try:
        from repositories.category_repository import CategoryRepository
        lib_info = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib_info:
            return _operation_rejected('library_not_found', 'api.err_library_not_found', 404)

        target_path = _resolve_library_scoped_path(lib_info['physical_path'], rel_path)
        if not target_path:
            return _scan_rejected('path_not_found', 404)

        from tools.scanner.core import scan_library_path
        from services.scan_refresh_service import track_direct_scan
        with track_direct_scan(db_type, library_id, target_path):
            result = scan_library_path(get_db_path_for_scan(db_type), library_id, target_path, force=force)

        errors = (result or {}).get('errors', 0)
        if errors == 1:
            message = _t('api.scan_request.path_scanned_with_one_error')
        elif errors:
            message = _t('api.scan_request.path_scanned_with_errors', count=errors)
        else:
            message = _t('api.scan_request.path_scanned')
        return jsonify(success=True, message=message, scan_errors=errors)
    except FileNotFoundError:
        return _scan_rejected('path_not_found', 404)
    except Exception as error:
        return _scan_failed(error, 'scan_path_failed')


@scan_bp.route('/api/media/libraries/<int:library_id>/cancel-scan', methods=['POST'])
@admin_required
def cancel_library_scan(library_id):
    """지정된 라이브러리 스캔을 안전하게 중단하도록 취소 신호를 보냅니다."""
    db_type = request.form.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return _scan_rejected('invalid_library_store')
    if not parse_media_id(library_id):
        return _scan_rejected('invalid_library_id')
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import cancel_scans, library_exists

            if not check_adult_permission(db_type):
                return _operation_rejected('adult_access_required', 'api.err_no_adult_access', 403)
            if not library_exists(db_type, library_id):
                return request_rejection(404, 'library_not_found', 'api.err_library_not_found')
            jobs = cancel_scans(library_id=library_id, db_type=db_type)
            message_key = 'api.msg_scan_cancelling' if any(row['status'] == 'running' for row in jobs) else 'api.msg_scan_cancelled'
            return jsonify(success=True, message=_t(message_key))
        from repositories.category_repository import CategoryRepository
        from repositories.scanner_queue_repository import ScannerQueueRepository
        from services.scanner_queue import ScannerQueueWriteError, scanner_queue

        task_key = f'library_scan_{db_type}_{library_id}'
        try:
            task = ScannerQueueRepository.get_task_by_key(task_key)
        except Exception as error:
            library = CategoryRepository.get_library_by_id(db_type, library_id)
            if library and library.get('scan_status') in ('scanning', 'cancelling'):
                CategoryRepository.update_library_scan_status(db_type, library_id, 'cancelling')
                return jsonify(success=True, message=_t('api.msg_scan_cancelling'))
            raise ScannerQueueWriteError('Cancellation queue lookup failed') from error

        task_status = (task or {}).get('status')
        if task_status == 'pending':
            if scanner_queue.cancel_pending_task(task_key, raise_on_error=True):
                CategoryRepository.update_library_scan_status(db_type, library_id, 'ready')
                return jsonify(success=True, message=_t('api.msg_scan_cancelled'))
            # The worker may have claimed the task after the initial lookup.
            task = ScannerQueueRepository.get_task_by_key(task_key)
            task_status = (task or {}).get('status')
            if task_status == 'pending':
                raise ScannerQueueWriteError('Cancellation did not remove the pending task')

        if task_status in ('running', 'exit_pending'):
            # Older workers also check the category status while working.
            CategoryRepository.update_library_scan_status(db_type, library_id, 'cancelling')
            if scanner_queue.cancel_running_task(task_key):
                return jsonify(success=True, message=_t('api.msg_scan_cancelling'))
            latest = ScannerQueueRepository.get_task_by_key(task_key)
            if (latest or {}).get('status') in ('running', 'exit_pending'):
                return jsonify(success=True, message=_t('api.msg_scan_cancelling'))

        if task is None:
            library = CategoryRepository.get_library_by_id(db_type, library_id)
            if library and library.get('scan_status') in ('scanning', 'cancelling'):
                CategoryRepository.update_library_scan_status(db_type, library_id, 'cancelling')
                return jsonify(success=True, message=_t('api.msg_scan_cancelling'))

        CategoryRepository.update_library_scan_status(db_type, library_id, 'ready')
        return jsonify(success=True, message=_t('api.msg_scan_cancelled'))
    except Exception as error:
        return _scan_failed(error, 'scan_cancel_failed')


@scan_bp.route('/api/media/libraries/<int:library_id>/scan-covers', methods=['POST'])
@admin_required
def trigger_library_cover_scan(library_id):
    """지정된 라이브러리 카테고리 표지 전용 즉시 비동기 스캔 실행"""
    db_type = request.form.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return _scan_rejected('invalid_library_store')
    try:
        from repositories.category_repository import CategoryRepository
        lib_info = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib_info:
            return _operation_rejected('library_not_found', 'api.err_library_not_found', 404)

        from services.scanner_queue import scanner_queue
        enqueued = scanner_queue.enqueue(
            'cover_scan', raise_on_error=True, db_type=db_type, db_path=get_db_path_for_scan(db_type),
            library_id=library_id, physical_path=lib_info['physical_path'], force_requeue=True,
        )
        if not enqueued:
            return _scan_duplicate()
        return jsonify(success=True, scan_queued=True, message=_t('api.msg_cover_scan_started'))
    except Exception as error:
        return _scan_failed(error, 'cover_scan_failed')


@scan_bp.route('/api/media/libraries/<int:library_id>/lazy-scan', methods=['POST'])
@admin_required
def trigger_library_lazy_scan(library_id):
    """지정 라이브러리 안의 Lazy-Scanner 후보만 보완 작업 큐에 추가한다."""
    db_type = str(request.form.get('type', 'general')).strip().lower()
    if db_type not in LAZY_SCAN_DB_TYPES:
        return _scan_rejected('invalid_book_store')
    try:
        from repositories.category_repository import CategoryRepository
        if not CategoryRepository.get_library_by_id(db_type, library_id):
            return _operation_rejected('library_not_found', 'api.err_library_not_found', 404)
        state = _enqueue_targeted_lazy_scan(db_type, library_id=library_id)
        return _lazy_scan_response(state, 'api.scan_request.library_lazy_queued', library_id=library_id)
    except Exception as error:
        return _scan_failed(error, 'lazy_scan_failed')


@scan_bp.route('/api/media/libraries/scan-all', methods=['POST'])
@admin_required
def trigger_all_libraries_scan():
    """모든 라이브러리 또는 지정 그룹의 라이브러리 스캔을 등록한다."""
    db_type = request.form.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return _scan_rejected('invalid_library_store')
    force = request.form.get('force', 'false').lower() in ('true', '1')
    group_id_raw = request.form.get('group_id', '').strip()
    group_id = parse_media_id(group_id_raw) if group_id_raw else None
    if group_id_raw and group_id is None:
        return _scan_rejected('invalid_group_id')
    queued = skipped = 0
    try:
        from repositories.category_repository import CategoryRepository
        rows = CategoryRepository.get_all_libraries(db_type)
        if group_id is not None:
            rows = [row for row in rows if row.get('group_id') == group_id]
        if not rows:
            return _operation_rejected('libraries_not_found', 'api.err_no_libraries', 404)

        if is_postgresql_mode():
            if db_type in ('general', 'adult') and force:
                return _scan_rejected('queue_unavailable', 503)
            if not check_adult_permission(db_type):
                return _operation_rejected('adult_access_required', 'api.err_no_adult_access', 403)
            for row in rows:
                if CategoryRepository.queue_local_scan(db_type, row['id'], session['user_id'], force=force):
                    queued += 1
                else:
                    skipped += 1
            return jsonify(
                success=True, queued_count=queued, skipped_count=skipped,
                message=_t('api.scan_request.libraries_queued', queued=queued, skipped=skipped),
            )

        db_path = get_db_path_for_scan(db_type)
        from services.scanner_queue import scanner_queue
        for row in rows:
            enqueued = scanner_queue.enqueue(
                'library_scan', raise_on_error=True, db_type=db_type, db_path=db_path,
                library_id=row['id'], physical_path=row['physical_path'], force=force,
                force_requeue=True, trigger_type='manual', is_cron=False,
            )
            if enqueued:
                queued += 1
            else:
                skipped += 1

        return jsonify(
            success=True, queued_count=queued, skipped_count=skipped,
            message=_t('api.scan_request.libraries_queued', queued=queued, skipped=skipped),
        )
    except Exception as error:
        return _scan_failed(error, 'scan_all_failed', queued_count=queued, skipped_count=skipped)


@scan_bp.route('/api/media/scan-history/<int:history_id>', methods=['DELETE'])
@admin_required
def hide_scan_history_api(history_id):
    if is_postgresql_mode():
        from services.catalog.scan_admin import hide_scan_history
    else:
        from repositories.scan_history import hide_scan_history
    if not 0 < history_id <= 2**63 - 1:
        return request_rejection(400, 'invalid_scan_history_id', 'api.err_filename_param_invalid')
    try:
        if not hide_scan_history(history_id):
            return request_rejection(404, 'scan_history_not_found', 'api.err_report_not_found')
        return jsonify(success=True)
    except Exception as error:
        return failure_response(error, 500, 'scan_history_delete_failed', 'settings.report_delete_failed')


@scan_bp.route('/api/media/scan-history', methods=['GET'])
@admin_required
def get_scan_history_api():
    """최근 스캔 이력 목록 (최대 20건, 레이지스캔 제외) 조회. 상대시간("N분 전")은 프론트엔드에서
    static/js/utils/time.js의 formatRelativeTime()으로 계산한다 (응답 캐시 시 서버 렌더값이 stale해지는 것을 피함)."""
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import scan_history

            response = jsonify(success=True, history=scan_history())
            response.cache_control.private = True
            response.cache_control.no_store = True
            response.vary.add('Cookie')
            return response
        from repositories.scanner_queue_repository import ScannerQueueRepository
        history = ScannerQueueRepository.get_scan_history(limit=20)
        from repositories.category_lifecycle import parse_failure_line
        from services.category_service import CATEGORY_TASK_TYPES, category_failure_message
        from services.task_failure_reports import failure_reason
        for item in history:
            failed = item.get('status') in ('failed', 'cancelled')
            stored_reason = item.get('error_message')
            if failed and item.get('task_type') in CATEGORY_TASK_TYPES:
                # A delete or move keeps "<code> [<reference>]". Show the reason in the page language
                # and the reference, as the queue page does (system_routes._failed_category_operations).
                code, item['error_id'] = parse_failure_line(stored_reason)
                item['failure_reason'] = item['error_message'] = category_failure_message(code)
            elif failed:
                reason = (failure_reason(stored_reason, hide_paths=True) if stored_reason
                          else _t('api.scan_history.no_reason'))
                item['failure_reason'] = reason
                item['error_message'] = reason if stored_reason else stored_reason
            else:
                item['failure_reason'] = ''

        response = jsonify(success=True, history=history)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    except Exception as error:
        if database_busy(error):
            return failure_response(error, 503, 'scan_history_busy', 'api.err_query_busy')
        return failure_response(error, 500, 'scan_history_failed', 'api.scan_history.read_failed')
