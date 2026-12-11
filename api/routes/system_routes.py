# -*- coding: utf-8 -*-
"""
system_routes.py – 시스템 상태, 큐, 정보 조회 라우터
"""
import copy
import hashlib
import hmac
import os
import re
import json
import sqlite3
from utils import file_lock
import tempfile
import threading
import time
import uuid
import datetime
from flask import Blueprint, after_this_request, request, jsonify, session
from api.auth import _refresh_content_rating_session, admin_required, check_adult_permission, login_required, verify_webhook_token, webhook_token_required
from flask import render_template, current_app, send_from_directory, redirect, url_for
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from services.settings_service import DEFAULT_DASHBOARD_THEME, SettingsService
from services.content_rating_service import LEVEL_PORN
from api.helpers.validation import parse_media_id
from api.query_errors import query_failure
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES
from utils.time_helper import queue_scan_time_iso
from utils.env_compat import env
import database

system_bp = Blueprint('system', __name__)

_LIB_NAME_MEM_CACHE = {}
_GITHUB_UPDATE_REPO = 'daydreamrabbit/BookOasis_stable'
_GITHUB_UPDATE_CACHE = {'checked_at': 0.0, 'version': None, 'commit': None}
_GITHUB_UPDATE_CACHE_LOCK = threading.Lock()


@system_bp.route('/api/system/scan-activity', methods=['GET'])
@admin_required
def get_scan_activity_details():
    if is_postgresql_mode():
        from services.catalog.scan_admin import scan_history
        from services.catalog.scan_schedule import upcoming_scan_schedules

        def scan_activity_details():
            return {"history": scan_history(), "upcoming": upcoming_scan_schedules(), "unavailable": []}
    else:
        from services.scan_activity_service import scan_activity_details
    try:
        response = jsonify(success=True, **scan_activity_details())
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as error:
        return failure_response(error, 503, 'scan_activity_unavailable', 'api.err_internal')


@system_bp.route('/api/system/metadata-history', methods=['GET', 'DELETE'])
@admin_required
def metadata_collection_history():
    postgresql = is_postgresql_mode()
    if postgresql:
        from services.catalog.metadata_history import delete_history, get_history
    else:
        from services.metadata_collection_history import delete_history, get_history
    if request.method == 'DELETE':
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return request_rejection(400, 'metadata_history_invalid_filter', 'metadata_history.invalid_filter')
        run = body.get('run_id')
        if not ((body.get('all_finished') is True and run is None)
                or (body.get('all_finished') is not True and isinstance(run, str) and 0 < len(run) <= 64)):
            return request_rejection(400, 'metadata_history_invalid_filter', 'metadata_history.invalid_filter')
        try:
            deleted = delete_history(run)
        except (OSError, sqlite3.DatabaseError) as error:
            return failure_response(error, 503, 'metadata_history_delete_failed', 'metadata_history.delete_error')
        except Exception as error:
            if postgresql:
                return query_failure(error)
            raise
        if run and not deleted:
            return request_rejection(409, 'metadata_history_not_deletable', 'metadata_history.not_deletable')
        return jsonify(success=True, deleted=deleted)
    try:
        page = max(1, min(100000, int(request.args.get('page', 1))))
        library_id = request.args.get('library_id') or None
        if library_id is not None:
            library_id = int(library_id)
            if not -(2**63) <= library_id < 2**63:
                raise ValueError('Library ID is outside the SQLite integer range')
    except ValueError:
        return request_rejection(400, 'metadata_history_invalid_filter', 'metadata_history.invalid_filter')
    try:
        result = get_history(request.args.get('run_id', '')[:64], page,
                             request.args.get('q', ''), request.args.get('status', ''),
                             library_id, request.args.get('type', '')[:30])
    except (OSError, sqlite3.OperationalError) as error:
        return failure_response(error, 503, 'metadata_history_unavailable', 'metadata_history.load_error')
    except sqlite3.DatabaseError as error:
        return failure_response(error, 500, 'metadata_history_read_failed', 'metadata_history.load_error')
    except Exception as error:
        if postgresql:
            return query_failure(error)
        raise
    if result is None:
        return request_rejection(404, 'metadata_history_missing', 'metadata_history.missing')
    if not postgresql:
        for row in ([result['run']] if 'run' in result else result['items']) + result.get('libraries', []):
            if not row.get('library_name'):
                row['library_name'] = get_library_name(row['db_type'], row['library_id']) or ''
    response = jsonify(success=True, **result)
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


@system_bp.route('/api/system/library-events', methods=['GET'])
@login_required
def library_events():
    from flask import Response
    from services.library_events import LIBRARY_EVENT_RETRY_SECONDS, STREAM_SLOTS, library_event_stream

    def unavailable():
        response = request_rejection(503, 'library_events_unavailable', 'api.library_events_unavailable')
        response.headers['Retry-After'] = str(LIBRARY_EVENT_RETRY_SECONDS)
        return response

    postgresql = is_postgresql_mode()
    if postgresql:
        from services.catalog import library_events

        tab = request.args.get('type')
        if tab is not None and tab not in MEDIA_DB_TYPES:
            return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
        if tab is not None and not check_adult_permission(tab):
            return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
        section = request.args.get('section_id')
        section_id = parse_media_id(section)
        if section is not None and section_id is None:
            return request_rejection(400, 'invalid_library_section', 'api.invalid_catalog_query')
        if not STREAM_SLOTS.acquire(blocking=False):
            return unavailable()
        user_id = session['user_id']
        try:
            initial = library_events.library_revisions(user_id, tab=tab, section_id=section_id)
        except Exception as error:
            STREAM_SLOTS.release()
            current_app.logger.warning("PostgreSQL library events unavailable (%s)", type(error).__name__)
            return unavailable()
        stream = library_events.library_event_stream(user_id, initial, tab=tab, section_id=section_id)
    else:
        from utils.redis_helper import get_redis_client

        client = get_redis_client()
        if client is None or not STREAM_SLOTS.acquire(blocking=False):
            return unavailable()
        stream = library_event_stream(client, include_health=session.get('role') == 'admin')

    response = Response(stream, mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Accel-Buffering'] = 'no'
    if postgresql:
        response.cache_control.private = True
        response.vary.add('Cookie')
    response.call_on_close(STREAM_SLOTS.release)
    return response


@system_bp.route('/api/system/library-revisions', methods=['GET'])
@login_required
def library_revisions():
    # Only opaque invalidation tokens; no titles, paths or restricted metadata.
    if is_postgresql_mode():
        from services.catalog.library_events import library_revisions as native_revisions

        response = jsonify(success=True, revisions=native_revisions(session['user_id']))
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    from services.series_service import _read_shared_books_cache_epoch
    response = jsonify(success=True, revisions={
        kind: str(_read_shared_books_cache_epoch(kind) or '')
        for kind in ('general', 'adult', 'audiobook', 'video')
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


def _elapsed_seconds_from_server_timestamp(value):
    """서버/DB가 기록한 타임스탬프와 같은 시간대 기준으로 경과 초를 계산합니다."""
    if value is None:
        return None
    try:
        if isinstance(value, datetime.datetime):
            started_at = value
        else:
            raw = str(value).strip()
            if raw.endswith('Z'):
                raw = raw[:-1] + '+00:00'
            started_at = datetime.datetime.fromisoformat(raw)
        now = datetime.datetime.now(started_at.tzinfo) if started_at.tzinfo else datetime.datetime.now()
        return max(0, int((now - started_at).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None

def get_library_name(db_type, lib_id):
    """라이브러리 ID에 대치되는 실제 카테고리(라이브러리) 명칭을 메모리 캐시에서 즉시 조회합니다 (DB Lock 예방)."""
    if not lib_id:
        return None
    cache_key = f"{db_type}:{lib_id}"
    if cache_key in _LIB_NAME_MEM_CACHE:
        return _LIB_NAME_MEM_CACHE[cache_key]

    try:
        from repositories.category_repository import CategoryRepository
        lib = CategoryRepository.get_library_by_id(db_type, lib_id)
        if lib:
            name = lib.get('name')
            _LIB_NAME_MEM_CACHE[cache_key] = name
            return name
    except Exception:
        pass
    return None


@system_bp.route('/health', methods=['GET'])
def health():
    return jsonify({
        'status': 'healthy',
        'service': 'Kiwiki'
    })


@system_bp.route('/favicon.ico', methods=['GET'])
def favicon():
    return send_from_directory(os.path.join(current_app.static_folder, 'images'),
                               'favicon.ico', mimetype='image/vnd.microsoft.icon', max_age=86400)

@system_bp.route('/', methods=['GET'])
@system_bp.route('/media-library', methods=['GET'])
@login_required
def index():
    account_error = _refresh_content_rating_session()
    if account_error is not None:
        return account_error
    if 'user_id' not in session:
        return redirect(url_for('media_api.auth.login'))
    settings = {
        'DASHBOARD_THEME': SettingsService.get_effective('DASHBOARD_THEME', session['user_id'], DEFAULT_DASHBOARD_THEME),
        'SHOW_DASHBOARD_INSIGHTS': SettingsService.get_effective('SHOW_DASHBOARD_INSIGHTS', session['user_id'], '1'),
    }
    view_log_enabled = os.environ.get('VIEW_LOG', 'false').lower() == 'true'
    develop_mode = os.environ.get('DEVELOP', 'false').lower() == 'true'

    # 홈 대시보드 "플러그인 배치 모드"가 켜진 사용자는, 코어 3섹션이 기본 배치로 먼저
    # 그려졌다가 JS가 뒤늦게 재배치/카드 삽입을 하면서 눈에 띄는 리플로우가 생겼었다.
    # 최초 페이지 로드 시점의 세션은 어차피 'general'(기본 랜딩)인 경우가 대부분이므로,
    # 서버가 이 시점에 이미 최종 순서로 HTML을 그려서 그 문제를 근본적으로 없앤다.
    # localStorage에 저장된 마지막 세션 타입(성인/오디오북 등)은 서버가 알 수 없으므로
    # 그 경우엔 static/js/dashboard.js가 기존처럼 클라이언트에서 재조회/재배치한다
    # (services/home_dashboard_service.py 참고 - 두 경로가 같은 함수를 공유해 순서가 어긋나지 않음).
    try:
        from services.home_dashboard_service import HomeDashboardService
        home_layout = HomeDashboardService.get_layout(session.get('user_id'), 'general', role=session.get('role'))
    except Exception as e:
        print(f"[Index] 홈 대시보드 초기 레이아웃 계산 실패, 클래식 레이아웃으로 폴백: {e}")
        home_layout = {'mode': 'classic', 'widgets': [], 'catalog': []}

    # Keep the final layout in SSR, but let independent widgets load in parallel
    # through their authenticated API. A slow plugin must not delay the HTML,
    # navigation controls or the core recent/history requests.
    home_widget_initial_data = {}

    # The first sidebar paint shows 'Statistics' only when the admin switch and the account's
    # sidebar choice both allow it (static/js/category/index.js redraws with the same rule).
    from services.stats_service import stats_enabled
    stats_menu_visible = stats_enabled() and str(
        SettingsService.get_effective('SHOW_SIDEBAR_STATS', session['user_id'], '1')).strip() != '0'

    return render_template(
        'index.html', active_page='media_library', settings=settings,
        view_log_enabled=view_log_enabled, develop_mode=develop_mode, home_layout=home_layout,
        home_widget_initial_data=home_widget_initial_data,
        menu_has_categories=_menu_has_categories(),
        stats_menu_visible=stats_menu_visible, require_account_identity=is_postgresql_mode(),
    )


def _menu_has_categories():
    """Hide audiobook/video tabs for non-admin users with no accessible category."""
    result = {'audiobook': True, 'video': True}
    if session.get('role') == 'admin':
        return result
    user_id = session.get('user_id')
    from repositories.category_repository import CategoryRepository
    for db_type in result:
        try:
            result[db_type] = bool(CategoryRepository.get_libraries_by_user_permissions(db_type, user_id))
        except Exception as error:
            # A failed visibility lookup must not alter route-level access checks.
            print(f"[Index] Failed to count {db_type} categories for user {user_id}; keeping the tab visible: {error}")
    return result

# Scan Activity (/api/system/status) is polled by every signed-in account. Queue entries carry server
# paths (db_path, physical_path, target_path, a Drive copy's destination, a watched folder), the
# names of libraries an account may not open and the names of series, books, folders and files above
# its content rating, so non-admins get a copy without them. They keep what the page needs to tell
# which list is being scanned (type, db_type, library_id, book_ids, times).
_READER_TASK_FIELDS = frozenset({'id', 'type', 'key', 'kwargs', 'enqueued_at', 'started_at', 'finished_at',
                                 'stage', 'status', 'elapsed_seconds', 'library_name'})
_READER_TASK_KWARGS = frozenset({'db_type', 'library_id', 'book_ids', 'scope', 'scan_mode', 'force'})
_PATH_TASK_TYPES = frozenset({'folder_watch', 'gdrive_copy'})  # their key and stage name a server folder
_RATED_DB_TYPES = frozenset({'general', 'adult'})  # the stores whose lists apply content ratings
_READER_NAME_LOOKUPS = 20  # series and book checks per reply; names past them are left out
# Queue keys hash their target (scanner_queue._get_task_key), which a guessed series name or folder
# reproduces. Non-admins get a keyed hash of the key, with its scope kept for the page.
_READER_KEY_SCOPES = ('lazy_scan_series', 'lazy_scan_library', 'lazy_scan_books')
_READER_KEY_FALLBACK_SECRET = os.urandom(32)  # only when the app has no secret key
_STAGE_COUNT = r'(\d[\d,]*)'
_STAGE_STORE = r'\[(general|adult|audiobook|video)\]'
# Progress lines the queue writes (utils/library_scan_progress.py, tools/lazy_scanner.py,
# services/scanner_queue.py) name the current folder, file or book. A non-admin gets a line only when
# it matches one here, rebuilt from its fixed words and numbers; any other line is not sent.
_READER_FIXED_STAGES = frozenset({
    'book_scan', 'vfs_refresh', '처리 대상 도서 파일 없음 · 마무리 중', '자동 메타데이터 수집 중',
    '워커 재기동 후 자동 이어서 수행', 'Worker restarted (Auto-Resumed)',
    '서버 종료 · 선택 도서 스캔 재개 대기', '우선순위 작업 양보 · 자동 이어서 처리 대기',
})
_READER_STAGES = tuple((re.compile(pattern), template) for pattern, template in (
    (rf'폴더 탐색 중 · {_STAGE_COUNT}개 방문', r'폴더 탐색 중 · \1개 방문'),
    (rf'도서 파일 {_STAGE_COUNT}/{_STAGE_COUNT} \((\d+)%\) · 남음 0권 · DB 반영 중',
     r'도서 파일 \1/\2 (\3%) · 남음 0권 · DB 반영 중'),
    (rf'도서 파일 {_STAGE_COUNT}/{_STAGE_COUNT} \((\d+)%\) · 남음 {_STAGE_COUNT}권(?: · .*)?',
     r'도서 파일 \1/\2 (\3%) · 남음 \4권'),
    (rf'{_STAGE_STORE} 스캔 후보를 찾는 중', r'[\1] 스캔 후보를 찾는 중'),
    (rf'{_STAGE_STORE} 이번 회차 대상 {_STAGE_COUNT}권 확인', r'[\1] 이번 회차 대상 \2권 확인'),
    (rf'{_STAGE_STORE} 이번 회차 {_STAGE_COUNT}/{_STAGE_COUNT}권 처리 중(?: · .*)?', r'[\1] 이번 회차 \2/\3권 처리 중'),
    (rf'선택 도서 스캔 {_STAGE_COUNT}/{_STAGE_COUNT} · .* \(완료 {_STAGE_COUNT}/{_STAGE_COUNT}\)',
     r'선택 도서 스캔 \1/\2 (완료 \3/\4)'),
    (rf'선택 도서 스캔 완료(?: · .*)? · 성공 {_STAGE_COUNT}/{_STAGE_COUNT}, 실패 {_STAGE_COUNT}',
     r'선택 도서 스캔 완료 · 성공 \1/\2, 실패 \3'),
    (rf'EPUB/PDF 표지 일괄 추출 시작 · {_STAGE_COUNT}/{_STAGE_COUNT}권', r'EPUB/PDF 표지 일괄 추출 시작 · \1/\2권'),
    (r'시리즈 폴더 강제 스캔 중 · .* · 신규 권/메타데이터 탐색', '시리즈 폴더 강제 스캔 중 · 신규 권/메타데이터 탐색'),
    (r'시리즈 폴더 강제 스캔 완료 · .* · 신규 권 검색 및 기존 권 갱신 완료',
     '시리즈 폴더 강제 스캔 완료 · 신규 권 검색 및 기존 권 갱신 완료'),
    (rf'(시간 한도|RAM 환수) 재기동 \(배치 #{_STAGE_COUNT}\)', r'\1 재기동 (배치 #\2)'),
))


def _reader_stage(stage):
    """The progress line without names, or None when it is not a known line."""
    text = str(stage or '').strip()
    if text in _READER_FIXED_STAGES:
        return text
    for pattern, template in _READER_STAGES:
        match = pattern.fullmatch(text)
        if match:
            return match.expand(template)
    return None


def _reader_task_key(task):
    """Stable and distinct per task across polls, but not checkable against a guessed target."""
    key = str(task.get('key') or '')
    scope = next((scope for scope in _READER_KEY_SCOPES if key.startswith(scope + '_')), str(task.get('type') or 'task'))
    secret = current_app.secret_key or _READER_KEY_FALLBACK_SECRET
    if isinstance(secret, str):
        secret = secret.encode('utf-8')
    digest = hmac.new(secret, b'scan-activity-key\0' + key.encode('utf-8'), hashlib.sha256).hexdigest()[:16]
    return f'{scope}_{digest}'


class _ReaderView:
    """What one non-admin account may see, looked up once per type, series and book for one status reply."""

    def __init__(self, user_id, rating):
        self.user_id = user_id
        self.rating = rating
        self._ids = {}
        self._names = {}
        self._keywords = None

    def _adult_keywords(self):
        # One settings read per reply for all its series and book checks.
        if self._keywords is None:
            from services.content_rating_service import ContentRatingService
            self._keywords = ContentRatingService.get_adult_keywords()
        return self._keywords

    def can_open(self, db_type, library_id):
        if library_id is None:
            return False
        db_type = str(db_type or 'general')
        if db_type not in self._ids:
            ids = frozenset()
            try:
                if db_type == 'general' or check_adult_permission(db_type):
                    from repositories.category_repository import CategoryRepository
                    ids = frozenset(str(library.get('id'))
                                    for library in CategoryRepository.get_libraries_by_user_permissions(db_type, self.user_id))
            except Exception as error:
                # Unknown means hidden: the reply shows no name rather than a wrong one.
                print(f"[Status] Library permissions for {db_type} unavailable: {type(error).__name__}")
            self._ids[db_type] = ids
        return str(library_id) in self._ids[db_type]

    def _within_rating(self, key, lookup):
        if key not in self._names:
            if len(self._names) >= _READER_NAME_LOOKUPS:
                return False
            try:
                self._names[key] = bool(lookup())
            except Exception as error:
                # Unknown means hidden, as for library permissions.
                print(f"[Status] Content rating lookup unavailable: {type(error).__name__}")
                self._names[key] = False
        return self._names[key]

    def series_visible(self, db_type, library_id, series_name):
        """The rule of the series list and detail: an open library, and a folder group within the rating."""
        db_type = str(db_type or 'general')
        name = str(series_name or '')
        if not name.strip() or not self.can_open(db_type, library_id):
            return False
        if db_type not in _RATED_DB_TYPES or self.rating >= LEVEL_PORN:
            return True
        from repositories.rated_series_page import series_name_within_rating
        return self._within_rating(('series', db_type, str(library_id), name),
                                   lambda: series_name_within_rating(db_type, int(library_id), name, self.rating,
                                                                     self._adult_keywords()))

    def book_visible(self, db_type, library_id, book_id):
        db_type = str(db_type or 'general')
        if not self.can_open(db_type, library_id):
            return False
        if db_type not in _RATED_DB_TYPES or self.rating >= LEVEL_PORN:
            return True
        from repositories.rated_series_page import book_within_rating
        return self._within_rating(('book', db_type, str(library_id), str(book_id)),
                                   lambda: book_within_rating(db_type, int(library_id), int(book_id),
                                                              self.user_id, self.rating, self._adult_keywords()))


def _task_for_reader(task, default_db_type, readable, recent=False):
    if not isinstance(task, dict):
        return task
    kwargs = task.get('kwargs') if isinstance(task.get('kwargs'), dict) else {}
    db_type = kwargs.get('db_type') or default_db_type
    library_id = kwargs.get('library_id')
    can_open = readable.can_open(db_type, library_id)
    shown = {key: value for key, value in task.items() if key in _READER_TASK_FIELDS}
    shown['kwargs'] = {key: value for key, value in kwargs.items() if key in _READER_TASK_KWARGS}
    series_name = kwargs.get('series_name')
    if series_name is not None and readable.series_visible(db_type, library_id, series_name):
        shown['kwargs']['series_name'] = series_name
    book_title = kwargs.get('book_title')
    # The page shows a title only on a finished single-book scan (scan_activity_status.js
    # getScanActivityTaskInfo), so running and queued tasks leave it out without a lookup.
    if book_title is not None and recent:
        book_ids = kwargs.get('book_ids')
        if kwargs.get('scan_mode') == 'force_series_path':
            # A series folder scan carries the series name as its title.
            title_visible = 'series_name' in shown['kwargs'] and str(book_title).strip() == str(series_name).strip()
        else:
            title_visible = (isinstance(book_ids, list) and len(book_ids) == 1
                             and readable.book_visible(db_type, library_id, book_ids[0]))
        if title_visible:
            shown['kwargs']['book_title'] = book_title
    if task.get('type') in _PATH_TASK_TYPES:
        shown['key'] = task.get('type')
    elif shown.get('key'):
        shown['key'] = _reader_task_key(task)
    # Progress lines name folders, files and books, also of tasks without one library (a whole-system
    # lazy scan, a batch across libraries): only libraries the account can open get one, without names.
    stage = _reader_stage(shown.get('stage')) if can_open and task.get('type') not in _PATH_TASK_TYPES else None
    if stage:
        shown['stage'] = stage
    else:
        shown.pop('stage', None)
    if library_id is not None and not can_open:
        shown.pop('library_name', None)
    return shown


def _activity_for_reader(activity, readable):
    if not isinstance(activity, dict):
        return activity
    shown = {key: value for key, value in activity.items() if key != 'failure_reason'}
    if not readable.can_open(activity.get('db_type'), activity.get('library_id')):
        shown.pop('library_name', None)
        shown.pop('stage', None)
    return shown


@system_bp.route('/api/system/status', methods=['GET'])
@login_required
def get_system_status():
    """현재 백그라운드 스캔 상태를 메모리 기반으로 조회합니다."""
    db_type = request.args.get('type', 'general')
    try:
        # 1. DB 튜닝 중 여부 (메모리 플래그)
        tuning_active = database.is_db_tuning(db_type)
        from services.scanner_queue import scanner_queue
        # The queue keeps this dict for 0.5 s and hands the same object to every caller: work on a copy,
        # so names added below and the non-admin copy never reach another account's reply.
        status = copy.deepcopy(scanner_queue.get_queue_status())
        readable = None
        if session.get('role') != 'admin':
            # The rating the series list and detail apply to this account (series_service).
            try:
                rating = max(0, min(LEVEL_PORN, int(session.get('content_rating_max', 18))))
            except (TypeError, ValueError):
                rating = 18
            readable = _ReaderView(session.get('user_id'), rating)

        def shown_library_name(task_db_type, library_id):
            if readable is not None and not readable.can_open(task_db_type, library_id):
                return None
            return get_library_name(task_db_type, library_id)

        try:
            from services.metadata_scan_activity import list_metadata_scan_activities
            metadata_activities = list_metadata_scan_activities()
        except Exception:
            metadata_activities = []
        if readable is not None:
            # Failure causes are admin-only, like scan history and Scan Activity details.
            metadata_activities = [_activity_for_reader(activity, readable) for activity in metadata_activities]
        status['metadata_activities'] = metadata_activities
        if status.get('running'):
            running = status['running']
            running['elapsed_seconds'] = _elapsed_seconds_from_server_timestamp(
                running.get('started_at') or running.get('enqueued_at')
            )
        if readable is not None:
            # The task lines below are written from this copy, so they name only what it keeps.
            if status.get('running'):
                status['running'] = _task_for_reader(status['running'], db_type, readable)
            status['pending'] = [_task_for_reader(task, db_type, readable) for task in status.get('pending') or []]
            for name in ('recent_book_scans', 'recent_library_scans'):
                status[name] = [_task_for_reader(task, db_type, readable, recent=True) for task in status.get(name) or []]

        running_tasks = []
        has_running = False
        has_pending = False
        is_active = False

        running = status.get('running')
        if running:
            has_running = True
            is_active = True
            task_type = running.get('type')
            kwargs = running.get('kwargs', {})
            db_t = kwargs.get('db_type', db_type)
            lib_id = kwargs.get('library_id')
            
            # 라이브러리 ID를 실제 명칭으로 치환(관리자가 아니면 열 수 있는 서재만)
            lib_name = shown_library_name(db_t, lib_id)
            target_disp = lib_name if lib_name else f"Library {lib_id}"
            
            if task_type == 'library_scan':
                running_tasks.append(f"[{target_disp} ({db_t})] 카테고리 도서 자동 스캔 동기화 진행 중...")
            elif task_type == 'cover_scan':
                running_tasks.append(f"[{target_disp} ({db_t})] 표지 전용 스캔 진행 중...")
            elif task_type == 'lazy_scan':
                series_name = str(kwargs.get('series_name') or '').strip()
                if series_name:
                    running_tasks.append(f"[{target_disp} · {series_name}] Lazy Scanner 실행 중...")
                elif lib_id is not None:
                    running_tasks.append(f"[{target_disp} ({db_t})] Lazy Scanner 실행 중...")
                else:
                    running_tasks.append("[전체 시스템] Lazy Scanner 실행 중...")
            elif task_type == 'batch_book_scan':
                if kwargs.get('scan_mode') == 'force_series_path':
                    series_name = str(kwargs.get('series_name') or '시리즈').strip()
                    running_tasks.append(f"[{series_name}] 시리즈 폴더 강제 스캔 진행 중...")
                else:
                    selected_count = len(kwargs.get('book_ids') or [])
                    prefix = '강제 재스캔' if kwargs.get('force') else '도서 스캔'
                    running_tasks.append(f"[선택 도서 {selected_count}권] {prefix} 진행 중...")
            else:
                running_tasks.append("백그라운드 작업 진행 중...")

        pending = status.get('pending', [])
        if pending:
            has_pending = True
            running_tasks.append(f"스캔 대기열: {len(pending)}건")
        
        if tuning_active:
            is_active = True
            running_tasks.append("데이터베이스 파일 물리 파편화 압축 정리 및 인덱스 정밀 튜닝 실행 중...")

        active_metadata = [
            activity for activity in metadata_activities
            if activity.get('status') == 'running'
        ]
        for activity in active_metadata:
            label = activity.get('library_name') or f"Library {activity.get('library_id')}"
            running_tasks.append(f"[{label}] {activity.get('stage') or '자동 메타데이터 수집 중'}")

        # 메타데이터 플러그인 훅도 스캔 활동에서 진행 중인 작업으로 보여준다.
        is_active = bool(has_running or has_pending or tuning_active or active_metadata)

        def _add_library_name(task):
            if not task:
                return task
            if task.get('type') in ('library_delete', 'library_transfer'):
                # A reader's copy has no stage left (_task_for_reader); an admin sees the progress line.
                from services.category_service import category_stage_text
                stage = category_stage_text(task.get('stage'))
                if stage:
                    task['stage'] = stage
            kwargs = task.get('kwargs', {})
            task_db_type = kwargs.get('db_type', db_type)
            library_id = kwargs.get('library_id')
            # A task without a library gets no name here: the page titles a whole-system or book-id lazy
            # scan in the screen language (notify.scan.whole_system, notify.scan.selected_books).
            if library_id is not None:
                library_name = shown_library_name(task_db_type, library_id)
                if library_name:
                    task['library_name'] = library_name
            return task

        if status.get('running'):
            _add_library_name(status['running'])
        for pending_task in status.get('pending', []):
            _add_library_name(pending_task)
        for recent_task in status.get('recent_book_scans', []):
            _add_library_name(recent_task)
        for recent_task in status.get('recent_library_scans', []):
            _add_library_name(recent_task)
        for activity in metadata_activities:
            _add_library_name(activity)

        system_warnings = []
        problem_cards = []
        if session.get('role') == 'admin':
            from services.system_health_service import SystemHealthService
            system_warnings = SystemHealthService.get_active_warnings(refresh=True)
            from services.problem_service import ProblemService
            problem_cards = ProblemService.list_cards()

        response = jsonify({
            'success': True,
            'system_warnings': system_warnings,
            'problem_cards': problem_cards,
            'is_active': is_active,
            'tasks': running_tasks,
            'raw_status': status,
            'has_running': has_running,
            'has_pending': has_pending,
            'pending_count': len(pending)
        })
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response
    except Exception as error:
        return failure_response(error, 500, 'system_status_unavailable', 'api.err_internal')

@system_bp.route('/api/system/db-pool-status', methods=['GET'])
@admin_required
def get_db_pool_status():
    """DB 커넥션 풀의 allocated/idle/in_use 스냅샷을 db_type별로 조회합니다.
    스캔 중에만 로그로 찍히던 [DB-Pool] 정보(tools/scanner/engine.py)를 평상시에도
    확인할 수 있게 하는 진단용 엔드포인트 - allocated가 idle/in_use 합보다 계속 커지며
    내려오지 않는다면 커넥션 반납 누수를 의심할 수 있다."""
    try:
        if is_postgresql_mode():
            from repositories.catalog.connection import get_pool

            stats = get_pool().get_stats()
            allocated = stats.get('pool_size', 0)
            idle = stats.get('pool_available', 0)
            pools = {'postgresql': {
                'allocated': allocated, 'idle': idle, 'in_use': allocated - idle,
                'max_size': stats.get('pool_max', 0), 'waiting': stats.get('requests_waiting', 0),
            }}
        else:
            pools = {db_type: database.get_pool_stats(db_type) for db_type in MEDIA_DB_TYPES}
        response = jsonify(success=True, pools=pools)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    except Exception as error:
        return failure_response(error, 500, 'database_pool_status_unavailable', 'api.err_internal')

def _queue_task_with_timestamps(task):
    timestamps = {f'{key}_iso': queue_scan_time_iso(task[key])
                  for key in ('enqueued_at', 'started_at', 'finished_at') if key in task}
    return {**task, **timestamps}


def _category_task_label(task):
    """Name and stores of a category step. The name was kept at queue time: the library row goes away."""
    kwargs = task.get('kwargs') or {}
    db_type = kwargs.get('db_type', 'general')
    library_id = kwargs.get('library_id')
    name = kwargs.get('library_name') or get_library_name(db_type, library_id) or f'Library {library_id}'
    stores = f"{db_type} → {kwargs['to_type']}" if task.get('type') == 'library_transfer' and kwargs.get('to_type') else db_type
    return f'{name} ({stores})'


def _failed_category_operations():
    """Failed category steps for the admin queue page: a translated reason and a reference, no cause."""
    from repositories.category_lifecycle import failed_operations
    from services.category_service import category_failure_message
    try:
        failed = failed_operations()
    except Exception as error:
        current_app.logger.warning('Failed category steps unavailable (%s)', type(error).__name__)
        return []
    rows = []
    for item in failed:
        row = _queue_task_with_timestamps(item)
        row['library_name'] = _category_task_label(row)
        row['error'] = category_failure_message(item['error_code'])
        rows.append(row)
    return rows


@system_bp.route('/api/media/system/queue', methods=['GET'])
@admin_required
def get_system_queue_status():
    """현재 스캐너 대기열의 상태를 조회합니다."""
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import scan_queue

            response = jsonify(success=True, queue=scan_queue())
            response.cache_control.private = True
            response.cache_control.no_store = True
            response.vary.add('Cookie')
            return response
        from services.scanner_queue import scanner_queue
        status = dict(scanner_queue.get_queue_status(raise_on_error=True))

        # 라이브러리 명칭 DB 룩업 보완
        def _enhance_task(task):
            task = _queue_task_with_timestamps(task)
            if task['type'] in ('library_scan', 'cover_scan', 'folder_watch'):
                db_type = task['kwargs'].get('db_type', 'general')
                lib_id = task['kwargs'].get('library_id')
                lib_name = get_library_name(db_type, lib_id)
                task['library_name'] = f"{lib_name} ({db_type})" if lib_name else f"Library {lib_id} ({db_type})"
            elif task['type'] == 'lazy_scan':
                kwargs = task.get('kwargs') or {}
                db_type = kwargs.get('db_type', 'general')
                library_id = kwargs.get('library_id')
                series_name = kwargs.get('series_name')
                if library_id is not None:
                    name = get_library_name(db_type, library_id) or f'Library {library_id}'
                    target = f'{name} ({db_type})'
                    task['library_name'] = f'{target} · {series_name}' if series_name else f'{target} · 카테고리 누락 정보 보완'
                elif kwargs.get('book_ids') is not None:
                    task['library_name'] = f"선택 도서 {len(kwargs['book_ids'])}권 ({db_type}) · 누락 정보 보완"
                else:
                    task['library_name'] = "전체 시스템 (Lazy Scanner)"
            elif task['type'] == 'batch_book_scan':
                kwargs = task.get('kwargs', {})
                db_type = kwargs.get('db_type', 'general')
                library_id = kwargs.get('library_id')
                if library_id is not None:
                    library_name = get_library_name(db_type, library_id)
                    task['library_name'] = f"{library_name} ({db_type})" if library_name else f"Library {library_id} ({db_type})"
                else:
                    task['library_name'] = f"선택 도서 {len(kwargs.get('book_ids') or [])}권"
            elif task['type'] in ('library_delete', 'library_transfer'):
                from services.category_service import category_stage_text
                task['library_name'] = _category_task_label(task)
                stage = category_stage_text(task.get('stage'))
                if stage:
                    task['stage'] = stage
            return task
        
        if status['running']:
            status['running'] = _enhance_task(status['running'])
        
        status['pending'] = [_enhance_task(task) for task in status['pending']]
        for key in ('recent_book_scans', 'recent_library_scans'):
            if key in status:
                status[key] = [_queue_task_with_timestamps(task) for task in status[key]]
        status['failed_category_operations'] = _failed_category_operations()

        response = jsonify({'success': True, 'queue': status})
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response
    except Exception as error:
        return failure_response(error, 503, 'scan_queue_unavailable', 'api.err_internal')

@system_bp.route('/api/media/system/queue/clear', methods=['POST'])
@admin_required
def clear_system_queue():
    """스캐너 대기열을 일괄 삭제합니다."""
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import cancel_scans

            count = len(cancel_scans(pending_only=True))
        else:
            from services.scanner_queue import scanner_queue
            count = scanner_queue.clear_queue(raise_on_error=True)
        return jsonify(success=True, message=f'대기열 {count}건이 삭제되었습니다.',
                       message_code='queue_cleared', cancelled_count=count)
    except Exception as error:
        return failure_response(error, 500, 'scan_queue_clear_failed', 'api.err_internal')

@system_bp.route('/api/media/system/queue/cancel', methods=['POST'])
@admin_required
def cancel_system_queue_task():
    """대기열에 있는 특정 스캐너 작업 1건을 취소합니다."""
    task_id = request.args.get('task_id') or request.form.get('task_id')
    if not task_id:
        return jsonify(success=False, error='task_id가 필요합니다.', error_code='queue_task_id_required'), 400
    from services.scanner_queue import is_category_task_key
    if is_category_task_key(task_id):
        # The library is already marked: only finishing the steps ends that state.
        return request_rejection(409, 'category_operation_not_cancellable', 'api.library_operation.not_cancellable')

    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import cancel_scans

            job_id = parse_media_id(task_id)
            jobs = cancel_scans(job_id=job_id) if job_id is not None else []
            if not jobs:
                return jsonify(success=False, error='대기열에서 작업을 찾지 못했습니다.',
                               error_code='queue_task_not_found'), 404
            if jobs[0]['status'] == 'running':
                return jsonify(success=True, message=_t('api.msg_scan_cancelling'),
                               message_code='queue_task_cancellation_requested')
            return jsonify(success=True, message=_t('api.msg_scan_cancelled'), message_code='queue_task_cancelled')
        from services.scanner_queue import scanner_queue
        removed = scanner_queue.cancel_pending_task(task_id, raise_on_error=True)
        if removed:
            return jsonify(success=True, message='대기열 작업이 취소되었습니다.', message_code='queue_task_cancelled')

        # 대기열(pending/exit_pending)에 없다면 현재 실행 중인 작업일 수 있으므로
        # 취소 요청 플래그를 설정한다. 워커가 폴링 중 이를 감지해 안전 중단한다.
        cancelling = scanner_queue.cancel_running_task(task_id, raise_on_error=True)
        if cancelling:
            return jsonify(success=True, message='실행 중인 작업에 중지를 요청했습니다. 잠시 후 안전하게 종료됩니다.',
                           message_code='queue_task_cancellation_requested')

        return jsonify(success=False, error='대기열에서 작업을 찾지 못했습니다.',
                       error_code='queue_task_not_found'), 404
    except Exception as error:
        return failure_response(error, 500, 'scan_queue_cancel_failed', 'api.err_internal')

def _dashboard_version_order(version):
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:\.([a-z]))?', str(version or '').strip(), re.I)
    if not match:
        raise ValueError('지원하지 않는 대시보드 버전 형식입니다.')
    suffix = match.group(4)
    # 커스텀 .a/.b 릴리스는 같은 공식 버전보다 뒤의 수정 릴리스로 취급한다.
    suffix_order = ord(suffix.lower()) - ord('a') + 1 if suffix else 0
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), suffix_order


def _read_dashboard_versions():
    version_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'VERSION'))
    values = {}
    with open(version_path, 'r', encoding='utf-8-sig') as version_file:
        for line in version_file:
            match = re.match(r'\s*"([^"]+)"\s*:\s*"([^"]+)"', line)
            if match:
                values[match.group(1)] = match.group(2).strip()
    return {
        'dashboard': values.get('dashboard', 'unknown'),
        'dbms': values.get('DBMS', 'unknown'),
        'state': values.get('state', 'unknown'),
    }


def _fetch_github_update_target():
    now = time.monotonic()
    with _GITHUB_UPDATE_CACHE_LOCK:
        if now - _GITHUB_UPDATE_CACHE['checked_at'] < 30:
            return _GITHUB_UPDATE_CACHE['version'], _GITHUB_UPDATE_CACHE['commit']

    version = commit = None
    try:
        commit_request = Request(
            f'https://api.github.com/repos/{_GITHUB_UPDATE_REPO}/git/ref/heads/main',
            headers={
                'User-Agent': 'Kiwiki-Custom-Updater/1.0',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28',
            }
        )
        with urlopen(commit_request, timeout=5) as response:
            branch_ref = json.loads(response.read(64 * 1024).decode('utf-8'))
        candidate = str((branch_ref.get('object') or {}).get('sha') or '').strip().lower()
        if re.fullmatch(r'[0-9a-f]{40}', candidate):
            version_request = Request(
                f'https://raw.githubusercontent.com/{_GITHUB_UPDATE_REPO}/{candidate}/VERSION',
                headers={'User-Agent': 'Kiwiki-Custom-Updater/1.0'}
            )
            with urlopen(version_request, timeout=5) as response:
                version_text = response.read(64 * 1024).decode('utf-8-sig', errors='replace')
            match = re.search(r'"dashboard"\s*:\s*"([^"]+)"', version_text)
            if match:
                version, commit = match.group(1).strip(), candidate
    except Exception as error:
        print(f'[Update] GitHub version check failed: {type(error).__name__}')

    with _GITHUB_UPDATE_CACHE_LOCK:
        _GITHUB_UPDATE_CACHE.update(checked_at=time.monotonic(), version=version, commit=commit)
    return version, commit


def _write_update_json(path, value):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.kiwiki-update-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as temp_file:
            json.dump(value, temp_file, ensure_ascii=False)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.chmod(temp_path, 0o640)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


@system_bp.get('/api/media/changelog')
@login_required
def get_installed_changelog():
    """Return the fixed release notes shipped alongside this installation."""
    from utils.i18n import _t
    from werkzeug.exceptions import NotFound
    try:
        response = send_from_directory(current_app.root_path, 'CHANGELOG.md',
                                       mimetype='text/plain', conditional=True, max_age=0)
    except NotFound:
        response = jsonify(success=False, error=_t('settings.changelog_error'))
        response.status_code = 404
        response.cache_control.no_store = True
    response.cache_control.private = True
    response.vary.add('Cookie')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@system_bp.route('/api/media/about', methods=['GET'])
def get_about_info():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Login required'}), 401

    versions = _read_dashboard_versions()
    postgresql = is_postgresql_mode()
    runner_managed = postgresql or env('UPDATE_MODE') == 'runner'
    if runner_managed:
        github_dashboard_ver, github_commit = None, None
    else:
        github_dashboard_ver, github_commit = _fetch_github_update_target()
    can_update = False
    update_reason = 'managed_by_runner' if runner_managed else 'github_version_unavailable'
    if github_dashboard_ver:
        try:
            can_update = _dashboard_version_order(versions['dashboard']) < _dashboard_version_order(github_dashboard_ver)
            update_reason = None if can_update else 'current_version_is_latest'
        except ValueError:
            update_reason = 'version_compare_failed'
    if can_update and not github_commit:
        update_reason = 'github_commit_unavailable'
        can_update = False

    update = {'can_update': can_update, 'reason': update_reason}
    if runner_managed:
        revision = current_app.config['RELEASE_VERSION'] if postgresql else env('RELEASE_COMMIT', '')
        if re.fullmatch(r'[0-9a-f]{40}', revision):
            update['installed_commit'] = revision
    response = jsonify({
        'success': True,
        'version': versions,
        'github_version': {'dashboard': github_dashboard_ver, 'commit': github_commit},
        'update': update,
        'github_url': f'https://github.com/{_GITHUB_UPDATE_REPO}',
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@system_bp.route('/api/media/update', methods=['POST'])
@admin_required
def request_github_update():
    origin = request.headers.get('Origin', '')
    origin_host = urlsplit(origin).netloc.lower() if origin else ''
    if not origin_host or origin_host != request.host.lower():
        return jsonify(success=False, error='요청 출처를 확인하지 못했습니다.'), 403

    if env('UPDATE_MODE') == 'runner':
        return jsonify(success=False, error_code='managed_by_runner',
                       error='이 서버의 업데이트는 배포 러너에서 관리합니다.'), 409

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='업데이트 요청 형식이 올바르지 않습니다.'), 400
    target_commit = str(data.get('commit') or '').strip().lower()
    target_version = str(data.get('version') or '').strip()
    if not re.fullmatch(r'[0-9a-f]{40}', target_commit):
        return jsonify(success=False, error='GitHub 커밋 식별자가 올바르지 않습니다.'), 400

    current_version = _read_dashboard_versions()['dashboard']
    latest_version, latest_commit = _fetch_github_update_target()
    if not latest_version or not latest_commit:
        return jsonify(success=False, error='GitHub 최신 버전을 확인하지 못했습니다.'), 503
    if target_commit != latest_commit or target_version != latest_version:
        return jsonify(success=False, error='GitHub에 새 변경이 올라왔습니다. 업데이트를 다시 확인해 주세요.'), 409
    try:
        if _dashboard_version_order(current_version) >= _dashboard_version_order(latest_version):
            return jsonify(success=False, error='현재 서버가 GitHub 버전과 같거나 더 최신입니다.'), 409
    except ValueError:
        return jsonify(success=False, error='현재 서버 버전 형식을 확인할 수 없습니다.'), 409

    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    logs_dir = os.path.join(base_dir, 'logs')
    request_path = os.path.join(logs_dir, 'bookoasis-update-request.json')
    status_path = os.path.join(logs_dir, 'bookoasis-update-status.json')
    request_id = uuid.uuid4().hex
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    request_data = {
        'request_id': request_id,
        'commit': target_commit,
        'version': target_version,
        'requested_at': now,
        'requested_by': int(session.get('user_id')),
    }
    status_data = {
        'request_id': request_id,
        'state': 'queued',
        'version': target_version,
        'message': '서버 업데이트 요청을 대기열에 넣었습니다.',
        'updated_at': now,
    }
    try:
        os.makedirs(logs_dir, exist_ok=True)
        lock_path = os.path.join(logs_dir, '.bookoasis-update-request.lock')
        with open(lock_path, 'a', encoding='utf-8') as request_lock:
            file_lock.flock(request_lock, file_lock.LOCK_EX)
            if os.path.isfile(request_path):
                try:
                    with open(request_path, 'r', encoding='utf-8') as pending_file:
                        pending = json.load(pending_file)
                    requested_at = datetime.datetime.fromisoformat(str(pending.get('requested_at') or '').replace('Z', '+00:00'))
                    if (datetime.datetime.now(datetime.timezone.utc) - requested_at).total_seconds() > 7200:
                        os.unlink(request_path)
                    else:
                        return jsonify(success=False, error='이미 업데이트 요청이 대기 중입니다.'), 409
                except (ValueError, OSError, TypeError):
                    return jsonify(success=False, error='기존 업데이트 요청을 확인하지 못했습니다. 서버 업데이트 상태를 점검해야 합니다.'), 409
            if os.path.isfile(status_path):
                try:
                    with open(status_path, 'r', encoding='utf-8') as status_file:
                        current_status = json.load(status_file)
                    if current_status.get('state') in {'queued', 'checking', 'waiting', 'downloading', 'building', 'restarting', 'verifying'}:
                        updated_at = datetime.datetime.fromisoformat(str(current_status.get('updated_at') or '').replace('Z', '+00:00'))
                        if (datetime.datetime.now(datetime.timezone.utc) - updated_at).total_seconds() <= 7200:
                            return jsonify(success=False, error='이미 서버 업데이트가 진행 중입니다.'), 409
                except Exception:
                    pass
            _write_update_json(status_path, status_data)
            _write_update_json(request_path, request_data)
    except Exception as error:
        print(f'[Update] Could not queue GitHub update: {type(error).__name__}')
        try:
            _write_update_json(status_path, {
                'request_id': request_id, 'state': 'failed',
                'message': '서버 업데이트 요청 파일을 저장하지 못했습니다.',
                'updated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
        except Exception:
            pass
        return jsonify(success=False, error='서버 업데이트 요청 파일을 저장하지 못했습니다.'), 503
    return jsonify(success=True, request_id=request_id, state='queued', version=target_version), 202


@system_bp.route('/api/media/update/status', methods=['GET'])
@admin_required
def github_update_status():
    request_id = str(request.args.get('request_id') or '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{32}', request_id):
        return jsonify(success=False, error='업데이트 요청 번호가 올바르지 않습니다.'), 400
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    status_path = os.path.join(base_dir, 'logs', 'bookoasis-update-status.json')
    try:
        with open(status_path, 'r', encoding='utf-8') as status_file:
            status = json.load(status_file)
    except FileNotFoundError:
        return jsonify(success=False, error='업데이트 상태를 아직 받지 못했습니다.'), 404
    except Exception:
        return jsonify(success=False, error='업데이트 상태를 읽지 못했습니다.'), 503
    if status.get('request_id') != request_id:
        return jsonify(success=False, error='해당 업데이트 요청의 상태가 만료되었거나 없습니다.'), 404
    return jsonify(success=True, status=status)

@system_bp.route('/api/client-log', methods=['POST'])
@login_required
def client_log():
    """Record allowlisted playback state from an explicitly enabled diagnostic tab."""
    from werkzeug.exceptions import RequestEntityTooLarge

    def reply(success=True, status=200, code=None):
        body = {'success': success}
        if code:
            body['error_code'] = code
        response = jsonify(body)
        response.status_code = status
        response.cache_control.no_store = True
        return response

    if not request.is_json:
        return reply(False, 415, 'expected_json')
    request.max_content_length = min(request.max_content_length or 4096, 4096)
    try:
        data = request.get_json(silent=True)
    except RequestEntityTooLarge:
        return reply(False, 413, 'diagnostic_too_large')
    except RecursionError:
        return reply(False, 400, 'invalid_diagnostic')
    if not isinstance(data, dict) or not isinstance(data.get('tag'), str):
        return reply(False, 400, 'invalid_diagnostic')

    # Cached clients used {tag, message} without an opt-in. Acknowledge them silently.
    if data.get('diagnostics') is not True:
        return reply()
    tag = data['tag']
    events = (
        'audio-pause', 'audio-stalled', 'audio-suspend', 'audio-waiting', 'audio-error', 'audio-playing',
        'visibility-hidden', 'visibility-visible', 'lockscreen-heartbeat', 'playback-engine-init',
        'audiocontext-resume-attempt', 'mediasession-metadata-set', 'mediasession-action',
        'video-error', 'video-loadstart', 'video-loadedmetadata', 'video-canplay', 'video-stalled', 'video-suspend',
    )
    if tag not in events:
        return reply()
    values = data.get('fields', {})
    if not isinstance(values, dict):
        return reply(False, 400, 'invalid_diagnostic')
    fields = {}
    for name in ('paused', 'ended', 'isMobile', 'advancing'):
        if isinstance(values.get(name), bool):
            fields[name] = values[name]
    for name, low, high in (('code', 1, 4), ('readyState', 0, 4), ('networkState', 0, 3)):
        value = values.get(name)
        if type(value) is int and low <= value <= high:
            fields[name] = value
    if values.get('hidden') in ('visible', 'hidden'):
        fields['hidden'] = values['hidden']
    if values.get('action') in ('play', 'pause', 'seekbackward', 'seekforward', 'previoustrack', 'nexttrack', 'seekto'):
        fields['action'] = values['action']
    print(f'[CLIENT-LOG:{tag}] {json.dumps(fields, sort_keys=True)}')
    return reply()


@system_bp.route('/api/webhook/scan', methods=['GET', 'POST'])
def trigger_scan_via_webhook():
    """외부 CLI 및 마운트 갱신 툴(gd-poller 등) 연동용 토큰 인증 방식 실시간 스캔 트리거 API"""
    @after_this_request
    def private_webhook_response(response):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('X-Webhook-Token')
        return response

    token = request.args.get('token') or request.form.get('token') or request.headers.get('X-Webhook-Token')
    library_id = request.args.get('library_id') or request.form.get('library_id')
    db_type = request.args.get('type') or request.form.get('type') or 'general'
    force_param = request.args.get('force') or request.form.get('force')
    force_requeue = True if force_param in ('1', 'true', 'True', 'on') else False
    rel_path = (request.args.get('path') or request.form.get('path') or '').strip()

    # 1. 보안 토큰 검증
    if not verify_webhook_token(token):
        return jsonify({'success': False, 'error': 'Invalid webhook token.'}), 401

    lib_id_int = parse_media_id(library_id)
    if lib_id_int is None:
        return request_rejection(400, 'scan_invalid_library_id', 'api.scan_request.invalid_library_id')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'scan_invalid_library_store', 'api.scan_request.invalid_library_store')

    # 2. 보관함 존재 여부, 경로 및 카테고리명 조회
    physical_path = None
    lib_name = None
    try:
        from repositories.category_repository import CategoryRepository
        lib_info = CategoryRepository.get_library_by_id(db_type, lib_id_int)
        if lib_info:
            physical_path = lib_info.get('physical_path')
            lib_name = lib_info.get('name')
    except Exception as error:
        return failure_response(error, 500, 'scan_webhook_library_unavailable', 'api.err_internal')

    if not lib_name or not physical_path:
        return request_rejection(404, 'scan_library_not_found', 'api.err_library_not_found')

    # 2-1. path가 지정된 경우: 시리즈/폴더 단위 즉시 동기 스캔 (전체 스캔 큐를 타지 않음)
    if rel_path:
        from repositories.category_lifecycle import LibraryNotWritable
        try:
            from api.routes.scan_routes import _resolve_library_scoped_path, get_db_path_for_scan
            target_path = _resolve_library_scoped_path(physical_path, rel_path)
            if not target_path:
                return request_rejection(404, 'scan_path_not_found', 'api.scan_request.path_not_found')

            db_path = get_db_path_for_scan(db_type)
            from tools.scanner.core import scan_library_path
            from services.scan_refresh_service import track_direct_scan
            with track_direct_scan(db_type, lib_id_int, target_path):
                scan_library_path(db_path, lib_id_int, target_path, force=force_requeue)

            return jsonify({
                'success': True,
                'message': f'"{lib_name} ({db_type})" 내 "{rel_path}" 경로의 스캔 및 등록이 완료되었습니다.'
            })
        except FileNotFoundError:
            return request_rejection(404, 'scan_path_not_found', 'api.scan_request.path_not_found')
        except LibraryNotWritable as error:
            return request_rejection(409, error.code, error.key)
        except Exception as error:
            return failure_response(error, 500, 'scan_webhook_path_failed', 'api.err_internal')

    # 3. 백그라운드 스캔 대기열 주입 (스캐너 워커 필수 인자 포함)
    try:
        db_path = database.get_db_path(db_type)
        from services.scanner_queue import scanner_queue
        enqueued = scanner_queue.enqueue(
            'library_scan',
            db_type=db_type,
            db_path=db_path,
            library_id=lib_id_int,
            physical_path=physical_path,
            force=force_requeue,
            force_requeue=force_requeue
        )
        
        if not enqueued:
            return jsonify({
                'success': True,
                'already_queued': True,
                'message': f'"{lib_name} ({db_type})" 스캔 작업이 이미 진행 중이거나 대기열에 존재합니다.'
            }), 200

        return jsonify({
            'success': True,
            'already_queued': False,
            'message': f'"{lib_name} ({db_type})" 스캔 작업이 대기열에 성공적으로 등록되었습니다.'
        })
    except Exception as error:
        return failure_response(error, 500, 'scan_webhook_queue_failed', 'api.err_internal')

@system_bp.route('/api/webhook/system/db-engine', methods=['GET'])
@webhook_token_required
def get_db_engine_webhook_api():
    """
    DB 게이트웨이(API)를 거치지 않고 DB에 직접 접속해야 하는 외부 연동 프로그램/플러그인이
    현재 운영 중인 DB 엔진(SQLite/MariaDB)을 사전에 확인할 수 있도록 제공하는 조회 API.
    관리자 세션 없이 기존 스캔 웹훅과 동일한 WEBHOOK_TOKEN으로 인증한다(?token=... 또는 X-Webhook-Token 헤더).
    """
    try:
        is_mariadb = database.is_mariadb_mode()
        response = jsonify(success=True, engine='mariadb' if is_mariadb else 'sqlite', is_mariadb=is_mariadb)
        response.cache_control.private = True
        response.cache_control.no_store = True
    except Exception as error:
        response = failure_response(error, 500, 'database_engine_unavailable', 'api.err_internal')
    response.vary.add('X-Webhook-Token')
    return response
