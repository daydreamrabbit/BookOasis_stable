# -*- coding: utf-8 -*-
from flask import Blueprint, abort, current_app, request, jsonify, session, redirect, url_for, render_template, g, send_file
from functools import wraps
import os
import json
import re
import database
from werkzeug.security import generate_password_hash, check_password_hash
from services.login_throttle import client_source, login_throttle, trusted_proxy_peer
from services import account_write_service as accounts
from services.settings_service import SettingsService
from services.content_rating_service import LEVEL_18, get_user_content_rating_max
from repositories.user_repository import UserRepository
from services.user_profile_service import (
    MAX_DISPLAY_NAME_LENGTH,
    MAX_PROFILE_AVATAR_BYTES,
    PROFILE_AVATARS,
    ProfileInputError,
    UserProfileService,
    get_custom_avatar_mimetype,
    get_custom_avatar_path,
    save_custom_avatar_image,
    normalize_profile_appearance,
)

from utils.db_engine import is_postgresql_mode
from utils.i18n_helper import get_available_languages
from utils.http_errors import failure_details, failure_response, protect_reference, request_rejection
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES as ACCOUNT_DB_TYPES
from utils.request_reference import request_reference

auth_bp = Blueprint('auth', __name__)

MAX_AUTH_REQUEST_BYTES = 16 * 1024
MAX_USERNAME_LENGTH = 128
MAX_PASSWORD_LENGTH = 256
MAX_ACCOUNT_EMAIL_LENGTH = 254
_EMAIL_SYNTAX = re.compile(
    r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*"
)


def _initial_setup_required():
    """사용자 테이블이 모두 비어 있는 완전한 신규 설치에서만 최초 설정을 허용한다."""
    try:
        if is_postgresql_mode():
            return not UserRepository.has_accounts()
        return all(len(UserRepository.get_all_users(db_type)) == 0 for db_type in ACCOUNT_DB_TYPES)
    except Exception:
        return False


def _as_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def parse_account_access_flag(value):
    """Read an explicit JSON flag from either the web form or a legacy client."""
    if value is None:
        return 0
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    if isinstance(value, str):
        flag = value.strip().casefold()
        if flag in ('1', 'true', 'yes', 'on'):
            return 1
        if flag in ('', '0', 'false', 'no', 'off'):
            return 0
    abort(admin_api_error('invalid_access_flag', _t('api.invalid_access_flag'), 400))


def admin_api_error(code, message, status):
    response = jsonify(success=False, error=message, error_code=code)
    response.status_code = status
    return response


def admin_mutation_json():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(admin_api_error('expected_json_object', _t('api.expected_json_object'), 400))
    return data


def _get_security_option(key, default=''):
    options = g.get('auth_proxy_options')
    if options is None:
        if is_postgresql_mode():
            from repositories.catalog.settings_repository import SettingsRepository

            options = SettingsRepository.get_values(
                ('PROXY_HEADER_AUTH', 'PROXY_HEADER_DENY_DIRECT', 'PROXY_HEADER_TRUSTED_IPS'),
            )
        else:
            with database.account_read_connection('general') as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT `key`, `value` FROM settings
                    WHERE `key` IN ('PROXY_HEADER_AUTH', 'PROXY_HEADER_DENY_DIRECT', 'PROXY_HEADER_TRUSTED_IPS')
                """)
                options = {row['key']: row['value'] for row in cursor.fetchall()}
        g.auth_proxy_options = options
    value = options.get(key)
    if value is not None and str(value).strip():
        return value
    return os.environ.get(key, default)


def request_login_source():
    forwarded = request.headers.get('X-Forwarded-For')
    trusted = _get_security_option('PROXY_HEADER_TRUSTED_IPS', '') if forwarded else ''
    return client_source(request.remote_addr, forwarded, trusted)


def _request_from_trusted_proxy():
    return trusted_proxy_peer(request.remote_addr, _get_security_option('PROXY_HEADER_TRUSTED_IPS', ''))


def _looks_like_proxy_request():
    return any([
        request.headers.get('X-Forwarded-For'),
        request.headers.get('X-Forwarded-Proto'),
        request.headers.get('X-Real-IP'),
        request.headers.get('Forwarded'),
    ])


def _reject_oversized_auth_request(limit=MAX_AUTH_REQUEST_BYTES):
    cl = request.content_length
    if cl is not None and cl > limit:
        return admin_api_error('request_too_large', 'Request payload too large', 413)
    return None


def _validate_username_password_lengths(username, password):
    u = str(username or '')
    p = str(password or '')
    if len(u) > MAX_USERNAME_LENGTH:
        return admin_api_error('username_too_long', f'Username too long (max {MAX_USERNAME_LENGTH})', 400)
    if len(p) > MAX_PASSWORD_LENGTH:
        return admin_api_error('password_too_long', f'Password too long (max {MAX_PASSWORD_LENGTH})', 400)
    return None


def _account_identity(data):
    if not is_postgresql_mode():
        return {}, None
    email = data.get('email')
    if isinstance(email, str):
        email = email.strip()
    if not isinstance(email, str) or len(email) > MAX_ACCOUNT_EMAIL_LENGTH or not _EMAIL_SYNTAX.fullmatch(email):
        return {}, request_rejection(400, 'invalid_email', 'api.invalid_account_email', invalid_field='email')
    display_name = data.get('display_name')
    if isinstance(display_name, str):
        display_name = ' '.join(display_name.split())
    if (not isinstance(display_name, str) or not 1 <= len(display_name) <= MAX_DISPLAY_NAME_LENGTH
            or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in display_name)):
        return {}, request_rejection(
            400, 'invalid_display_name', 'api.invalid_account_display_name', invalid_field='display_name',
        )
    return {'email': email, 'display_name': display_name}, None


def _validate_password_length_only(password):
    p = str(password or '')
    if len(p) > MAX_PASSWORD_LENGTH:
        return admin_api_error('password_too_long', f'Password too long (max {MAX_PASSWORD_LENGTH})', 400)
    return None


def _auth_read_unavailable():
    from sys import exc_info
    error = exc_info()[1] or RuntimeError('account lookup')
    response = failure_response(error, 503, 'account_unavailable', 'api.account_read_unavailable')
    response.vary.add('Authorization')
    return response, 503


def _account_write_unavailable(error, code):
    response = failure_response(error, 503, code, 'api.err_internal')
    response.vary.add('Authorization')
    return response


def _apply_account_permissions(user):
    fields = {
        'role': user.get('role', 'user'),
        'is_default_password': user.get('is_default_password', 0),
        'has_adult_access': user.get('has_adult_access', 0),
        'has_audiobook_access': user.get('has_audiobook_access', 1),
        'has_video_access': user.get('has_video_access', 1),
        'has_download_access': user.get('has_download_access', 1),
        'content_rating_max': get_user_content_rating_max(user),
        'session_version': user.get('session_version', 0),
    }
    for key, value in fields.items():
        if session.get(key) != value:
            session[key] = value


def _start_session(user, permanent=False):
    session.clear()
    session['user_id'] = user['id']
    session['username'] = user['username']
    if permanent:
        session.permanent = True
    _apply_account_permissions(user)
    g.auth_account = {key: value for key, value in user.items() if key != 'password_hash'}


def _refresh_content_rating_session():
    """Refresh this request's signed session from the authoritative general account."""
    if 'user_id' not in session or 'auth_account' in g:
        return None
    try:
        user = UserRepository.find_by_id('general', session['user_id'])
    except Exception:
        return _auth_read_unavailable()
    if not user or session.get('session_version', 0) != user.get('session_version', 0):
        session.clear()
        return None
    if user.get('username') and session.get('username') and user['username'] != session['username']:
        session.clear()
        return None
    _apply_account_permissions(user)
    g.auth_account = user
    return None


def _expects_web_api_response():
    return request.path.startswith(('/api/', '/experimental/pagedjs-test/api/'))


def _login_needed():
    if _expects_web_api_response() or request.path == '/change-password':
        return request_rejection(401, 'login_required', 'api.login_required')
    return redirect(url_for('media_api.auth.login'))


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return _login_needed()
        
        # 기본 비밀번호 상태인데 비밀번호 변경 요청이 아닌 경우 차단
        if session.get('is_default_password') == 1 and request.endpoint != 'auth.change_password':
            # index 페이지(SPA 로더)는 허용하되, 데이터 조회용 API는 차단
            if _expects_web_api_response():
                return jsonify({'success': False, 'error': _t('api.default_pw_change_required')}), 403
            
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        error = _refresh_content_rating_session()
        if error is not None:
            return error
        if 'user_id' not in session:
            return _login_needed()
        if session.get('is_default_password') == 1:
            return jsonify(success=False, error=_t('api.default_pw_change_required')), 403
        if session.get('role') != 'admin':
            return admin_api_error('admin_required', _t('api.admin_required'), 403)
        return f(*args, **kwargs)
    return decorated_function

def verify_webhook_token(token):
    """
    외부 연동 프로그램(gd-poller 등 CLI/스크립트)용 공용 웹훅 토큰(WEBHOOK_TOKEN) 검증.
    브라우저 세션 없이 호출하는 read-only 외부 API에서 재사용한다 — 새 토큰을 발급하지 않고
    기존 스캔 웹훅(/api/webhook/scan)과 동일한 시스템 설정값(WEBHOOK_TOKEN)을 공유한다.
    """
    sys_token = SettingsService.get('WEBHOOK_TOKEN', '') or os.environ.get('WEBHOOK_TOKEN')
    return bool(sys_token) and bool(token) and token == sys_token

def webhook_token_required(f):
    """쿼리스트링/폼(token) 또는 X-Webhook-Token 헤더로 전달된 WEBHOOK_TOKEN을 검증하는 데코레이터"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = request.args.get('token') or request.form.get('token') or request.headers.get('X-Webhook-Token')
        if not verify_webhook_token(token):
            return jsonify({'success': False, 'error': 'Invalid webhook token.'}), 401
        return f(*args, **kwargs)
    return decorated_function

def check_adult_permission(db_type):
    if db_type == 'adult':
        if session.get('has_adult_access') == 1:
            return True
        return False

    if db_type == 'audiobook':
        if session.get('has_audiobook_access') == 1:
            return True
        return False

    if db_type == 'video':
        if session.get('has_video_access') == 1:
            return True
        return False

    return True

def check_download_permission():
    """역할과 관계없이 저장된 파일 다운로드 권한을 판별한다."""
    return session.get('has_download_access') == 1

def check_book_rating_permission(db_type, book_id):
    """역할과 관계없이 개별 도서의 콘텐츠 등급 열람 권한을 판별한다."""
    from services.content_rating_service import ContentRatingService
    return ContentRatingService.can_view_book(db_type, book_id, session.get('content_rating_max', 18))

@auth_bp.before_app_request
def check_authentication():
    # i18n 언어 스캔 API는 세션 예외
    if request.path == '/api/i18n/languages':
        return
        
    # 예외 대상 경로 리스트
    exempt_paths = [
        url_for('media_api.auth.login'),
        '/login',
        '/setup',
        '/logout',
    ]
    
    # TV and the two OPDS catalogs can use a browser login without requiring
    # one. On revocation their own guest/challenge behavior still applies.
    if request.path == '/tv' or request.path.startswith(('/opds', '/app-opds')):
        auth = request.authorization
        if request.path == '/tv' or not (auth and auth.username and auth.password):
            return _refresh_content_rating_session()
        return

    # static 폴더, health 체크, OPDS/cover, 웹훅 경로 예외
    if (request.path.startswith('/static/')
            or request.path in ('/health', '/favicon.ico')
            or request.path.startswith('/kosync/')    # KOReader 진행 동기화 (x-auth-user/x-auth-key 자체 인증)
            or request.path.startswith('/covers')
            or request.path.startswith('/api/webhook/')):
        return
        
    # 예외 경로 검사
    if request.path in exempt_paths:
        return

    try:
        proxy_header_auth_enabled = _as_bool(_get_security_option('PROXY_HEADER_AUTH', '0'))
        proxy_deny_direct_enabled = _as_bool(_get_security_option('PROXY_HEADER_DENY_DIRECT', '0'))
    except Exception:
        return _auth_read_unavailable()

    # [선택 옵션] Proxy Header Auth 사용 시, 프록시 헤더가 없는 직접 접근을 차단할 수 있음
    if proxy_header_auth_enabled and proxy_deny_direct_enabled and not _looks_like_proxy_request():
        if request.path.startswith('/api/'):
            return jsonify({'success': False, 'error': 'Direct access denied. Please use reverse proxy.'}), 403
        return jsonify({'success': False, 'error': 'Direct access denied. Please use reverse proxy.'}), 403
        
    # [프록시 헤더 인증 처리]
    if 'user_id' not in session:
        if proxy_header_auth_enabled:
            remote_user = request.headers.get('Remote-User') or request.headers.get('X-Forwarded-User')
            if remote_user:
                if not _request_from_trusted_proxy():
                    current_app.logger.warning('Ignored an authentication header from an untrusted proxy.')
                else:
                    try:
                        user = UserRepository.find_by_username('general', remote_user)
                    except Exception:
                        return _auth_read_unavailable()
                    if user:
                        _start_session(user)

    error = _refresh_content_rating_session()
    if error is not None:
        return error

    # 1. 미로그인 시 차단
    if 'user_id' not in session:
        return _login_needed()
        
    # 2. 기본 비밀번호 상태 시 일반 API 조회 차단
    if session.get('is_default_password') == 1:
        # index(SPA 로드)는 허용하여 변경 모달이 뜰 수 있도록 함
        if request.path in ['/', '/media-library']:
            return
        if _expects_web_api_response():
            return jsonify({'success': False, 'is_default': True, 'error': _t('api.default_pw_change_required')}), 403

def _read_auth_json_object():
    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else None
    if not isinstance(data, dict):
        status = 400 if is_json else 415
        return None, request_rejection(status, 'expected_json_object', 'api.expected_json_object')
    return data, None


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        oversized = _reject_oversized_auth_request()
        if oversized:
            return oversized

        # JSON 요청과 일반 Form 요청 모두 대응
        remember_me = False
        if request.is_json:
            data, rejection = _read_auth_json_object()
            if rejection is not None:
                return rejection
            username = data.get('username')
            password = data.get('password')
            remember_me = data.get('remember_me', False)
        else:
            username = request.form.get('username')
            password = request.form.get('password')
            remember_me = request.form.get('remember_me') == 'on'

        length_error = _validate_username_password_lengths(username, password)
        if length_error:
            return length_error
            
        if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
            return jsonify({'success': False, 'error': _t('api.username_password_required')}), 400
            
        try:
            source = request_login_source()
        except Exception:
            return _auth_read_unavailable()
        attempt, retry_after = login_throttle.reserve(current_app.secret_key, source, username)
        if retry_after:
            return jsonify(success=False, error=_t('api.login_rate_limited')), 429, {'Retry-After': str(retry_after)}

        try:
            user = UserRepository.find_by_username('general', username, include_password_hash=True)
            authenticated = user and check_password_hash(user['password_hash'], password)
        except Exception:
            login_throttle.finish(attempt, 'cancel')
            return _auth_read_unavailable()
        if authenticated:
            login_throttle.finish(attempt, 'success')
            _start_session(user, permanent=remember_me)
            content_rating_max = session['content_rating_max']
            return jsonify({
                'success': True,
                'role': user['role'],
                'is_default_password': user['is_default_password'],
                'has_adult_access': user.get('has_adult_access', 0),
                'has_audiobook_access': user.get('has_audiobook_access', 1),
                'has_video_access': user.get('has_video_access', 1),
                'has_download_access': user.get('has_download_access', 1),
                'content_rating_max': content_rating_max
            })
        else:
            login_throttle.finish(attempt, 'failure')
            return jsonify({'success': False, 'error': _t('api.invalid_credentials')}), 401
            
    # GET 요청 시 로그인 템플릿 반환
    if 'user_id' in session:
        return redirect(url_for('media_api.media_admin.system.index'))
    return render_template(
        'login.html', setup_required=_initial_setup_required(), require_account_identity=is_postgresql_mode(),
    )


@auth_bp.route('/setup', methods=['POST'])
def setup_initial_admin():
    """Create the first administrator of an empty installation."""
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized

    data, rejection = _read_auth_json_object()
    if rejection is not None:
        return rejection
    for field in ('username', 'password', 'confirm_password'):
        value = data.get(field)
        if value is not None and not isinstance(value, str):
            return request_rejection(400, 'setup_credentials_must_be_text', 'api.setup_credentials_must_be_text',
                                     invalid_field=field)

    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    confirm_password = data.get('confirm_password') or ''
    length_error = _validate_username_password_lengths(username, password)
    if length_error:
        return length_error
    if not username or not password:
        return jsonify({'success': False, 'error': _t('api.setup_credentials_required')}), 400
    if len(password) < 4:
        return jsonify({'success': False, 'error': _t('api.password_length_error')}), 400
    if password != confirm_password:
        return jsonify({'success': False, 'error': _t('api.setup_password_confirmation_mismatch')}), 400

    identity, rejection = _account_identity(data)
    if rejection is not None:
        return rejection
    try:
        expected_user_id = accounts.create_account(
            username, generate_password_hash(password), 'admin', 1, 1, 1, 1, initial=True, **identity,
        )
    except accounts.AccountConflict as error:
        return jsonify(success=False, error=str(error)), 409
    except Exception:
        return _auth_read_unavailable()

    session.clear()
    session['user_id'] = expected_user_id
    session['username'] = username
    session['role'] = 'admin'
    session['is_default_password'] = 0
    session['has_adult_access'] = 1
    session['has_audiobook_access'] = 1
    session['has_video_access'] = 1
    session['has_download_access'] = 1
    session['content_rating_max'] = LEVEL_18
    session['session_version'] = 0
    return jsonify({'success': True})

@auth_bp.route('/logout', methods=['GET'])
def logout():
    session.clear()
    return redirect(url_for('media_api.auth.login'))

def _save_account_password(account, new_hash, set_default):
    accounts.change_credential(account, new_hash, set_default)
    if account['id'] == session.get('user_id'):
        session['session_version'] = account.get('session_version', 0) + 1
        session['is_default_password'] = set_default


@auth_bp.route('/change-password', methods=['POST'])
@login_required
def change_password():
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized

    data, rejection = _read_auth_json_object()
    if rejection is not None:
        return rejection
    new_password = data.get('new_password')
    if new_password is not None and not isinstance(new_password, str):
        return request_rejection(400, 'new_password_must_be_text', 'api.new_password_must_be_text',
                                 invalid_field='new_password')

    length_error = _validate_password_length_only(new_password)
    if length_error:
        return length_error
    
    if not new_password or len(new_password.strip()) < 4:
        return jsonify({'success': False, 'error': _t('api.new_password_length_error')}), 400
        
    # This endpoint is also used to leave the initial-password state.
    error = _refresh_content_rating_session()
    if error is not None:
        return error
    if 'auth_account' not in g:
        return _login_needed()
    try:
        _save_account_password(g.auth_account, generate_password_hash(new_password.strip()), set_default=0)
    except Exception:
        return _auth_read_unavailable()
    return jsonify({'success': True, 'message': _t('api.password_changed_success')})


@auth_bp.route('/api/account/media-access', methods=['GET'])
@login_required
def get_account_media_access():
    error = _refresh_content_rating_session()
    if error is not None:
        return error
    if 'user_id' not in session:
        return _login_needed()
    response = jsonify(success=True, **{
        key: str(session.get(key)).strip().lower() in ('1', 'true')
        for key in ('has_audiobook_access', 'has_video_access')
    })
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def _profile_rejected(code, status=400):
    reference = request_reference()
    response = jsonify(success=False, error=_t(f'api.profile_request.{code}'), error_code=code, error_id=reference)
    response.status_code = status
    return protect_reference(response, reference)


def _profile_failure(error, operation):
    return failure_response(error, 500, f'profile_{operation}_failed', f'api.profile_request.{operation}_failed')


def _private_profile_image(path, mime_type):
    response = send_file(path, mimetype=mime_type, conditional=True, max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Cookie')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@auth_bp.route('/api/account/profile', methods=['GET'])
@login_required
def get_account_profile():
    """현재 로그인 사용자의 표시 정보와 실제 독서 기록 기반 통계를 반환한다."""
    user_id = session['user_id']
    username = session.get('username', '')
    compact = request.args.get('compact') == '1'
    year = request.args.get('year', type=int)
    if request.args.get('year') and (year is None or not 2000 <= year <= 2100):
        return _profile_rejected('year_invalid')
    try:
        user = g.get('auth_account') or UserRepository.find_by_id('general', user_id) or {}
        preferences = UserProfileService.get_preferences(user_id, username)
    except Exception as error:
        return _profile_failure(error, 'read')
    payload = {
        'success': True,
        'profile': {
            'username': username,
            'role': session.get('role', 'user'),
            'created_at': str(user.get('created_at') or ''),
            **preferences,
        },
        'avatars': [
            {'key': key, 'icon': icon} for key, icon in PROFILE_AVATARS.items()
        ],
    }
    postgresql = is_postgresql_mode()
    if not compact:
        include_adult = session.get('has_adult_access') == 1
        if postgresql:
            from services.catalog.profile import build_profile_reading_overview, get_profile_reading_statistics

        try:
            if postgresql:
                payload['statistics'], read_items = get_profile_reading_statistics(
                    user_id, include_adult=include_adult, year=year,
                )
            else:
                payload['statistics'] = UserProfileService.get_statistics(
                    user_id, include_adult=include_adult, year=year,
                )
        except Exception as error:
            return _profile_failure(error, 'read')
        try:
            if postgresql:
                payload['overview'] = build_profile_reading_overview(read_items)
            else:
                from services.profile_reading_overview import get_profile_reading_overview

                payload['overview'] = get_profile_reading_overview(
                    user_id, include_adult=include_adult,
                    content_rating_max=session.get('content_rating_max', 18),
                )
        except Exception as error:
            details = failure_details(error, 'profile_overview_failed', 'api.profile_request.overview_failed')
            payload.update(overview_error=_t('api.profile_request.overview_failed'),
                           overview_error_code=details['error_code'], overview_error_id=details['error_id'])
            return protect_reference(jsonify(payload), details['error_id'])
    response = jsonify(payload)
    if postgresql:
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


@auth_bp.route('/api/account/profile/library', methods=['GET'])
@login_required
def get_account_profile_library():
    """Lazy profile tabs; account identity and visibility come only from session."""
    mode = request.args.get('mode', 'reading')
    status = request.args.get('status', '')
    sort = request.args.get('sort', 'title')
    page = request.args.get('page', type=int) if 'page' in request.args else 1
    if mode not in ('reading', 'favorites', 'statistics', 'activity') or status not in ('', 'reading', 'completed', 'planning') or sort not in ('title', 'recent', 'rating') or page is None or page < 1:
        return _profile_rejected('library_query_invalid')
    from services.profile_library import profile_charts
    flags = dict(include_adult=session.get('has_adult_access') == 1,
                 include_ratings=mode in ('reading', 'statistics'), include_history=mode == 'statistics')
    try:
        if is_postgresql_mode():
            from services.catalog.profile import get_profile_library

            works, activity, rating_error = get_profile_library(session['user_id'], **flags)
        else:
            from services.profile_library import profile_library

            works, activity, rating_error = profile_library(
                session['user_id'], content_rating_max=session.get('content_rating_max', 18), **flags
            )
    except Exception as error:
        return _profile_failure(error, 'read')
    if mode == 'statistics':
        return jsonify(success=True, charts=profile_charts(works), rating_error=rating_error)
    options = {'genres': sorted({name for row in works for name in row['genres']}),
        'tags': sorted({name for row in works for name in row['tags']}),
        'formats': sorted({row['file_format'] for row in works if row['file_format']}),
        'years': sorted({row['release_year'] for row in works if row['release_year']}, reverse=True)}
    counts = {key: sum(row['status'] == key for row in works) for key in ('reading', 'completed', 'planning')}
    items = activity if mode == 'activity' else works
    if mode == 'favorites':
        items = [row for row in items if row['favorite'] or row['collected'] or row.get('bookmarked')]
    if status and mode != 'activity':
        items = [row for row in items if row['status'] == status]
    query = request.args.get('q', '').strip().casefold()[:200]
    if query:
        items = [row for row in items if query in row['name'].casefold() or query in row['series_name'].casefold()]
    if mode == 'reading':
        for argument, field in [('genre', 'genres'), ('tag', 'tags'), ('format', 'file_format'), ('year', 'release_year')]:
            value = request.args.get(argument, '').strip()[:200]
            if value:
                items = [row for row in items if (value in row[field] if isinstance(row[field], list) else value == row[field])]
    if mode != 'activity':
        if sort == 'title':
            items.sort(key=lambda row: (row['name'].casefold(), row['db_type'], row['id']))
        elif sort == 'recent':
            items.sort(key=lambda row: (row['last_read_at'], row['db_type'], row['id']), reverse=True)
        else:
            items.sort(key=lambda row: (-(row['rating'] or 0), row['name'].casefold(), row['db_type'], row['id']))
    limit = 60
    return jsonify(success=True, items=items[(page-1)*limit:page*limit], total=len(items), page=page,
        page_size=limit, counts=counts, options=options, rating_error=rating_error)


def _profile_post_services():
    if is_postgresql_mode():
        from services.catalog import profile_posts

        return profile_posts, profile_posts
    from services import profile_guestbook, profile_messages

    return profile_messages, profile_guestbook


@auth_bp.route('/api/account/profile/messages', methods=['GET', 'POST'])
@login_required
def account_profile_messages():
    messages, _ = _profile_post_services()
    if request.method == 'GET':
        page = request.args.get('page', type=int) if 'page' in request.args else 1
        if page is None or page < 1:
            return jsonify(success=False,error='페이지가 올바르지 않습니다.'),400
        return jsonify(success=True,**messages.list_messages(session['user_id'],page))
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized
    data=request.get_json(silent=True)
    if not isinstance(data,dict):
        return jsonify(success=False,error='메시지 요청이 올바르지 않습니다.'),400
    try:
        item=messages.create_message(session['user_id'],data.get('body'),data.get('id'))
    except ValueError as error:
        return jsonify(success=False,error=str(error)),400
    return jsonify(success=True,item=item),201


@auth_bp.route('/api/account/profile/messages/<message_id>', methods=['DELETE'])
@login_required
def remove_account_profile_message(message_id):
    messages, _ = _profile_post_services()
    try:
        removed=messages.delete_message(session['user_id'],message_id)
    except ValueError as error:
        return jsonify(success=False,error=str(error)),400
    if not removed:
        return jsonify(success=False,error='메시지를 찾을 수 없습니다.'),404
    return jsonify(success=True)


@auth_bp.route('/api/account/community/settings', methods=['GET','POST'])
@login_required
def account_community_settings():
    _, guestbook = _profile_post_services()
    if request.method=='GET':
        return jsonify(success=True,user_id=session['user_id'],enabled=guestbook.public_setting(session['user_id']))
    oversized=_reject_oversized_auth_request()
    if oversized:return oversized
    data=request.get_json(silent=True)
    try:
        if not isinstance(data,dict):raise ValueError('공개 설정을 확인해 주세요.')
        enabled=guestbook.save_public_setting(session['user_id'],data.get('enabled'))
    except ValueError as error:
        return jsonify(success=False,error=str(error)),400
    except LookupError:
        return jsonify(success=False,error='사용자를 찾을 수 없습니다.'),404
    return jsonify(success=True,user_id=session['user_id'],enabled=enabled)


@auth_bp.route('/api/account/community/members', methods=['GET'])
@login_required
def account_community_members():
    _, guestbook = _profile_post_services()
    page=request.args.get('page',type=int) if 'page' in request.args else 1
    if page is None or page<1:return jsonify(success=False,error='페이지가 올바르지 않습니다.'),400
    return jsonify(success=True,**guestbook.member_directory(request.args.get('q','').strip()[:80],page))


@auth_bp.route('/api/account/community/profiles/<int:owner_id>', methods=['GET'])
@login_required
def account_member_profile(owner_id):
    _, guestbook = _profile_post_services()
    try:
        profile=guestbook.member_profile(owner_id,session['user_id'])
    except LookupError:
        return jsonify(success=False,error='공개된 프로필을 찾을 수 없습니다.'),404
    return jsonify(success=True,profile=profile)


@auth_bp.route('/api/account/community/profiles/<int:owner_id>/avatar', methods=['GET'])
@login_required
def account_member_avatar(owner_id):
    _, guestbook = _profile_post_services()
    try:guestbook.member_profile(owner_id,session['user_id'])
    except LookupError:return jsonify(success=False,error='이미지를 찾을 수 없습니다.'),404
    path=get_custom_avatar_path(owner_id)
    if not path.is_file():return jsonify(success=False,error='이미지를 찾을 수 없습니다.'),404
    response=send_file(path,mimetype=get_custom_avatar_mimetype(owner_id),conditional=True,max_age=0)
    response.headers['Cache-Control']='private, no-store'
    return response


@auth_bp.route('/api/account/community/profiles/<int:owner_id>/guestbook', methods=['GET','POST'])
@login_required
def account_member_guestbook(owner_id):
    _, guestbook = _profile_post_services()
    try:
        if request.method=='GET':
            page=request.args.get('page',type=int) if 'page' in request.args else 1
            if page is None or page<1:raise ValueError('페이지가 올바르지 않습니다.')
            return jsonify(success=True,**guestbook.guestbook_entries(owner_id,session['user_id'],page))
        oversized=_reject_oversized_auth_request()
        if oversized:return oversized
        data=request.get_json(silent=True)
        if not isinstance(data,dict):raise ValueError('메시지 요청이 올바르지 않습니다.')
        item=guestbook.create_guest_entry(owner_id,session['user_id'],data.get('body'),data.get('id'))
        return jsonify(success=True,item=item),201
    except LookupError:
        return jsonify(success=False,error='공개된 프로필을 찾을 수 없습니다.'),404
    except ValueError as error:
        return jsonify(success=False,error=str(error)),400


@auth_bp.route('/api/account/community/profiles/<int:owner_id>/guestbook/<message_id>', methods=['DELETE'])
@login_required
def remove_member_guestbook_message(owner_id,message_id):
    _, guestbook = _profile_post_services()
    try:removed=guestbook.delete_guest_entry(owner_id,session['user_id'],message_id)
    except ValueError as error:return jsonify(success=False,error=str(error)),400
    if not removed:return jsonify(success=False,error='메시지를 찾을 수 없습니다.'),404
    return jsonify(success=True)


@auth_bp.route('/api/account/profile', methods=['POST'])
@login_required
def update_account_profile():
    """표시 이름과 서버 동기화되는 프리셋 프로필 이미지를 저장한다."""
    if request.content_length is not None and request.content_length > 256 * 1024:
        return _profile_rejected('profile_request_too_large', 413)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _profile_rejected('profile_json_required')
    display_name = str(data.get('display_name') or '').strip()
    avatar = str(data.get('avatar') or '').strip().lower()
    if len(display_name) > 40:
        return _profile_rejected('display_name_too_long')
    if avatar not in PROFILE_AVATARS and not (avatar == 'custom' and get_custom_avatar_path(session['user_id']).is_file()):
        return _profile_rejected('avatar_unsupported')
    try:
        profile = UserProfileService.save_preferences(
            session['user_id'], session.get('username', ''), display_name, avatar, data.get('appearance')
        )
    except ProfileInputError as error:
        return _profile_rejected(error.code)
    except Exception as error:
        return _profile_failure(error, 'save')
    return jsonify({'success': True, 'profile': profile})


@auth_bp.route('/api/account/profile/avatar', methods=['GET'])
@login_required
def get_account_profile_avatar():
    """현재 로그인 계정의 사용자 업로드 프로필 이미지를 반환한다."""
    path = get_custom_avatar_path(session['user_id'])
    if not path.is_file():
        return _profile_rejected('avatar_not_found', 404)
    return _private_profile_image(path, get_custom_avatar_mimetype(session['user_id']))


@auth_bp.route('/api/account/profile/bio-images', methods=['POST'])
@login_required
def upload_profile_bio_image():
    from services.profile_bio_images import MAX_BIO_IMAGE_BYTES, save_image
    if request.content_length is not None and request.content_length > MAX_BIO_IMAGE_BYTES + 256 * 1024:
        return _profile_rejected('bio_image_too_large', 413)
    upload = request.files.get('image')
    if upload is None:
        return _profile_rejected('bio_image_missing')
    try:
        url = save_image(session['user_id'], upload.stream)
    except ProfileInputError as error:
        return _profile_rejected(error.code)
    except Exception as error:
        return _profile_failure(error, 'save')
    return jsonify(success=True, url=url), 201


@auth_bp.route('/api/account/profile/bio-images/<int:owner_id>/<key>', methods=['GET'])
@login_required
def get_profile_bio_image(owner_id, key):
    from services.profile_bio_images import image_path, is_referenced
    _, guestbook = _profile_post_services()
    try:
        path = image_path(owner_id, key)
    except ValueError:
        return _profile_rejected('bio_image_not_found', 404)
    if owner_id != session['user_id'] and (not guestbook.public_setting(owner_id) or not is_referenced(owner_id, key)):
        return _profile_rejected('bio_image_not_found', 404)
    if not path.is_file():
        return _profile_rejected('bio_image_not_found', 404)
    return _private_profile_image(path, 'image/webp')


@auth_bp.route('/api/account/profile/avatar', methods=['POST'])
@login_required
def upload_account_profile_avatar():
    """사용자 이미지를 정규화하여 계정별 프로필 이미지로 저장한다."""
    # multipart 경계/필드 오버헤드를 감안하되 실제 이미지 데이터는 서비스에서 다시 5MB로 제한한다.
    if request.content_length is not None and request.content_length > MAX_PROFILE_AVATAR_BYTES + 256 * 1024:
        return _profile_rejected('avatar_too_large', 413)
    upload = request.files.get('avatar')
    if upload is None:
        return _profile_rejected('avatar_missing')
    display_name = str(request.form.get('display_name') or '').strip()
    if len(display_name) > 40:
        return _profile_rejected('display_name_too_long')
    try:
        appearance = None
        if 'appearance' in request.form:
            try:
                appearance = normalize_profile_appearance(json.loads(request.form['appearance']))
            except json.JSONDecodeError:
                return _profile_rejected('appearance_invalid')
        save_custom_avatar_image(session['user_id'], upload.stream)
        profile = UserProfileService.save_preferences(
            session['user_id'], session.get('username', ''), display_name, 'custom', appearance
        )
    except ProfileInputError as error:
        return _profile_rejected(error.code)
    except Exception as error:
        return _profile_failure(error, 'save')
    return jsonify({'success': True, 'profile': profile})

# --- 어드민 전용 사용자 관리 API ---

@auth_bp.route('/api/admin/users', methods=['GET'])
@admin_required
def get_users():
    users = UserRepository.get_all_users('general')
    return jsonify({'success': True, 'users': users})


@auth_bp.route('/api/admin/users/<int:target_user_id>/role', methods=['PUT'])
@admin_required
def update_user_role(target_user_id):
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized

    data = admin_mutation_json()
    new_role = str(data.get('role') or '').strip()
    if new_role not in ('user', 'admin'):
        return admin_api_error('invalid_role', '역할 값은 user 또는 admin이어야 합니다.', 400)

    if target_user_id == int(session.get('user_id') or 0) and new_role != 'admin':
        return admin_api_error('cannot_demote_self', '현재 로그인한 관리자 계정의 역할은 낮출 수 없습니다.', 400)
    try:
        unchanged = accounts.set_account_value(target_user_id, 'role', new_role)
    except accounts.AccountNotFound:
        return admin_api_error('user_not_found', _t('api.user_not_found'), 404)
    except accounts.LastAdmin as error:
        return admin_api_error('last_admin', str(error), 400)
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except Exception as error:
        return _account_write_unavailable(error, 'account_role_write_failed')
    if unchanged:
        return jsonify(success=True, role=new_role, unchanged=True)
    return jsonify(success=True, role=new_role, synchronized_databases=1 if is_postgresql_mode() else len(ACCOUNT_DB_TYPES))

@auth_bp.route('/api/admin/users', methods=['POST'])
@admin_required
def add_user():
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized
        
    data = admin_mutation_json()
    username = data.get('username', '')
    password = data.get('password', '')
    role = data.get('role', 'user')
    if not isinstance(username, str) or not isinstance(password, str):
        return admin_api_error('invalid_account_fields', _t('api.username_password_initial_required'), 400)
    username = username.strip()
    password = password.strip()
    role = role.strip() if isinstance(role, str) else ''
    has_adult_access = parse_account_access_flag(data.get('has_adult_access', True))
    has_audiobook_access = parse_account_access_flag(data.get('has_audiobook_access', True))
    has_video_access = parse_account_access_flag(data.get('has_video_access', True))
    has_download_access = parse_account_access_flag(data.get('has_download_access', True))

    length_error = _validate_username_password_lengths(username, password)
    if length_error:
        return length_error
    
    if not username or not password:
        return admin_api_error('username_password_required', _t('api.username_password_initial_required'), 400)
        
    if len(password) < 4:
        return admin_api_error('password_too_short', _t('api.password_length_error'), 400)
        
    if role not in ('user', 'admin'):
        return admin_api_error('invalid_role', '올바른 역할을 선택해 주세요.', 400)
    identity, rejection = _account_identity(data)
    if rejection is not None:
        return rejection
    try:
        accounts.create_account(username, generate_password_hash(password), role, has_adult_access,
                                has_audiobook_access, has_video_access, has_download_access, **identity)
    except accounts.EmailInUse:
        return admin_api_error('email_exists', _t('api.account_email_exists'), 409)
    except accounts.AccountConflict:
        return admin_api_error('username_exists', _t('api.username_exists'), 409)
    except Exception as error:
        return _account_write_unavailable(error, 'account_create_failed')
    return jsonify(success=True, message=_t('api.user_added_success'), message_code='user_added_success')

@auth_bp.route('/api/admin/users/<int:target_user_id>', methods=['DELETE'])
@admin_required
def delete_user(target_user_id):
    if session.get('user_id') == target_user_id:
        return admin_api_error('cannot_delete_self', _t('api.delete_self_error'), 400)

    try:
        accounts.remove_account(target_user_id)
    except accounts.AccountNotFound:
        return admin_api_error('user_not_found', _t('api.user_not_found'), 404)
    except accounts.LastAdmin as error:
        return admin_api_error('last_admin', str(error), 400)
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except Exception as error:
        return _account_write_unavailable(error, 'account_delete_failed')
    return jsonify(success=True, message=_t('api.user_deleted_success'), message_code='user_deleted_success')

@auth_bp.route('/api/admin/users/<int:target_user_id>/password', methods=['PUT'])
@admin_required
def reset_user_password(target_user_id):
    oversized = _reject_oversized_auth_request()
    if oversized:
        return oversized
        
    data = admin_mutation_json()
    new_password = data.get('new_password', '')
    current_password = data.get('current_password', '')
    if not isinstance(new_password, str) or not isinstance(current_password, str):
        return admin_api_error('invalid_password_fields', _t('api.new_password_length_error'), 400)
    new_password = new_password.strip()
    current_password = current_password.strip()

    length_error = _validate_password_length_only(new_password)
    if length_error:
        return length_error
    current_length_error = _validate_password_length_only(current_password)
    if current_length_error:
        return current_length_error
    
    if len(new_password) < 4:
        return admin_api_error('password_too_short', _t('api.new_password_length_error'), 400)
        
    try:
        target_user = UserRepository.find_by_id('general', target_user_id, include_password_hash=True)
    except Exception:
        return _auth_read_unavailable()
    if not target_user:
        return admin_api_error('user_not_found', _t('api.user_not_found'), 404)
        
    set_default = 1
    try:
        if target_user['role'] == 'admin':
            if not current_password:
                return admin_api_error('current_password_required', _t('api.current_password_required'), 400)
            if not check_password_hash(target_user['password_hash'], current_password):
                return admin_api_error('invalid_current_password', _t('api.invalid_current_password'), 401)
            set_default = 0
        _save_account_password(target_user, generate_password_hash(new_password), set_default)
    except accounts.AccountNotFound:
        return admin_api_error('user_not_found', _t('api.user_not_found'), 404)
    except accounts.AccountConflict as error:
        return admin_api_error('account_conflict', str(error), 409)
    except Exception as error:
        return _account_write_unavailable(error, 'account_password_write_failed')

    return jsonify(success=True, message=_t('api.password_changed_success'), message_code='password_changed_success')

@auth_bp.route('/api/i18n/languages', methods=['GET'])
def get_languages():
    try:
        langs = get_available_languages()
        return jsonify({'success': True, 'languages': langs})
    except Exception as error:
        return failure_response(error, 500, 'language_list_failed', 'api.err_internal')
