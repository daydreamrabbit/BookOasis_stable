# -*- coding: utf-8 -*-
"""
library_routes.py – 라이브러리(카테고리) CRUD 및 스케줄 관리 라우터
"""
import re
import threading
from flask import Blueprint, abort, current_app, request, jsonify, session
from apscheduler.triggers.cron import CronTrigger
from services.category_service import COVER_ASPECT_RATIOS, CategoryService, LibraryFormError, apply_running_scan_status
from services.scheduler_service import run_scan_job, SchedulerService, normalize_cron_expression
from api.auth import admin_api_error, admin_mutation_json, admin_required, parse_account_access_flag
from api.query_errors import database_busy, query_failure
from utils import category_operation_lock
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, protect_reference, request_rejection
from utils.request_reference import request_reference
from utils.time_helper import library_scan_time_iso
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES
from api.helpers.validation import validate_library_paths, detect_library_media_mismatch, parse_remote_flag, normalize_rclone_url, parse_media_id
from repositories.category_repository import CategoryRepository
from repositories.library_group_errors import LibraryGroupNotFound
import database

library_bp = Blueprint('library', __name__)
MAX_LIBRARY_NAME_LENGTH = 25
MAX_LIBRARY_GROUP_NAME_LENGTH = 25
_library_schedule_updates = threading.Lock()


@library_bp.route('/api/media/libraries/<int:library_id>/watch', methods=['GET', 'POST'])
@admin_required
def library_watch(library_id):
    from services.folder_watch_service import validate_config, status
    from services import folder_watch_store as store
    db_type = request.args.get('type', 'general')
    if db_type not in ('general', 'adult'):
        return jsonify(success=False, error_code='invalid_media_type',
                       error='폴더 감시는 일반/성인 도서 라이브러리에서 지원합니다.'), 400
    try:
        if is_postgresql_mode():
            return _postgresql_library_watch(db_type, library_id)
        lib = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib:
            return jsonify(success=False, error_code='library_not_found',
                           error='라이브러리를 찾을 수 없습니다.'), 404
        key = f'{db_type}:{library_id}'
        if request.method == 'POST':
            # A delete or move owns the library: its step removes or carries the watch, so a save
            # now would be left behind. Refused like the other library edits.
            if int(lib.get('pending_delete') or 0):
                return request_rejection(409, 'library_pending', 'api.library_operation.pending')
            try:
                data = request.get_json(silent=True)
                if not isinstance(data, dict):
                    raise ValueError('JSON 설정이 필요합니다.')
                config = validate_config(data, lib)
            except (ValueError, TypeError) as error:
                return jsonify(success=False, error_code='invalid_watch_config', error=str(error)), 400
            store.configure(key, config)
        response = jsonify(success=True, watch=status(key))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as error:
        operation = 'read' if request.method == 'GET' else 'save'
        return failure_response(error, 500, f'folder_watch_{operation}_failed', 'api.err_internal')


def _postgresql_library_watch(db_type, library_id):
    from repositories.catalog.category_repository import CategoryRepository as NativeCategoryRepository
    from services.catalog.folder_watch import WatchScopeChanged, WatchUnavailable, save_watch, watch_statuses

    if parse_media_id(library_id) is None or NativeCategoryRepository.get_library_by_id(db_type, library_id) is None:
        return admin_api_error('library_not_found', _t('api.err_library_not_found'), 404)
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(success=False, error_code='invalid_watch_config', error='JSON 설정이 필요합니다.'), 400
        try:
            watch = save_watch(db_type, library_id, data)
        except WatchUnavailable:
            return request_rejection(422, 'watch_mode_unavailable', 'scheduler.watch_postgresql_unavailable')
        except WatchScopeChanged:
            return request_rejection(409, 'library_pending', 'api.library_operation.pending')
        except (ValueError, TypeError) as error:
            return jsonify(success=False, error_code='invalid_watch_config', error=str(error)), 400
    else:
        watch = watch_statuses([library_id])[library_id]
    response = jsonify(success=True, watch=watch)
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _parse_group_id(raw_value):
    if raw_value in (None, '', 'null'):
        return None
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        raise ValueError('올바르지 않은 그룹입니다.')


def _form_media_type():
    db_type = request.form.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        abort(admin_api_error('invalid_media_type', _t('api.library_group.invalid_type'), 400))
    return db_type


def _required_group_id():
    try:
        value = _parse_group_id(request.form.get('id'))
    except ValueError:
        value = None
    if value is None or not 0 < value <= 2**63 - 1:
        abort(admin_api_error('invalid_group_id', _t('api.library_group.invalid_id'), 400))
    return value


def _required_group_name():
    name = request.form.get('name', '').strip()
    if not name or len(name) > MAX_LIBRARY_GROUP_NAME_LENGTH:
        abort(admin_api_error('invalid_group_name', _t('api.library_group.invalid_name'), 400))
    return name


def _group_write_failure(error, code, message_key):
    if isinstance(error, LibraryGroupNotFound):
        return admin_api_error('library_group_not_found', _t('api.library_group.not_found'), 400)
    if isinstance(error, LibraryFormError):
        return admin_api_error(error.code, str(error), 400)
    if database.is_unique_constraint_error(error):
        return admin_api_error('library_group_name_exists', _t('api.library_group.name_exists'), 400)
    return failure_response(error, 500, code, message_key)


@library_bp.route('/api/media/library-groups/add', methods=['POST'])
@admin_required
def add_library_group():
    db_type, name = _form_media_type(), _required_group_name()
    try:
        group_id = CategoryService.add_library_group(db_type, name)
    except Exception as error:
        return _group_write_failure(error, 'library_group_add_failed', 'category.group_add_failed')
    return jsonify(success=True, group_id=group_id, message=_t('api.library_group.added'))


@library_bp.route('/api/media/library-groups/edit', methods=['POST'])
@admin_required
def edit_library_group():
    db_type, group_id, name = _form_media_type(), _required_group_id(), _required_group_name()
    try:
        CategoryService.edit_library_group(db_type, group_id, name)
    except Exception as error:
        return _group_write_failure(error, 'library_group_edit_failed', 'category.group_rename_failed')
    return jsonify(success=True, message=_t('api.library_group.renamed'))


@library_bp.route('/api/media/library-groups/delete', methods=['POST'])
@admin_required
def delete_library_group():
    db_type, group_id = _form_media_type(), _required_group_id()
    try:
        CategoryService.delete_library_group(db_type, group_id)
    except Exception as error:
        return _group_write_failure(error, 'library_group_delete_failed', 'category.group_delete_failed')
    return jsonify(success=True, message=_t('api.library_group.deleted'))


def _library_kind_write_failure(error, operation):
    if database_busy(error):
        return query_failure(error)
    return failure_response(error, 500, f'library_kind_{operation}_failed', f'api.library_kind.{operation}_failed')


@library_bp.route('/api/media/library-kinds/add', methods=['POST'])
@admin_required
def add_library_kind():
    """카테고리 속성(만화/도서/잡지 등) 종류 추가 (관리자 전용)"""
    db_type = _form_media_type()
    try:
        code = CategoryService.add_library_kind(
            db_type, request.form.get('code', ''), request.form.get('name', '')
        )
        return jsonify({'success': True, 'code': code, 'message': _t('api.library_kind.added')})
    except LibraryFormError as error:
        return request_rejection(400, error.code, error.key, **error.values)
    except Exception as error:
        return _library_kind_write_failure(error, 'add')


@library_bp.route('/api/media/library-kinds/edit', methods=['POST'])
@admin_required
def edit_library_kind():
    """속성 이름 변경 (코드는 바꿀 수 없다)"""
    db_type = _form_media_type()
    try:
        CategoryService.edit_library_kind(db_type, request.form.get('code', ''), request.form.get('name', ''))
        return jsonify({'success': True, 'message': _t('api.library_kind.edited')})
    except LibraryFormError as error:
        return request_rejection(400, error.code, error.key, **error.values)
    except Exception as error:
        return _library_kind_write_failure(error, 'edit')


@library_bp.route('/api/media/library-kinds/delete', methods=['POST'])
@admin_required
def delete_library_kind():
    """속성 삭제 - 기본 속성과 사용 중인 속성은 삭제할 수 없다"""
    db_type = _form_media_type()
    try:
        CategoryService.delete_library_kind(db_type, request.form.get('code', ''))
        return jsonify({'success': True, 'message': _t('api.library_kind.deleted')})
    except LibraryFormError as error:
        return request_rejection(400, error.code, error.key, **error.values)
    except Exception as error:
        return _library_kind_write_failure(error, 'delete')


@library_bp.route('/api/media/library-groups/move', methods=['POST'])
@admin_required
def move_library_groups():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'invalid_group_order', 'api.library_mutation.group_order_invalid')
    db_type = payload.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.library_group.invalid_type')
    try:
        CategoryService.move_library_groups(db_type, payload.get('items'))
    except ValueError:
        return request_rejection(400, 'invalid_group_order', 'api.library_mutation.group_order_invalid')
    except Exception as error:
        return failure_response(error, 500, 'group_order_failed', 'api.library_mutation.group_order_failed')
    return jsonify(success=True, message=_t('api.library_mutation.group_order_saved'))


@library_bp.route('/api/media/plugin-groups/assign', methods=['POST'])
@admin_required
def assign_plugin_groups():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = payload.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.library_group.invalid_type')
    try:
        CategoryService.assign_plugin_groups(db_type, payload.get('items'))
    except LibraryFormError as error:
        return request_rejection(400, error.code, error.key, **error.values)
    except Exception as error:
        return failure_response(error, 500, 'plugin_group_assign_failed', 'api.library_kind.plugin_group_save_failed')
    return jsonify(success=True, message=_t('api.library_kind.plugin_group_saved'))


@library_bp.route('/api/media/libraries/move', methods=['POST'])
@admin_required
def move_media_libraries():
    # The older transfer form shares this URL with JSON ordering requests.
    if request.mimetype in ('application/x-www-form-urlencoded', 'multipart/form-data') and (
        {'id', 'from_type', 'to_type'} <= request.form.keys()
    ):
        return request_rejection(409, 'library_transfer_unavailable', 'api.err_library_transfer_unavailable')
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'invalid_library_order', 'api.err_library_order_input')
    db_type = payload.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.library_group.invalid_type')
    try:
        raw_section = payload.get('section_id') if is_postgresql_mode() else None
        if raw_section is None:
            CategoryService.move_libraries(db_type, payload.get('items'))
        else:
            section_id = parse_media_id(raw_section)
            if section_id is None:
                return request_rejection(400, 'invalid_library_section', 'api.invalid_catalog_query')
            CategoryService.move_libraries(db_type, payload.get('items'), section_id=section_id)
    except ValueError:
        return request_rejection(400, 'invalid_library_order', 'api.err_library_order_input')
    except Exception as error:
        return failure_response(error, 500, 'library_order_failed', 'api.err_library_order_failed')
    return jsonify(success=True, message=_t('api.msg_library_order_saved'))


def get_db_path_for_scan(db_type):
    """db_type에 대응하는 스캔 대상 데이터베이스 경로/식별자 반환 (MariaDB 모드 대응)"""
    return database.get_db_path(db_type)

def _library_confirmation(mismatch):
    reference = request_reference()
    response = jsonify(
        success=False, needs_confirmation=True, error=mismatch['message'],
        confirm_message=mismatch['confirm_message'], mismatch_kind=mismatch['kind'],
        error_code='library_media_mismatch', error_id=reference,
    )
    response.status_code = 409
    return protect_reference(response, reference)


def _library_form_rejection(code, message, status=400):
    reference = request_reference()
    current_app.logger.warning('%s [%s] at %s', code, reference, request.endpoint)
    response = jsonify(success=False, error=message, error_code=code, error_id=reference)
    response.status_code = status
    return protect_reference(response, reference)


def _library_id_from_form():
    raw_id = request.form.get('id')
    if raw_id in (None, ''):
        abort(_library_form_rejection('library_id_required', _t('api.err_library_id_required')))
    try:
        library_id = int(raw_id)
    except ValueError:
        library_id = 0
    if not 0 < library_id <= 2**63 - 1:
        abort(_library_form_rejection('invalid_library_id', _t('api.library_mutation.invalid_id')))
    return library_id


# Library states, not form mistakes: the request may succeed later or never.
_LIBRARY_STATE_STATUS = {
    'library_not_found': 404,
    'library_pending': 409,
    'library_scan_active': 409,
    'category_operation_state_changed': 409,
    'category_transfer_inconsistent': 409,
    'category_operation_missing': 404,
    'category_operation_active': 409,
    'category_operation_already_done': 409,
}
_TRANSFER_TYPES = ('general', 'adult')
# Queue keys of category steps (services/scanner_queue.py _get_task_key).
_CATEGORY_TASK_KEY = re.compile(r'library_(delete|transfer)_(general|adult|audiobook|video)_[1-9][0-9]{0,18}')


def _library_write_failure(error, operation):
    if isinstance(error, LibraryFormError):
        return _library_form_rejection(error.code, str(error), _LIBRARY_STATE_STATUS.get(error.code, 400))
    if isinstance(error, ValueError):
        return _library_form_rejection('invalid_library_settings', _t('api.library_mutation.invalid_form'))
    if operation != 'delete' and database.is_unique_constraint_error(error):
        return _library_form_rejection('library_name_exists', _t('api.err_library_name_exists'))
    if database_busy(error):
        return query_failure(error)
    return failure_response(error, 500, f'library_{operation}_failed', f'api.library_mutation.{operation}_failed')


@library_bp.route('/api/media/libraries/add', methods=['POST'])
@admin_required
def add_media_library():
    """신규 라이브러리 카테고리 추가 및 즉시 스캔"""
    db_type = _form_media_type()
    name = request.form.get('name', '').strip()
    physical_path = request.form.get('physical_path', '').strip()

    raw_paths = [p.strip() for p in str(physical_path or '').replace('\r', '').split('\n') if p.strip()]
    is_remote_val = request.form.get('is_remote')
    is_remote = parse_remote_flag(is_remote_val, raw_paths)

    target_paths, error = validate_library_paths(physical_path, is_remote=is_remote)
    if error:
        return _library_form_rejection('invalid_library_path', error)

    mismatch = detect_library_media_mismatch(db_type, target_paths, is_remote=is_remote)
    confirm_override = request.form.get('confirm_media_mismatch', '0') in ('1', 'true', 'True', 'on')
    if mismatch and not confirm_override:
        return _library_confirmation(mismatch)

    if not name:
        return _library_form_rejection('library_name_required', _t('api.err_name_required'))
    if len(name) > MAX_LIBRARY_NAME_LENGTH:
        return _library_form_rejection('library_name_too_long', _t('api.library_mutation.name_too_long', limit=MAX_LIBRARY_NAME_LENGTH))

    is_remote_val = request.form.get('is_remote')
    is_remote = parse_remote_flag(is_remote_val, target_paths)
    hide_cover = 1 if request.form.get('hide_cover', '0') in ('1', 'true', 'True', 'on') else 0
    hide_title = 1 if request.form.get('hide_title', '0') in ('1', 'true', 'True', 'on') else 0
    use_folder_cover = 1 if request.form.get('use_folder_cover', '0') in ('1', 'true', 'True', 'on') else 0
    cover_aspect_ratio = request.form.get('cover_aspect_ratio', '4:3').strip()
    if cover_aspect_ratio not in COVER_ASPECT_RATIOS:
        cover_aspect_ratio = '4:3'
    rclone_rc_url = normalize_rclone_url(request.form.get('rclone_rc_url'))
    icon = request.form.get('icon', 'fa-book').strip() or 'fa-book'
    color = request.form.get('color', '#94a3b8').strip() or '#94a3b8'
    gdrive_copy_remote = request.form.get('gdrive_copy_remote', '').strip() or None
    gdrive_view_local_mirror_path = request.form.get('gdrive_view_local_mirror_path', '').strip() or None
    # 속성은 선택 항목이다 - 보내지 않으면 '미지정'이라 기존 호출(자동화 등)이 그대로 동작한다.
    content_kind = request.form.get('content_kind')
    try:
        group_id = _parse_group_id(request.form.get('group_id'))
    except ValueError:
        return _library_form_rejection('invalid_group_id', _t('api.library_group.invalid_id'))

    initial_scan = {"initial_scan_requested_by": session["user_id"]} if is_postgresql_mode() else {}
    raw_section = request.form.get("section_id") if is_postgresql_mode() else None
    if raw_section is not None:
        section_id = parse_media_id(raw_section)
        if section_id is None:
            return request_rejection(400, "invalid_library_section", "api.invalid_catalog_query")
        initial_scan["section_id"] = section_id
    try:
        library_id = CategoryService.add_library(
            db_type, name, physical_path, is_remote, rclone_rc_url, icon, color,
            hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path,
            cover_aspect_ratio, hide_title, content_kind,
            use_folder_cover=use_folder_cover,
            grant_existing_users=True,
            **initial_scan,
        )
    except Exception as error:
        return _library_write_failure(error, 'add')
    
    # 즉시 스캔 비동기 수행
    if initial_scan:
        return jsonify(success=True, library_id=library_id, scan_queued=True, message=_t('api.msg_library_added'))
    scan_queued = False
    try:
        db_path = get_db_path_for_scan(db_type)
        from services.scanner_queue import scanner_queue
        scan_queued = scanner_queue.enqueue('library_scan', db_type=db_type, db_path=db_path,
                             library_id=library_id, physical_path=physical_path, force=False,
                             initial_add_scan=True, trigger_type='manual', is_cron=False)
        SchedulerService.reload_all_jobs()
    except Exception as e:
        print(f"[API] Background scan failed: {e}")
    
    return jsonify({'success': True, 'library_id': library_id, 'scan_queued': scan_queued,
                    'message': _t('api.msg_library_added')})

@library_bp.route('/api/media/libraries/edit', methods=['POST'])
@admin_required
def edit_media_library():
    """라이브러리 카테고리 정보 수정 및 재스캔"""
    db_type = _form_media_type()
    library_id = _library_id_from_form()
    name = request.form.get('name', '').strip()
    physical_path = request.form.get('physical_path', '').strip()

    raw_paths = [p.strip() for p in str(physical_path or '').replace('\r', '').split('\n') if p.strip()]
    is_remote_val = request.form.get('is_remote')
    is_remote = parse_remote_flag(is_remote_val, raw_paths)

    target_paths, error = validate_library_paths(physical_path, is_remote=is_remote)
    if error:
        return _library_form_rejection('invalid_library_path', error)
    
    mismatch = detect_library_media_mismatch(db_type, target_paths, is_remote=is_remote)
    confirm_override = request.form.get('confirm_media_mismatch', '0') in ('1', 'true', 'True', 'on')
    if mismatch and not confirm_override:
        return _library_confirmation(mismatch)
    
    if not name:
        return _library_form_rejection('library_name_required', _t('api.err_name_required'))
    if len(name) > MAX_LIBRARY_NAME_LENGTH:
        return _library_form_rejection('library_name_too_long', _t('api.library_mutation.name_too_long', limit=MAX_LIBRARY_NAME_LENGTH))
    
    hide_cover = 1 if request.form.get('hide_cover', '0') in ('1', 'true', 'True', 'on') else 0
    hide_title = 1 if request.form.get('hide_title', '0') in ('1', 'true', 'True', 'on') else 0
    use_folder_cover_provided = 'use_folder_cover' in request.form
    use_folder_cover = 1 if request.form.get('use_folder_cover', '0') in ('1', 'true', 'True', 'on') else 0
    cover_aspect_ratio = request.form.get('cover_aspect_ratio', '4:3').strip()
    if cover_aspect_ratio not in COVER_ASPECT_RATIOS:
        cover_aspect_ratio = '4:3'
    rclone_rc_url = normalize_rclone_url(request.form.get('rclone_rc_url'))
    icon = request.form.get('icon', 'fa-book').strip() or 'fa-book'
    color = request.form.get('color', '#94a3b8').strip() or '#94a3b8'
    raw_content_kind = request.form.get('content_kind')
    try:
        group_id = _parse_group_id(request.form.get('group_id'))
    except ValueError:
        return _library_form_rejection('invalid_group_id', _t('api.library_group.invalid_id'))

    # 기존 라이브러리 정보 가져오기 (경로 변경 여부 판단용)
    try:
        old_library = CategoryService.get_library_by_id(db_type, library_id)
    except Exception as error:
        return failure_response(error, 500, 'library_read_failed', 'api.err_internal')
    if not old_library:
        return _library_form_rejection('library_not_found', _t('api.err_library_not_found'), 404)

    # The Drive controls are absent when developer mode is off. An explicit
    # empty value still disconnects the remote when the controls are available.
    gdrive_copy_remote = request.form.get(
        'gdrive_copy_remote', old_library.get('gdrive_copy_remote') or '').strip() or None
    gdrive_view_local_mirror_path = request.form.get(
        'gdrive_view_local_mirror_path', old_library.get('gdrive_view_local_mirror_path') or '').strip() or None
    old_folder_cover_value = int(old_library.get('use_folder_cover') or 0)

    if raw_content_kind is None:
        content_kind = old_library.get('content_kind') or 'unspecified'
    else:
        content_kind = raw_content_kind.strip().lower()
    if not use_folder_cover_provided:
        # Older clients do not send the optional folder-cover field. Preserve
        # the existing setting during an otherwise unrelated library edit.
        use_folder_cover = old_folder_cover_value

    scan_request = {"rescan_requested_by": session["user_id"]} if is_postgresql_mode() else {}
    try:
        queued = CategoryService.edit_library(
            db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover,
            group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio,
            hide_title, content_kind, use_folder_cover=use_folder_cover, **scan_request,
        )
    except Exception as error:
        return _library_write_failure(error, 'edit')
    if scan_request:
        msg_key = 'api.msg_library_edited_with_scan' if queued else 'api.msg_library_edited_meta_only'
        return jsonify(success=True, message=_t(msg_key), scan_queued=bool(queued))
    
    # 경로 변경 또는 폴더 표지 활성화 시 스캔을 등록한다.
    scan_enqueued = False
    try:
        old_path = CategoryService._clean_physical_path(old_library['physical_path'])
        new_path = CategoryService._clean_physical_path(physical_path)
        is_path_changed = (old_path != new_path)
        
        folder_cover_just_enabled = bool(use_folder_cover and not old_folder_cover_value)
        if is_path_changed or folder_cover_just_enabled:
            db_path = get_db_path_for_scan(db_type)
            from services.scanner_queue import scanner_queue
            scan_enqueued = scanner_queue.enqueue(
                'library_scan', db_type=db_type, db_path=db_path, library_id=library_id,
                physical_path=physical_path, force=False, trigger_type='manual', is_cron=False)
            if scan_enqueued:
                print(f"[API] Category {library_id} scan enqueued.")
        else:
            print(f"[API] Category {library_id} meta updated (no path change). Scan skipped.")
            
        SchedulerService.reload_all_jobs()
    except Exception as e:
        print(f"[API Warning] Conditional background scan triggering failed: {e}")
    
    msg_key = 'api.msg_library_edited_with_scan' if scan_enqueued else 'api.msg_library_edited_meta_only'
    return jsonify(success=True, message=_t(msg_key), scan_queued=scan_enqueued)

@library_bp.route('/api/media/libraries/delete', methods=['POST'])
@admin_required
def delete_media_library():
    """라이브러리 카테고리 및 도서 연쇄 삭제"""
    db_type = _form_media_type()
    library_id = _library_id_from_form()
    
    if not library_id:
        return jsonify({'success': False, 'error': _t('api.err_library_id_required')}), 400
    
    try:
        # Marks the library and queues the delete steps (services/category_service.py).
        CategoryService.delete_library(db_type, library_id)
    except Exception as error:
        return _library_write_failure(error, 'delete')
    if is_postgresql_mode():
        return jsonify(success=True, queued=False, message=_t('api.library_operation.deleted'))
    SchedulerService.remove_job(db_type, library_id)
    return jsonify(success=True, queued=True, message=_t('api.library_operation.delete_queued'))


@library_bp.route('/api/media/libraries/transfer', methods=['POST'])
@admin_required
def transfer_media_library():
    """Move a library between the general and adult stores through the scanner queue."""
    library_id = _library_id_from_form()
    from_type = request.form.get('from_type', '')
    to_type = request.form.get('to_type', '')
    if from_type not in _TRANSFER_TYPES or to_type not in _TRANSFER_TYPES or from_type == to_type:
        return _library_form_rejection('library_transfer_types', _t('api.library_operation.transfer_types'))
    try:
        CategoryService.move_library(from_type, to_type, library_id)
    except Exception as error:
        return _library_write_failure(error, 'transfer')
    # The source's schedule ends now. The receiver's schedule is loaded and skips runs until the move is done.
    SchedulerService.remove_job(from_type, library_id)
    try:
        SchedulerService.reload_all_jobs()
    except Exception as error:
        current_app.logger.warning('Schedule reload after a library move deferred (%s)', type(error).__name__)
    return jsonify(success=True, queued=True, message=_t('api.library_operation.move_queued'))


@library_bp.route('/api/media/libraries/operations/retry', methods=['POST'])
@admin_required
def retry_category_operation():
    """Queue a failed category delete or move again (JSON {"task_key": ...})."""
    task_key = admin_mutation_json().get('task_key')
    if not isinstance(task_key, str) or not _CATEGORY_TASK_KEY.fullmatch(task_key):
        return _library_form_rejection('invalid_category_task_key', _t('api.library_operation.invalid_task_key'))
    try:
        CategoryService.retry_category_operation(task_key)
    except Exception as error:
        return _library_write_failure(error, 'retry')
    return jsonify(success=True, queued=True, message=_t('api.library_operation.retry_queued'))

@library_bp.route('/api/media/libraries/schedules', methods=['GET'])
@admin_required
def get_libraries_schedules():
    """Return scheduler status for libraries in the selected media store."""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return admin_api_error('invalid_media_type', _t('api.err_invalid_media_type'), 400)
    try:
        if is_postgresql_mode():
            from services.catalog.folder_watch import watch_statuses
            from services.catalog.scan_schedule import get_library_schedules

            rows = get_library_schedules(db_type)
            watches = watch_statuses([row['id'] for row in rows]) if db_type in ('general', 'adult') else {}
            libraries = []
            for row in rows:
                timestamp = row['last_scanned_at']
                value = timestamp.isoformat() if timestamp else None
                library = _format_library_row({**row, 'last_scanned_at': value, 'last_scanned_at_iso': value})
                if row['id'] in watches:
                    library['watch'] = watches[row['id']]
                libraries.append(library)
            response = jsonify(success=True, libraries=libraries)
            response.cache_control.private = True
            response.cache_control.no_store = True
            response.vary.add('Cookie')
            return response
        rows = CategoryRepository.get_all_libraries(db_type)
        libraries = [_format_library_row(row) for row in rows]
        if db_type in ('general', 'adult'):
            from services.folder_watch_service import status
            for library in libraries:
                library['watch'] = status(f"{db_type}:{library['id']}")
        from services.scanner_queue import scanner_queue
        libraries = apply_running_scan_status(libraries, db_type, scanner_queue.get_queue_status())
        response = jsonify(success=True, libraries=libraries)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    except Exception as error:
        return failure_response(error, 500, 'library_query_failed', 'api.err_internal')


def _cron_validation_error(cron):
    try:
        CronTrigger.from_crontab(normalize_cron_expression(cron))
    except ValueError as error:
        return admin_api_error('invalid_cron', _t('api.err_invalid_cron', error=str(error)), 400)
    return None


def _sync_saved_library_schedule(db_type, library_id, message_code, **fields):
    """Read back the stored schedule and reconcile the current worker's timer."""
    try:
        row = CategoryRepository.get_library_by_id(db_type, library_id)
        if not row:
            return admin_api_error('library_not_found', _t('api.err_library_not_found'), 404)
        cron = row['cron_schedule']
        enabled = row['schedule_enabled'] == 1
        if cron and enabled:
            db_path = get_db_path_for_scan(db_type)
            if not SchedulerService.register_job(db_type, db_path, library_id, row['physical_path'], cron):
                raise RuntimeError('Stored cron could not be registered')
        else:
            SchedulerService.remove_job(db_type, library_id, raise_on_error=True)
        return jsonify(success=True, message_code=message_code, schedule_enabled=int(enabled), **fields)
    except Exception as error:
        return failure_response(error, 503, 'library_schedule_apply_failed', 'api.err_internal')


def _save_library_schedule(db_type, library_id, save, message_code, **fields):
    """Check the library, save and set the timer, all under the category lock: a delete or move
    cannot mark the library before the save, and its timer cleanup comes after ours. save(row)
    writes and returns None, or returns the answer that refuses the request."""
    try:
        with category_operation_lock.operation_guard():
            row = CategoryRepository.get_library_by_id(db_type, library_id)
            if not row:
                return admin_api_error('library_not_found', _t('api.err_library_not_found'), 404)
            if int(row.get('pending_delete') or 0):
                # A move's receiver already copied the schedule, so a save on the source would be lost.
                return _library_form_rejection('library_pending', _t('api.library_operation.pending'), 409)
            rejection = save(row)
            if rejection is not None:
                return rejection
            return _sync_saved_library_schedule(db_type, library_id, message_code, **fields)
    except category_operation_lock.CategoryOperationBusy as error:
        return query_failure(error)
    except Exception as error:
        return failure_response(error, 503, 'library_schedule_save_failed', 'api.err_internal')


@library_bp.route('/api/media/libraries/<int:library_id>/schedule', methods=['POST'])
@admin_required
def update_library_schedule(library_id):
    """Save a cron expression and its VFS and rclone settings."""
    data = admin_mutation_json() if request.is_json else request.form
    db_type = data.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return admin_api_error('invalid_media_type', _t('api.err_invalid_media_type'), 400)
    cron = data.get('cron_schedule')
    if cron is not None and not isinstance(cron, str):
        return admin_api_error('invalid_cron', _t('api.err_invalid_cron_general'), 400)
    cron = (cron or '').strip() or None
    if cron and len(cron) > 50:
        return admin_api_error('cron_too_long', _t('api.err_cron_too_long'), 400)
    if cron:
        invalid = _cron_validation_error(cron)
        if invalid is not None:
            return invalid
    rclone_url = data.get('rclone_rc_url')
    if rclone_url is not None and not isinstance(rclone_url, str):
        return admin_api_error('invalid_rclone_url', _t('api.err_invalid_rclone_url'), 400)
    rclone_url = normalize_rclone_url(rclone_url)
    vfs_refresh = parse_account_access_flag(data.get('vfs_refresh_before_scan'))
    if is_postgresql_mode():
        if rclone_url or vfs_refresh:
            return request_rejection(422, 'postgresql_setting_unavailable',
                                     'api.settings_update.postgresql_unavailable', invalid_field='rclone_rc_url')
        return _save_postgresql_schedule(db_type, library_id, 'library_schedule_updated', cron=cron or '')

    def save(_row):
        CategoryRepository.update_schedule(db_type, library_id, cron, vfs_refresh, rclone_url)

    with _library_schedule_updates:
        return _save_library_schedule(db_type, library_id, save, 'library_schedule_updated',
                                      message=_t('api.msg_schedule_updated'))


@library_bp.route('/api/media/libraries/<int:library_id>/schedule-enabled', methods=['POST'])
@admin_required
def update_library_schedule_enabled(library_id):
    """Change automatic scheduling while preserving the stored cron expression."""
    data = admin_mutation_json() if request.is_json else request.form
    db_type = data.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return admin_api_error('invalid_media_type', _t('api.err_invalid_media_type'), 400)
    if request.is_json and 'enabled' not in data:
        return admin_api_error('invalid_access_flag', _t('api.invalid_access_flag'), 400)
    enabled = bool(parse_account_access_flag(data.get('enabled')))
    if is_postgresql_mode():
        return _save_postgresql_schedule(db_type, library_id, 'library_schedule_enabled_updated', enabled=enabled)

    def save(row):
        if enabled and row['cron_schedule']:
            invalid = _cron_validation_error(row['cron_schedule'])
            if invalid is not None:
                return invalid
        CategoryRepository.update_schedule_enabled(db_type, library_id, enabled)
        return None

    with _library_schedule_updates:
        return _save_library_schedule(db_type, library_id, save, 'library_schedule_enabled_updated')


def _save_postgresql_schedule(db_type, library_id, message_code, **changes):
    from services.catalog.scan_schedule import save_library_schedule

    if db_type not in MEDIA_DB_TYPES or parse_media_id(library_id) is None:
        return admin_api_error('invalid_media_type', _t('api.err_invalid_media_type'), 400)
    try:
        result = save_library_schedule(db_type, library_id, **changes)
        if result is None:
            return admin_api_error('library_not_found', _t('api.err_library_not_found'), 404)
        return jsonify(success=True, message_code=message_code, **result)
    except ValueError as error:
        return admin_api_error('invalid_cron', _t('api.err_invalid_cron', error=str(error)), 400)
    except Exception as error:
        return failure_response(error, 503, 'library_schedule_save_failed', 'api.err_internal')


def _format_library_row(r):
    """DB 행을 JSON 형식으로 변환"""
    return {
        'id': r['id'],
        'name': r['name'],
        'physical_path': r['physical_path'],
        'cron_schedule': r['cron_schedule'] or '',
        'schedule_enabled': int(r['schedule_enabled']) if r['schedule_enabled'] is not None else 1,
        'last_scanned_at': r['last_scanned_at'] or '-',
        'last_scanned_at_iso': library_scan_time_iso(r['last_scanned_at'], r.get('last_scanned_at_iso')),
        'scan_status': r['scan_status'] or 'ready',
        'is_remote': r['is_remote'] or 0,
        'vfs_refresh_before_scan': r['vfs_refresh_before_scan'] or 0,
        'rclone_rc_url': r['rclone_rc_url'] or ''
    }
