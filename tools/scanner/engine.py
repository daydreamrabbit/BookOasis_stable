# -*- coding: utf-8 -*-
# Kiwiki 라이브러리 스캐너 핵심 로직
# Copyright (c) Kiwiki contributors. Licensed under the GNU AGPLv3 (see LICENSE).
# 이 파일을 포함한 수정본을 네트워크 서비스로 운용하는 경우, AGPLv3 13조에 따라
# 이용자에게 대응 소스코드(Corresponding Source)를 제공해야 하며, 5조에 따라
# 위 저작권/라이선스 고지를 임의로 제거할 수 없습니다.
import os
import sys
import gc
import time
import sqlite3
import threading
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

MEDIA_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if MEDIA_SERVER_DIR not in sys.path:
    sys.path.append(MEDIA_SERVER_DIR)

import database
from tools.scanner.vfs import trigger_vfs_refresh
from services.webhook_dispatcher import dispatch_webhook_event
from services.webhook_dispatcher import build_book_event_payload, dispatch_standard_book_event
from services.metadata_factory import MetadataFactory
from utils.drive_helper import is_remote_path
from tools.scanner.memory_helper import check_memory_exceeded
from tools.scanner.path_utils import canonical_path, join_canonical, legacy_windows_path
from tools.scanner.db_writer import update_book_metadata, insert_new_book_v2, save_book_offsets, bulk_update_books, bulk_update_book_covers, clear_book_banners, bulk_insert_books, bulk_save_book_offsets
from tools.scanner.tasks import process_folder_task, process_folder_covers, SUPPORTED_FORMATS, SUPPORTED_IMAGE_FORMATS, SUPPORTED_METADATA_TITLE_FORMATS, IMGDIR_VIRTUAL_FILENAME
from embedded_metadata_version import (
    COMICINFO_RATING_METADATA_VERSION,
    CURRENT_EMBEDDED_METADATA_VERSION,
    is_embedded_metadata_outdated,
    needs_comicinfo_rating_refresh,
)
from utils.library_scan_progress import LibraryScanProgress, count_scan_units
from utils.folder_sidecar import page_image_files
from tools.scanner.folder_image import clear_folder_listing_cache
from tools.scanner.sync_detector import detect_and_handle_book_movement, handle_deleted_books
from tools.scanner.cover import cleanup_unreferenced_generated_banners
from repositories.category_lifecycle import LibraryNotWritable, library_open, require_library_writable

MAX_SCANNER_THREADS = 4
DB_DIR = os.path.join(MEDIA_SERVER_DIR, 'db')

# 우아한 종료 시그널 감지 플래그
stop_requested = False


def _load_folder_mtimes(cursor, path_scope=None):
    """Read only the literal subtree for partial scans, not every library's cache."""
    if path_scope:
        from tools.scanner.path_utils import descendant_like_pattern
        cursor.execute(
            "SELECT folder_path, dir_mtime, meta_mtime FROM folder_mtimes "
            "WHERE folder_path = ? OR folder_path LIKE ? ESCAPE '!'",
            (canonical_path(path_scope), descendant_like_pattern(path_scope)),
        )
    else:
        cursor.execute("SELECT folder_path, dir_mtime, meta_mtime FROM folder_mtimes")


def _uses_library_scan_checkpoints(path_scope):
    """Only full-library scans may read or write the shared resume checkpoints.

    A path-scoped scan is an explicit request to inspect that subtree now; a
    checkpoint left by a previous library scan must not suppress that request.
    """
    return not bool(path_scope)


def _should_skip_checkpointed_folder(root, scanned_folders, path_scope=None):
    """Return whether a completed-folder checkpoint applies to this scan."""
    return _uses_library_scan_checkpoints(path_scope) and root in scanned_folders


def _is_book_scan_complete(book):
    """Return whether an unchanged book has enough persisted state to skip I/O.

    A current embedded-metadata marker and a real cover are the stable minimum
    required for the fast path. Sparse author/summary fields are valid and must
    not force an archive to be reopened forever.
    """
    if not isinstance(book, dict):
        return False
    cover_image = book.get('cover_image')
    if not cover_image or str(cover_image).upper() == 'NO_COVER':
        return False
    try:
        return int(book.get('embedded_metadata_version') or 0) >= CURRENT_EMBEDDED_METADATA_VERSION
    except (TypeError, ValueError):
        return False


def _is_db_locked_error(exc):
    """SQLite 'database is locked'뿐 아니라 MariaDB의 lock-wait-timeout(1205)/
    deadlock(1213)도 진짜 '일시적 경합'으로 인식해 재시도 대상으로 잡는다.
    이 체크가 SQLite만 보던 예전에는, MariaDB에서 진짜 락 경합이 발생해도
    항상 False로 판정되어 재시도 없이 즉시 실패 처리되는 별개 문제가 있었다."""
    try:
        if isinstance(exc, sqlite3.OperationalError) and 'locked' in str(exc).lower():
            return True
        msg = str(exc).lower()
        if 'lock wait timeout' in msg or 'deadlock' in msg or 'try restarting transaction' in msg:
            return True
        try:
            import pymysql
            if isinstance(exc, pymysql.err.OperationalError):
                code = exc.args[0] if exc.args else None
                return code in (1205, 1213) or 'lock' in msg
        except ImportError:
            pass
        return False
    except Exception:
        return False


# MariaDB VARCHAR(N) 컬럼과 실제 길이 제한을 맞춘 스캐너 메타데이터 필드.
# SQLite는 TEXT 컬럼이 길이 제한이 없어 조용히 통과하지만, 같은 값을 MariaDB로
# 보내면 "Data too long for column ..."(1406)으로 INSERT/UPDATE 자체가 실패한다.
# 스캔 중 사이드카(YAML/XML/JSON) 메타데이터의 author/genre 등에 길이 제한 없이
# 긁어온 값을 그대로 흘려보내던 것이 원인 — 여기서 한 곳에서 안전하게 자른다.
_METADATA_FIELD_MAX_LEN = {
    'title': 500,
    'metadata_title': 500,
    'series_name': 500,
    'author': 500,
    'translator': 500,
    'isbn': 100,
    'publisher': 255,
    'release_date': 100,
    'genre': 255,
    'books_lv': 20,
    'publication_status': 10,
    'cover_artist': 500,
    'teams': 255,
    'locations': 255,
    'characters': 255,
}


def _clamp_text(value, max_len):
    s = value if isinstance(value, str) else ('' if value is None else str(value))
    return s[:max_len] if len(s) > max_len else s


def _require_open_library(cursor, library_id):
    """Stop a scan before it starts in a library that a category delete or move owns."""
    if not library_open(cursor, library_id):
        print(f"[Scanner] Library {library_id} is being deleted or moved. The scan does not start.")
        raise LibraryNotWritable()


def _ensure_library_writable(conn, cursor, library_id):
    """Stop before committing into a library that a category delete or move owns."""
    try:
        require_library_writable(cursor, library_id)
    except LibraryNotWritable:
        conn.rollback()
        raise


def _commit_with_retry(conn, context_label, max_attempts=12):
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            conn.commit()
            return True
        except Exception as e:
            last_exc = e
            if not _is_db_locked_error(e):
                raise
            # SQLite keeps the original transaction open after a busy COMMIT.
            # A MariaDB deadlock can abort the transaction: replay at the batch boundary.
            if database.is_mariadb_mode():
                raise
            wait_sec = min(3.0, 0.2 * (2 ** (attempt - 1)))
            print(f"[Scanner-DB] {context_label} commit locked (attempt {attempt}/{max_attempts}). Retrying in {wait_sec:.2f}s...")
            time.sleep(wait_sec)

    if last_exc:
        raise last_exc
    return False


def _publish_plugin_metadata_changes(db_type, result):
    """Async metadata finishes after the scan's own cache invalidation."""
    if not isinstance(result, dict):
        return
    stats = result.get('stats') or {}
    scan_refresh_required = bool(stats.get('book_cache_refresh_required'))
    metadata_updated = bool(result.get('success') and stats.get('updated'))
    if not scan_refresh_required and not metadata_updated:
        return
    from repositories.series_repository import SeriesRepository
    from services.series_service import SeriesService
    from utils.redis_helper import redis_delete_pattern
    try:
        SeriesRepository.rebuild_summary(db_type)
        redis_delete_pattern(f'cache:recent_added*:{db_type}:*')
    finally:
        # Publish only after committed metadata and refreshed summary are available.
        SeriesService.invalidate_all_books_cache(db_type=db_type)


def _dispatch_new_books_to_plugin_hooks(db_type, event_payload):
    """Call optional on_scan_new_books_detected hook on each enabled metadata plugin."""
    try:
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)
    except Exception as discover_err:
        print(f"[Scanner-PluginHook] provider discovery failed: {discover_err}")
        return

    for meta in providers:
        try:
            if not meta.get('enabled'):
                continue

            provider_id = meta.get('id')
            if not provider_id:
                continue

            provider = MetadataFactory.get_provider_by_id(provider_id)
            hook = getattr(provider, 'on_scan_new_books_detected', None)
            if not callable(hook):
                continue

            result = hook(db_type, dict(event_payload))
            _publish_plugin_metadata_changes(db_type, result)
            print(f"[Scanner-PluginHook] provider={provider_id} result={result}")
        except Exception as hook_err:
            print(f"[Scanner-PluginHook] provider={meta.get('id')} failed: {hook_err}")


def _dispatch_scan_completed_to_plugin_hooks(db_type, event_payload):
    """Call optional hooks that need to retry work after every completed scan."""
    try:
        providers = MetadataFactory.get_available_providers(include_view_ui=False, include_settings_ui=False)
    except Exception as discovery_error:
        print(f"[Scanner-PluginHook] scan completion provider discovery failed: {discovery_error}")
        return

    for meta in providers:
        try:
            if not meta.get('enabled'):
                continue
            provider_id = meta.get('id')
            if not provider_id:
                continue
            if provider_id == 'rabbit_plugins' and event_payload.get('_rabbit_durable_delivery'):
                continue
            provider = MetadataFactory.get_provider_by_id(provider_id)
            hook = getattr(provider, 'on_scan_completed', None)
            if not callable(hook):
                continue
            hook_payload = dict(event_payload)
            hook_payload.pop('_rabbit_durable_delivery', None)
            if provider_id == 'rabbit_plugins':
                hook_payload['_rabbit_progress_callback'] = _make_metadata_scan_progress_callback(
                    db_type, hook_payload)
            result = hook(db_type, hook_payload)
            _publish_plugin_metadata_changes(db_type, result)
            print(f"[Scanner-PluginHook] provider={provider_id} completion result={result}")
            if provider_id == 'rabbit_plugins' and isinstance(result, dict):
                callback = hook_payload.get('_rabbit_progress_callback')
                if callable(callback) and not result.get('skipped'):
                    event = 'completed' if result.get('success') else 'failed'
                    details = dict(result.get('stats') or {})
                    if event == 'failed':
                        details['reason'] = str(result.get('error') or '')
                    try:
                        callback(event, **details)
                    except Exception as progress_err:
                        print(f"[Scanner-PluginHook] metadata progress publish failed: {progress_err}")
        except Exception as hook_error:
            print(f"[Scanner-PluginHook] provider={meta.get('id')} completion failed: {hook_error}")
            if meta.get('id') == 'rabbit_plugins':
                try:
                    callback = locals().get('hook_payload', {}).get('_rabbit_progress_callback')
                    if callable(callback):
                        callback('failed', reason=f'{type(hook_error).__name__}: {hook_error}')
                except Exception:
                    pass


def _queue_scan_completed_plugin_hook(db_type, event_payload):
    """Dispatch post-scan plugin work after scanner writes have committed."""
    completion_thread = threading.Thread(
        target=_dispatch_scan_completed_to_plugin_hooks,
        args=(db_type, dict(event_payload or {})),
        daemon=True,
    )
    completion_thread.start()


def _lookup_detected_book_ids(cursor, library_id, detected_books):
    """Resolve freshly inserted scanner paths to committed books row IDs."""
    paths = list(dict.fromkeys(
        str(book.get('file_path') or '').strip()
        for book in (detected_books or [])
        if str(book.get('file_path') or '').strip()
    ))
    book_ids = []
    for offset in range(0, len(paths), 500):
        batch = paths[offset:offset + 500]
        placeholders = ','.join('?' for _ in batch)
        cursor.execute(
            f'SELECT id FROM books WHERE library_id = ? AND file_path IN ({placeholders})',
            (library_id, *batch),
        )
        for row in cursor.fetchall():
            book_id = row.get('id') if isinstance(row, dict) else row[0]
            try:
                book_id = int(book_id)
            except (TypeError, ValueError, OverflowError):
                continue
            if book_id > 0 and book_id not in book_ids:
                book_ids.append(book_id)
    return book_ids


# Any scheme: provider URLs can carry keys in any query name.
_FAILURE_URL = re.compile(r'\b[A-Za-z][A-Za-z0-9+.\-]*://\S+')
# A path runs from its first separator to the next quote, parenthesis or line end,
# because an unquoted path can contain spaces ('/volume1/My Books/Title/01.cbz').
_FAILURE_PATH = re.compile(r'(?<![\w/.\\])(?:/(?=[\w.~-])|[A-Za-z]:[\\/]|\\\\)[^\'"()\r\n]*')
# Query strings without a scheme, e.g. requests' "with url: search?q=..&client_key=..".
_FAILURE_QUERY = re.compile(r'(?<=[\w\]/.%-])\?[^\s\'"()=]*=[^\s\'"()]*')
# Key names failure_reason does not know (client_key, ttbkey ...). A value that is
# already a '[...]' placeholder is left alone.
_FAILURE_SECRET = re.compile(
    r'(?i)\b([\w.-]*?(?:key|token|secret|password|passwd|pwd|credential|signature)s?\s*[=:]\s*)'
    r'(?!\[)[^\s,;&\'")\]}]+')
# failure_reason would hide only the word 'Bearer' of 'Authorization: Bearer <token>'.
_FAILURE_BEARER = re.compile(r'(?i)\b(bearer\s+)(?!\[)[^\s,;\'")\]}]+')


def _public_metadata_failure_reason(value):
    """Short cause for the Scan Activity popover. Only admins receive it
    (get_system_status), but it is stored in Redis, so keep it redacted."""
    text = str(value or '').split('Traceback (most recent call last):', 1)[0]
    if not text.strip():
        # failure_reason would answer with a Korean "no stored cause" sentence.
        return ''
    # '[URL]' reads the same in both languages; '[경로]' is the token failure_reason already uses.
    text = _FAILURE_URL.sub('[URL]', text)
    # Keep the space before a following '(Caused by ...)'.
    text = _FAILURE_PATH.sub(lambda match: '[경로]' + match[0][len(match[0].rstrip()):], text)
    text = _FAILURE_QUERY.sub('', text)
    text = _FAILURE_BEARER.sub(r'\1[숨김]', text)
    from services.task_failure_reports import failure_reason
    # Same redaction as scan failure reasons: no traceback, secrets or storage paths.
    # The extra key names run afterwards so failure_reason does not hide '[숨김' again.
    text = _FAILURE_SECRET.sub(r'\1[숨김]', failure_reason(text, hide_paths=True))
    return ' '.join(text.split())[:240]


def _make_metadata_scan_progress_callback(db_type, event_payload):
    """Publish scan-hook metadata progress for the Scan Activity popover."""
    library_id = event_payload.get('library_id')
    if library_id is None:
        return None
    library_name = str(event_payload.get('library_name') or '').strip()
    started_at = time.strftime('%Y-%m-%d %H:%M:%S')
    activity_key = f'metadata_auto_collect_{db_type}_{library_id}'
    import uuid
    history_run_id = uuid.uuid4().hex
    suppressed = False

    def report(event, **details):
        nonlocal suppressed
        if not suppressed:
            try:
                from services.metadata_collection_history import record_event
                record_event(history_run_id, db_type, library_id, library_name, event, details)
            except Exception as history_error:
                print(f'[Scanner-PluginHook] metadata history write failed: {history_error}')
        if event in ('item_started', 'item_result'):
            return  # Detailed titles belong only in the admin history page.
        if event == 'clear':
            suppressed = True
            try:
                from services.metadata_scan_activity import clear_metadata_scan_activity
                clear_metadata_scan_activity(db_type, library_id)
            except Exception:
                pass
            return
        if suppressed:
            return
        status = 'running'
        reason = ''
        failure_code = ''
        if event == 'completed':
            status = 'completed'
            message = (
                '자동 메타데이터 수집 완료 · '
                f"검색 {int(details.get('processed') or 0)}개 · "
                f"매칭 {int(details.get('matched') or 0)}개 · "
                f"적용 {int(details.get('updated') or 0)}개"
            )
            scheduled = int(details.get('scheduled_retries') or 0)
            if scheduled:
                message += f' · 예약 재확인 {scheduled}개'
        elif event == 'retry_pending':
            status = 'retry_pending'
            message = '자동 메타데이터 재시도 대기'
            failure_code = 'retry_pending'
        elif event == 'failed':
            status = 'failed'
            message = '자동 메타데이터 수집 실패'
            reason = _public_metadata_failure_reason(details.get('reason'))
        elif event == 'progress':
            message = (
                '자동 메타데이터 검색 '
                f"{int(details.get('completed') or 0)}/{int(details.get('total') or 0)}개 · "
                f"매칭 {int(details.get('matched') or 0)}개 · "
                f"적용 {int(details.get('updated') or 0)}개"
            )
        else:
            message = '자동 메타데이터 수집 준비 중'

        activity = {
            'type': 'metadata_auto_collect',
            'key': activity_key,
            'status': status,
            'db_type': db_type,
            'library_id': library_id,
            'library_name': library_name,
            'kwargs': {'db_type': db_type, 'library_id': library_id},
            'stage': message,
            'started_at': started_at,
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        if status != 'running':
            activity['finished_at'] = activity['updated_at']
        if reason:
            # Scan Activity shows this under the translated "Cause:" label, like scan failures.
            activity['failure_reason'] = reason
        if failure_code:
            activity['failure_code'] = failure_code
        try:
            from services.metadata_scan_activity import save_metadata_scan_activity
            save_metadata_scan_activity(activity)
        except Exception as error:
            print(f"[Scanner-PluginHook] metadata activity update failed: {error}")

    return report

def _existing_book_ids(cursor, library_id, paths, *, lock=False, include_legacy=False):
    """Read actual identities, bounded by the scan's category."""
    result = {}
    paths = list(dict.fromkeys(canonical_path(p) for p in paths))
    # A concurrent move can leave a native Windows spelling in another library.
    if include_legacy and os.name == 'nt':
        paths += [native for path in paths if (native := legacy_windows_path(path)) and native != path]
    for start in range(0, len(paths), 900):
        chunk = paths[start:start + 900]
        placeholders = ','.join('?' for _ in chunk)
        scope = 'library_id = ? AND ' if library_id is not None else ''
        # Category moves must not race a path-based bulk writer. MariaDB's
        # locking read also sees current rows under REPEATABLE READ.
        locking = ' FOR UPDATE' if lock and hasattr(cursor, '_cursor') else ''
        cursor.execute(
            f'SELECT id, file_path FROM books WHERE {scope}file_path IN ({placeholders}){locking}',
            (library_id, *chunk) if library_id is not None else tuple(chunk),
        )
        result.update((canonical_path(r['file_path']), r['id']) for r in cursor.fetchall())
    return result


def _record_scan_problems(db_type, library_id, **details):
    if db_type not in ('general', 'adult'):
        return
    from services import scan_problem_service
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        scan_problem_service.record_trashed(
            cursor, db_type, library_id, details.pop('trashed_paths'), details.pop('db_books'))
        error_paths = scan_problem_service.record_scan_errors(
            cursor, db_type, library_id, details.pop('library_errors'))
        # Incomplete listings cannot prove absent paths or library roots healed.
        if details.get('held') == 'incomplete':
            return
        scan_problem_service.reconcile(cursor, db_type, library_id, error_paths=error_paths, **details)


def _scan_library_internal(
    conn, db_path, library_id, physical_path, force, db_type, target_paths,
    is_remote, threads_to_use, library_errors, path_scope=None,
    progress_callback=None, cancel_event=None, gdrive_subpath=None,
    allow_missing=True,
    gdrive_listing=None,
    moves_reconciled=False,
    result_summary=None,
):
    _require_open_library(conn.cursor(), library_id)
    # Every scanner entry (including direct path scans) must preserve identity
    # before loading its per-library book cache or inserting destination rows.
    from services.folder_watch_moves import reconcile_before_scan
    if not moves_reconciled:
        reconcile_before_scan(db_type, library_id, target_paths)
    cursor = conn.cursor()

    # This option is intentionally fail-closed. Older databases may not have
    # the column yet; those libraries keep the original per-book cover policy.
    use_folder_cover = False
    try:
        cursor.execute("SELECT COALESCE(use_folder_cover, 0) AS use_folder_cover FROM libraries WHERE id = ?", (library_id,))
        library_row = cursor.fetchone()
        if library_row:
            try:
                use_folder_cover = bool(int(library_row['use_folder_cover'] or 0))
            except (KeyError, TypeError, IndexError):
                use_folder_cover = bool(int(library_row[0] or 0))
    except Exception as option_error:
        print(f"[Scanner] Shared-cover option lookup failed; keeping it disabled: {option_error}")
    # 스캔 활동창용 진행 알림(폴더 탐색 수, 처리 완료 도서 파일 수). 콜백이 없으면 아무 일도 하지 않는다.
    progress = LibraryScanProgress(progress_callback)
    # 폴더 표지 조회 캐시(folder_image.py)를 비워서 이번 스캔이 최신 폴더 내용을 보게 한다.
    clear_folder_listing_cache()

    # Not empty once a flush finds the library taken by a category delete or move: the
    # folder workers stop too, so the scan does not read the rest of the library for nothing.
    library_closed = []

    def cancellation_requested():
        """Return whether this scan should stop, tolerating old callers."""
        if stop_requested or library_closed:
            return True
        if cancel_event is not None:
            try:
                if cancel_event.is_set():
                    return True
            except Exception as event_error:
                print(f"[Scanner-Cancel WARNING] Cancel event check failed (ignored): {event_error}")
        return False

    def report_progress(phase, **details):
        if not callable(progress_callback):
            return
        try:
            progress_callback(phase, **details)
        except Exception as progress_err:
            print(f"[Scanner-Progress] Progress update failed (ignored): {progress_err}")

    use_folder_cover = False
    try:
        cursor.execute("SELECT COALESCE(use_folder_cover, 0) AS use_folder_cover FROM libraries WHERE id = ?", (library_id,))
        library_row = cursor.fetchone()
        if library_row:
            try:
                use_folder_cover = bool(int(library_row['use_folder_cover'] or 0))
            except (KeyError, TypeError, IndexError):
                use_folder_cover = bool(int(library_row[0] or 0))
    except Exception as e:
        print(f"[Scanner] Library shared-cover option lookup failed; using default off: {e}")

    def log_pool_stats(tag):
        try:
            s = database.get_pool_stats(db_type)
            state = 'ready' if s.get('initialized') else 'cold'
            print(
                f"[DB-Pool] ({db_type}) [{tag}] state={state} "
                f"allocated={s['allocated']} in_use={s['in_use']} idle={s['idle']} "
                f"max={s['max_size']} util={s['utilization_pct']:.1f}%"
            )
        except Exception as e:
            print(f"[DB-Pool] ({db_type}) [{tag}] stats read failed: {e}")

    # path_scope가 주어지면(단일 경로 부분 스캔) 이동/삭제 감지 대상을 해당 하위 트리로 한정해
    # 스캔 범위 밖의 책들이 오탐으로 휴지통 처리되는 것을 방지한다.
    scope_clause = ""
    scope_params = (library_id,)
    if path_scope:
        from tools.scanner.path_utils import descendant_like_pattern
        scope_clause = " AND (file_path = ? OR file_path LIKE ? ESCAPE '!')"
        scope_params = (library_id, canonical_path(path_scope), descendant_like_pattern(path_scope))
        native = legacy_windows_path(path_scope)
        if native and native != canonical_path(path_scope):
            # Restrict the legacy match to the same literal directory boundary.
            scope_clause = " AND (file_path = ? OR file_path LIKE ? ESCAPE '!' OR file_path = ? OR file_path LIKE ? ESCAPE '!')"
            scope_params += (native, descendant_like_pattern(path_scope).replace('/', '\\'))


    cursor.execute(f"""
        SELECT id, file_path, has_offsets,
               cover_image, author, publisher, summary, file_mtime, file_size, banner_image,
               metadata_title, metadata_title_checked, metadata_locked,
               embedded_metadata_version, books_lv, translator
        FROM books WHERE library_id = ?{scope_clause}
    """, scope_params)
    all_rows = cursor.fetchall()
    db_books = {}
    legacy_book_rows = []
    stored_paths = None
    db_meta_full = set()
    verified_sparse_archives = set()
    db_offsets_cached = set()
    db_files_cache = {}
    db_metadata_title_unchecked = set()
    db_embedded_metadata_outdated = set()
    db_comicinfo_rating_outdated = set()
    db_cover_images = {}
    db_banner_images = {}
    banner_cache_cleanup_candidates = set()
    # 배너가 아직 없는 기존 도서 경로 집합 - 커버/메타데이터가 이미 다 채워져 있어 평소엔
    # "변경 없음"으로 스킵되는 파일이라도, 폴더에 새로 배너가 감지되면 이 집합을 근거로
    # 스킵을 풀어 배너만이라도 반영되게 한다(공유 드라이브 담당자가 나중에 배너만 추가하는
    # 흔한 시나리오 - 안 그러면 강제 재스캔 전까진 영원히 배너가 DB에 반영되지 않는다).
    db_banner_missing = set()
    for row in all_rows:
        norm_path = canonical_path(row['file_path'])
        if row['file_path'] != norm_path and row['file_path'] == legacy_windows_path(norm_path):
            # Earlier scans may already have made a separate canonical row.
            # Keep both identities and use the canonical row for subsequent scans.
            if stored_paths is None:
                stored_paths = {item['file_path'] for item in all_rows}
            if norm_path in stored_paths:
                continue
            legacy_book_rows.append((norm_path, row['id'], library_id, row['file_path']))
        db_books[norm_path] = row['id']
        db_files_cache[norm_path] = (row['file_mtime'] or 0.0, row['file_size'] or 0)
        db_cover_images[norm_path] = row['cover_image']
        db_banner_images[norm_path] = row['banner_image']
        if row['banner_image']:
            banner_cache_cleanup_candidates.add(row['banner_image'])
        if (
            not row['metadata_title']
            and not row['metadata_title_checked']
            and not row['metadata_locked']
            and str(row['file_path']).lower().endswith(SUPPORTED_METADATA_TITLE_FORMATS)
        ):
            db_metadata_title_unchecked.add(norm_path)
        # Version 3 preserves the earlier extraction migration and selectively
        # rechecks legacy CBZs with a missing or generic adult-only rating.
        if is_embedded_metadata_outdated(
            row['file_path'], row['embedded_metadata_version'], row['books_lv'], row['translator']
        ):
            db_embedded_metadata_outdated.add(norm_path)
        if (
            str(row['file_path']).lower().endswith(('.cbz', '.zip'))
            and int(row['embedded_metadata_version'] or 0) < COMICINFO_RATING_METADATA_VERSION
            and needs_comicinfo_rating_refresh(row['books_lv'])
        ):
            db_comicinfo_rating_outdated.add(norm_path)
        if row['has_offsets'] == 1:
            db_offsets_cached.add(norm_path)
        if row['cover_image'] and not row['cover_image'].startswith('series_'):
            if row['author'] and row['publisher'] and row['summary']:
                db_meta_full.add(norm_path)
            elif (not is_remote and norm_path.lower().endswith(('.cbz', '.zip'))
                  and int(row['embedded_metadata_version'] or 0) >= CURRENT_EMBEDDED_METADATA_VERSION):
                verified_sparse_archives.add(norm_path)
        if not row['banner_image']:
            db_banner_missing.add(norm_path)

    if db_metadata_title_unchecked:
        print(
            f"[Scanner] Existing books with unchecked metadata titles: "
            f"{len(db_metadata_title_unchecked)}; checking during this scan."
        )

    _load_folder_mtimes(cursor, path_scope)
    db_folder_mtimes = {canonical_path(row['folder_path']): (row['dir_mtime'], row['meta_mtime']) for row in cursor.fetchall()}

    # 0. Load completely scanned folders from previous checkpoint. An explicit
    # path scan is authoritative for its subtree and must not inherit the
    # library-wide resume state (which can be stale for newly added files).
    use_library_scan_checkpoints = _uses_library_scan_checkpoints(path_scope)
    scanned_folders = set()
    if use_library_scan_checkpoints:
        cursor.execute("SELECT folder_path FROM scanner_progress WHERE library_id = ?", (str(library_id),))
        scanned_folders = set(canonical_path(row['folder_path']) for row in cursor.fetchall())
        if scanned_folders:
            print(f"[Scanner-Progress] 🔄 Previous scan progress detected ({len(scanned_folders)}folders completed). Resuming scan.")
    else:
        print(f"[Scanner-Progress] Explicit path scan ignores library checkpoints (library_id={library_id}).")

    # 1. Traverse physical folder tree and pre-collect file list
    tasks = []
    found_file_paths = set()
    traversal_errors = []

    def _walk_onerror(err):
        traversal_errors.append(str(err))
        print(f"[Scanner] os.walk traversal warning: {err}")

    print(f"[Scanner] Scanning physical folder tree...")
    walked_folder_count = 0
    from tools.scanner.ignore_filter import IGNORE_FILE_NAMES, IgnoreFilter
    cursor.execute("SELECT `value` FROM settings WHERE `key` = 'SCAN_IGNORE_PATTERNS'")
    ignore_row = cursor.fetchone()
    ignore_patterns_str = ignore_row['value'] if ignore_row else None
    ignore_filter = IgnoreFilter(ignore_patterns_str)

    from utils.drive_helper import is_gdrive_url
    for t_path in target_paths:
        if is_gdrive_url(t_path):
            print(f"[Scanner] 구글 드라이브 원격 링크 카테고리 스캔 시작: {t_path}")
            from utils.drive_helper import fetch_gdrive_folder_files, extract_gdrive_folder_id, encode_gdrive_file_id
            target_drive_subpath = gdrive_subpath if gdrive_subpath is not None else None
            max_drive_depth = 4
            if target_drive_subpath:
                max_drive_depth += len(str(target_drive_subpath).strip('/').split('/'))
            g_files = gdrive_listing if gdrive_listing is not None else fetch_gdrive_folder_files(
                t_path,
                max_depth=max_drive_depth,
                target_subpath=target_drive_subpath,
            )
            folder_id = extract_gdrive_folder_id(t_path) or 'gdrive_root'

            grouped_files = {}
            grouped_file_ids = {}  # v_root -> {filename: drive file_id} — 나중에 실제 바이트를 받아올 때 필요
            for item in g_files:
                fname = item.get('name')
                if not fname:
                    continue
                rel_f = item.get('rel_folder', '')
                if ignore_filter.should_ignore_file(fname, parent_path=rel_f) or ignore_filter.should_ignore_dir(rel_f):
                    continue

                if rel_f:
                    v_root = canonical_path(f"gdrive://{folder_id}/{rel_f}")
                else:
                    v_root = canonical_path(f"gdrive://{folder_id}")

                if v_root not in grouped_files:
                    grouped_files[v_root] = []
                    grouped_file_ids[v_root] = {}
                grouped_files[v_root].append(fname)
                grouped_file_ids[v_root][fname] = item.get('id')

            for v_root, fnames in grouped_files.items():
                file_ids = grouped_file_ids[v_root]
                for fn in fnames:
                    found_file_paths.add(encode_gdrive_file_id(join_canonical(v_root, fn), file_ids.get(fn)))
                tasks.append((v_root, fnames, t_path, file_ids))

            progress.folder_visited(len(grouped_files))
            print(f"[Scanner] 구글 드라이브 원격 도서 총 {len(g_files)}개 ({len(grouped_files)}개 폴더) 감지 완료!")
            continue

        if not os.path.exists(t_path):
            print(f"[Scanner] Warning: Path does not exist, skipping: {t_path}")
            continue
        for root, dirs, files in os.walk(t_path, onerror=_walk_onerror):
            root = canonical_path(root)
            progress.folder_visited()

            # Local .kiwikiignore 파일 체크
            for ignore_name in IGNORE_FILE_NAMES:
                local_ig = os.path.join(root, ignore_name)
                if os.path.exists(local_ig):
                    ignore_filter.load_ignore_file(local_ig, base_dir=root)

            # 디렉토리 조기 차단 (In-place dirs 제거로 하위 탐색 물리 차단) 및 스킵 로그 출력
            ignored_dirs = [d for d in dirs if ignore_filter.should_ignore_dir(d, parent_path=root)]
            for d in ignored_dirs:
                print(f"[Scanner-Ignore] 🚫 스캔 예외 디렉토리 하위 탐색 차단: {os.path.join(root, d)}")
            dirs[:] = [d for d in dirs if d not in ignored_dirs]

            # 파일 수준 필터링 및 스킵 로그 출력
            ignored_files = [f for f in files if ignore_filter.should_ignore_file(f, parent_path=root)]
            for f in ignored_files:
                if f.lower() not in IGNORE_FILE_NAMES:
                    print(f"[Scanner-Ignore] 🚫 스캔 예외 파일 무시: {os.path.join(root, f)}")
            files = [f for f in files if f not in ignored_files]

            media_files = [f for f in files if f.lower().endswith(SUPPORTED_FORMATS)]
            # 부속 이미지(cover.jpg, banner.png 등)만 있는 폴더는 이미지 폴더 책이 아니다. 예전에 그렇게
            # 색인된 행은 여기서 찾은 경로에 들지 않으므로 평소의 삭제 확인(gate_deletions)을 거쳐 정리된다.
            has_imgdir_candidate = bool(page_image_files(files, SUPPORTED_IMAGE_FORMATS)) and not media_files
            if not media_files and not has_imgdir_candidate:
                continue
            for f in media_files:
                found_file_paths.add(join_canonical(root, f))
            if has_imgdir_candidate:
                found_file_paths.add(join_canonical(root, IMGDIR_VIRTUAL_FILENAME))
            
            if _should_skip_checkpointed_folder(root, scanned_folders, path_scope):
                continue
                
            tasks.append((root, files, t_path, None))

    # Keep the existing book ID and its reader data when an old Windows row is
    # rediscovered on disk. Missing files and rows transferred to another library are left alone.
    rediscovered = [row for row in legacy_book_rows if row[0] in found_file_paths]
    if rediscovered:
        try:
            occupied = _existing_book_ids(cursor, None, (row[0] for row in rediscovered), lock=True)
            updates = [row for row in rediscovered if row[0] not in occupied]
            cursor.executemany('UPDATE books SET file_path=? WHERE id=? AND library_id=? AND file_path=?',
                               updates)
            require_library_writable(cursor, library_id)
            if not _commit_with_retry(conn, 'rediscovered-windows-paths'):
                raise RuntimeError('Scanner could not save rediscovered Windows paths')
        except Exception:
            conn.rollback()
            raise

    # 순회가 부분 실패한 경우 삭제/이동 동기화를 건너뛰어 오탐 soft-delete를 방지한다.
    if traversal_errors:
        print(
            f"[Scanner] Traversal completed with {len(traversal_errors)} warning(s). "
            "Move/delete synchronization is skipped for safety."
        )
        deleted_paths = set()
    else:
        # ── [Book movement detection and history preservation layer - pre-process before thread execution] ──
        deleted_paths = detect_and_handle_book_movement(cursor, db_books, found_file_paths, db_meta_full, db_offsets_cached)
        _ensure_library_writable(conn, cursor, library_id)
        _commit_with_retry(conn, 'pre-move-detection')

    # 폴더별 도서 파일 수로 전체 처리량을 확정해 진행률의 분모로 쓴다.
    progress_units = {}
    for task_root, task_files, _task_path, _task_file_ids in tasks:
        progress_units[task_root] = progress_units.get(task_root, 0) + count_scan_units(
            task_files, SUPPORTED_FORMATS, SUPPORTED_IMAGE_FORMATS
        )
    task_unit_counts = [
        count_scan_units(task_files, SUPPORTED_FORMATS, SUPPORTED_IMAGE_FORMATS)
        for _task_root, task_files, _task_path, _task_file_ids in tasks
    ]
    progress_total = sum(task_unit_counts)
    progress.start_processing(progress_units)

    # 2. Run thread pool and streaming process (as_completed)
    print(f"[Scanner] Multithread scan pool created (threads: {threads_to_use})")
    log_pool_stats('scan-start')
    
    processed_folders_count = 0
    import json
    import threading
    import datetime
    import re
    from dotenv import load_dotenv

    cursor.execute("SELECT name FROM libraries WHERE id = ?", (library_id,))
    lib_row = cursor.fetchone()
    library_name = lib_row['name'] if lib_row else f"Lib_{library_id}"
    safe_lib_name = re.sub(r'[\\/*?:"<>|]', "", library_name)
    scan_time_str = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    
    scan_temp_file = os.path.join(DB_DIR, f'{safe_lib_name}_{scan_time_str}.jsonl')
    
    # ── [Orphan File Cleanup] ──
    try:
        for f in os.listdir(DB_DIR):
            if f.endswith('.jsonl') and f != os.path.basename(scan_temp_file):
                try:
                    os.remove(os.path.join(DB_DIR, f))
                    print(f"[Scanner] Orphan JSONL removed: {f}")
                except Exception:
                    pass
    except Exception:
        pass

    if os.path.exists(scan_temp_file):
        os.remove(scan_temp_file)
    file_lock = threading.Lock()

    def process_batch(cur, ins_list, upd_list):
        existing = _existing_book_ids(cur, library_id, [d['full_path'] for d in upd_list], lock=True)
        recovered = [d for d in upd_list if canonical_path(d['full_path']) not in existing]
        # Cover/offset-only work has no complete metadata payload; report a
        # missing target rather than manufacturing a sparse replacement book.
        ins_list = list(ins_list) + [d for d in recovered
                                    if not d.get('folder_cover_only') and not d.get('is_offset_only')]
        upd_list = [d for d in upd_list if canonical_path(d['full_path']) in existing]
        # A category move may have transferred ownership during this scan.
        # The path-unique upsert must not pull that row back into this library.
        candidates = [d['full_path'] for d in ins_list]
        existing_targets = _existing_book_ids(cur, library_id, candidates, lock=True)
        foreign_paths = (_existing_book_ids(cur, None, candidates, lock=True, include_legacy=True).keys()
                         - existing_targets.keys())
        ins_list = [d for d in ins_list if canonical_path(d['full_path']) not in foreign_paths]
        if upd_list:
            update_data = []
            folder_cover_update_data = []
            for d in upd_list:
                if d.get('folder_cover_only'):
                    if d.get('cover_image'):
                        folder_cover_update_data.append((
                            d['cover_image'], canonical_path(d['full_path']), int(d['library_id'])
                        ))
                    continue
                if d.get('is_offset_only'):
                    continue
                meta = d['merged_meta']
                score = meta.get('score', 0)
                lib_id_int = int(d['library_id']) if d.get('library_id') is not None else None
                banner_image = d.get('banner_image')
                update_data.append((
                    lib_id_int,
                    _clamp_text(d.get('series_name', ''), _METADATA_FIELD_MAX_LEN['series_name']),
                    _clamp_text(meta.get('title', ''), _METADATA_FIELD_MAX_LEN['metadata_title']),
                    d['cover_image'], d['cover_image'], d['cover_image'],
                    banner_image, banner_image, banner_image,
                    _clamp_text(meta.get('author', ''), _METADATA_FIELD_MAX_LEN['author']),
                    _clamp_text(meta.get('isbn', ''), _METADATA_FIELD_MAX_LEN['isbn']),
                    _clamp_text(meta.get('publisher', ''), _METADATA_FIELD_MAX_LEN['publisher']),
                    meta.get('link',''),
                    score, score, meta.get('summary',''),
                    _clamp_text(meta.get('release_date', ''), _METADATA_FIELD_MAX_LEN['release_date']),
                    _clamp_text(meta.get('genre', ''), _METADATA_FIELD_MAX_LEN['genre']),
                    meta.get('tags',''),
                    _clamp_text(meta.get('books_lv', ''), _METADATA_FIELD_MAX_LEN['books_lv']),
                    _clamp_text(meta.get('publication_status', ''), _METADATA_FIELD_MAX_LEN['publication_status']),
                    _clamp_text(meta.get('cover_artist', ''), _METADATA_FIELD_MAX_LEN['cover_artist']),
                    _clamp_text(meta.get('translator', ''), _METADATA_FIELD_MAX_LEN['translator']),
                    _clamp_text(meta.get('teams', ''), _METADATA_FIELD_MAX_LEN['teams']),
                    _clamp_text(meta.get('locations', ''), _METADATA_FIELD_MAX_LEN['locations']),
                    _clamp_text(meta.get('characters', ''), _METADATA_FIELD_MAX_LEN['characters']),
                    # MariaDB/SQLite bulk upsert SQL also updates document-level
                    # series/number metadata. Keep these five values in the
                    # same order as db_writer_{mariadb,sqlite}.py.
                    meta.get('localized_series', ''),
                    meta.get('document_series_name', ''),
                    meta.get('document_volume_index'),
                    meta.get('document_number'),
                    meta.get('document_volume_count'),
                    d.get('file_mtime', 0.0), d.get('file_size', 0),
                    canonical_path(d['full_path'])
                ))
            if update_data:
                bulk_update_books(cur, update_data, force=force)
            if folder_cover_update_data:
                bulk_update_book_covers(cur, folder_cover_update_data)
            clear_banner_paths = [
                canonical_path(d['full_path'])
                for d in upd_list
                if d.get('clear_banner')
            ]
            if clear_banner_paths:
                clear_book_banners(cur, library_id, clear_banner_paths)
            
        if ins_list:
            insert_data = []
            for d in ins_list:
                meta = d['merged_meta']
                title = d.get('title')
                if not title:
                    title, _ = os.path.splitext(d['filename'])
                lib_id_int = int(d['library_id']) if d.get('library_id') is not None else None
                insert_data.append((
                    lib_id_int,
                    _clamp_text(title, _METADATA_FIELD_MAX_LEN['title']),
                    _clamp_text(meta.get('title', ''), _METADATA_FIELD_MAX_LEN['metadata_title']),
                    _clamp_text(d['series_name'], _METADATA_FIELD_MAX_LEN['series_name']),
                    _clamp_text(meta.get('author', ''), _METADATA_FIELD_MAX_LEN['author']),
                    _clamp_text(meta.get('isbn', ''), _METADATA_FIELD_MAX_LEN['isbn']),
                    canonical_path(d['full_path']), d['file_format'], 100 if d['file_format'] == 'epub' else 0,
                    d['cover_image'],
                    d.get('banner_image'),
                    _clamp_text(meta.get('publisher', ''), _METADATA_FIELD_MAX_LEN['publisher']),
                    meta.get('link',''),
                    meta.get('score',0), meta.get('summary',''),
                    _clamp_text(meta.get('release_date', ''), _METADATA_FIELD_MAX_LEN['release_date']),
                    _clamp_text(meta.get('genre', ''), _METADATA_FIELD_MAX_LEN['genre']),
                    meta.get('tags',''),
                    _clamp_text(meta.get('books_lv', ''), _METADATA_FIELD_MAX_LEN['books_lv']),
                    _clamp_text(meta.get('publication_status', ''), _METADATA_FIELD_MAX_LEN['publication_status']),
                    _clamp_text(meta.get('cover_artist', ''), _METADATA_FIELD_MAX_LEN['cover_artist']),
                    _clamp_text(meta.get('translator', ''), _METADATA_FIELD_MAX_LEN['translator']),
                    _clamp_text(meta.get('teams', ''), _METADATA_FIELD_MAX_LEN['teams']),
                    _clamp_text(meta.get('locations', ''), _METADATA_FIELD_MAX_LEN['locations']),
                    _clamp_text(meta.get('characters', ''), _METADATA_FIELD_MAX_LEN['characters']),
                    meta.get('localized_series', ''),
                    meta.get('document_series_name', ''),
                    meta.get('document_volume_index'),
                    meta.get('document_number'),
                    meta.get('document_volume_count'),
                    d.get('file_mtime', 0.0), d.get('file_size', 0)
                ))
            bulk_insert_books(cur, insert_data)

        checked_paths = [
            canonical_path(item['full_path']) for item in ins_list
        ] + [
            canonical_path(item['full_path']) for item in upd_list
            if not item.get('folder_cover_only') and not item.get('is_offset_only')
        ]
        for start in range(0, len(checked_paths), 900):
            chunk = checked_paths[start:start + 900]
            placeholders = ','.join(['?'] * len(chunk))
            cur.execute(
                f"UPDATE books SET metadata_title_checked = 1 "
                f"WHERE library_id = ? AND file_path IN ({placeholders})",
                (library_id, *chunk),
            )

        # A failed reread of an already indexed file must stay eligible after
        # its new mtime/size are committed. Skipped and cover-only rows have
        # no metadata result and keep their last confirmed version.
        version_paths = {}
        for item in ins_list + upd_list:
            version = item.get('embedded_version')
            if version is not None:
                version_paths.setdefault(version, []).append(canonical_path(item['full_path']))
        for version, paths in version_paths.items():
            for start in range(0, len(paths), 900):
                chunk = paths[start:start + 900]
                placeholders = ','.join(['?'] * len(chunk))
                cur.execute(
                    f"UPDATE books SET embedded_metadata_version = ? "
                    f"WHERE library_id = ? AND file_path IN ({placeholders})",
                    (version, library_id, *chunk),
                )

        all_paths = [canonical_path(d['full_path']) for d in ins_list + upd_list]
        if all_paths:
            path_to_id = _existing_book_ids(cur, library_id, all_paths)
            from services.scan_delivery import current
            run = current()
            if run is not None:
                new_ids = [path_to_id[path] for path in (canonical_path(d['full_path']) for d in ins_list)
                           if path in path_to_id and path not in existing_targets]
                run.add(cur, library_id, new_ids, new=True)
                if path_scope or not force:
                    run.add(cur, library_id, set(path_to_id.values()).difference(new_ids))
            db_books.update(path_to_id)
            # Bulk metadata writers restore is_deleted but do not clear the
            # old trash timestamp. Complete restoration for every saved row.
            persisted_paths = list(path_to_id)
            for start in range(0, len(persisted_paths), 900):
                chunk = persisted_paths[start:start + 900]
                placeholders = ','.join('?' for _ in chunk)
                cur.execute(
                    f'UPDATE books SET is_deleted = 0, deleted_at = NULL '
                    f'WHERE library_id = ? AND file_path IN ({placeholders})',
                    (library_id, *chunk))
            
            offsets_to_save = []
            for d in upd_list + ins_list:
                if d.get('offsets_data'):
                    bid = path_to_id.get(canonical_path(d['full_path']))
                    if bid:
                        for off in d['offsets_data']:
                            offsets_to_save.append((bid, *off))
                            
            if offsets_to_save:
                bulk_save_book_offsets(cur, offsets_to_save)

    pending_inserts = []
    pending_updates = []
    pending_folders = []
    detected_new_books = []
    folder_processing_errors = []
    processed_file_paths = set()
    db_write_missing = set()

    def unpersisted(items):
        existing = _existing_book_ids(cursor, library_id, [d['full_path'] for d in items])
        return [d for d in items if canonical_path(d['full_path']) not in existing]

    def flush_pending_data(is_final=False):
        if not pending_inserts and not pending_updates and not pending_folders:
            print(f"[Scanner-DB] Flush skipped: 0 pending items (is_final={is_final})")
            return True

        max_attempts = 20 if is_final else 15
        lock_timeout = 10.0 if is_final else 5.0
        for attempt in range(1, max_attempts + 1):
            gate_token = None
            try:
                from utils.redis_helper import redis_acquire_lock, redis_release_lock

                gate_token = redis_acquire_lock(f"lock:db_write:{db_type}", ttl=90, wait_timeout=lock_timeout)
                if not gate_token:
                    wait_sec = min(4.0, 0.25 * (2 ** (attempt - 1)))
                    print(
                        f"[Scanner-DB] DB write gate busy (attempt {attempt}/{max_attempts}, is_final={is_final}) "
                        f"db={db_type} ins={len(pending_inserts)} upd={len(pending_updates)} folders={len(pending_folders)} "
                        f"Retrying in {wait_sec:.2f}s..."
                    )
                    time.sleep(wait_sec)
                    continue

                print(
                    f"[Scanner-DB] Flush start (attempt {attempt}/{max_attempts}, is_final={is_final}) "
                    f"ins={len(pending_inserts)} upd={len(pending_updates)} folders={len(pending_folders)}"
                )
                # End MariaDB REPEATABLE READ's old snapshot before deciding
                # whether an UPDATE target still exists.
                conn.commit()
                # 1. DB Bulk Update
                if pending_inserts or pending_updates:
                    process_batch(cursor, pending_inserts, pending_updates)

                # 2. Scanner Progress Update
                # 부분 경로 스캔이 전체 라이브러리의 재개 상태를 오염시키지
                # 않도록 공유 체크포인트는 전체 스캔에서만 기록한다.
                for pf in pending_folders:
                    # Partial scans must not create shared library checkpoints:
                    # that state belongs to a resumable full-library scan.
                    if use_library_scan_checkpoints:
                        cursor.execute("INSERT OR IGNORE INTO scanner_progress (library_id, folder_path) VALUES (?, ?)", (str(library_id), pf['root']))
                    if pf.get('dir_mtime') is not None:
                        cursor.execute("INSERT OR REPLACE INTO folder_mtimes (folder_path, dir_mtime, meta_mtime) VALUES (?, ?, ?)", (pf['root'], pf['dir_mtime'], pf['meta_mtime']))

                # 3. Commit ALL at once (Atomic Transaction), unless a category delete or
                # move took the library meanwhile.
                require_library_writable(cursor, library_id)
                if not _commit_with_retry(conn, 'flush-pending'):
                    raise RuntimeError('Scanner batch commit failed')
                items = pending_inserts + pending_updates
                retry_items = unpersisted(items)
                if retry_items:
                    process_batch(cursor, [], retry_items)
                    require_library_writable(cursor, library_id)
                    if not _commit_with_retry(conn, 'flush-pending-recover'):
                        raise RuntimeError('Scanner recovery commit failed')
                    missing = unpersisted(retry_items)
                else:
                    missing = []
                missing_paths = {canonical_path(d['full_path']) for d in missing}
                db_write_missing.difference_update(canonical_path(d['full_path']) for d in items)
                db_write_missing.update(missing_paths)
                processed_file_paths.update(
                    canonical_path(d['full_path']) for d in items
                    if canonical_path(d['full_path']) not in missing_paths)
                conn.commit()
                time.sleep(0.05)

                # 4. Append to JSONL log
                if pending_inserts or pending_updates:
                    with file_lock:
                        with open(scan_temp_file, 'a', encoding='utf-8') as f:
                            for item in pending_inserts:
                                f.write(json.dumps(item, ensure_ascii=False) + '\n')
                            for item in pending_updates:
                                f.write(json.dumps(item, ensure_ascii=False) + '\n')

                pending_inserts.clear()
                pending_updates.clear()
                pending_folders.clear()
                print(
                    f"[Scanner-DB] Flush success (attempt {attempt}/{max_attempts}, is_final={is_final}) "
                    f"remaining_ins={len(pending_inserts)} remaining_upd={len(pending_updates)} remaining_folders={len(pending_folders)}"
                )

                # 5. WAL checkpoint (PASSIVE) for SQLite mode only
                if hasattr(conn, 'execute') and not hasattr(conn, '_cursor'):
                    try:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                    except Exception:
                        pass

                return True
            except LibraryNotWritable:
                # Nothing of this batch is written; the whole scan stops.
                library_closed.append(True)
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                if _is_db_locked_error(e) and attempt < max_attempts:
                    wait_sec = min(4.0, 0.25 * (2 ** (attempt - 1)))
                    print(
                        f"[Scanner-DB] Flush locked (attempt {attempt}/{max_attempts}, is_final={is_final}) "
                        f"ins={len(pending_inserts)} upd={len(pending_updates)} folders={len(pending_folders)} "
                        f"Retrying in {wait_sec:.2f}s..."
                    )
                    time.sleep(wait_sec)
                    continue
                print(
                    f"[Scanner ERROR] Flush failed after attempt {attempt}/{max_attempts}: {e} "
                    f"ins={len(pending_inserts)} upd={len(pending_updates)} folders={len(pending_folders)}"
                )
                if not is_final:
                    # 락 경합이 아닌 영구적 오류(예: "Data too long for column ..." 같은
                    # 데이터 오류)는 아무리 다음 체크포인트로 미뤄도 절대 저절로 풀리지
                    # 않는다. 예전에는 이런 경우도 "락 경합" 문구로 잘못 로그하고 그냥
                    # pending 버퍼를 비우지 않은 채 True(성공)를 반환해버려서, 같은 배치가
                    # 다음 체크포인트마다 같은 이유로 계속 실패를 반복하면서도 겉으로는 정상
                    # 진행되는 것처럼 보이는 문제가 있었다(그 시점 이후 신규/변경 도서가
                    # 전부 조용히 DB에 반영 안 됨 — 스캔 하나 전체가 사실상 죽어버림).
                    # 이제는 이 배치만 명시적으로 버려서 그 오염이 이후 배치까지 전파되지
                    # 않게 하고, 로그도 실제 원인 그대로 남긴 뒤 스캔 자체는 계속 진행한다
                    # (한 폴더의 데이터 문제로 라이브러리 전체 스캔을 중단시키지 않기 위해).
                    dropped_ins, dropped_upd, dropped_folders = len(pending_inserts), len(pending_updates), len(pending_folders)
                    for item in pending_inserts + pending_updates:
                        library_errors.append({'file_path': item['full_path'],
                                               'error_type': 'DBWriteError', 'message': str(e)})
                    if path_scope:
                        return False
                    pending_inserts.clear()
                    pending_updates.clear()
                    pending_folders.clear()
                    print(
                        f"[Scanner ERROR] Non-retryable flush failure — dropping this batch "
                        f"({dropped_ins} ins, {dropped_upd} upd, {dropped_folders} folders) and continuing scan. "
                        f"Affected files were NOT saved to the DB this run: {e}"
                    )
                    return True
                return False
            finally:
                if gate_token:
                    try:
                        redis_release_lock(f"lock:db_write:{db_type}", gate_token)
                    except Exception:
                        pass

        if not is_final:
            print(
                f"[Scanner-DB] ⚠️ Mid-scan flush deferred due to lock contention after {max_attempts} attempts. "
                f"Holding pending items ({len(pending_inserts)} ins, {len(pending_updates)} upd, {len(pending_folders)} folders) for next checkpoint."
            )
            return True

        return False

    def cleanup_jsonl_file():
        load_dotenv()
        if str(os.getenv('SCAN_JSONL_REMOVE', 'true')).strip().lower() == 'false':
            try:
                log_jsonl_dir = os.path.join(MEDIA_SERVER_DIR, 'logs', 'jsonl')
                os.makedirs(log_jsonl_dir, exist_ok=True)
                import shutil
                if os.path.exists(scan_temp_file):
                    shutil.move(scan_temp_file, os.path.join(log_jsonl_dir, os.path.basename(scan_temp_file)))
                    print(f"[Scanner] JSONL debug file saved to: {os.path.join(log_jsonl_dir, os.path.basename(scan_temp_file))}")
            except Exception as e:
                print(f"[Scanner ERROR] Failed to move JSONL file: {e}")
        else:
            try:
                if os.path.exists(scan_temp_file):
                    os.remove(scan_temp_file)
            except Exception:
                pass

    progress_lock = threading.Lock()
    completed_by_task = [0] * len(tasks)
    completed_items = 0

    def make_task_progress_callback(task_index):
        if not callable(progress_callback):
            return None

        def _task_progress(event, current=None):
            nonlocal completed_items
            with progress_lock:
                if event == 'item_done' and completed_by_task[task_index] < task_unit_counts[task_index]:
                    completed_by_task[task_index] += 1
                    completed_items += 1
                completed = completed_items
            report_progress(
                'process', event=event, completed=completed,
                total=progress_total, current=current
            )
        return _task_progress

    def finish_task_progress(task_index, current):
        nonlocal completed_items
        if not callable(progress_callback):
            return
        with progress_lock:
            remaining = max(0, task_unit_counts[task_index] - completed_by_task[task_index])
            completed_by_task[task_index] += remaining
            completed_items += remaining
            completed = completed_items
        report_progress(
            'process', event='folder_done', completed=completed,
            total=progress_total, current=current
        )

    with ThreadPoolExecutor(max_workers=threads_to_use) as executor:
        futures = {}
        future_task_indexes = {}
        for task_index, (root, files, t_path, file_ids) in enumerate(tasks):
            future = executor.submit(
                process_folder_task, root, files, force, db_meta_full, db_offsets_cached,
                db_folder_mtimes, is_remote, library_id, db_files_cache, t_path, file_ids,
                db_type, db_books, cancel_checker=cancellation_requested,
                use_folder_cover=use_folder_cover, db_cover_images=db_cover_images,
                progress_callback=make_task_progress_callback(task_index),
                db_metadata_title_unchecked=db_metadata_title_unchecked,
                db_embedded_metadata_outdated=db_embedded_metadata_outdated,
                db_comicinfo_rating_outdated=db_comicinfo_rating_outdated,
                verified_sparse_archives=verified_sparse_archives,
            )
            futures[future] = root
            future_task_indexes[future] = task_index

        def cancel_queued_futures():
            """Prevent already-submitted but not-yet-started folders from running."""
            for pending_future in futures:
                try:
                    pending_future.cancel()
                except Exception:
                    pass
        
        for fut in as_completed(futures):
            if cancellation_requested():
                print("[Scanner] ⚠️ 스캔 중단 요청이 감지되었습니다. 현재까지의 변경점만 DB에 쓰고 마감합니다.")
                cancel_queued_futures()
                if cancel_event is not None:
                    try:
                        cancel_event.set()
                    except Exception:
                        pass
                if not flush_pending_data():
                    raise RuntimeError('Scanner flush failed while processing cancel request.')
                cursor.execute("UPDATE libraries SET scan_status = 'ready' WHERE id = ?", (library_id,))
                from services.scan_delivery import current
                run = current()
                if run is not None:
                    run.finish(cursor, cancelled=not stop_requested)
                _commit_with_retry(conn, 'cancel-status-update')
                if run is not None:
                    run.finished = True
                conn.close()
                cleanup_jsonl_file()
                return
            root_folder = futures[fut]
            task_index = future_task_indexes[fut]
            try:
                res = fut.result()

                if not res:
                    # process_folder_task()가 None을 반환하는 것은 예외가 아니라
                    # "Ultra-fast skip" 등으로 처리할 변경점이 없다는 정상 조기 종료다.
                    processed_folders_count += 1
                    finish_task_progress(task_index, root_folder)
                    continue

                dir_mtime = res.get('dir_mtime')
                meta_mtime = res.get('meta_mtime')
                merged_meta = res['merged_meta']
                failed_embedded = {error['file_path'] for error in res.get('errors', ())
                                   if error.get('error_type') == 'EmbeddedMetadataRead'}
                processed_file_paths.add(canonical_path(root_folder))
                if 'errors' in res and res['errors']:
                    library_errors.extend(res['errors'])

                batch_item_count = 0
                for item in res['results']:
                    full_path = item['full_path']
                    old_banner_image = db_banner_images.get(canonical_path(full_path))
                    banner_image = item.get('banner_image')
                    clear_banner = bool(item.get('clear_banner'))
                    # 책 파일은 그대로여도 배너 원본이 변경/삭제됐으면 일반 스캔에서
                    # 해당 책의 DB 배너만 갱신하거나 지운다.
                    banner_only_update = bool(
                        full_path in db_books
                        and (
                            clear_banner
                            or (banner_image and banner_image != old_banner_image)
                        )
                    )
                    folder_cover_only_update = bool(
                        item.get('folder_cover_only') and full_path in db_books and not banner_only_update
                    )
                    if item['skip'] and not banner_only_update and not folder_cover_only_update:
                        continue

                    filename = item['filename']
                    file_format = item['file_format']
                    series_name = item['series_name']
                    title = item.get('title')
                    cover_image = item['cover_image']
                    offsets_data = item['offsets_data']
                    is_offset_only = item.get('offset_only', False)
                    # Archive-embedded metadata (ComicInfo.xml) is per volume,
                    # while folder sidecars are shared.  Prefer the per-item
                    # result when the scanner supplied one, with the folder
                    # metadata as a backwards-compatible fallback.
                    item_metadata = item.get('merged_meta') or merged_meta
                    embedded_version = None
                    if not item['skip'] and not is_offset_only and not folder_cover_only_update:
                        if item.get('embedded_metadata_checked'):
                            embedded_version = CURRENT_EMBEDDED_METADATA_VERSION
                        elif full_path in failed_embedded:
                            embedded_version = 0

                    if full_path in db_books:
                        if banner_only_update:
                            if old_banner_image:
                                banner_cache_cleanup_candidates.add(old_banner_image)
                            if banner_image and banner_image != old_banner_image:
                                # 잠금으로 기존 참조가 유지되면 새로 만든 파일은
                                # 최종 참조 검사 후에만 안전하게 정리한다.
                                banner_cache_cleanup_candidates.add(banner_image)
                        pending_updates.append({
                            "embedded_version": embedded_version,
                            "action": "update", "library_id": library_id, "is_offset_only": is_offset_only, "folder_cover_only": folder_cover_only_update, "full_path": full_path,
                            "cover_image": cover_image, "banner_image": banner_image, "clear_banner": clear_banner, "merged_meta": {} if folder_cover_only_update else item_metadata, "offsets_data": offsets_data,
                            "filename": filename, "file_format": file_format, "title": title,
                            "series_name": series_name, "file_mtime": item.get('file_mtime', 0.0), "file_size": item.get('file_size', 0)
                        })
                    else:
                        pending_inserts.append({
                            "embedded_version": embedded_version,
                            "action": "insert", "library_id": library_id, "full_path": full_path,
                            "filename": filename, "file_format": file_format, "series_name": series_name,
                            "title": title,
                            "cover_image": cover_image, "banner_image": banner_image, "merged_meta": item_metadata, "offsets_data": offsets_data,
                            "file_mtime": item.get('file_mtime', 0.0), "file_size": item.get('file_size', 0)
                        })
                        detected_new_books.append({
                            'title': title or os.path.splitext(filename)[0],
                            'file_path': full_path,
                            'series_name': series_name,
                            'author': (item_metadata.get('author') if isinstance(item_metadata, dict) else '') or '',
                            'publisher': (item_metadata.get('publisher') if isinstance(item_metadata, dict) else '') or '',
                            'format': file_format,
                        })
                        print(f"[Scanner-Process] Found new book: {filename} (Series: {series_name})")
                    batch_item_count += 1

                if batch_item_count > 0:
                    # ── [GIL Throttling] ──
                    time.sleep(0.01 * min(batch_item_count, 5))

                del res

                # 락 경쟁 최소화 최적화: 폴더의 수정 시간(mtime)이 DB 캐시와 완전히 일치하고,
                # 해당 폴더 내에서 새로 추가되거나 변경된 도서(ins/upd)가 전혀 없다면
                # 불필요한 folder_mtimes 갱신 및 scanner_progress DB 쓰기를 건너뜁니다.
                has_actual_changes = (batch_item_count > 0)
                cached_mtimes = db_folder_mtimes.get(root_folder)
                mtimes_match = False
                if cached_mtimes:
                    cached_dir_mtime, cached_meta_mtime = cached_mtimes
                    if cached_dir_mtime == dir_mtime and cached_meta_mtime == meta_mtime:
                        mtimes_match = True
                
                if has_actual_changes or not mtimes_match:
                    pending_folders.append({
                        'root': root_folder,
                        'dir_mtime': dir_mtime,
                        'meta_mtime': meta_mtime
                    })
                
                processed_folders_count += 1

            except Exception as e:
                print(f"[Scanner-DEBUG-Pool] ❌ Folder '{root_folder}' processing exception: {e}")
                folder_processing_errors.append({
                    'file_path': root_folder,
                    'error_type': 'FolderProcessingError',
                    'message': str(e)
                })
                if path_scope:
                    # 부분 경로 스캔(scan-path)은 대상 폴더 처리 실패를 삼키지 않고
                    # 상위로 전달해 API가 성공 응답을 반환하지 않도록 한다.
                    raise RuntimeError(f"부분 경로 스캔 실패: {folder_processing_errors}") from e
                finish_task_progress(task_index, root_folder)
                continue

            finish_task_progress(task_index, root_folder)

            if processed_folders_count % 20 == 0:
                log_pool_stats(f'progress-{processed_folders_count}')
            
            # Hybrid Flush Trigger
            if (len(pending_inserts) + len(pending_updates) >= 100) or len(pending_folders) >= 50:
                if not flush_pending_data():
                    raise RuntimeError('Scanner flush failed due to persistent DB contention.')

            if processed_folders_count % 50 == 0:
                gc.collect()

            # Detect manual cancel (abort) request and exit
            # [버그수정] 장기 conn은 WAL 스냅샷 격리로 인해 다른 세션의 COMMIT을 읽지 못함.
            # 취소 상태 확인만 독립 커넥션으로 조회하여 항상 최신 상태를 반영한다.
            if processed_folders_count % 3 == 0:
                is_cancelled = False
                _cancel_conn = None
                try:
                    # 중단 표시(libraries.scan_status)는 카테고리가 속한 DB에, 큐(scanner_tasks)는 general에 있다.
                    _status_conn = database.get_connection(db_type)
                    try:
                        _status_cur = _status_conn.cursor()
                        _status_cur.execute("SELECT scan_status FROM libraries WHERE id = ?", (library_id,))
                        status_row = _status_cur.fetchone()
                        if status_row and status_row['scan_status'] == 'cancelling':
                            is_cancelled = True
                    finally:
                        try:
                            _status_conn.close()
                        except Exception:
                            pass

                    if not is_cancelled:
                        _cancel_conn = database.get_connection('general')
                        _cancel_cur = _cancel_conn.cursor()
                        task_key = f"library_scan_{db_type}_{library_id}"
                        _cancel_cur.execute("SELECT status FROM scanner_tasks WHERE task_key = ? AND status = 'cancelled'", (task_key,))
                        if _cancel_cur.fetchone():
                            is_cancelled = True
                except Exception as _e:
                    print(f"[Scanner-Cancel] ⚠️ 취소 상태 확인 중 오류 (무시하고 계속 진행): {_e}")
                finally:
                    if _cancel_conn:
                        try:
                            _cancel_conn.close()
                        except Exception:
                            pass

                if is_cancelled:
                    print(f"[Scanner-Cancel] 🛑 Safely aborting scan due to user cancel request. (Completed folders: {processed_folders_count} folders)")
                    if cancel_event is not None:
                        try:
                            cancel_event.set()
                        except Exception:
                            pass
                    cancel_queued_futures()
                    log_pool_stats('cancel-abort')
                    if not flush_pending_data():
                        raise RuntimeError('Scanner flush failed while processing cancel request.')
                    cursor.execute("UPDATE libraries SET scan_status = 'ready' WHERE id = ?", (library_id,))
                    from services.scan_delivery import current
                    run = current()
                    if run is not None:
                        run.finish(cursor, cancelled=not stop_requested)
                    _commit_with_retry(conn, 'cancel-status-update')
                    if run is not None:
                        run.finished = True
                    conn.close()
                    cleanup_jsonl_file()
                    return

            # Self-exit for real-time OOM prevention
            if check_memory_exceeded(db_type=db_type):
                print(f"[Scanner-Memory] 🛑 Emergency pause due to memory limit. (Progress: {processed_folders_count} folders applied)")
                log_pool_stats('memory-emergency')
                if not flush_pending_data():
                    raise RuntimeError('Scanner flush failed during memory emergency handling.')
                try:
                    task_key = f"library_scan_{db_type}_{library_id}"
                    _exit_conn = database.get_connection('general')
                    _exit_cur = _exit_conn.cursor()
                    _exit_cur.execute(
                        "UPDATE scanner_tasks SET status = 'exit_pending', stage = 'Paused due to memory limit (Auto-Resuming...)' WHERE task_key = ? AND status = 'running'",
                        (task_key,)
                    )
                    _exit_conn.commit()
                    _exit_conn.close()
                except Exception as _ex_err:
                    print(f"[Scanner-Memory Warning] Failed to update task exit status: {_ex_err}")
                try:
                    conn.close()
                except Exception:
                    pass
                cleanup_jsonl_file()
                worker_script = os.path.join(MEDIA_SERVER_DIR, 'tools', 'scanner_worker.py')
                print(f"[Scanner-Memory] Restarting worker process for auto-resume: {worker_script}", flush=True)
                os.execv(sys.executable, [sys.executable, worker_script])

        # Final flush for any remaining data at the end of the loop
        print(
            f"[Scanner-DB] Final flush begin db={db_type} library_id={library_id} "
            f"pending_ins={len(pending_inserts)} pending_upd={len(pending_updates)} pending_folders={len(pending_folders)}"
        )
        if not flush_pending_data(is_final=True):
            raise RuntimeError('Scanner final flush failed due to persistent DB contention.')
        print(f"[Scanner-DB] Final flush done db={db_type} library_id={library_id}")
        log_pool_stats('scan-final-flush')
        cleanup_jsonl_file()

    if result_summary is not None:
        result_summary['new_books'] = len(detected_new_books)
    for missing_path in sorted(db_write_missing):
        library_errors.append({'file_path': missing_path, 'error_type': 'DBWriteInvariantError',
                               'message': 'Book row missing after scanner write and recovery'})
    if db_write_missing and path_scope:
        _record_scan_problems(
            db_type, library_id, library_errors=library_errors, trashed_paths=set(), db_books=db_books,
            found_file_paths=found_file_paths, processed_paths=set(), scope_paths=[path_scope], held='incomplete')
        raise RuntimeError(f'Partial scan DB registration failed: {sorted(db_write_missing)}')

    # 3. Real-time deletion monitoring: Remove book info disappeared from file system
    if not _commit_with_retry(conn, 'pre-deletion-gate'):
        raise RuntimeError('Scanner pre-deletion commit failed')
    # Discard stale ownership after category/path moves before trash handling.
    current_books = _existing_book_ids(cursor, library_id, db_books, lock=True)
    db_books = {p: bid for p, bid in db_books.items() if current_books.get(p) == bid}
    deleted_paths = set(deleted_paths).intersection(db_books)
    deletion_ok, deletion_held, newly_missing_paths = False, 'incomplete', set()
    if allow_missing and not traversal_errors:
        from services import scan_problem_service
        deletion_ok, deletion_held, newly_missing_paths = scan_problem_service.gate_deletions(
            cursor, db_type, library_id, deleted_paths, db_books, target_paths, len(found_file_paths))
    trashed_paths = set(newly_missing_paths) if deletion_ok else set()
    print(f"[Scanner-DB] Deletion sync begin db={db_type} library_id={library_id} held={deletion_held}")
    missing_options = {} if allow_missing else {'allow_missing': False}
    if not handle_deleted_books(cursor, db_books, deleted_paths if deletion_ok else set(), target_paths, found_file_paths, **missing_options):
        print(f"[Scanner-DB] Deletion sync aborted db={db_type} library_id={library_id}")
        conn.close()
        return
    print(f"[Scanner-DB] Deletion sync done db={db_type} library_id={library_id}")

    # DB 변경을 확정한 뒤 현재 어떤 도서에서도 참조하지 않는 생성 배너만
    # 제거한다. 다른 권이나 성인/일반 DB가 같은 파일을 참조하면 보존한다.
    _ensure_library_writable(conn, cursor, library_id)
    if not _commit_with_retry(conn, 'scan-deletion-sync'):
        raise RuntimeError('Scanner deletion commit failed')
    if banner_cache_cleanup_candidates:
        try:
            referenced_banner_images = set()
            reference_check_complete = True
            for reference_db_type in ('general', 'adult'):
                reference_conn = None
                reference_cursor = cursor
                try:
                    if reference_db_type != db_type:
                        reference_conn = database.get_connection(reference_db_type)
                        reference_cursor = reference_conn.cursor()
                    reference_cursor.execute(
                        """
                        SELECT banner_image FROM books
                        WHERE library_id = ? AND banner_image IS NOT NULL AND banner_image != ''
                        """,
                        (library_id,),
                    )
                    referenced_banner_images.update(
                        row['banner_image'] for row in reference_cursor.fetchall()
                        if row['banner_image']
                    )
                except Exception as reference_error:
                    # 확인에 실패하면 삭제하지 않는 쪽으로 안전하게 처리한다.
                    reference_check_complete = False
                    print(f"[Scanner-Cleanup WARNING] Could not verify {reference_db_type} banner references: {reference_error}")
                    break
                finally:
                    if reference_conn:
                        try:
                            reference_conn.close()
                        except Exception:
                            pass
            if reference_check_complete:
                cleanup_unreferenced_generated_banners(
                    banner_cache_cleanup_candidates,
                    referenced_banner_images,
                    library_id,
                )
        except Exception as cleanup_error:
            print(f"[Scanner-Cleanup WARNING] Banner cache cleanup skipped: {cleanup_error}")

    # Initialize checkpoint of library upon successful completion
    # path_scope가 있는 부분 스캔(scan-path)은 전체 라이브러리의 scanner_progress/scan_status를
    # 건드리지 않는다. 동시에 전체 스캔이 진행 중일 때 부분 스캔이 먼저 끝나면서
    # 전체 스캔의 진행 상태(scanning)와 진행 목록을 지워버리는 것을 방지하기 위함이다.
    from services.scan_delivery import current
    run = current()

    def finish_delivery():
        if cancellation_requested():
            if run is not None:
                run.finish(cursor, cancelled=not stop_requested)
            return False
        if run is not None:
            if force and not path_scope and not detected_new_books:
                run.completed_library(cursor, library_id)
            elif force and path_scope and not detected_new_books:
                run.add(cursor, library_id, (db_books[path] for path in found_file_paths if path in db_books))
            run.finish(cursor)
        return True

    if path_scope:
        completed = finish_delivery()
        _ensure_library_writable(conn, cursor, library_id)
        conn.commit()
        print(f"[Scanner-DB] scan-end-cleanup skipped (partial path_scope scan) db={db_type} library_id={library_id}")
    else:
        print(f"[Scanner-DB] scan-end-cleanup commit begin db={db_type} library_id={library_id}")
        end_gate_token = None
        try:
            from utils.redis_helper import redis_acquire_lock, redis_release_lock

            end_gate_token = redis_acquire_lock(f"lock:db_write:{db_type}", ttl=90, wait_timeout=5.0)
            if not end_gate_token:
                raise RuntimeError(f"scan-end-cleanup db write gate busy for db_type={db_type}")
            cursor.execute("DELETE FROM scanner_progress WHERE library_id = ?", (str(library_id),))
            from utils.time_helper import scan_completion_times
            end_str, end_iso = scan_completion_times()
            cursor.execute("""
                UPDATE libraries
                SET scan_status = 'ready',
                    last_scanned_at = ?,
                    last_scanned_at_iso = ?
                WHERE id = ?
            """, (end_str, end_iso, library_id))
            completed = finish_delivery()
            _ensure_library_writable(conn, cursor, library_id)
            if not _commit_with_retry(conn, 'scan-end-cleanup'):
                raise RuntimeError('Scanner completion commit failed')
        finally:
            if end_gate_token:
                try:
                    redis_release_lock(f"lock:db_write:{db_type}", end_gate_token)
                except Exception:
                    pass
        print(f"[Scanner-DB] scan-end-cleanup commit done db={db_type} library_id={library_id}")
    if run is not None:
        run.finished = True
    if not completed:
        conn.close()
        return
    detected_new_book_ids = []
    if detected_new_books:
        try:
            detected_new_book_ids = _lookup_detected_book_ids(
                cursor, library_id, detected_new_books)
        except Exception as lookup_error:
            print(f"[Scanner-PluginHook] New scanned book ID lookup failed: {lookup_error}")
    conn.close()
    log_pool_stats('scan-end')
    gc.collect()

    # Save scan result error reports
    if folder_processing_errors:
        library_errors.extend(folder_processing_errors)
    _record_scan_problems(
        db_type, library_id, library_errors=library_errors, trashed_paths=trashed_paths, db_books=db_books,
        found_file_paths=found_file_paths, processed_paths=processed_file_paths,
        scope_paths=[path_scope] if path_scope else target_paths,
        # A successful subtree cannot clear a library-wide root alert. 'root'
        # retains that alert while still reconciling found files in this scope.
        held=('root' if path_scope and deletion_held != 'incomplete' else deletion_held))
    report_file = None
    if library_errors:
        try:
            from utils.report_helper import save_scan_report
            report_file = save_scan_report(library_id, library_errors, db_type=db_type)
        except Exception as report_err:
            print(f"[Scanner ERROR] Scan report save failed: {report_err}")
    if result_summary is not None:
        result_summary.update(new_books=len(detected_new_books), errors=len(library_errors), report_file=report_file)

    if detected_new_books:
        def _async_event_worker(books, target_db, lib_id, lib_name):
            try:
                sample = [b['title'] for b in books[:10]]
                event_payload = {
                    'db_type': target_db,
                    'library_id': lib_id,
                    'library_name': lib_name,
                    'new_books_count': len(books),
                    'sample_titles': sample,
                }
                try:
                    dispatch_webhook_event('scan.new_books_detected', event_payload)
                except Exception as hook_err:
                    print(f"[Scanner-Webhook] dispatch failed: {hook_err}")

                # 커뮤니티 표준 이벤트: book.new (신규 도서별 개별 발행)
                try:
                    for book in books:
                        metadata = {
                            'type': 'book',
                            'format': (book.get('format') or '').lower(),
                            'title': book.get('title') or '',
                            'author': book.get('author') or '',
                            'publisher': book.get('publisher') or '',
                            'series': book.get('series_name') or None,
                            'seriesIndex': None,
                            'progress': 0,
                            'totalPages': None,
                            'currentLocation': None,
                            'addedAt': int(time.time()),
                        }
                        payload = build_book_event_payload('book.new', metadata=metadata, user=False)
                        dispatch_standard_book_event(payload)
                except Exception as hook_err:
                    print(f"[Scanner-Webhook] standard book.new dispatch failed: {hook_err}")

                _dispatch_new_books_to_plugin_hooks(target_db, event_payload)
            except Exception as async_err:
                print(f"[Scanner-AsyncEvent ERROR] Failed to dispatch scan events: {async_err}")

        dispatch_thread = threading.Thread(
            target=_async_event_worker,
            args=(detected_new_books, db_type, library_id, library_name),
            daemon=True
        )
        dispatch_thread.start()

    # A scan can update existing rows without detecting a new file.  Give
    # plugins a completion hook so they can retry work that was deferred or
    # failed during an earlier scan (for example automatic metadata collection).
    completion_payload = {
        'db_type': db_type,
        'library_id': library_id,
        'library_name': library_name,
        'new_books_count': len(detected_new_books),
        'sample_titles': [book['title'] for book in detected_new_books[:10]],
        'force_rescan': bool(force),
        'scan_scope': 'series' if path_scope else 'library',
    }
    if path_scope:
        completion_payload['scan_path'] = str(path_scope)
    if detected_new_books:
        # A failed ID lookup must not turn a known new-book event into a
        # library-wide collection. Older count-only clients are still supported.
        completion_payload['book_ids'] = detected_new_book_ids
    elif path_scope:
        completion_payload['book_ids'] = sorted(
            db_books[path] for path in found_file_paths if path in db_books)
    if run is not None:
        completion_payload['_rabbit_durable_delivery'] = True
    _queue_scan_completed_plugin_hook(db_type, completion_payload)


def _scan_library_covers_only_internal(conn, db_path, library_id, physical_path, target_paths, db_type):
    cursor = conn.cursor()
    _require_open_library(cursor, library_id)
    use_folder_cover = False
    try:
        cursor.execute("SELECT COALESCE(use_folder_cover, 0) AS use_folder_cover FROM libraries WHERE id = ?", (library_id,))
        library_row = cursor.fetchone()
        if library_row:
            try:
                use_folder_cover = bool(int(library_row['use_folder_cover'] or 0))
            except (KeyError, TypeError, IndexError):
                use_folder_cover = bool(int(library_row[0] or 0))
    except Exception as e:
        print(f"[Scanner-Covers] Library shared-cover option lookup failed; using default off: {e}")

    cursor.execute("""
        SELECT id, file_path, series_name, cover_image,
               COALESCE(metadata_locked, 0) AS metadata_locked
        FROM books WHERE library_id = ?
    """, (library_id,))
    rows = cursor.fetchall()
    
    if not rows:
        print(f"[Scanner-Covers] No books to scan.")
        return

    is_remote = any(is_remote_path(p) for p in target_paths)

    # Group by folder (share first successful cover in folder as shared_cover_image)
    from collections import defaultdict
    from utils.sort_helper import natural_sort_key
    
    folder_groups = defaultdict(list)
    for row in rows:
        parent_dir = os.path.dirname(row['file_path'])
        folder_groups[parent_dir].append(row)
    
    # Sort files in each folder by title
    for parent_dir in folder_groups:
        folder_groups[parent_dir].sort(key=lambda r: natural_sort_key(r['file_path']))

    print(f"[Scanner-Covers] Folder-level cover extraction started (total {len(folder_groups)} folders, {len(rows)} books)")
    
    all_results = []
    with ThreadPoolExecutor(max_workers=MAX_SCANNER_THREADS) as executor:
        futures = {
            executor.submit(process_folder_covers, parent_dir, folder_rows, is_remote, library_id, use_folder_cover): parent_dir
            for parent_dir, folder_rows in folder_groups.items()
        }
        for fut in as_completed(futures):
            res = fut.result()
            if res:
                all_results.extend(res)
                
    print(f"[Scanner-Covers] Extraction completed. Bulk updating DB covers and timestamps...")
    processed_count = 0
    for book_id, cover_image in all_results:
        if cover_image:
            cursor.execute("""
                UPDATE books SET 
                    cover_image = ?,
                    cover_updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND COALESCE(metadata_locked, 0) = 0
            """, (cover_image, book_id))
            processed_count += 1
            
    _ensure_library_writable(conn, cursor, library_id)
    _commit_with_retry(conn, 'cover-only-scan')
    print(f"[Scanner-Covers] Cover-only scan finally completed! (total {processed_count} covers updated)")
