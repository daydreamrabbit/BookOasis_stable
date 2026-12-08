# -*- coding: utf-8 -*-
"""
system_routes.py – 시스템 상태, 큐, 정보 조회 라우터
"""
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
from api.auth import _refresh_content_rating_session, admin_required, login_required, verify_webhook_token, webhook_token_required
from flask import render_template, current_app, send_from_directory
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from services.settings_service import DEFAULT_DASHBOARD_THEME, SettingsService
from api.helpers.validation import parse_media_id
from utils.http_errors import failure_response, request_rejection
from utils.media_types import MEDIA_DB_TYPES
from utils.time_helper import queue_scan_time_iso
import database

system_bp = Blueprint('system', __name__)

_LIB_NAME_MEM_CACHE = {}
_GITHUB_UPDATE_REPO = 'daydreamrabbit/BookOasis_stable'
_GITHUB_UPDATE_CACHE = {'checked_at': 0.0, 'version': None, 'commit': None}
_GITHUB_UPDATE_CACHE_LOCK = threading.Lock()


@system_bp.route('/api/system/scan-activity', methods=['GET'])
@admin_required
def get_scan_activity_details():
    from services.scan_activity_service import scan_activity_details
    try:
        response = jsonify(success=True, **scan_activity_details())
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as error:
        return failure_response(error, 503, 'scan_activity_unavailable', 'api.err_internal')


@system_bp.route('/api/system/metadata-history', methods=['GET'])
@admin_required
def metadata_collection_history():
    from services.metadata_collection_history import get_history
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
    if result is None:
        return request_rejection(404, 'metadata_history_missing', 'metadata_history.missing')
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
    from utils.redis_helper import get_redis_client
    client = get_redis_client()
    if client is None or not STREAM_SLOTS.acquire(blocking=False):
        response = request_rejection(503, 'library_events_unavailable', 'api.library_events_unavailable')
        response.headers['Retry-After'] = str(LIBRARY_EVENT_RETRY_SECONDS)
        return response
    response = Response(library_event_stream(client, include_health=session.get('role') == 'admin'), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Accel-Buffering'] = 'no'
    response.call_on_close(STREAM_SLOTS.release)
    return response


@system_bp.route('/api/system/library-revisions', methods=['GET'])
@login_required
def library_revisions():
    # Only opaque invalidation tokens; no titles, paths or restricted metadata.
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
        'service': 'BookOasis'
    })


@system_bp.route('/favicon.ico', methods=['GET'])
def favicon():
    return send_from_directory(os.path.join(current_app.static_folder, 'images'),
                               'icon-192.png', mimetype='image/png', max_age=86400)

@system_bp.route('/', methods=['GET'])
@system_bp.route('/media-library', methods=['GET'])
@login_required
def index():
    _refresh_content_rating_session()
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

    return render_template(
        'index.html', active_page='media_library', settings=settings,
        view_log_enabled=view_log_enabled, develop_mode=develop_mode, home_layout=home_layout,
        home_widget_initial_data=home_widget_initial_data,
        menu_has_categories=_menu_has_categories(),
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

@system_bp.route('/api/system/status', methods=['GET'])
@login_required
def get_system_status():
    """현재 백그라운드 스캔 상태를 메모리 기반으로 조회합니다."""
    db_type = request.args.get('type', 'general')
    try:
        # 1. DB 튜닝 중 여부 (메모리 플래그)
        tuning_active = database.is_db_tuning(db_type)
        from services.scanner_queue import scanner_queue
        status = scanner_queue.get_queue_status()
        try:
            from services.metadata_scan_activity import list_metadata_scan_activities
            metadata_activities = list_metadata_scan_activities()
        except Exception:
            metadata_activities = []
        status['metadata_activities'] = metadata_activities
        if status.get('running'):
            running = status['running']
            running['elapsed_seconds'] = _elapsed_seconds_from_server_timestamp(
                running.get('started_at') or running.get('enqueued_at')
            )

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
            
            # 라이브러리 ID를 실제 명칭으로 치환
            lib_name = get_library_name(db_t, lib_id)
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
            kwargs = task.get('kwargs', {})
            task_db_type = kwargs.get('db_type', db_type)
            library_id = kwargs.get('library_id')
            if library_id is not None:
                library_name = get_library_name(task_db_type, library_id)
                if library_name:
                    task['library_name'] = library_name
            elif task.get('type') == 'lazy_scan':
                task['library_name'] = '전체 시스템'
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
        pools = {}
        for db_type in ('general', 'adult', 'audiobook', 'video'):
            pools[db_type] = database.get_pool_stats(db_type)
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


@system_bp.route('/api/media/system/queue', methods=['GET'])
@admin_required
def get_system_queue_status():
    """현재 스캐너 대기열의 상태를 조회합니다."""
    try:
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
            return task
        
        if status['running']:
            status['running'] = _enhance_task(status['running'])
        
        status['pending'] = [_enhance_task(task) for task in status['pending']]
        for key in ('recent_book_scans', 'recent_library_scans'):
            if key in status:
                status[key] = [_queue_task_with_timestamps(task) for task in status[key]]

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

    try:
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


def _github_updates_enabled():
    return os.environ.get('BOOKOASIS_ENABLE_GITHUB_UPDATES', '').strip().lower() in ('1', 'true')


def _fetch_github_update_target():
    now = time.monotonic()
    with _GITHUB_UPDATE_CACHE_LOCK:
        if now - _GITHUB_UPDATE_CACHE['checked_at'] < 30:
            return _GITHUB_UPDATE_CACHE['version'], _GITHUB_UPDATE_CACHE['commit']

    version = commit = None
    try:
        version_request = Request(
            f'https://raw.githubusercontent.com/{_GITHUB_UPDATE_REPO}/main/VERSION',
            headers={'User-Agent': 'BookOasis-Custom-Updater/1.0'}
        )
        with urlopen(version_request, timeout=5) as response:
            version_text = response.read(64 * 1024).decode('utf-8-sig', errors='replace')
        match = re.search(r'"dashboard"\s*:\s*"([^"]+)"', version_text)
        if match:
            version = match.group(1).strip()

        commit_request = Request(
            f'https://api.github.com/repos/{_GITHUB_UPDATE_REPO}/commits/main',
            headers={
                'User-Agent': 'BookOasis-Custom-Updater/1.0',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28',
            }
        )
        with urlopen(commit_request, timeout=5) as response:
            commit_data = json.loads(response.read(64 * 1024).decode('utf-8'))
        candidate = str(commit_data.get('sha') or '').strip().lower()
        if re.fullmatch(r'[0-9a-f]{40}', candidate):
            commit = candidate
    except Exception as error:
        print(f'[Update] GitHub version check failed: {type(error).__name__}')

    with _GITHUB_UPDATE_CACHE_LOCK:
        _GITHUB_UPDATE_CACHE.update(checked_at=time.monotonic(), version=version, commit=commit)
    return version, commit


def _write_update_json(path, value):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.bookoasis-update-', suffix='.tmp', dir=directory)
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
    runner_managed = os.environ.get('BOOKOASIS_UPDATE_MODE') == 'runner'
    github_dashboard_ver, github_commit = None, None
    if runner_managed:
        update_reason = 'managed_by_runner'
    elif not _github_updates_enabled():
        update_reason = 'github_updates_disabled'
    else:
        github_dashboard_ver, github_commit = _fetch_github_update_target()
        update_reason = 'github_version_unavailable'
    can_update = False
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
        revision = os.environ.get('BOOKOASIS_RELEASE_COMMIT', '')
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

    if os.environ.get('BOOKOASIS_UPDATE_MODE') == 'runner':
        return jsonify(success=False, error_code='managed_by_runner',
                       error='이 서버의 업데이트는 배포 러너에서 관리합니다.'), 409
    if not _github_updates_enabled():
        from utils.i18n import _t
        return jsonify(success=False, error_code='github_updates_disabled',
                       error=_t('settings.update_disabled')), 409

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
    request.max_content_length = min(request.max_content_length or (32 * 1024), 32 * 1024)
    try:
        data = request.get_json(silent=True)
    except RequestEntityTooLarge:
        return reply(False, 413, 'diagnostic_too_large')
    except RecursionError:
        return reply(False, 400, 'invalid_diagnostic')
    if isinstance(data, dict) and isinstance(data.get('lines'), list):
        # Preserve the server's temporary, rate-limited viewer layout diagnostics.
        from utils import client_diag_log
        if not client_diag_log.is_enabled():
            return reply()
        items = [line for line in data['lines'][:20] if isinstance(line, dict)]
        user_id = session.get('user_id', 'unknown')
        written = sum(
            1 for item in items
            if client_diag_log.write(user_id, item.get('tag', 'client'), item.get('message', ''))
        )
        return jsonify(success=True, written=written)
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


@system_bp.route('/api/client-log/state', methods=['GET'])
@login_required
def client_log_state():
    from utils import client_diag_log
    status = client_diag_log.state()
    response = jsonify(success=True, enabled=status['enabled'], remaining_sec=status['remaining_sec'])
    response.headers['Cache-Control'] = 'no-store'
    return response


@system_bp.route('/api/admin/client-diag', methods=['GET', 'POST'])
@admin_required
def admin_client_diag():
    from utils import client_diag_log
    try:
        if request.method == 'GET':
            return jsonify(success=True, **client_diag_log.state(force=True))
        data = request.get_json(silent=True) or {}
        if data.get('off'):
            status = client_diag_log.disable()
        else:
            try:
                status = client_diag_log.enable(data.get('hours', 24))
            except ValueError as error:
                return jsonify(success=False, error=str(error)), 400
        return jsonify(success=True, **status)
    except Exception as error:
        return failure_response(error, 500, 'client_diag_failed', 'api.err_internal')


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
