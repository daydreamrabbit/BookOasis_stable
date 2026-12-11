# -*- coding: utf-8 -*-
from flask import Blueprint, request, jsonify, session
import math
from markupsafe import escape
from builtin_providers import BUNDLED_READING_PROVIDERS, RABBIT_PROVIDER_ID

from services.metadata_service import MetadataService
from services.plugin_service import PluginService, SampleUpdateValidationError
from api.auth import login_required, check_adult_permission, admin_required, webhook_token_required
from api.helpers.plugin_requests import (
    PluginRequestError, plugin_action_from, plugin_context, plugin_id_from, plugin_json, plugin_media_type, plugin_provider,
)
from api.reader_requests import ReaderInput, integer
from utils.db_engine import is_postgresql_mode
from utils.i18n import _t
from utils.http_errors import failure_details, failure_response, protect_reference, provider_action_failure, request_rejection
from utils.legacy_settings_http import legacy_settings_storage_error, protect_legacy_settings_response
from utils.media_types import MEDIA_DB_TYPES
from utils.provider_paths import validate_provider_id
from utils.plugin_session_helper import PLUGIN_SESSION_TYPES, resolve_plugin_sessions as _resolve_plugin_sessions

plugin_routes_bp = Blueprint('media_plugin_routes', __name__)
plugin_routes_bp.after_request(protect_legacy_settings_response)


def _private_plugin_data(payload):
    response = jsonify(payload)
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _native_extension_slots(key):
    # Native statistics and related books are served as first-class features.
    # The PostgreSQL runtime has no registered providers for these legacy extension slots.
    return _private_plugin_data({'success': True, 'supported': False, key: []})


def _plugin_operation_failed(error):
    return failure_response(error, 500, 'plugin_operation_failed', 'api.err_internal')


@plugin_routes_bp.route('/api/media/metadata/plugins', methods=['GET'])
@admin_required
def get_metadata_plugins_api():
    """수동 검색 모달에 사용 가능한 메타데이터 플러그인 목록 조회"""
    try:
        if is_postgresql_mode():
            return _native_extension_slots('plugins')
        plugins = MetadataService.get_searchable_plugins()
        return jsonify({'success': True, 'plugins': plugins})
    except Exception as error:
        return legacy_settings_storage_error(error)

def _build_plugin_load_status_payload(*, include_builtin=True):
    from services.metadata_factory import MetadataFactory
    from repositories.plugin_repository import PluginRepository

    # 조회 시점 기준 최신 상태를 보장하기 위해 discovery를 1회 강제 갱신한다(캐시를 건너뜀) -
    # 이 패널은 SSH로 plugins/metadata/에 직접 파일을 넣거나 지운 경우까지 관리자가 즉시
    # 확인하려는 용도라, 성공/실패 상태 변화가 있으면 DB에도 바로 반영된다.
    MetadataFactory._discover_provider_classes(force_refresh=True)

    statuses = PluginRepository.get_latest_load_status('general')
    recent_events = PluginRepository.get_recent_load_events('general', limit=50)
    if not include_builtin:
        statuses = [row for row in statuses if row.get('plugin_id') != RABBIT_PROVIDER_ID]
        recent_events = [row for row in recent_events if row.get('plugin_id') != RABBIT_PROVIDER_ID]
    error_count = sum(1 for s in statuses if s.get('status') == 'error')

    return {
        'success': True,
        'statuses': statuses,
        'error_count': error_count,
        'recent_events': recent_events,
    }

@plugin_routes_bp.route('/api/media/plugins/load-status', methods=['GET'])
@admin_required
def get_plugin_load_status_api():
    """관리자 대시보드용 플러그인 로드 성공/실패 현황 및 최근 이력 조회"""
    try:
        if is_postgresql_mode():
            from repositories.catalog.plugin_status_repository import load_status

            return _private_plugin_data(load_status())
        return jsonify(_build_plugin_load_status_payload(include_builtin=False))
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/webhook/plugins/status', methods=['GET'])
@webhook_token_required
def get_plugin_load_status_webhook_api():
    """
    외부 연동 프로그램(모니터링 스크립트 등)용 플러그인 로드 상태 조회 API.
    관리자 세션 없이, 기존 스캔 웹훅과 동일한 WEBHOOK_TOKEN으로 인증한다(?token=... 또는 X-Webhook-Token 헤더).
    """
    try:
        return jsonify(_build_plugin_load_status_payload())
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/plugins/add-plugin-check', methods=['GET'])
def check_add_plugin_api():
    """
    비공개(private) 플러그인이 자기 자신의 선택적 활성화 여부를 스스로 판단할 수 있도록 하는 조회 API.
    베타 테스트 단계라 고정된 단일 plugin_id("security-kiwiki-plugin")만 지원하며,
    운영자가 .env/docker-compose override 또는 DB 설정값의 ADD_PLUGIN을 정확히 이 값으로
    설정해두지 않는 한, 비공개 플러그인은 이 값을 확인해 스스로 비활성 상태로 남아야 한다.
    조회한 plugin_id 하나의 일치 여부만 반환하며, ADD_PLUGIN 설정값 자체는 노출하지 않는다.
    """
    plugin_id = request.args.get('plugin_id', '').strip()
    if not plugin_id:
        return jsonify({'success': False, 'error': _t('api.err_plugin_id_missing')}), 400

    try:
        from utils.plugin_env import is_plugin_in_add_plugin_list
        enabled = is_plugin_in_add_plugin_list(plugin_id)
        return jsonify({'success': True, 'plugin_id': plugin_id, 'enabled': enabled})
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/metadata/plugins/manage', methods=['GET'])
@admin_required
def get_metadata_plugins_manage_api():
    """환경설정 > 플러그인 관리에 표시할 전체 메타데이터 플러그인 목록 조회"""
    try:
        if is_postgresql_mode():
            from repositories.catalog.plugin_status_repository import registered_plugins

            return _private_plugin_data(dict(
                success=True, read_only=True, supported=False, plugins=registered_plugins(),
            ))
        from services.metadata_factory import MetadataFactory
        # 이 화면은 플러그인별 커스텀 설정 패널(settings_ui)만 렌더링하고 카테고리
        # 뷰 번들(view ui)은 안 쓰므로 view는 뺀다.
        plugins = MetadataFactory.get_available_providers(include_view_ui=False, include_builtin=False)
        return jsonify({'success': True, 'plugins': plugins})
    except Exception as error:
        return legacy_settings_storage_error(error)

@plugin_routes_bp.route('/api/media/plugins/update-eligibility', methods=['POST'])
@login_required
def plugin_update_eligibility():
    try:
        data = plugin_json()
        plugin_id = data.get('plugin_id')
        has_plugin_id = plugin_id is not None and (not isinstance(plugin_id, str) or plugin_id.strip())
        if has_plugin_id and plugin_id_from(plugin_id).casefold() in {RABBIT_PROVIDER_ID, *BUNDLED_READING_PROVIDERS}:
            return jsonify(success=True, can_update=False, reason=_t('api.plugin_request.builtin_update'), builtin=True)

        version_keys = ('current_version', 'github_version')
        values = [data.get(key) for key in version_keys]
        if not all(isinstance(value, str) and value.strip() for value in values):
            return request_rejection(400, 'plugin_versions_required', 'api.plugin_request.versions_required')
        can_update, _ = PluginService.can_update_to_github_version(*(value.strip() for value in values))
        reason = None if can_update else _t('api.plugin_request.version_not_newer')
        return jsonify(success=True, can_update=can_update, reason=reason)
    except PluginRequestError as error:
        return error.response()
    except SampleUpdateValidationError:
        return request_rejection(400, 'plugin_version_invalid', 'api.plugin_request.invalid_version')
    except Exception as error:
        return _plugin_operation_failed(error)


@plugin_routes_bp.route('/api/media/books/search-metadata', methods=['GET'])
@admin_required
def search_book_metadata_api():
    """지정된 메타데이터 플러그인을 활용하여 도서 메타데이터 후보군 검색"""
    db_type = request.args.get('type', 'general')
    query = request.args.get('query', '').strip()
    source = request.args.get('source', '').strip() or None
    
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'metadata_invalid_type', 'api.err_invalid_media_type')
    if not query:
        return request_rejection(400, 'metadata_query_required', 'api.err_query_missing')
        
    try:
        return jsonify(MetadataService.search_metadata_with_status(db_type, query, source))
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/books/<int:book_id>/apply-metadata', methods=['POST'])
@admin_required
def apply_book_metadata_api(book_id):
    """사용자가 선택한 메타데이터 정보를 도서 정보에 최종 반영"""
    payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    if not isinstance(payload, dict):
        return request_rejection(400, 'metadata_invalid_request', 'api.favorite_json_object_required')
    db_type = payload.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'metadata_invalid_type', 'api.err_invalid_media_type')
    source = payload.get('source')
    if source is not None and not isinstance(source, str):
        return request_rejection(400, 'metadata_invalid_source', 'api.err_plugin_id_missing')
    source = (source or '').strip() or None
    if request.is_json:
        item_data = payload.get('item_data') or payload.get('aladin_item')
    else:
        item_data = {key: value for key, value in payload.items() if key not in ('type', 'source')}
    if not isinstance(item_data, dict) or not item_data:
        return request_rejection(400, 'metadata_item_required', 'api.err_metadata_missing')

    try:
        success, message = MetadataService.apply_metadata(db_type, book_id, item_data, source)
        if success:
            return jsonify({'success': True, 'message': message})
        else:
            return jsonify({'success': False, 'error': message}), 400
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/metadata/plugins/toggle', methods=['POST'])
@admin_required
def toggle_metadata_plugin_api():
    """특정 플러그인의 ON/OFF 활성화 상태를 업데이트합니다."""
    db_type = request.form.get('type', 'general')
    plugin_id = request.form.get('plugin_id', '').strip()
    enabled_val = request.form.get('enabled', '1').strip()
    
    if not plugin_id:
        return jsonify({'success': False, 'error': _t('api.err_plugin_id_missing')}), 400
        
    try:
        success, error = PluginService.toggle_plugin_enabled(db_type, plugin_id, enabled_val)
        if not success:
            return jsonify({'success': False, 'error': error}), 400
        status_txt = _t('api.status_enabled') if enabled_val == '1' else _t('api.status_disabled')
        return jsonify({'success': True, 'message': _t('api.msg_plugin_status_updated', plugin_id=plugin_id, status_txt=status_txt)})
    except Exception as error:
        return legacy_settings_storage_error(error)

@plugin_routes_bp.route('/api/media/metadata/plugins/save-config', methods=['POST'])
@admin_required
def save_metadata_plugin_config_api():
    """특정 플러그인의 JSON 설정 데이터를 DB에 저장합니다."""
    fields = request.get_json(silent=True) if request.is_json else request.form
    if not isinstance(fields, dict):
        return jsonify(success=False, error='설정 요청은 JSON 객체여야 합니다.'), 400
    db_type = fields.get('type', 'general')
    plugin_id = fields.get('plugin_id')
    config_data = fields.get('config')
    
    if not plugin_id:
        return jsonify({'success': False, 'error': _t('api.err_plugin_id_missing')}), 400
        
    if config_data is None:
        return jsonify({'success': False, 'error': _t('api.err_config_data_missing')}), 400
        
    try:
        success, error = PluginService.save_plugin_config(db_type, plugin_id, config_data)
        if not success:
            return jsonify({'success': False, 'error': error}), 400
        return jsonify({'success': True, 'message': _t('api.msg_plugin_config_saved', plugin_id=plugin_id)})
    except Exception as error:
        return legacy_settings_storage_error(error)

@plugin_routes_bp.route('/api/media/metadata/plugins/sample-update', methods=['POST'])
@admin_required
def sample_update_metadata_plugin_api():
    try:
        plugin_id = plugin_id_from(plugin_json().get('plugin_id'))
        success, payload = PluginService.sample_update_plugin(plugin_id)
        return _sample_operation_response(success, payload)
    except PluginRequestError as error:
        return _sample_rejection(error.code, error.key)
    except SampleUpdateValidationError:
        return _sample_rejection('sample_update_invalid', 'api.plugin_request.update_invalid')
    except Exception as error:
        return failure_response(error, 500, 'sample_update_failed', 'api.err_sample_update_failed')


@plugin_routes_bp.route('/api/media/metadata/plugins/samples', methods=['GET'])
@admin_required
def list_sample_plugins_api():
    """sample_plugins/metadata/ 에 있는, 아직 설치되지 않은 것 포함 전체 샘플 플러그인 카탈로그 조회"""
    try:
        samples = PluginService.list_sample_plugins()
        return jsonify({'success': True, 'samples': samples})
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/metadata/plugins/install-from-sample', methods=['POST'])
@admin_required
def install_sample_plugin_api():
    """Install one locally packaged sample."""
    try:
        plugin_id = plugin_id_from(plugin_json().get('plugin_id'))
        success, payload = PluginService.install_from_sample(plugin_id)
        return _sample_operation_response(success, payload)
    except PluginRequestError as error:
        return _sample_rejection(error.code, error.key)
    except SampleUpdateValidationError:
        return _sample_rejection('sample_install_invalid', 'api.plugin_request.install_invalid')
    except Exception as error:
        return failure_response(error, 500, 'sample_install_failed', 'api.plugin_request.install_failed')


def _sample_rejection(code, message_key):
    return jsonify(success=False, error=_t(message_key), error_code=code), 400


def _sample_operation_response(success, payload):
    if not success:
        return jsonify(success=False, **payload), 400
    response = jsonify(success=True, **payload)
    reload = payload.get('reload') or {}
    if reload.get('error_id'):
        return protect_reference(response, reload['error_id'])
    return response


@plugin_routes_bp.route('/api/media/dashboard/widgets', methods=['GET'])
def get_dashboard_widgets_api():
    """대시보드에 표시할 활성화된 위젯(플러그인) 목록을 반환합니다."""
    db_type = request.args.get('type', 'general').strip()
    if is_postgresql_mode():
        if db_type not in MEDIA_DB_TYPES:
            return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
        if not check_adult_permission(db_type):
            return request_rejection(403, 'media_access_denied', 'api.err_no_adult_access')
        return _native_extension_slots('widgets')
    try:
        from services.metadata_factory import MetadataFactory
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)

        active_widgets = []
        for p in providers:
            if not p.get('enabled'):
                continue
            if p.get('admin_only') and session.get('role') != 'admin':
                continue
            widget = p.get('dashboard_widget')
            if not isinstance(widget, dict):
                continue

            supported_types = widget.get('supported_types')
            if isinstance(supported_types, list) and db_type not in supported_types:
                continue

            active_widgets.append({
                'id': p.get('id'),
                'name': p.get('name'),
                'title': widget.get('title') or p.get('name'),
                'subtitle': widget.get('subtitle') or '',
                'provider': widget.get('provider') or p.get('name'),
                'icon': widget.get('icon') or 'fa-solid fa-puzzle-piece',
                'limit': int(widget.get('limit') or 10),
                'all_desk_tab': bool(widget.get('all_desk_tab') or False),
            })

        return jsonify({'success': True, 'widgets': active_widgets}), 200
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/dashboard/widgets/<plugin_id>/data', methods=['GET'])
@login_required
def get_dashboard_widget_data_api(plugin_id):
    """Return dashboard data for the explicitly selected provider."""
    try:
        db_type = plugin_media_type(request.args.get('type', 'general'))
        limit = integer(request.args.get('limit', 10), key='api.plugin_request.invalid_limit')
        plugin_id = plugin_id_from(plugin_id)
        provider = plugin_provider(plugin_id)
        result = provider.get_dashboard_data(db_type, limit=limit)
        if not isinstance(result, dict):
            raise TypeError('Widget providers must return an object')
        from services.metadata_factory import MetadataFactory

        MetadataFactory.add_dashboard_ui_bundle(plugin_id, result)
        response = jsonify(result)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response, 200 if result.get('success') else 400
    except ReaderInput as error:
        return request_rejection(error.status, 'plugin_widget_limit_invalid', error.key)
    except PluginRequestError as error:
        return error.response()
    except Exception as error:
        return _plugin_operation_failed(error)


@plugin_routes_bp.route('/api/media/home-layout', methods=['GET'])
def get_home_layout_api():
    """사용자가 '내 설정 > 홈 화면 플러그인 배치 모드'를 켠 경우에만 실제 홈 대시보드에
    노출할 위젯 순서/숨김 상태를 계산해 반환한다. 코어 3섹션(독서 인사이트/최근 읽은
    도서/신규 추가 도서)도 home_widget 플러그인과 동일한 취급의 '빌트인 위젯'으로 섞어
    배치한다 (docs/plan_home_dashboard_pluginization.md 참고). 모드가 꺼져 있으면 프론트가
    기존 고정 레이아웃을 그대로 쓰도록 위젯 목록 없이 mode만 반환한다."""
    db_type = request.args.get('type', 'general').strip()
    user_id = session.get('user_id')

    try:
        from services.home_dashboard_service import HomeDashboardService

        layout = HomeDashboardService.get_layout(user_id, db_type, role=session.get('role'))
        return jsonify({'success': True, **layout}), 200
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/detail-sidebar-widgets', methods=['GET'])
@login_required
def get_detail_sidebar_widgets_api():
    """도서 상세 페이지 사이드바에 마운트할 활성화된 위젯(플러그인)의 데이터를 한 번에 반환합니다.

    예전엔 "목록 조회 → 위젯별 데이터 조회"로 나뉘어 있어 위젯이 하나뿐인 기본 설치
    상태에서도 상세 페이지를 열 때마다 불필요한 왕복이 1회 더 발생했다 - 사이드바는
    항상 목록과 데이터를 동시에 필요로 하므로 단일 호출로 합쳐 체감 로딩 속도를 개선했다.
    """
    db_type = request.args.get('type', 'general').strip()
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403

    if is_postgresql_mode():
        if db_type not in MEDIA_DB_TYPES:
            return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
        return _native_extension_slots('widgets')

    context = {
        'series_name': request.args.get('series_name', ''),
        'library_id': request.args.get('library_id') or None,
        'book_id': request.args.get('book_id') or None,
        'author': request.args.get('author', ''),
        'genre': request.args.get('genre', ''),
        'tags': request.args.get('tags', ''),
    }

    try:
        from services.metadata_factory import MetadataFactory
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)

        active_widgets = []
        for p in providers:
            if not p.get('enabled'):
                continue
            if p.get('admin_only') and session.get('role') != 'admin':
                continue
            widget = p.get('detail_sidebar_widget')
            if not isinstance(widget, dict):
                continue
            if db_type not in _resolve_plugin_sessions(widget):
                continue

            active_widgets.append({
                'id': p.get('id'),
                'title': widget.get('title') or p.get('name'),
                'order': int(widget.get('order') or 50),
            })
        active_widgets.sort(key=lambda x: x['order'])

        widgets_with_data = []
        for widget in active_widgets:
            try:
                provider = MetadataFactory.get_provider_by_id(widget['id'])
                result = provider.get_detail_sidebar_data(db_type, context)
            except Exception as plugin_err:
                print(f"[detail-sidebar-widgets] Skipping widget '{widget['id']}' due to error: {plugin_err}")
                continue
            if not result.get('success') or not result.get('items'):
                continue
            widgets_with_data.append({
                'id': widget['id'],
                'title': result.get('title') or widget['title'],
                'items': result['items'],
            })

        return jsonify({'success': True, 'widgets': widgets_with_data}), 200
    except Exception as error:
        return _plugin_operation_failed(error)

def _rating_refused(refusal):
    return jsonify(success=False, error=_t(refusal.message_key),
                   error_code=refusal.code), refusal.status


def _rating_context(source):
    return {
        'series_name': source.get('series_name', ''),
        'library_id': source.get('library_id') or None,
        'book_id': source.get('book_id') or None,
        'author': source.get('author', ''),
        'isbn': source.get('isbn', ''),
    }


@plugin_routes_bp.route('/api/media/rating-widget', methods=['GET'])
@login_required
def get_rating_widget_api():
    """조회한 보관함에서 현재 이용할 수 있는 별점(평균·인원·내 별점)을 반환한다.

    일반·성인 서재는 앱에 들어 있는 별점(services/rating_service.py)만 쓴다. 오디오북·영상 강좌는
    rating_widget을 선언한 플러그인이 있을 때만 그 플러그인이 답한다."""
    db_type = request.args.get('type', 'general').strip()
    if db_type not in MEDIA_DB_TYPES:
        return jsonify(success=False, error=_t('api.err_invalid_media_type'),
                       error_code='invalid_media_type'), 400
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403

    context = _rating_context(request.args)

    try:
        from services import rating_service
        if db_type in rating_service.RATED_TYPES:
            try:
                return jsonify(rating_service.get_rating(db_type, context)), 200
            except rating_service.RatingRefused as refusal:
                return _rating_refused(refusal)

        from services.metadata_factory import MetadataFactory
        provider = MetadataFactory.get_active_rating_provider(db_type, role=session.get('role'))
        if not provider:
            return jsonify(success=False, error=_t('api.err_rating_provider_unavailable'),
                           error_code='rating_provider_unavailable'), 404

        result = provider.get_rating_widget_data(db_type, context)
        status_code = 200 if result.get('success') else 400
        return jsonify(result), status_code
    except Exception as error:
        return failure_response(error, 500, 'rating_read_failed', 'api.err_rating_read')

@plugin_routes_bp.route('/api/media/rating-widget/submit', methods=['POST'])
@login_required
def submit_rating_widget_api():
    """별점 저장(0.5~5)·취소(0). 일반·성인 서재는 앱의 별점에 사용자마다 하나씩 저장한다.
    오디오북·영상 강좌는 rating_widget을 선언한 플러그인의 submit_rating()/cancel_rating()을 부른다."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, error=_t('api.err_rating_body'),
                       error_code='invalid_rating_body'), 400
    db_type = payload.get('type')
    if db_type is None or db_type == '':
        db_type = 'general'
    if isinstance(db_type, str):
        db_type = db_type.strip()
    if db_type not in MEDIA_DB_TYPES:
        return jsonify(success=False, error=_t('api.err_invalid_media_type'),
                       error_code='invalid_media_type'), 400
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403

    raw_rating = payload.get('rating')
    if isinstance(raw_rating, bool):
        raw_rating = None
    try:
        rating = float(raw_rating)
    except (TypeError, ValueError, OverflowError):
        rating = math.nan
    if not (rating == 0 or 0.5 <= rating <= 5):
        return jsonify(success=False, error=_t('api.err_invalid_rating_value'),
                       error_code='invalid_rating_value'), 400
    rating = round(rating * 2) / 2

    context = _rating_context(payload)

    try:
        from services import rating_service
        provider = None
        if db_type in rating_service.RATED_TYPES:
            try:
                result = rating_service.submit_rating(db_type, context, rating)
            except rating_service.RatingRefused as refusal:
                return _rating_refused(refusal)
        else:
            from services.metadata_factory import MetadataFactory
            provider = MetadataFactory.get_active_rating_provider(db_type, role=session.get('role'))
            if not provider:
                return jsonify(success=False, error=_t('api.err_rating_provider_unavailable'),
                               error_code='rating_provider_unavailable'), 404
            if rating == 0:
                cancel = getattr(provider, 'cancel_rating', None)
                if not callable(cancel):
                    return jsonify(success=False, error=_t('api.err_rating_cancel_unsupported'),
                                   error_code='rating_cancel_unsupported'), 400
                result = cancel(db_type, context)
            else:
                result = provider.submit_rating(db_type, context, rating)
        # Built-in ratings need no cache reset: rating sorts read them fresh on every
        # request (get_books_list and the jump index skip their caches for rating_*),
        # and no other cached list depends on them. A plugin may cache its export.
        if provider is not None and result.get('success'):
            try:
                invalidate = getattr(provider, 'invalidate_sort_ratings', None)
                if callable(invalidate):
                    invalidate(db_type)
                from services.series_service import SeriesService
                SeriesService.invalidate_all_books_cache(db_type)
            except Exception:
                # The vote is already committed; do not report a failed save.
                import logging
                logging.getLogger(__name__).warning('별점 저장 후 목록 캐시 갱신 실패', exc_info=True)
        status_code = 200 if result.get('success') else 400
        return jsonify(result), status_code
    except Exception as error:
        return failure_response(error, 500, 'rating_write_failed', 'api.err_rating_write')

@plugin_routes_bp.route('/api/media/smart-recommend-widgets', methods=['GET'])
@login_required
def get_smart_recommend_widgets_api():
    """"스마트 추천" 화면(최근 읽은 시리즈 기준, tab_smart_recommend.js)에 코어 기본 제공
    장르/태그/작가 섹션과 나란히 붙일 플러그인 섹션 데이터를 한 번에 반환합니다.
    get_detail_sidebar_widgets_api()와 완전히 동일한 집계 방식 - 화면만 다르다."""
    db_type = request.args.get('type', 'general').strip()
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'recommendation_invalid_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'adult_access_required', 'api.err_no_adult_access')

    context = {
        'series_name': request.args.get('series_name', ''),
        'library_id': request.args.get('library_id') or None,
    }

    try:
        from services.metadata_factory import MetadataFactory
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)

        active_widgets = []
        for p in providers:
            if not p.get('enabled'):
                continue
            if p.get('admin_only') and session.get('role') != 'admin':
                continue
            widget = p.get('smart_recommend_widget')
            if not isinstance(widget, dict):
                continue
            if db_type not in _resolve_plugin_sessions(widget):
                continue

            active_widgets.append({
                'id': p.get('id'),
                'title': widget.get('title') or p.get('name'),
                'order': int(widget.get('order') or 50),
            })
        active_widgets.sort(key=lambda x: x['order'])

        widgets_with_data = []
        for widget in active_widgets:
            try:
                provider = MetadataFactory.get_provider_by_id(widget['id'])
                result = provider.get_smart_recommend_data(db_type, context)
            except Exception as plugin_err:
                print(f"[smart-recommend-widgets] Skipped provider widget: {type(plugin_err).__name__}")
                continue
            if not result.get('success') or not result.get('items'):
                continue
            widgets_with_data.append({
                'id': widget['id'],
                'title': result.get('title') or widget['title'],
                'items': result['items'],
            })

        return jsonify({'success': True, 'widgets': widgets_with_data}), 200
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/category-plugins', methods=['GET'])
def get_category_plugins_api():
    """사이드바 및 뷰포트에 마운트할 활성화된 카테고리 레벨 플러그인 목록을 반환합니다."""
    db_type = request.args.get('type', 'general').strip()
    user_id = session.get('user_id')
    user_role = session.get('role', 'user')

    if db_type not in PLUGIN_SESSION_TYPES:
        return jsonify({'success': True, 'category_plugins': []}), 200
    if is_postgresql_mode():
        if not check_adult_permission(db_type):
            return request_rejection(403, 'media_access_denied', 'api.err_no_adult_access')
        return _native_extension_slots('category_plugins')

    try:
        from services.metadata_factory import MetadataFactory
        from services.category_service import CategoryService
        # 사이드바는 name/icon/order 등 가벼운 메타데이터만 필요하다 - UI 번들은 실제로
        # 화면을 열 때 /api/media/plugins/<id>/ui가 따로 불러온다 (아래 category_tab 조립부
        # 참고, 'ui' 필드를 응답에 넣지 않는 이유이기도 하다).
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)

        perm_map = {}
        if user_id:
            from repositories.settings_repository import SettingsRepository
            perm_map = SettingsRepository.get_settings_by_prefix(f"PERM_CATEGORY_{user_id}_plugin_")

        plugin_group_map = CategoryService.get_plugin_group_assignments(db_type)

        active_category_plugins = []
        for p in providers:
            try:
                if not p.get('enabled'):
                    continue
                if p.get('admin_only') and user_role != 'admin':
                    continue
                cat_tab = p.get('category_tab')
                if not isinstance(cat_tab, dict):
                    continue

                # 플러그인이 매니페스트의 'sessions'로 자신이 노출될 세션을 선언한다
                # (예: sessions=['adult']면 일반 도서 사이드바에는 뜨지 않음, 'all'이면
                # 4개 세션 전체). 선언이 없으면 하위 호환을 위해 general에만 노출된다.
                if db_type not in _resolve_plugin_sessions(cat_tab):
                    continue

                plugin_cat_id = f"plugin_{p.get('id')}"
                if user_id:
                    perm_key = f"PERM_CATEGORY_{user_id}_{plugin_cat_id}"
                    if perm_map.get(perm_key) == '0':
                        continue

                raw_order = cat_tab.get('order')
                try:
                    order_val = int(raw_order) if raw_order is not None else 50
                except (TypeError, ValueError):
                    order_val = 50

                active_category_plugins.append({
                    'id': p.get('id'),
                    'name': p.get('name'),
                    'category_id': plugin_cat_id,
                    'title': cat_tab.get('title') or p.get('name'),
                    'icon': cat_tab.get('icon') or 'fa-solid fa-puzzle-piece',
                    'order': order_val,
                    'group_id': plugin_group_map.get(p.get('id'))
                })
            except Exception as plugin_err:
                # 개별 플러그인 매니페스트 오류로 인해 사이드바 전체 동적 카테고리가
                # 통째로 렌더링 실패하는 것을 방지 (한 플러그인 문제가 다른 정상
                # 플러그인의 동적 카테고리 노출까지 막지 않도록 격리)
                print(f"[category-plugins] Skipping plugin '{p.get('id')}' due to error: {plugin_err}")
                continue

        active_category_plugins.sort(key=lambda x: x['order'])
        return jsonify({'success': True, 'category_plugins': active_category_plugins}), 200
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/plugins/<plugin_id>/ui', methods=['GET'])
@login_required
def get_plugin_ui_bundle_api(plugin_id):
    """특정 플러그인의 풀페이지 UI 번들(index.html, style.css, script.js)을 반환합니다."""
    try:
        from services.metadata_factory import MetadataFactory
        bundle = MetadataFactory._load_plugin_ui_bundle(plugin_id)
        if not bundle:
            return jsonify({'success': False, 'error': 'UI bundle not found'}), 404
        return jsonify({'success': True, 'plugin_id': plugin_id, 'bundle': bundle}), 200
    except ValueError:
        return jsonify({'success': False, 'error': 'Plugin not found'}), 404
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/plugins/<plugin_id>/detail-ui', methods=['GET'])
@login_required
def get_plugin_detail_ui_bundle_api(plugin_id):
    """도서 상세페이지 본문을 대체하는 플러그인 UI 번들(detail/index.html 등)을 반환합니다.
    detail_view를 선언한 플러그인에 한해서만 제공한다."""
    try:
        from services.metadata_factory import MetadataFactory
        provider = MetadataFactory.get_provider_by_id(plugin_id)
        if not provider or not getattr(provider, 'detail_view', None):
            return jsonify({'success': False, 'error': 'This plugin does not declare a detail_view'}), 404

        bundle = MetadataFactory._load_plugin_ui_bundle(plugin_id, target='detail')
        if not bundle:
            return jsonify({'success': False, 'error': 'Detail UI bundle not found'}), 404
        bundle = dict(bundle)
        initial_mode = provider.detail_view.get('initial_data_mode')
        if initial_mode:
            bundle['initial_data_mode'] = str(initial_mode)
        response = jsonify({'success': True, 'plugin_id': plugin_id, 'bundle': bundle})
        if plugin_id.casefold() == RABBIT_PROVIDER_ID:
            response.cache_control.private = True
            response.cache_control.no_cache = True
            response.vary.add('Cookie')
            response.add_etag(weak=True)
            response.make_conditional(request)
        return response
    except ValueError:
        return jsonify({'success': False, 'error': 'Plugin not found'}), 404
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/context-menu/book/plugins', methods=['POST'])
@login_required
def get_book_context_menu_plugin_items_api():
    """활성화된 플러그인의 도서 컨텍스트 메뉴 항목을 동적으로 조회합니다."""
    try:
        payload = plugin_json(allow_empty=True)
        db_type = plugin_media_type(payload.get('type', 'general'))
        context = plugin_context(payload, db_type)
        from services.metadata_factory import MetadataFactory

        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)
        merged_items = []

        for provider_meta in providers:
            if not provider_meta.get('enabled'):
                continue
            if provider_meta.get('admin_only') and session.get('role') != 'admin':
                continue

            provider_id = provider_meta.get('id')
            if not provider_id:
                continue

            try:
                provider = plugin_provider(provider_id)
                items = provider.get_context_menu_items(db_type, context) or []
            except Exception:
                items = []

            if not isinstance(items, list):
                continue

            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue

                action_id = str(raw_item.get('id') or '').strip()
                label = str(raw_item.get('label') or '').strip()
                if not action_id or not label:
                    continue

                merged_items.append({
                    'plugin_id': provider_id,
                    'plugin_name': provider_meta.get('name') or provider_id,
                    'id': action_id,
                    'label': label,
                    'icon': raw_item.get('icon') or 'fa-solid fa-puzzle-piece',
                })

        return jsonify({'success': True, 'items': merged_items}), 200
    except PluginRequestError as error:
        return error.response()
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/context-menu/book/plugins/action', methods=['POST'])
@login_required
def run_book_context_menu_plugin_action_api():
    """Run a book action using the requested provider and current reader scope."""
    try:
        payload = plugin_json()
        db_type = plugin_media_type(payload.get('type', 'general'))
        plugin_id, action_id = plugin_action_from(payload)
        context = plugin_context(payload, db_type)
        result = plugin_provider(plugin_id).run_context_menu_action(db_type, action_id, context)
        return _plugin_action_response(result)
    except PluginRequestError as error:
        return error.response()
    except Exception as error:
        return failure_response(error, 500, 'plugin_action_failed', 'detail.request_failed')


def _plugin_action_response(result):
    if not isinstance(result, dict):
        raise TypeError('Plugin actions must return an object')
    if result.get('success'):
        return jsonify(result), 200
    return provider_action_failure(result, 400)


def _resolve_cover_url(cover_image):
    """book_context_menu용과 동일하게, DB의 cover_image 원본값을 실제 접근 가능한 경로로
    정규화한다 (static/js/cover_fallback.js의 getBookCoverSrc()와 동일 규칙)."""
    if not cover_image:
        return None
    clean = str(cover_image).strip()
    if not clean:
        return None
    if clean.startswith('http://') or clean.startswith('https://') or clean.startswith('/api/'):
        return clean
    clean = clean.lstrip('/\\')
    if clean.lower().startswith('covers/'):
        clean = clean[len('covers/'):].lstrip('/\\')
    return f"/covers/{clean}" if clean else None


def _enrich_annotation_context(db_type, context):
    """클라이언트가 보낸 얕은 context(annotation_id, quote, note 등)에 도서 요약 정보
    (title/series_name/cover_image)를 서버에서 직접 조회해 채워 넣는다. 매번 각 플러그인이
    self.get_db_gateway(db_type)로 재조회하지 않아도 내보내기(옵시디언/노션 등)에 필요한
    최소한의 서지정보를 바로 쓸 수 있게 하기 위함."""
    enriched = dict(context)
    book_id = enriched.get('book_id')
    if not book_id:
        return enriched

    try:
        from repositories.book_repository import BookRepository

        info = BookRepository.get_book_annotation_context_info(db_type, book_id)
        if info:
            if info.get('title'):
                enriched['book_title'] = info['title']
            enriched['series_name'] = info.get('series_name') or None
            enriched['cover_image'] = _resolve_cover_url(info.get('cover_image'))
    except Exception:
        # 조회 실패 시에도 클라이언트가 보낸 얕은 context는 그대로 살려서 플러그인 호출은 계속 진행
        pass
    return enriched


@plugin_routes_bp.route('/api/media/context-menu/annotation/plugins', methods=['POST'])
@login_required
def get_annotation_context_menu_plugin_items_api():
    """활성화된 플러그인의 EPUB/TXT 하이라이트(주석) 컨텍스트 메뉴 항목을 동적으로 조회합니다."""
    try:
        payload = plugin_json(allow_empty=True)
        db_type = plugin_media_type(payload.get('type', 'general'))
        context = _enrich_annotation_context(db_type, plugin_context(payload, db_type, annotation=True))
        from services.metadata_factory import MetadataFactory

        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)
        merged_items = []

        for provider_meta in providers:
            if not provider_meta.get('enabled'):
                continue
            if provider_meta.get('admin_only') and session.get('role') != 'admin':
                continue

            provider_id = provider_meta.get('id')
            if not provider_id:
                continue

            try:
                provider = plugin_provider(provider_id)
                items = provider.get_annotation_context_menu_items(db_type, context) or []
            except Exception:
                items = []

            if not isinstance(items, list):
                continue

            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue

                action_id = str(raw_item.get('id') or '').strip()
                label = str(raw_item.get('label') or '').strip()
                if not action_id or not label:
                    continue

                merged_items.append({
                    'plugin_id': provider_id,
                    'plugin_name': provider_meta.get('name') or provider_id,
                    'id': action_id,
                    'label': label,
                    'icon': raw_item.get('icon') or 'fa-solid fa-puzzle-piece',
                })

        return jsonify({'success': True, 'items': merged_items}), 200
    except PluginRequestError as error:
        return error.response()
    except Exception as error:
        return _plugin_operation_failed(error)

@plugin_routes_bp.route('/api/media/context-menu/annotation/plugins/action', methods=['POST'])
@login_required
def run_annotation_context_menu_plugin_action_api():
    """Run a provider action for the reader's saved annotation or selection."""
    try:
        payload = plugin_json()
        db_type = plugin_media_type(payload.get('type', 'general'))
        plugin_id, action_id = plugin_action_from(payload)
        context = _enrich_annotation_context(db_type, plugin_context(payload, db_type, annotation=True))
        result = plugin_provider(plugin_id).run_annotation_context_menu_action(db_type, action_id, context)
        if isinstance(result, dict) and result.get('success') and 'marker' in result and context.get('annotation_id'):
            warning = _save_plugin_marker(db_type, context['annotation_id'], result['marker'])
            if warning:
                response = jsonify({**result, 'marker_save': warning})
                return protect_reference(response, warning['error_id'])
        return _plugin_action_response(result)
    except PluginRequestError as error:
        return error.response()
    except Exception as error:
        return failure_response(error, 500, 'plugin_action_failed', 'detail.request_failed')


def _save_plugin_marker(kind, annotation_id, marker):
    from repositories.annotation_repository import AnnotationRepository

    try:
        user_id = session['user_id']
        changed = AnnotationRepository.update_plugin_marker(kind, annotation_id, user_id, marker)
        if not changed:
            saved = AnnotationRepository.get_annotation_by_id(kind, annotation_id, user_id)
            if not saved or saved.get('plugin_marker') != (marker or None):
                raise LookupError('The annotation marker could not be confirmed')
    except Exception as error:
        return failure_details(error, 'plugin_marker_save_failed', 'api.plugin_request.marker_save_failed')
    return None


@plugin_routes_bp.route('/callback', methods=['GET'])
@admin_required
def generic_oauth_callback_api():
    """서드파티 OAuth 제공자(Spotify 등)가 인가 코드와 함께 리다이렉트해오는 범용 콜백 다리.
    플러그인은 자체 라우트를 등록할 수 없으므로, 여러 OAuth 연동 플러그인이 이 경로 하나를
    공유해서 쓴다. 코어는 state에 인코딩된 "{plugin_id}:{nonce}" 형식만 보고 해당 plugin_id의
    handle_oauth_callback()에 그대로 위임할 뿐, 어떤 서드파티 서비스인지/무엇을 하는지는 전혀
    모른다 - CSRF nonce 검증 등 실제 로직은 각 플러그인이 자기 책임으로 처리한다."""
    code = request.args.get('code')
    state = request.args.get('state', '') or ''
    error = request.args.get('error')
    db_type = request.args.get('type', 'general')

    plugin_id, _, nonce = state.partition(':')
    if not nonce or db_type not in PLUGIN_SESSION_TYPES:
        return '잘못된 콜백 요청입니다.', 400
    try:
        validate_provider_id(plugin_id)
    except ValueError:
        return '잘못된 콜백 요청입니다.', 400

    try:
        from services.metadata_factory import MetadataFactory
        provider = MetadataFactory.get_provider_by_id(plugin_id)
    except ValueError:
        return f"플러그인 '{plugin_id}'을(를) 찾을 수 없습니다.", 404
    except Exception:
        return '플러그인을 불러올 수 없습니다.', 500

    # A missing external provider can fall back to the default metadata provider.
    if getattr(provider, 'id', None) != plugin_id:
        return f"플러그인 '{plugin_id}'을(를) 찾을 수 없습니다.", 404
    handler = getattr(provider, 'handle_oauth_callback', None)
    if not callable(handler):
        return f"'{plugin_id}' 플러그인은 OAuth 콜백을 지원하지 않습니다.", 400

    try:
        result = handler(db_type, code, state, error) or {}
    except Exception:
        result = {'success': False, 'message': '콜백을 처리하지 못했습니다.'}
    if not isinstance(result, dict):
        result = {'success': False}

    ok = bool(result.get('success'))
    message = result.get('message') or ('연결이 완료되었습니다.' if ok else '연결에 실패했습니다.')
    color = '#1db954' if ok else '#e74c3c'
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>연결 결과</title></head>
<body style="font-family:sans-serif;background:#111;color:#eee;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;">
  <div style="text-align:center;padding:0 1.5rem;">
    <h2 style="color:{color};">{escape(str(message))}</h2>
    <p>이 창(탭)을 닫고 앱으로 돌아가셔도 됩니다.</p>
  </div>
</body></html>"""
