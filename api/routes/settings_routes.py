# -*- coding: utf-8 -*-
"""
settings_routes.py – 시스템 설정 관리 라우터
"""
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from apscheduler.triggers.cron import CronTrigger
from flask import Blueprint, Response, current_app, request, jsonify, send_file, session
from builtin_providers import RABBIT_PROVIDER_ID
from services.mcp_proposal_service import McpProposalService, McpProposalStateError
from services.scheduler_service import SchedulerService
from repositories.settings_repository import SettingsRepository
from api.auth import admin_required, login_required
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection
from utils.i18n import _t
from utils.legacy_settings_http import legacy_settings_storage_error, protect_legacy_settings_response

settings_bp = Blueprint('settings', __name__)
settings_bp.after_request(protect_legacy_settings_response)

_PRIVATE_OPERATIONS = {
    'get_custom_themes', 'rescan_custom_themes', 'trigger_lazy_scan_api',
    'migrate_cover_storage', 'get_cover_storage_migrate_status',
    'get_mcp_pending_changes', 'approve_mcp_pending_change', 'reject_mcp_pending_change',
}


@settings_bp.after_request
def _protect_settings_operations(response):
    endpoint = (request.endpoint or '').rsplit('.', 1)[-1]
    if endpoint in _PRIVATE_OPERATIONS:
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


@settings_bp.get('/api/reader-apps/kiwiki.apk')
# Links and bookmarks made before the product was renamed use the former file name.
@settings_bp.get('/api/reader-apps/bookoasis.apk')  # kiwiki-rename: keep
@login_required
def download_reader_extension():
    """Download the original signed reader extension bundled with this release."""
    package = Path(current_app.root_path) / 'tools' / 'tachiyomi-all.bookoasis-v1.4.34-debug.apk'
    if not package.is_file():
        response = jsonify(success=False, error_code='extension_unavailable',
                           error='이 설치에 독서 앱 확장 파일이 없습니다.')
        response.cache_control.no_store = True
        return response, 404
    response = send_file(
        package,
        mimetype='application/vnd.android.package-archive',
        as_attachment=True,
        download_name='Kiwiki-Reader-1.4.34-debug.apk',
        conditional=True,
    )
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


MAX_SETTINGS_REQUEST_BYTES = 32 * 1024
MAX_SETTING_KEY_LENGTH = 64
MAX_SETTING_VALUE_DEFAULT_LENGTH = 4096
SETTING_VALUE_LIMITS = {
    'RCLONE_RC_URL': 512,
    'LAZY_SCAN_CRON': 100,
    'SCAN_IGNORE_PATTERNS': 4096,
    'TIMEZONE': 64,
    'SEARCH_SHORTCUT': 64,
    'PROXY_HEADER_TRUSTED_IPS': 2048,
    'WEBHOOK_TOKEN': 512,
    'WEBHOOK_EVENT_SECRET': 1024,
    'HOME_WIDGET_LAYOUT': 8192,
    'PLUGIN_DESK_ORDER': 8192,
    'PLUGIN_SETTINGS_ORDER': 8192,
    'PLUGIN_DESK_LOCKED': 8,
    'ADULT_GENRE_TAG_KEYWORDS': 2048,
}

# These keys have active consumers in the PostgreSQL catalog, reader or dashboard.
# Never accept a value for a legacy worker or pool configuration with no native consumer.
_POSTGRESQL_SYSTEM_SETTING_KEYS = frozenset({
    'ADULT_GENRE_TAG_KEYWORDS', 'BOOK_THUMBNAIL_WIDTH', 'COLLAPSE_DETAIL_GENRE_TAGS',
    'DASHBOARD_THEME', 'DETAIL_VOLUME_GRID_VIEW', 'PAGE_LIMIT', 'RECENT_BOOKS_LIMIT', 'SCAN_IGNORE_PATTERNS',
    'SHOW_CONTENT_RATING_BADGE', 'SHOW_SIDEBAR_CATEGORY_ALL', 'SHOW_TXT_NO_COVER_INFO_BANNER',
    'TIMEZONE',
})


# applySettingsToUI()가 모든 로그인 사용자의 화면 렌더링/동작에 사용하는 값들.
# 민감한 키(RCLONE_RC_URL, WEBHOOK_TOKEN, DB 풀 크기 등)는 절대 포함하지 않는다 -
# 그런 값은 /api/media/settings(관리자 전용)로만 제공된다.
PUBLIC_UI_SETTING_KEYS = (
    'DASHBOARD_THEME',
    'SHOW_DASHBOARD_INSIGHTS',
    'BOOK_THUMBNAIL_WIDTH',
    'PAGE_LIMIT',
    'HIDE_COMPLETED_IN_HISTORY',
    'TAG_FILTER_SEARCH_SCOPE_ALL',
    'SHOW_TXT_NO_COVER_INFO_BANNER',
    'SHOW_SIDEBAR_CATEGORY_ALL',
    'STATS_ENABLED',
    'SHOW_SIDEBAR_STATS',
    'HDD_AGGRESSIVE_WARMUP',
    'AUDIO_MINI_PLAYER_MODE',
    'AUDIO_RIGHT_DOCK_DIM_ENABLED',
    'TTS_ENABLED',
    'TTS_WAKE_LOCK',
    'DETAIL_VOLUME_GRID_VIEW',
    'COLLAPSE_DETAIL_GENRE_TAGS',
    'SHOW_CONTENT_RATING_BADGE',
    'SHOW_METADATA_CONNECTION_STATUS',
    'SMART_RECOMMEND_ENABLED',
    'BOOK_RECOMMEND_ENABLED',
    'HOME_DASHBOARD_PLUGIN_MODE',
    'DETAIL_VIEW_PROVIDER_GENERAL',
    'DETAIL_VIEW_PROVIDER_ADULT',
    'DETAIL_VIEW_PROVIDER_AUDIOBOOK',
    'DETAIL_VIEW_PROVIDER_VIDEO',
    'RATINGS_ENABLED',
)

# 사용자가 자신의 계정에서 개인화(override)할 수 있는 설정 키.
# 관리자 전역 설정(DB_POOL_SIZE, LAZY_SCAN_CRON, TIMEZONE, RCLONE_RC_URL, WEBHOOK_TOKEN 등
# 보안/스캔/시스템 값)은 절대 포함하지 않는다 - 이 목록은 UI/열람 취향에 한정된다.
USER_OVERRIDABLE_SETTING_KEYS = (
    'BOOK_THUMBNAIL_WIDTH',
    'READING_ACTIVITY_COLOR',
    'HOME_WELCOME_CONFIG',
    'DASHBOARD_THEME',
    'SHOW_DASHBOARD_INSIGHTS',
    'VIEWER_FONT_SIZE',
    'VIEWER_FONT_FAMILY',
    'VIEWER_THEME',
    'VIEWER_LINE_HEIGHT',
    'VIEWER_PARAGRAPH_SPACING',
    'DETAIL_VOLUME_GRID_VIEW',
    'COLLAPSE_DETAIL_GENRE_TAGS',
    'SHOW_CONTENT_RATING_BADGE',
    'SHOW_METADATA_CONNECTION_STATUS',
    'AUDIO_MINI_PLAYER_MODE',
    'AUDIO_RIGHT_DOCK_DIM_ENABLED',
    'SHOW_SIDEBAR_CATEGORY_ALL',
    'SHOW_SIDEBAR_STATS',
    'HIDE_COMPLETED_IN_HISTORY',
    'TAG_FILTER_SEARCH_SCOPE_ALL',
    'SHOW_TXT_NO_COVER_INFO_BANNER',
    'SMART_RECOMMEND_ENABLED',
    'BOOK_RECOMMEND_ENABLED',
    'HOME_DASHBOARD_PLUGIN_MODE',
    'HOME_WIDGET_LAYOUT',
    'PLUGIN_DESK_ORDER',
    'PLUGIN_SETTINGS_ORDER',
    'PLUGIN_DESK_LOCKED',
)

@settings_bp.route('/api/media/settings', methods=['GET'])
@admin_required
def get_system_settings():
    """모든 시스템 설정값 조회"""
    # 예전에는 도서관 종류(adult/audiobook/video)별로 settings 테이블을 따로 두고
    # ?type= 쿼리로 구분했으나, 실제로는 모두 general과 동일하거나(adult) 아무도
    # 편집한 적 없는 시드 기본값(audiobook/video)뿐이었다. 지금은 general 하나만
    # 읽고 쓰므로 type 파라미터는 무시한다 - 캐시된 구버전 JS가 여전히 붙여 보내도
    # 에러 없이 동작하도록 값만 받고 사용하지 않는다.
    try:
        # The native settings endpoint returns the effective options and key presence.
        internal_keys = {f'plugin_config_{RABBIT_PROVIDER_ID}', 'integrated_metadata_yes24_cleared'}
        settings = {k: v for k, v in SettingsRepository.get_all_settings().items()
                    if k.casefold() not in internal_keys}
        return jsonify({'success': True, 'settings': settings})
    except Exception as error:
        return legacy_settings_storage_error(error)

@settings_bp.route('/api/media/settings/public', methods=['GET'])
@login_required
def get_public_ui_settings():
    """
    화면 렌더링/동작에 필요한 공개 설정값만 반환 (관리자 여부와 무관하게 모든 로그인
    사용자가 조회 가능). 관리자가 저장한 값이 일반 사용자 세션에도 동일하게 반영되도록
    최초 로드 시 이 엔드포인트를 사용한다.
    """
    try:
        all_settings = SettingsRepository.get_all_settings()
        overrides = SettingsRepository.get_all_user_settings(session['user_id'])
        public_settings = {}
        # 전역 settings 테이블에 행이 아예 없는 키(관리자 화면에 대응 필드가 없는
        # 사용자 전용 설정, 예: DETAIL_VOLUME_GRID_VIEW)는 all_settings에 없어서
        # 예전 방식(all_settings.items()를 순회하며 필터링)으로는 사용자가 저장한
        # override 값이 있어도 응답에서 통째로 누락됐다. PUBLIC_UI_SETTING_KEYS를
        # 기준으로 순회해야 그런 키의 override도 정상적으로 내려간다.
        for k in PUBLIC_UI_SETTING_KEYS:
            if k in USER_OVERRIDABLE_SETTING_KEYS:
                effective = overrides.get(k, all_settings.get(k))
                if effective is not None:
                    public_settings[k] = effective
            elif k in all_settings:
                public_settings[k] = all_settings[k]
        return jsonify({'success': True, 'settings': public_settings,
                        'active_detail_view_providers': _active_detail_view_providers(all_settings)})
    except Exception as error:
        return legacy_settings_storage_error(error)

def _active_detail_view_providers(settings):
    """UI visibility follows usable providers, not stale saved plugin IDs."""
    from services.metadata_factory import MetadataFactory
    from utils.plugin_session_helper import resolve_plugin_sessions
    result = {}
    loaded = {}
    for kind in ('general', 'adult', 'audiobook', 'video'):
        provider_id = settings.get(f'DETAIL_VIEW_PROVIDER_{kind.upper()}', 'core') or 'core'
        result[kind] = 'core'
        if provider_id == 'core' or settings.get(f'PLUGIN_ENABLED_{provider_id}') == '0':
            continue
        try:
            if provider_id not in loaded:
                loaded[provider_id] = MetadataFactory.get_provider_by_id(provider_id)
            manifest = getattr(loaded[provider_id], 'detail_view', None)
            if isinstance(manifest, dict) and kind in resolve_plugin_sessions(manifest):
                result[kind] = provider_id
        except Exception:
            pass  # Disabled/unavailable plugins fall back to the core controls.
    return result

def _read_setting_update():
    json_request = request.is_json
    payload = request.get_json(silent=True) if json_request else request.form
    if json_request and not isinstance(payload, dict):
        return None, request_rejection(400, 'settings_body_invalid', 'api.settings_update.invalid_body')

    key = payload.get('key', '')
    if not isinstance(key, str) or not key.strip():
        return None, request_rejection(400, 'settings_key_required', 'api.err_setting_key_required',
                                       invalid_field='key')
    key = key.strip()
    if len(key) > MAX_SETTING_KEY_LENGTH:
        return None, request_rejection(400, 'settings_key_too_long', 'api.settings_update.key_too_long',
                                       invalid_field='key', limit=MAX_SETTING_KEY_LENGTH)

    # Legacy form clients may clear a value by omitting it. A JSON update has to
    # say which text to save, including an explicit empty string when clearing.
    value = payload.get('value') if json_request else payload.get('value', '')
    if not isinstance(value, str):
        return None, request_rejection(400, 'settings_value_must_be_text', 'api.settings_update.value_must_be_text',
                                       invalid_field='value')
    return (key, value.strip(), payload.get('migrate_for')), None


def _setting_value_length_error(key, value):
    limit = SETTING_VALUE_LIMITS.get(key, MAX_SETTING_VALUE_DEFAULT_LENGTH)
    if len(value) <= limit:
        return None
    if key == 'HOME_WELCOME_CONFIG':
        return request_rejection(400, 'home_welcome_value_length', 'api.home_welcome_value_length',
                                 invalid_field='value', limit=limit)
    return request_rejection(400, 'settings_value_too_long', 'api.settings_update.value_too_long',
                             invalid_field='value', limit=limit)


@settings_bp.route('/api/media/settings', methods=['POST'])
@admin_required
def update_system_setting():
    """시스템 설정값 추가 및 업데이트"""
    content_length = request.content_length
    if content_length is not None and content_length > MAX_SETTINGS_REQUEST_BYTES:
        return request_rejection(413, 'settings_body_too_large', 'api.settings_update.body_too_large')

    payload, rejection = _read_setting_update()
    if rejection is not None:
        return rejection
    key, value, _ = payload
    length_error = _setting_value_length_error(key, value)
    if length_error is not None:
        return length_error

    if key == 'TIMEZONE' and value:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            return request_rejection(400, 'timezone_invalid', 'api.settings_update.invalid_timezone',
                                     invalid_field='value')

    if key == 'LAZY_SCAN_CRON' and value:
        # Keep the running job if the scheduler cannot parse the replacement.
        try:
            CronTrigger.from_crontab(value, timezone='UTC')
        except ValueError:
            return request_rejection(400, 'lazy_scan_cron_invalid', 'api.err_invalid_cron_general',
                                     invalid_field='value')

    if key == 'DB_POOL_SIZE':
        try:
            val = int(value)
            if val < 1 or val > 50:
                raise ValueError()
        except ValueError:
            return request_rejection(400, 'db_pool_size_invalid', 'api.err_db_pool_size_range',
                                     invalid_field='value')

    if key == 'RATINGS_ENABLED' and value not in ('0', '1'):
        return request_rejection(400, 'ratings_enabled_invalid', 'api.settings_update.invalid_ratings_enabled',
                                 invalid_field='value')

    if key == 'COVER_STORAGE_ROOT' and value and not os.path.isabs(value):
        return request_rejection(400, 'cover_storage_root_invalid', 'api.settings_update.invalid_cover_root',
                                 invalid_field='value')

    if is_postgresql_mode():
        if key not in _POSTGRESQL_SYSTEM_SETTING_KEYS:
            return request_rejection(422, 'postgresql_setting_unavailable',
                                     'api.settings_update.postgresql_unavailable', invalid_field='key')
        if value and key == 'BOOK_THUMBNAIL_WIDTH' and value not in {str(width) for width in range(120, 241, 10)}:
            return request_rejection(400, 'card_width_invalid', 'settings.card_width_invalid',
                                     invalid_field='value')
        if value and key == 'PAGE_LIMIT' and value not in {'30', '60', '90', '120'}:
            return request_rejection(400, 'settings_page_limit_invalid', 'api.settings_update.page_limit_invalid',
                                     invalid_field='value')
        if value and key == 'RECENT_BOOKS_LIMIT' and (
            not value.isascii() or not value.isdecimal() or not 10 <= int(value) <= 100
        ):
            return request_rejection(400, 'settings_recent_limit_invalid', 'api.settings_update.recent_limit_invalid',
                                     invalid_field='value')

    try:
        if key.casefold() == 'integrated_metadata_yes24_cleared':
            return request_rejection(400, 'native_metadata_setting_required',
                                     'api.settings_update.use_native_metadata', invalid_field='key')
        if key.casefold() in (f'plugin_config_{RABBIT_PROVIDER_ID}', f'plugin_enabled_{RABBIT_PROVIDER_ID}'):
            # Previously cached admin clients can still submit these form keys.
            from services.plugin_service import PluginService
            update = (PluginService.save_plugin_config if key.casefold().startswith('plugin_config_')
                      else PluginService.toggle_plugin_enabled)
            success, _ = update('general', RABBIT_PROVIDER_ID, value)
            if not success:
                return request_rejection(400, 'native_metadata_setting_invalid',
                                         'api.settings_update.invalid_native_metadata', invalid_field='value')
        else:
            SettingsRepository.set_value(key, value)
        if key == 'DB_POOL_SIZE':
            import database
            database.invalidate_pool_size_cache()
        if not is_postgresql_mode() and key in ('LAZY_SCAN_CRON', 'TIMEZONE'):
            try:
                SchedulerService.reload_all_jobs()
                print(f"[API] Scheduler reloaded due to {key} change")
            except Exception as error:
                print(f"[API WARNING] Failed to reload scheduler on {key} change ({type(error).__name__})")
        if key == 'COVER_STORAGE_ROOT':
            from services.cover_storage_service import invalidate_cache
            invalidate_cache()
        return jsonify({'success': True, 'message': _t('api.msg_setting_saved', key=key)})
    except Exception as error:
        return legacy_settings_storage_error(error)

@settings_bp.route('/api/media/settings/user', methods=['GET'])
@login_required
def get_user_settings():
    """호출한 사용자 본인의 설정 오버라이드 + 전역 기본값을 병합한 유효값 반환."""
    user_id = session.get('user_id')
    try:
        effective = {}
        globals_ = SettingsRepository.get_all_settings()
        user_overrides = SettingsRepository.get_all_user_settings(user_id)
        for k in USER_OVERRIDABLE_SETTING_KEYS:
            if k in user_overrides:
                effective[k] = user_overrides[k]
            elif k in globals_:
                effective[k] = globals_[k]
        return jsonify({'success': True, 'settings': effective, 'overrides': user_overrides,
                        'defaults': {'BOOK_THUMBNAIL_WIDTH': globals_.get('BOOK_THUMBNAIL_WIDTH') or '160'}})
    except Exception as error:
        return legacy_settings_storage_error(error)

@settings_bp.route('/api/media/settings/user', methods=['POST'])
@login_required
def update_user_setting():
    """호출한 사용자 본인의 설정 오버라이드 저장 (허용 목록 내 키만)."""
    user_id = session.get('user_id')
    payload, rejection = _read_setting_update()
    if rejection is not None:
        return rejection
    key, value, migrate_for = payload
    if key not in USER_OVERRIDABLE_SETTING_KEYS:
        return request_rejection(400, 'personal_setting_not_allowed', 'api.settings_update.personal_key_not_allowed',
                                 invalid_field='key')
    length_error = _setting_value_length_error(key, value)
    if length_error is not None:
        return length_error
    try:
        if migrate_for is not None:
            if str(user_id) != migrate_for or key not in ('DASHBOARD_THEME', 'SHOW_DASHBOARD_INSIGHTS'):
                return request_rejection(400, 'personal_settings_migration_invalid',
                                         'api.settings_update.invalid_migration', invalid_field='migrate_for')
            SettingsRepository.set_user_value(user_id, key, value, only_if_absent=True)
            return jsonify(success=True, value=SettingsRepository.get_user_value(user_id, key))
        if key == 'BOOK_THUMBNAIL_WIDTH':
            if value == 'inherit':
                SettingsRepository.delete_user_value(user_id, key)
            elif value in {str(width) for width in range(120, 241, 10)}:
                SettingsRepository.set_user_value(user_id, key, value)
            else:
                return request_rejection(400, 'card_width_invalid', 'settings.card_width_invalid',
                                         invalid_field='value')
            default_width = SettingsRepository.get_value(key) or '160'
            return jsonify({'success': True, 'width': default_width if value == 'inherit' else value,
                            'default_width': default_width})
        if key == 'READING_ACTIVITY_COLOR':
            from services.user_profile_service import normalize_activity_color
            try:
                value = normalize_activity_color(value)
            except ValueError:
                return request_rejection(400, 'reading_activity_color_invalid', 'api.settings_operations.invalid_activity_color')
            SettingsRepository.set_user_value(user_id, key, value)
            return jsonify({'success': True})
        if key == 'HOME_WELCOME_CONFIG':
            from services.home_welcome_service import WelcomeConfigError, validate_welcome_config
            try:
                value = validate_welcome_config(value)
            except WelcomeConfigError as error:
                return request_rejection(400, error.code, f'api.{error.code}', invalid_field='value')
            # This UI must not report success when persistence actually failed.
            SettingsRepository.set_user_value(user_id, key, value)
            return jsonify({'success': True})
        SettingsRepository.set_user_value(user_id, key, value)
        return jsonify({'success': True, 'message': _t('api.msg_setting_saved', key=key)})
    except Exception as error:
        return legacy_settings_storage_error(error)

@settings_bp.route('/api/media/settings/trigger-lazy-scan', methods=['POST'])
@admin_required
def trigger_lazy_scan_api():
    """Lazy 표지 스캔 강제 즉시 실행 API"""
    try:
        from services.scheduler_service import run_lazy_scanner_job
        import threading
        threading.Thread(
            target=run_lazy_scanner_job,
            daemon=True
        ).start()
        return jsonify({'success': True, 'message': _t('api.msg_lazy_scanner_triggered')})
    except Exception as error:
        return failure_response(error, 500, 'lazy_scan_start_failed', 'api.settings_operations.lazy_scan_failed')

@settings_bp.route('/api/media/settings/custom-themes', methods=['GET'])
@login_required
def get_custom_themes():
    """themes/*.yaml 검증 통과분의 id/label 목록 (테마 선택 드롭다운 동적 렌더링용)."""
    try:
        from services.custom_theme_service import get_themes
        themes = [{'id': t['id'], 'label': t['label']} for t in get_themes()]
        return jsonify({'success': True, 'themes': themes})
    except Exception as error:
        return failure_response(error, 500, 'custom_themes_read_failed', 'api.settings_operations.themes_failed')

@settings_bp.route('/api/media/settings/custom-themes.css', methods=['GET'])
@login_required
def get_custom_themes_css():
    """검증 통과한 커스텀 테마들을 [data-app-theme="id"] CSS 블록으로 렌더링."""
    try:
        from services.custom_theme_service import css_version, generate_css

        css = generate_css()
        version = css_version(css)
        response = Response(css, mimetype='text/css')
        response.cache_control.private = True
        if request.args.get('v') == version:
            # 첫 화면은 지금 내용의 지문을 붙여 부른다(core.py custom_themes_css_url). 같은 URL은 내용이 같다.
            response.cache_control.max_age = 31536000
            response.cache_control.immutable = True
        else:
            response.cache_control.no_cache = True
            response.cache_control.must_revalidate = True
        response.vary.add('Cookie')
        # 내용이 그대로면 304로 본문 없이 답한다.
        response.set_etag(version)
        return response.make_conditional(request)
    except Exception as error:
        return failure_response(error, 500, 'custom_themes_css_failed', 'api.settings_operations.themes_failed')

@settings_bp.route('/api/media/settings/custom-themes/rescan', methods=['POST'])
@admin_required
def rescan_custom_themes():
    """themes/ 디렉토리를 다시 스캔해 캐시를 갱신 (관리자 전용)."""
    try:
        from services.custom_theme_service import rescan_themes
        loaded_count, rejected = rescan_themes()
        return jsonify({
            'success': True,
            'loaded_count': loaded_count,
            'rejected': rejected,
        })
    except Exception as error:
        return legacy_settings_storage_error(error)

@settings_bp.route('/api/media/settings/cover-storage/migrate', methods=['POST'])
@admin_required
def migrate_cover_storage():
    """기본 커버 경로(./covers)에 남은 파일을 현재 설정된 커버 저장 루트로 백그라운드 이관 (관리자 전용)."""
    try:
        from services.cover_storage_service import start_migration
        started, reason = start_migration()
        if not started:
            return request_rejection(400, reason, f'api.settings_operations.{reason}')
        return jsonify(success=True, message=_t('api.settings_operations.cover_migration_started'))
    except Exception as error:
        return failure_response(error, 500, 'cover_migration_start_failed', 'api.settings_operations.cover_migration_failed')

@settings_bp.route('/api/media/settings/cover-storage/migrate/status', methods=['GET'])
@admin_required
def get_cover_storage_migrate_status():
    """진행 중인/마지막 커버 이관 상태 조회 (관리자 전용)."""
    try:
        from services.cover_storage_service import get_migration_status
        status = get_migration_status()
        if status.get('error'):
            status['error'] = _t('api.settings_operations.cover_migration_failed')
        return jsonify(success=True, status=status)
    except Exception as error:
        return failure_response(error, 500, 'cover_migration_status_failed', 'api.settings_operations.cover_migration_failed')

@settings_bp.route('/api/admin/mcp-pending-changes', methods=['GET'])
@admin_required
def get_mcp_pending_changes():
    """MCP Tier B(대량/파괴적 작업) 제안 목록 조회 (관리자 전용). status 쿼리파라미터로
    필터 가능(pending/approved/rejected), 생략 시 전체."""
    try:
        status = request.args.get('status') or None
        if status not in (None, 'pending', 'approved', 'rejected'):
            return request_rejection(400, 'mcp_proposal_status_invalid', 'api.mcp_proposal.status_invalid')
        return jsonify(success=True, changes=McpProposalService.list_pending(status=status))
    except Exception as error:
        return failure_response(error, 500, 'mcp_proposal_list_failed', 'api.mcp_proposal.list_failed')

@settings_bp.route('/api/admin/mcp-pending-changes/<int:change_id>/approve', methods=['POST'])
@admin_required
def approve_mcp_pending_change(change_id):
    """MCP Tier B 제안을 승인해 실제로 DB에 반영한다 (관리자 전용). MCP_WRITE_ENABLED
    설정과 무관하게 항상 동작한다 - 이건 관리자가 인증된 웹 세션에서 직접 누르는 액션."""
    try:
        result = McpProposalService.approve(change_id, session.get('user_id'))
        return jsonify(result)
    except McpProposalStateError as error:
        return request_rejection(400, f'mcp_proposal_{error.reason}', f'api.mcp_proposal.{error.reason}')
    except Exception as error:
        return failure_response(error, 500, 'mcp_proposal_approve_failed', 'api.mcp_proposal.write_failed')

@settings_bp.route('/api/admin/mcp-pending-changes/<int:change_id>/reject', methods=['POST'])
@admin_required
def reject_mcp_pending_change(change_id):
    """관리자가 제안 상태를 거부로 기록한다."""
    data = request.get_json(silent=True)
    if data is None and not request.get_data(cache=True):
        data = {}
    if not isinstance(data, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    note = data.get('note')
    if note is not None and not isinstance(note, str):
        return request_rejection(400, 'mcp_proposal_note_invalid', 'api.mcp_proposal.note_invalid')
    try:
        result = McpProposalService.reject(change_id, session.get('user_id'), note=note)
        return jsonify(result)
    except McpProposalStateError as error:
        return request_rejection(400, f'mcp_proposal_{error.reason}', f'api.mcp_proposal.{error.reason}')
    except Exception as error:
        return failure_response(error, 500, 'mcp_proposal_reject_failed', 'api.mcp_proposal.write_failed')
