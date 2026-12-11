# -*- coding: utf-8 -*-
from flask import Blueprint, jsonify, session
from werkzeug.exceptions import HTTPException

from api.auth import admin_api_error, admin_mutation_json, admin_required, parse_account_access_flag
from api.helpers.validation import parse_media_id
from repositories.category_repository import CategoryRepository
from repositories.user_repository import UserRepository
from services import account_write_service as accounts
from repositories.settings_repository import SettingsRepository
from services.content_rating_service import SUPPORTED_CONTENT_RATING_LEVELS
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_details, failure_response, protect_reference
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES

permission_bp = Blueprint('permission', __name__)


class PermissionInputError(ValueError):
    """A category permission record is missing required input."""


def _fetch_library_permissions(db_type, include_plugins=False, primary_users=None):
    postgresql = is_postgresql_mode()
    if postgresql:
        from repositories.catalog.permission_repository import PermissionRepository

        libraries, raw_perms = PermissionRepository.list_library_matrix(db_type)
    else:
        libraries = CategoryRepository.get_all_libraries(db_type)
        raw_perms = UserRepository.get_all_category_permissions(db_type)
    categories = [
        {'id': library['id'], 'name': library['name'], 'db_type': db_type}
        for library in libraries
    ]

    if include_plugins and db_type == 'general':
        try:
            from services.metadata_factory import MetadataFactory
            providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)
            for p in providers:
                if p.get('enabled') and p.get('category_tab'):
                    cat_tab = p.get('category_tab')
                    title = cat_tab.get('title') if isinstance(cat_tab, dict) else p.get('name')
                    categories.append({
                        'id': f"plugin_{p['id']}",
                        'name': f"🧩 {title}",
                        'db_type': 'plugin'
                    })
        except Exception as p_err:
            print(f"[PermissionRoutes] Failed to fetch plugin categories: {p_err}")

    owners = None
    if db_type != 'general' and not postgresql:
        if primary_users is None:
            primary_users = UserRepository.get_all_users('general')
        by_name = {row['username']: row['id'] for row in primary_users}
        owners = {row['id']: by_name[row['username']] for row in UserRepository.get_all_users(db_type)
                  if row['username'] in by_name}

    permissions = {}
    for row in raw_perms:
        local_id = row['user_id']
        if owners is not None and local_id not in owners:
            continue
        uid = str(local_id if owners is None else owners[local_id])
        lid = str(row['library_id'])
        if uid not in permissions:
            permissions[uid] = {}
        permissions[uid][f"{db_type}_{lid}"] = bool(row['has_access'])

    if include_plugins and db_type == 'general':
        perm_map = SettingsRepository.get_settings_by_prefix('PERM_CATEGORY_')
        user_rows = [u['id'] for u in UserRepository.get_all_users(db_type)]
        for uid in user_rows:
            uid_str = str(uid)
            if uid_str not in permissions:
                permissions[uid_str] = {}
            for cat in categories:
                if cat['db_type'] == 'plugin':
                    key_perm = f"PERM_CATEGORY_{uid_str}_{cat['id']}"
                    val = perm_map.get(key_perm, '1')
                    permissions[uid_str][f"{db_type}_{cat['id']}"] = (val == '1')

    return categories, permissions

@permission_bp.route('/api/admin/permissions', methods=['GET'])
@admin_required
def get_permissions():
    """사용자 목록, 세션별 카테고리/접근 권한 현황 조회"""
    try:
        # 1. 사용자 목록 조회 (general DB 기준)
        users = UserRepository.get_all_users('general')
        general_categories, general_permissions = _fetch_library_permissions('general', include_plugins=True)
        audiobook_categories, audiobook_permissions = _fetch_library_permissions('audiobook', primary_users=users)
        video_categories, video_permissions = _fetch_library_permissions('video', primary_users=users)

        response = jsonify({
            'success': True,
            'users': users,
            'sessions': [
                {
                    'id': 'general',
                    'title': '일반 도서',
                    'subtitle': '일반 카테고리와 플러그인 권한',
                    'kind': 'matrix'
                },
                {
                    'id': 'adult',
                    'title': '성인 서재',
                    'subtitle': '성인 도서 DB 접근 권한',
                    'kind': 'switch',
                    'field': 'has_adult_access'
                },
                {
                    'id': 'audiobook',
                    'title': '오디오북 서재',
                    'subtitle': '오디오북 카테고리 권한',
                    'kind': 'matrix'
                },
                {
                    'id': 'video',
                    'title': '영상 강좌',
                    'subtitle': '영상 강좌 카테고리 권한',
                    'kind': 'matrix'
                },
                {
                    'id': 'download',
                    'title': '파일 다운로드',
                    'subtitle': '원본 도서 파일 다운로드 허용 권한',
                    'kind': 'switch',
                    'field': 'has_download_access'
                },
                {
                    'id': 'content_rating',
                    'title': '콘텐츠 등급',
                    'subtitle': '일반 도서관 내 등급(books_lv)/성인 장르·태그 콘텐츠 열람 허용 범위',
                    'kind': 'rating_select',
                    'field': 'content_rating_max'
                }
            ],
            'matrices': {
                'general': {
                    'categories': general_categories,
                    'permissions': general_permissions,
                },
                'audiobook': {
                    'categories': audiobook_categories,
                    'permissions': audiobook_permissions,
                },
                'video': {
                    'categories': video_categories,
                    'permissions': video_permissions,
                }
            }
        })
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    except Exception as error:
        return failure_response(error, 500, 'permission_read_failed', 'api.err_internal')

def _check_permission_owner(db_type, user_id):
    primary = UserRepository.find_by_id('general', user_id)
    if not primary:
        raise accounts.AccountConflict('사용자를 찾을 수 없습니다.')
    if db_type in ('general', 'plugin') or is_postgresql_mode():
        return
    mirror = UserRepository.find_by_id(db_type, user_id)
    if not mirror or mirror['username'] != primary['username']:
        raise accounts.AccountConflict('이 보관함의 사용자 번호가 일치하지 않아 권한을 변경할 수 없습니다.')


def _apply_single_permission_change(change):
    """change 1건({user_id, library_id, has_access, target_db})을 실제로 반영한다.
    plugin_ 접두사 카테고리는 settings 키-값 저장소로, 나머지는 실제 라이브러리 권한 테이블로 간다
    (기존 /update 엔드포인트의 분기를 그대로 옮긴 것 - bulk-update/copy-from-user와 공유)."""
    if not isinstance(change, dict):
        raise PermissionInputError(_t('api.expected_json_object'))
    user_id = change.get('user_id')
    library_id = change.get('library_id')
    has_access = 1 if change.get('has_access') else 0
    target_db = change.get('target_db', 'general')

    if not isinstance(user_id, (int, str)) or not isinstance(library_id, (int, str)) or str(library_id).strip() == '':
        raise PermissionInputError('user_id와 library_id는 필수 항목입니다.')
    if target_db not in (*MEDIA_DB_TYPES, 'plugin'):
        raise PermissionInputError(_t('api.err_invalid_media_type'))

    plugin = target_db == 'plugin' or str(library_id).startswith('plugin_')
    if is_postgresql_mode() and not plugin:
        from repositories.catalog.permission_repository import PermissionRepository

        user_id = parse_media_id(user_id)
        library_id = parse_media_id(library_id)
        if user_id is None or library_id is None or change.get('has_access') is None:
            raise PermissionInputError('사용자, 서재, 접근 허용 여부를 확인해 주세요.')
        try:
            has_access = parse_account_access_flag(change['has_access'])
        except HTTPException:
            raise PermissionInputError(_t('api.invalid_access_flag')) from None
        PermissionRepository.set_library_grant(target_db, user_id, library_id, bool(has_access))
        return

    _check_permission_owner(target_db, user_id)
    if plugin:
        safe_library_id = str(library_id).strip()
        key_perm = f"PERM_CATEGORY_{user_id}_{safe_library_id}"
        SettingsRepository.set_value(key_perm, str(has_access))
    else:
        UserRepository.update_category_permission(target_db, user_id, library_id, has_access)


def _apply_permission_changes_bulk(changes):
    """change 목록을 순차 적용하고 (applied_count, errors) 반환. DB가 general/audiobook/video/
    plugin(설정 테이블)로 갈라져 있어 진짜 단일 트랜잭션은 못 묶으므로 best-effort 루프 +
    실패 항목 개별 보고 방식을 쓴다 - 기존 열 전체선택이 암묵적으로 하던 것과 같은 의미론이다."""
    applied = 0
    errors = []
    for idx, change in enumerate(changes):
        try:
            _apply_single_permission_change(change)
            applied += 1
        except accounts.AccountConflict as error:
            errors.append(dict(index=idx, error=str(error), error_code='account_conflict'))
        except PermissionInputError as error:
            errors.append(dict(index=idx, error=str(error), error_code='invalid_permission_change'))
        except Exception as error:
            details = failure_details(error, 'permission_write_failed', 'api.err_settings_storage')
            errors.append(dict(index=idx, **details))
    return applied, errors


def _bulk_permission_response(changes):
    applied, errors = _apply_permission_changes_bulk(changes)
    response = jsonify(success=True, applied=applied, errors=errors)
    reference = next((row['error_id'] for row in errors if 'error_id' in row), None)
    return protect_reference(response, reference) if reference else response


@permission_bp.route('/api/admin/permissions/update', methods=['POST'])
@admin_required
def update_permission():
    """사용자별 특정 카테고리 접근 권한 토글 업데이트"""
    data = admin_mutation_json()

    try:
        _apply_single_permission_change(data)
        return jsonify(success=True, message='권한 정보가 업데이트되었습니다.', message_code='permission_updated')
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except PermissionInputError as error:
        return admin_api_error('invalid_permission_change', str(error), 400)
    except Exception as error:
        return failure_response(error, 500, 'permission_write_failed', 'api.err_settings_storage')


@permission_bp.route('/api/admin/permissions/bulk-update', methods=['POST'])
@admin_required
def bulk_update_permissions():
    """여러 카테고리 권한 변경을 한 번의 요청으로 반영 (행/열 전체선택, 권한 복사 등에서 사용).
    changes: [{user_id, library_id, has_access, target_db}, ...]"""
    data = admin_mutation_json()
    changes = data.get('changes')
    if not isinstance(changes, list) or not changes:
        return admin_api_error('invalid_permission_changes', 'changes는 비어있지 않은 배열이어야 합니다.', 400)

    return _bulk_permission_response(changes)


@permission_bp.route('/api/admin/permissions/copy-from-user', methods=['POST'])
@admin_required
def copy_permissions_from_user():
    """source_user_id의 현재 카테고리 권한 상태를 target_user_ids 각각에 그대로 복사한다."""
    data = admin_mutation_json()
    source_user_id = data.get('source_user_id')
    target_user_ids = data.get('target_user_ids')
    target_db = data.get('target_db', 'general')
    if is_postgresql_mode():
        source_user_id = parse_media_id(source_user_id)

    if not source_user_id or not isinstance(target_user_ids, list) or not target_user_ids:
        return admin_api_error('invalid_permission_targets', 'source_user_id와 target_user_ids는 필수 항목입니다.', 400)
    if target_db not in MEDIA_DB_TYPES:
        return admin_api_error('invalid_media_type', _t('api.err_invalid_media_type'), 400)

    try:
        _check_permission_owner(target_db, source_user_id)
        categories, permissions = _fetch_library_permissions(target_db, include_plugins=(target_db == 'general'))
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except Exception as error:
        return failure_response(error, 500, 'permission_copy_failed', 'api.err_settings_storage')

    source_perms = permissions.get(str(source_user_id), {})
    changes = []
    for cat in categories:
        key = f"{target_db}_{cat['id']}"
        has_access = source_perms.get(key, True)
        cat_target_db = cat.get('db_type') or target_db
        for target_user_id in target_user_ids:
            if str(target_user_id) == str(source_user_id):
                continue
            changes.append({
                'user_id': target_user_id,
                'library_id': cat['id'],
                'has_access': has_access,
                'target_db': cat_target_db,
            })

    return _bulk_permission_response(changes)


def _save_account_permission(user_id, field, value, message):
    if not user_id:
        return admin_api_error('user_id_required', 'user_id는 필수 항목입니다.', 400)
    if isinstance(user_id, bool) or not isinstance(user_id, (int, str)):
        return admin_api_error('invalid_user_id', '사용자 번호가 올바르지 않습니다.', 400)
    try:
        user_id = int(user_id)
    except ValueError:
        return admin_api_error('invalid_user_id', '사용자 번호가 올바르지 않습니다.', 400)

    try:
        accounts.set_account_value(user_id, field, value)
        if user_id == int(session.get('user_id') or 0):
            session[field] = value
        return jsonify(success=True, message=message, message_code='permission_updated')
    except accounts.AccountNotFound:
        return admin_api_error('user_not_found', _t('api.user_not_found'), 404)
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except Exception as error:
        return failure_response(error, 503, 'permission_write_failed', 'api.err_settings_storage')


def _update_account_access_flag(field, message):
    data = admin_mutation_json()
    value = parse_account_access_flag(data.get(field))
    return _save_account_permission(data.get('user_id'), field, value, message)


@permission_bp.route('/api/admin/permissions/update-adult', methods=['POST'])
@admin_required
def update_adult_permission():
    """사용자별 성인도서 접근 권한 토글 업데이트"""
    return _update_account_access_flag('has_adult_access', '성인 도서 접근 권한이 변경되었습니다.')


@permission_bp.route('/api/admin/permissions/update-download', methods=['POST'])
@admin_required
def update_download_permission():
    """사용자별 파일 다운로드 접근 권한 토글 업데이트"""
    return _update_account_access_flag('has_download_access', '파일 다운로드 접근 권한이 변경되었습니다.')


@permission_bp.route('/api/admin/permissions/update-content-rating', methods=['POST'])
@admin_required
def update_content_rating_permission():
    """사용자별 콘텐츠 등급(최대 허용 books_lv 등급) 업데이트"""
    data = admin_mutation_json()
    user_id = data.get('user_id')
    content_rating_max = data.get('content_rating_max')

    if not user_id:
        return admin_api_error('user_id_required', 'user_id는 필수 항목입니다.', 400)
    try:
        content_rating_max = int(content_rating_max)
    except (TypeError, ValueError, OverflowError):
        return admin_api_error('invalid_content_rating', 'content_rating_max 값이 올바르지 않습니다.', 400)
    if content_rating_max not in SUPPORTED_CONTENT_RATING_LEVELS:
        return admin_api_error('invalid_content_rating', 'content_rating_max는 0, 15, 18, 19, 20 중 하나여야 합니다.', 400)

    return _save_account_permission(user_id, 'content_rating_max', content_rating_max, '콘텐츠 등급 권한이 변경되었습니다.')


@permission_bp.route('/api/admin/permissions/update-audiobook', methods=['POST'])
@admin_required
def update_audiobook_permission():
    """사용자별 오디오북 접근 권한 토글 업데이트"""
    return _update_account_access_flag('has_audiobook_access', '오디오북 접근 권한이 변경되었습니다.')


@permission_bp.route('/api/admin/permissions/update-video', methods=['POST'])
@admin_required
def update_video_permission():
    """사용자별 영상 강좌 접근 권한 토글 업데이트"""
    return _update_account_access_flag('has_video_access', '영상 강좌 접근 권한이 변경되었습니다.')
