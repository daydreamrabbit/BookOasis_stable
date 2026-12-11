import mimetypes as _mimetypes
_mimetypes.add_type('text/javascript', '.mjs')
_mimetypes.add_type('application/wasm', '.wasm')
import os
import sys
import json
import time
import hashlib
import subprocess
from functools import lru_cache
from threading import Lock
from urllib.parse import urlencode
from dotenv import load_dotenv
from utils.env_compat import env
# Read before load_dotenv(): only the entrypoint may hand over a schema receipt, never .env.
schema_boot_receipt = env("SCHEMA_BOOT_RECEIPT")
load_dotenv()

from utils.db_engine import require_application_backend

require_application_backend()

import plugin_framework  # Keep plugin contract identity stable across mounted old plugins.

# 다른 어떤 print()보다 먼저 실행되어야 한다 - Windows(특히 한국어 로캘, CP949) 콘솔에서
# 로그의 한글/이모지가 깨지거나 UnicodeEncodeError가 나는 문제의 근본 수정.
from utils.encoding_helper import force_utf8_stdio
force_utf8_stdio()

from utils import page_assets
from utils.page_assets import is_language_pack

from utils.process_helper import (is_scanner_worker_running_os, should_enable_embedded_scanner_worker,
                                  stop_owned_scanners)

# 자식 워커 프로세스 여부 감지
IS_WORKER = env('IS_WORKER') == 'true'

# 글로벌 자식 프로세스 레퍼런스
_worker_process = None
_worker_start_lock = Lock()


@lru_cache(maxsize=512)
def _static_asset_content_hash(asset_path, modified_ns, file_size):
    """CSS/JS 파일 내용이 바뀌면 프록시 캐시 URL도 바뀌도록 짧은 지문을 반환합니다."""
    try:
        with open(asset_path, 'rb') as asset_file:
            return hashlib.sha256(asset_file.read()).hexdigest()[:16]
    except OSError:
        return ''

def start_scanner_worker_process():
    """독립 스캐너 워커 프로세스를 기동합니다."""
    global _worker_process
    if _worker_process is not None and _worker_process.poll() is None:
        return

    base_dir = os.path.dirname(os.path.abspath(__file__))
    worker_script = os.path.join(base_dir, 'tools', 'scanner_worker.py')
    env = os.environ.copy()
    env['KIWIKI_IS_WORKER'] = 'true'
    _worker_process = subprocess.Popen(
        [sys.executable, worker_script],
        cwd=base_dir,
        env=env
    )
            
    print(f"[Scanner-Process] Started daemon worker process (PID: {_worker_process.pid})")


def ensure_scanner_worker_running():
    """독립 스캐너 워커 프로세스가 실행 중인지 확인하고 필요 시 출발시킵니다."""
    if not should_enable_embedded_scanner_worker():
        return
    with _worker_start_lock:
        if _worker_process is not None and _worker_process.poll() is None:
            return
        if is_scanner_worker_running_os():
            return
        start_scanner_worker_process()



if not IS_WORKER:
    from utils.logger import setup_rotating_logger
    setup_rotating_logger()

    from flask import Flask, request, jsonify
    from database import init_databases
    from api import api_bp
    from repositories.scanner_queue_repository import ScannerQueueRepository

    # 부팅 시점 유령 태스크 및 고착 스캔 상태 정화
    try:
        ScannerQueueRepository.startup_cleanup_ghost_tasks()
    except Exception as _e:
        print(f"[Core-Startup Warning] Failed to cleanup ghost tasks: {_e}")

    # Set template and static folders relative to this script
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    app = Flask(__name__, 
                template_folder=os.path.join(BASE_DIR, 'templates'),
                static_folder=os.path.join(BASE_DIR, 'static'))

    def _get_max_content_length_bytes():
        raw = os.environ.get('MAX_CONTENT_LENGTH_MB', '100').strip()
        try:
            size_mb = int(raw)
        except ValueError:
            size_mb = 100
        size_mb = max(1, min(size_mb, 1024))
        return size_mb * 1024 * 1024

    app.config['MAX_CONTENT_LENGTH'] = _get_max_content_length_bytes()

    from utils.signing_keys import session_signing_key
    app.secret_key = session_signing_key(os.path.join(BASE_DIR, 'db'))

    def _load_release_version():
        """VERSION 파일의 dashboard 값을 읽어 릴리스 식별자로 사용."""
        default_version = 'dev'
        version_path = os.path.join(BASE_DIR, 'VERSION')
        try:
            if not os.path.exists(version_path):
                return default_version
            with open(version_path, 'r', encoding='utf-8') as vf:
                for raw_line in vf:
                    line = raw_line.strip()
                    if not line.startswith('"dashboard"'):
                        continue
                    parts = line.split(':', 1)
                    if len(parts) != 2:
                        continue
                    value = parts[1].strip().rstrip(',').strip().strip('"').strip("'")
                    return value or default_version
        except Exception as ve:
            print(f"[Core-Version Warning] failed to load VERSION dashboard key: {ve}")
        return default_version

    app.config['RELEASE_VERSION'] = _load_release_version()

    def _env_flag(name, default=False):
        raw = os.environ.get(name)
        if raw is None:
            return default
        return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')

    # 세션 쿠키 SameSite를 명시적으로 Lax로 고정한다 - 기존엔 설정이 없어 브라우저 기본값에
    # 암묵적으로 의존했는데, 이걸 명시해두면 앱 전체의 모든 상태변경(POST) 라우트가 고전적인
    # cross-site form CSRF로부터 구조적으로 보호된다(플러그인마다 개별 CSRF 검증을 넣을 필요
    # 없음 - 플러그인은 애초에 서버 라우트를 갖지 않으므로 그렇게 할 수도 없다). SESSION_COOKIE_
    # SECURE는 기본 False로 둔다 - 대부분의 배포가 LAN에서 순수 HTTP로 접속하는데 True로
    # 고정하면 그 환경에서 세션 쿠키 자체가 전송되지 않아 로그인이 깨진다. 리버스 프록시로
    # HTTPS를 앞단에 두는 배포는 SESSION_COOKIE_SECURE=1로 명시적으로 켤 수 있다.
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_SECURE'] = _env_flag('SESSION_COOKIE_SECURE', False)

    def _env_int(name, default, min_value=0, max_value=1000000):
        raw = os.environ.get(name)
        if raw is None:
            return default
        try:
            value = int(str(raw).strip())
        except ValueError:
            return default
        return max(min_value, min(max_value, value))

    def _build_csp_policy(report_path='/api/security/csp-report'):
        override = os.environ.get('SECURITY_CSP_POLICY', '').strip()
        if override:
            return override

        directives = [
            "default-src 'self'",
            "base-uri 'self'",
            "object-src 'none'",
            "frame-ancestors 'self'",
            "img-src 'self' data: blob: https:",
            "font-src 'self' data: https:",
            "style-src 'self' 'unsafe-inline' https:",
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:",
            "connect-src 'self' https: ws: wss:",
            "frame-src 'self' https:",
            "media-src 'self' data: blob: https:",
            "worker-src 'self' blob:",
            "manifest-src 'self'",
            f"report-uri {report_path}",
        ]
        return '; '.join(directives)

    app.config['SECURITY_CSP_ENABLED'] = _env_flag('SECURITY_CSP_ENABLED', True)
    app.config['SECURITY_CSP_REPORT_ONLY'] = _env_flag('SECURITY_CSP_REPORT_ONLY', True)
    app.config['SECURITY_CSP_ENFORCE'] = _env_flag('SECURITY_CSP_ENFORCE', False)
    app.config['SECURITY_CSP_LOG_REPORTS'] = _env_flag('SECURITY_CSP_LOG_REPORTS', True)
    app.config['SECURITY_CSP_REPORT_PATH'] = '/api/security/csp-report'
    app.config['SECURITY_CSP_REPORT_FILE'] = os.environ.get(
        'SECURITY_CSP_REPORT_FILE',
        os.path.join(BASE_DIR, 'logs', 'csp_reports.jsonl')
    ).strip()
    app.config['SECURITY_CSP_REPORT_RATE_LIMIT_PER_MIN'] = _env_int(
        'SECURITY_CSP_REPORT_RATE_LIMIT_PER_MIN',
        120,
        min_value=1,
        max_value=20000
    )
    app.config['SECURITY_CSP_REPORT_DEDUP_WINDOW_SEC'] = _env_int(
        'SECURITY_CSP_REPORT_DEDUP_WINDOW_SEC',
        30,
        min_value=0,
        max_value=3600
    )
    app.config['SECURITY_CSP_POLICY'] = _build_csp_policy(app.config['SECURITY_CSP_REPORT_PATH'])
    app.config['SECURITY_CSP_REPORT_STATE'] = {
        'minute_bucket': int(time.time() // 60),
        'count_in_bucket': 0,
        'suppressed_in_bucket': 0,
        'last_seen_by_fingerprint': {},
    }

    def _append_csp_report_file(entry):
        report_file = (app.config.get('SECURITY_CSP_REPORT_FILE') or '').strip()
        if not report_file:
            return
        try:
            os.makedirs(os.path.dirname(report_file), exist_ok=True)
            with open(report_file, 'a', encoding='utf-8') as fp:
                fp.write(json.dumps(entry, ensure_ascii=False) + '\n')
        except Exception as file_err:
            print(f"[CSP-REPORT-WARN] failed to write report file: {file_err}")

    @app.context_processor
    def inject_asset_helpers():
        def static_asset_url(filename, **kwargs):
            from flask import url_for
            params = dict(kwargs or {})
            params.setdefault('v', app.config.get('RELEASE_VERSION', 'dev'))
            asset_name = os.fspath(filename)
            if asset_name.lower().endswith(('.css', '.js')) or is_language_pack(asset_name):
                asset_path = os.path.join(app.static_folder, asset_name)
                try:
                    asset_stat = os.stat(asset_path)
                    content_hash = _static_asset_content_hash(
                        asset_path,
                        asset_stat.st_mtime_ns,
                        asset_stat.st_size,
                    )
                    if content_hash:
                        params.setdefault('asset', content_hash)
                except (OSError, TypeError, ValueError):
                    pass
            return url_for('static', filename=filename, **params)

        def append_release_version(url):
            if not url:
                return url
            if 'v=' in url:
                return url
            sep = '&' if '?' in url else '?'
            return f"{url}{sep}{urlencode({'v': app.config.get('RELEASE_VERSION', 'dev')})}"

        # 첫 화면은 언어 목록과 언어팩의 내용 지문 URL을 페이지에 싣는다(static/js/i18n.js). 언어 목록 요청 없이
        # 팩을 바로 받고, 바뀌지 않은 팩은 브라우저 캐시에서 읽는다.
        def i18n_boot():
            return page_assets.i18n_boot(static_asset_url)

        # 사용자 테마 CSS(로그인 필요). 내용이 같으면 같은 URL이라 다시 열 때 요청하지 않는다(api/routes/settings_routes.py).
        def custom_themes_css_url():
            url = f'{request.script_root}/api/media/settings/custom-themes.css'
            try:
                from services.custom_theme_service import css_version
                return f'{url}?v={css_version()}'
            except Exception:
                return url

        # 첫 화면의 import map과 modulepreload 목록(utils/module_graph.py). 다른 모듈이 import하는 모든
        # static/js 모듈과 진입 모듈을 내용 지문 URL로 보내, 다시 열 때 304 재검증 없이 캐시에서 읽는다.
        def module_urls_key():
            return (request.script_root, app.config.get('RELEASE_VERSION', 'dev'))

        def module_import_map(*entries):
            return page_assets.module_import_map(static_asset_url, os.path.dirname(app.static_folder), entries,
                                                 module_urls_key())

        def module_preloads(*entries):
            return page_assets.module_preloads(static_asset_url, os.path.dirname(app.static_folder), entries,
                                               module_urls_key())

        return {
            'release_version': app.config.get('RELEASE_VERSION', 'dev'),
            'static_asset_url': static_asset_url,
            'append_release_version': append_release_version,
            'module_import_map': module_import_map,
            'module_preloads': module_preloads,
            'i18n_boot': i18n_boot,
            'custom_themes_css_url': custom_themes_css_url,
        }

    # 블루프린트 등록
    app.register_blueprint(api_bp)

    @app.context_processor
    def inject_feature_flags():
        # 오디오북 기능은 기본 상시 활성화 정책으로 전환
        audiobook_enabled = True
        return dict(audiobook_enabled=audiobook_enabled)

    @app.errorhandler(413)
    def handle_request_entity_too_large(_error):
        if request.path.startswith('/api/'):
            return jsonify({'success': False, 'error': 'Request payload too large'}), 413
        return 'Request payload too large', 413

    @app.route('/api/security/csp-report', methods=['POST'])
    def csp_report_receiver():
        """CSP 위반 리포트를 수집합니다. (Report-Only 단계 관측용)"""
        from utils.csp_report import MAX_REPORT_BYTES, reports_for_log
        if (request.content_length or 0) > MAX_REPORT_BYTES:
            return jsonify(success=False, error='CSP report too large'), 413
        raw = request.stream.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            return jsonify(success=False, error='CSP report too large'), 413
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return '', 204
        for report in reports_for_log(payload, request.headers):
            _record_csp_report(report)
        return '', 204

    def _record_csp_report(report):
        now_ts = int(time.time())
        log_line = {'ts': now_ts, **report}

        # 동일 리포트 반복 스팸을 줄이기 위해 핵심 필드 기반 지문 + dedup window 적용
        fp_source = '|'.join([
            str(log_line.get('effective_directive') or ''),
            str(log_line.get('violated_directive') or ''),
            str(log_line.get('blocked_uri') or ''),
            str(log_line.get('source_file') or ''),
            str(log_line.get('line_number') or ''),
            str(log_line.get('document_uri') or ''),
        ])
        fingerprint = hashlib.sha1(fp_source.encode('utf-8', errors='ignore')).hexdigest()

        state = app.config.get('SECURITY_CSP_REPORT_STATE') or {}
        minute_bucket = int(now_ts // 60)
        prev_bucket = state.get('minute_bucket', minute_bucket)
        if minute_bucket != prev_bucket:
            suppressed_prev = int(state.get('suppressed_in_bucket', 0) or 0)
            if suppressed_prev > 0:
                summary = {
                    'ts': now_ts,
                    'type': 'csp_report_suppressed_summary',
                    'minute_bucket': prev_bucket,
                    'suppressed_count': suppressed_prev,
                }
                _append_csp_report_file(summary)
                if app.config.get('SECURITY_CSP_LOG_REPORTS', True):
                    print(f"[CSP-REPORT] {json.dumps(summary, ensure_ascii=False)}")
            state['minute_bucket'] = minute_bucket
            state['count_in_bucket'] = 0
            state['suppressed_in_bucket'] = 0

        dedup_window = int(app.config.get('SECURITY_CSP_REPORT_DEDUP_WINDOW_SEC', 30) or 0)
        last_seen = state.get('last_seen_by_fingerprint', {})
        last_seen_ts = int(last_seen.get(fingerprint, 0) or 0)
        if dedup_window > 0 and now_ts - last_seen_ts < dedup_window:
            state['suppressed_in_bucket'] = int(state.get('suppressed_in_bucket', 0) or 0) + 1
            app.config['SECURITY_CSP_REPORT_STATE'] = state
            return

        per_min_limit = int(app.config.get('SECURITY_CSP_REPORT_RATE_LIMIT_PER_MIN', 120) or 120)
        if int(state.get('count_in_bucket', 0) or 0) >= per_min_limit:
            state['suppressed_in_bucket'] = int(state.get('suppressed_in_bucket', 0) or 0) + 1
            app.config['SECURITY_CSP_REPORT_STATE'] = state
            return

        last_seen[fingerprint] = now_ts
        if len(last_seen) > 2000:
            cutoff_ts = now_ts - max(dedup_window, 60)
            last_seen = {k: v for k, v in last_seen.items() if int(v) >= cutoff_ts}
        state['last_seen_by_fingerprint'] = last_seen
        state['count_in_bucket'] = int(state.get('count_in_bucket', 0) or 0) + 1
        app.config['SECURITY_CSP_REPORT_STATE'] = state

        _append_csp_report_file(log_line)
        if app.config.get('SECURITY_CSP_LOG_REPORTS', True):
            try:
                print(f"[CSP-REPORT] {json.dumps(log_line, ensure_ascii=False)}")
            except Exception:
                print(f"[CSP-REPORT] {str(log_line)}")

        return

    from utils.request_failure_log import log_failed_write_request
    app.after_request(log_failed_write_request)
    from utils.request_debug_log import init_app as init_request_debug_log
    init_request_debug_log(app)
    from utils.request_reference import add_request_reference
    app.after_request(add_request_reference)
    from services.user_activity_service import init_app as init_user_activity
    init_user_activity(app)

    @app.after_request
    def add_security_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')

        csp_enabled = app.config.get('SECURITY_CSP_ENABLED', True)
        csp_policy = app.config.get('SECURITY_CSP_POLICY', '')
        if csp_enabled and csp_policy:
            if app.config.get('SECURITY_CSP_ENFORCE', False):
                response.headers.add('Content-Security-Policy', csp_policy)
            elif app.config.get('SECURITY_CSP_REPORT_ONLY', True):
                response.headers['Content-Security-Policy-Report-Only'] = csp_policy

        if request.path in ('/', '/login'):
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
            # 첫 화면 HTML(약 520KB)은 매번 받으므로 압축해 보낸다(utils/page_assets.py).
            return page_assets.gzip_page(response, request) if request.path == '/' else response
        # 우리 앱 자체 JS(static/js/**)는 ES 모듈 중첩 import 경로 대부분(229개 중 224개)에
        # 배포 버전 쿼리스트링(?v=...)이 안 붙어 있어(진입점 <script src>만 static_asset_url()로
        # 자동 버저닝됨), 브라우저/중간 캐시가 예전 파일을 계속 재사용하면 배포해도 반영이
        # 안 되는 문제가 있었다(2026-08-18, 사이드바 디버그 로그가 배포 후에도 안 없어지던 사례).
        # 파일 하나하나 버전을 붙이는 대신, 이 경로 전체를 "매번 서버에 재검증"으로 바꿔서
        # (Last-Modified/ETag 기반 조건부 GET → 변경 없으면 304, 변경됐으면 즉시 새 내용) 근본
        # 해결한다. CSS(static/css/**)도 동일하게 <link>가 static_asset_url() 버전 쿼리스트링
        # 없이 로드되는 경로가 있어 같은 문제가 재현됐다(2026-09-01, 상세페이지 레이아웃 CSS가
        # 배포 후에도 브라우저에 반영 안 되던 사례) - 같은 이유로 같이 묶는다.
        # /static/lib/**(서드파티 라이브러리)은 별도로 영구 캐시 대상이라 여기서 제외.
        def content_addressed():
            # Only immutable content-addressed URLs may skip revalidation.
            # Arbitrary or legacy ?v= values must still pick up later fixes.
            asset = request.args.get('asset', '')
            if response.status_code in (200, 304) and len(asset) == 16:
                try:
                    path = os.path.join(app.static_folder, request.path[len('/static/'):])
                    stat = os.stat(path)
                    return asset == _static_asset_content_hash(path, stat.st_mtime_ns, stat.st_size)
                except OSError:
                    pass
            return False

        if request.path.startswith('/static/js/') or request.path.startswith('/static/css/'):
            response.headers['Cache-Control'] = 'no-cache, must-revalidate'
            if content_addressed():
                response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            return page_assets.gzip_static(response, app.static_folder, request)
        # 언어팩: 내용 지문이 맞는 URL(첫 화면)만 오래 캐시한다. 예전 ?rev= URL은 지금처럼 브라우저가 다시 확인한다.
        if request.path.startswith('/static/') and is_language_pack(request.path[len('/static/'):]):
            if content_addressed():
                response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            return page_assets.gzip_static(response, app.static_folder, request)

        is_cacheable_path = request.path.startswith('/static/lib/') or request.path.startswith('/static/fonts/')
        is_cacheable_ext = any(request.path.endswith(ext) for ext in ['.woff', '.woff2', '.ttf', '.eot', '.png', '.jpg', '.jpeg', '.svg', '.ico'])
        if request.path.startswith('/static/') and (is_cacheable_path or is_cacheable_ext):
            response.cache_control.max_age = 31536000
            response.cache_control.public = True
            response.cache_control.immutable = True
            # send_file()이 붙인 no-cache가 남아 있으면 브라우저는 매번 다시 확인한다(304). 내용 지문이 맞는
            # URL(static_asset_url로 부른 라이브러리 CSS·JS)만 뺀다. 지문 없는 글꼴·그림은 배포 뒤에도 새 파일을 받도록 둔다.
            if content_addressed():
                response.cache_control.no_cache = None
            return page_assets.gzip_static(response, app.static_folder, request)
        return response

    from utils.engine_signature import engine_banner_line
    print(f"[Scanner-Trigger] {engine_banner_line()}")

    # 앱 기동 시 DB 초기화 수행
    init_databases(boot_receipt=schema_boot_receipt)

    # 상세검색 선택값은 백그라운드 스레드가 미리 계산한다(기동과 요청 처리를 막지 않는다).
    # 도서 캐시 신호(epoch)가 바뀌고 잠잠해지면 다시 계산한다(services/advanced_search_service.py).
    try:
        from services.advanced_search_service import start_options_warmer
        start_options_warmer()
    except Exception as _warm_error:
        print(f"[Core-Startup Warning] Advanced search warm-up not started: {type(_warm_error).__name__}")

    # 백그라운드 스케줄러 기동
    from services.scheduler_service import SchedulerService
    SchedulerService.start_scheduler()

    # 상시 백그라운드 서비스가 필요한 플러그인(예: 로컬 폴더 워처) 기동
    from services.metadata_factory import MetadataFactory
    MetadataFactory.start_all_plugin_background_services()

    # The web process owns the optional embedded worker. A queue producer
    # without a running web app leaves child-process ownership to its runtime.
    from services.scanner_queue import scanner_queue
    is_reloader_parent = os.environ.get('FLASK_DEBUG') in ('1', 'true', 'yes', 'on') and os.environ.get('WERKZEUG_RUN_MAIN') != 'true'
    if should_enable_embedded_scanner_worker() and not is_reloader_parent:
        scanner_queue.set_embedded_worker_wakeup(ensure_scanner_worker_running)
        ensure_scanner_worker_running()

    # ── Graceful Shutdown 핸들러 등록 ──
    import atexit
    import signal
    from database import shutdown_all_pools

    def _graceful_shutdown(signum=None, frame=None):
        """SIGTERM/SIGINT 수신 시 스케줄러 및 자식 프로세스 중지, DB 풀 안전 종료"""
        sig_name = signal.Signals(signum).name if signum else 'atexit'
        print(f"\n[Graceful-Shutdown] {sig_name} 수신, 서버 종료 프로세스 시작...")
        
        try:
            SchedulerService.stop_scheduler()
        except Exception as error:
            print(f"[Graceful-Shutdown] 스케줄러 중지 중 오류 (무시): {error}")

        # ── [Redis 캐시 강제 Flush 동기화] ──
        try:
            from services.reading_progress_service import ReadingProgressService
            ReadingProgressService.flush_progress_cache()
        except Exception as fe:
            print(f"[Graceful-Shutdown] Redis cache flush failed (ignored): {fe}")
        
        scanner_queue.set_embedded_worker_wakeup(None)
        try:
            stop_owned_scanners(_worker_process)
        except Exception as error:
            print(f"[Graceful-Shutdown] 스캐너 종료 오류: {error}")

        shutdown_all_pools()
        print("[Graceful-Shutdown] 종료 완료.")
        if signum is not None:
            raise SystemExit(0)

    # atexit: 정상 종료 시 DB 풀 정리
    atexit.register(_graceful_shutdown)

    if __name__ == '__main__':
        # The standalone server owns its signals. Gunicorn drains requests
        # with its own handlers, then runs the registered cleanup in worker_exit.
        try:
            signal.signal(signal.SIGTERM, _graceful_shutdown)
            signal.signal(signal.SIGINT, _graceful_shutdown)
        except (OSError, ValueError):
            pass

        import argparse
        parser = argparse.ArgumentParser(description='Kiwiki Media Server')
        parser.add_argument('-p', '--port', type=int, default=int(os.environ.get('PORT', 5930)), help='Port to run the server on (default: 5930 or $PORT)')
        parser.add_argument('--debug', action='store_true', help='Enable Flask debug mode (default: disabled)')
        args = parser.parse_args()

        env_debug = str(os.environ.get('FLASK_DEBUG', '')).strip().lower() in ('1', 'true', 'yes', 'on')
        debug_mode = bool(args.debug or env_debug)

        app.run(host='0.0.0.0', port=args.port, debug=debug_mode)
