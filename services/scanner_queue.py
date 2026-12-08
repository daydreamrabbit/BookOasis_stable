# -*- coding: utf-8 -*-
import os
import sys
import json
import hashlib
import time
import subprocess
import datetime
import threading
import database
from services.scan_cancellation import DocumentScanPaused, ScanCancelledError
from repositories.category_lifecycle import LibraryNotWritable

# SIGTERM/SIGINT 수신 시 워커 루프를 안전 종료하기 위한 전역 플래그
stop_requested = False

# Category deletes and moves (services/category_service.py). They cannot be cancelled: the library
# is already marked, and only finishing the steps or a failed-step retry ends that state.
CATEGORY_TASK_TYPES = ('library_delete', 'library_transfer')
_CATEGORY_KEY_PREFIXES = tuple(f'{task_type}_' for task_type in CATEGORY_TASK_TYPES)
_CATEGORY_RECOVERY_SECONDS = 60
_CATEGORY_PAUSED = object()
# A category step that only waited too long (category_service.category_wait_error) runs again after
# these pauses. A finished chunk starts the count again, so only a holder that never lets go fails the
# step: after about ten minutes it shows on the queue page as before.
_CATEGORY_WAIT_RETRY_SECONDS = (5, 10, 20, 40, 60, 60, 60, 60, 60, 60, 60, 60)
_CATEGORY_WAIT_POLL_SECONDS = 0.5
_SPACE_RECLAIM_POLL_SECONDS = 1.0


def is_category_task_key(task_key):
    return str(task_key or '').startswith(_CATEGORY_KEY_PREFIXES)


def _is_recent_scan_finished_at(value, now=None, max_age_seconds=20):
    """작업 종료 시각이 활동창에 남길 짧은 표시 구간 안인지 판정한다."""
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith('Z'):
            raw = raw[:-1] + '+00:00'
        try:
            value = datetime.datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return False
    if not isinstance(value, datetime.datetime):
        return False

    if now is None:
        now = datetime.datetime.now(value.tzinfo)
    elif value.tzinfo and now.tzinfo is None:
        now = now.replace(tzinfo=value.tzinfo)
    elif not value.tzinfo and now.tzinfo:
        now = now.replace(tzinfo=None)

    age_seconds = (now - value).total_seconds()
    return -2 <= age_seconds <= max_age_seconds


def _queue_status_kwargs(raw):
    try:
        args = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(args, dict):
        return {}
    args.pop('_lazy_scan_progress', None)
    args.pop('_selected_book_results', None)
    return args


class ScannerQueueWriteError(RuntimeError):
    """A scan request could not be written to the persistent queue."""


class ScannerQueue:
    _instance = None
    _embedded_worker_wakeup = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(ScannerQueue, cls).__new__(cls)
        return cls._instance

    def log(self, message):
        try:
            from utils.logger import print_msg
            print_msg(f"[Queue] {message}")
        except:
            print(f"[Queue] {message}")

    def set_embedded_worker_wakeup(self, callback):
        """Register the worker owner in this process."""
        self._embedded_worker_wakeup = callback

    def _invalidate_status_cache(self):
        self._cached_status = None
        self._cached_status_time = 0.0

    def _get_task_key(self, task_type, kwargs):
        if task_type == 'folder_watch':
            return 'folder_watch_' + kwargs['token']
        if task_type == 'lazy_scan':
            db_type = str(kwargs.get('db_type') or 'general')
            series_name = str(kwargs.get('series_name') or '').strip()
            library_id = kwargs.get('library_id')
            if series_name and library_id is not None:
                target = f"{db_type}:{library_id}:{series_name}"
                target_hash = hashlib.sha256(target.encode('utf-8')).hexdigest()[:16]
                return f'lazy_scan_series_{target_hash}'
            if library_id is not None:
                return f'lazy_scan_library_{db_type}_{library_id}'
            book_ids = kwargs.get('book_ids')
            if book_ids is not None:
                normalized_ids = ','.join(sorted(str(book_id) for book_id in book_ids))
                target_hash = hashlib.sha256(f'{db_type}:{normalized_ids}'.encode('utf-8')).hexdigest()[:16]
                return f'lazy_scan_books_{target_hash}'
            return 'lazy_scan'
        elif task_type in ('library_scan', 'cover_scan') + CATEGORY_TASK_TYPES:
            db_type = kwargs.get('db_type', 'general')
            library_id = kwargs.get('library_id')
            return f"{task_type}_{db_type}_{library_id}"
        elif task_type == 'batch_book_scan':
            db_type = kwargs.get('db_type', 'general')
            book_ids = kwargs.get('book_ids') or []
            normalized_ids = ','.join(sorted(str(book_id) for book_id in book_ids))
            target_path = str(kwargs.get('target_path') or '').strip()
            if target_path:
                normalized_ids = f"path:{target_path}"
            elif kwargs.get('force'):
                normalized_ids = f"force:{normalized_ids}"
            target_hash = hashlib.sha256(normalized_ids.encode('utf-8')).hexdigest()[:16]
            return f"batch_book_scan_{db_type}_{target_hash}"
        elif task_type == 'gdrive_copy':
            db_type = kwargs.get('db_type', 'general')
            dest_local_path = str(kwargs.get('dest_local_path') or '').strip().rstrip('/\\')
            return f"gdrive_copy_{db_type}_{dest_local_path}"
        return str(task_type)

    def enqueue(self, task_type, *, raise_on_error=False, **kwargs):
        task_key = self._get_task_key(task_type, kwargs)
        force_requeue = kwargs.pop('force_requeue', False)
        active_states = ('pending', 'running', 'exit_pending')
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            existing = ScannerQueueRepository.get_task_by_key(task_key)
            if existing and existing['status'] in active_states:
                self.log(f"Task '{task_key}' is already in state '{existing['status']}'. Rejecting duplicate.")
                return False

            if task_type in ('library_scan', 'batch_book_scan', 'folder_watch'):
                from uuid import uuid4
                kwargs['_scan_generation'] = uuid4().hex
            kwargs_json = json.dumps(kwargs, ensure_ascii=False)
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if existing:
                success = ScannerQueueRepository.update_task_to_pending(
                    existing['id'], task_type, kwargs_json, now_str, force_requeue=force_requeue
                )
            else:
                try:
                    success = ScannerQueueRepository.insert_task(task_type, task_key, kwargs_json, now_str)
                except Exception as error:
                    # A competing insert can accept this key after the initial lookup.
                    if (raise_on_error and database.is_unique_constraint_error(error)
                            and ScannerQueueRepository.get_task_by_key(task_key) is not None):
                        return False
                    raise

            if not success:
                if raise_on_error:
                    latest = ScannerQueueRepository.get_task_by_key(task_key)
                    if not latest or latest['status'] not in active_states:
                        raise ScannerQueueWriteError("No pending scan request was written")
                return False
        except Exception as error:
            if raise_on_error:
                if isinstance(error, ScannerQueueWriteError):
                    raise
                raise ScannerQueueWriteError("Could not store the scan request") from error
            self.log(f"Enqueue failed: {error}")
            return False

        # A notification failure cannot undo the already committed job.
        try:
            self._notify_enqueued(task_key)
        except Exception:
            pass
        return True

    def enqueue_scheduled(self, task_type, scheduled_at_epoch, **kwargs):
        """Accept a cron occurrence and its queue task in the same database transaction."""
        from repositories.scanner_queue_repository import ScannerQueueRepository

        task_key = self._get_task_key(task_type, kwargs)
        if task_type == 'library_scan':
            from uuid import uuid4
            kwargs['_scan_generation'] = uuid4().hex
        kwargs['scheduled_at_epoch'] = scheduled_at_epoch
        kwargs_json = json.dumps(kwargs, ensure_ascii=False)
        now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        result = ScannerQueueRepository.enqueue_scheduled_task(
            task_type, task_key, kwargs_json, now_str, scheduled_at_epoch,
        )
        if result == 'queued':
            self._notify_enqueued(task_key)
        return result

    def _notify_enqueued(self, task_key):
        self._invalidate_status_cache()
        self.log(f"Task '{task_key}' enqueued successfully (DB-backed).")

        # The web runtime can own a child worker. Other producers notify the
        # existing worker through Redis and the durable queue.
        wake_embedded_worker = self._embedded_worker_wakeup
        if wake_embedded_worker is not None:
            try:
                wake_embedded_worker()
            except Exception:
                self.log('Could not wake the embedded scanner worker.')

        try:
            from utils.redis_helper import redis_lpush
            redis_lpush("queue:scanner", task_key)
        except Exception as error:
            self.log(f"Redis queue push failed (ignored): {error}")

    def add_task(self, task_type, **kwargs):
        """webhook 등에서 호출하는 하위 호환성용 메서드"""
        return self.enqueue(task_type, **kwargs)

    def get_queue_status(self, *, raise_on_error=False):
        """현재 실행 중인 작업과 큐 대기열의 상태를 반환합니다 (DB Lock 지연 방지 메모리 캐시 포함)."""
        import time
        now = time.time()
        if hasattr(self, '_cached_status') and hasattr(self, '_cached_status_time'):
            if now - self._cached_status_time < 0.5:
                return self._cached_status

        status = {
            'running': None,
            'pending': [],
            'recent_book_scans': [],
            'recent_library_scans': [],
        }
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            row_run, rows_pending = ScannerQueueRepository.fetch_queue_status()
            recent_rows = ScannerQueueRepository.fetch_recent_batch_book_scans()
            fetch_recent_library_scans = getattr(
                ScannerQueueRepository, 'fetch_recent_library_scans', lambda limit=5: [])
            recent_library_rows = fetch_recent_library_scans()
            
            if row_run:
                kwargs = _queue_status_kwargs(row_run.get('kwargs'))
                status['running'] = {
                    'type': row_run['task_type'],
                    'key': row_run['task_key'],
                    'kwargs': kwargs,
                    'enqueued_at': row_run['enqueue_at'],
                    'started_at': row_run['started_at'],
                    'stage': row_run['stage']
                }

            for row in rows_pending:
                kwargs = _queue_status_kwargs(row.get('kwargs'))
                status['pending'].append({
                    'type': row['task_type'],
                    'key': row['task_key'],
                    'kwargs': kwargs,
                    'enqueued_at': row['enqueue_at'],
                    'stage': row['stage']
                })

            for row in recent_rows:
                if not _is_recent_scan_finished_at(row.get('finished_at')):
                    continue
                kwargs = _queue_status_kwargs(row.get('kwargs'))
                status['recent_book_scans'].append({
                    'id': row['id'],
                    'type': row['task_type'],
                    'key': row['task_key'],
                    'kwargs': kwargs,
                    'enqueued_at': row['enqueue_at'],
                    'started_at': row['started_at'],
                    'finished_at': row['finished_at'],
                    'stage': row.get('stage'),
                    'status': row['status'],
                })
            for row in recent_library_rows:
                if not _is_recent_scan_finished_at(row.get('finished_at')):
                    continue
                kwargs = _queue_status_kwargs(row.get('kwargs'))
                status['recent_library_scans'].append({
                    'id': row['id'],
                    'type': row['task_type'],
                    'key': row['task_key'],
                    'kwargs': kwargs,
                    'enqueued_at': row['enqueue_at'],
                    'started_at': row['started_at'],
                    'finished_at': row['finished_at'],
                    'stage': row.get('stage'),
                    'status': row['status'],
                })
        except Exception as e:
            if raise_on_error:
                raise
            self.log(f"Failed to get queue status from DB: {e}")
            return status

        self._cached_status = status
        self._cached_status_time = now
        return status


    def clear_queue(self, *, raise_on_error=False):
        """대기열에 있는 모든 작업을 취소(cancelled) 처리합니다."""
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            count = ScannerQueueRepository.clear_pending_tasks(now_str)
            if count:
                self._invalidate_status_cache()
                try:
                    from utils.redis_helper import redis_del
                    redis_del("queue:scanner")
                except Exception as redis_error:
                    self.log(f"Redis queue clear failed (ignored): {redis_error}")
            self.log(f"Queue cleared. Cancelled {count} pending items in DB.")
            return count
        except Exception as e:
            if raise_on_error:
                raise
            self.log(f"Failed to clear queue: {e}")
            return 0

    def cancel_pending_task(self, task_key, *, raise_on_error=False):
        """대기열에 있는 특정 작업 1건을 취소(cancelled) 처리합니다."""
        if not task_key or is_category_task_key(task_key):
            return False
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            success = ScannerQueueRepository.cancel_task(task_key, now_str)
            if success:
                self._invalidate_status_cache()
                try:
                    from utils.redis_helper import redis_lrem
                    redis_lrem("queue:scanner", task_key)
                except Exception as redis_error:
                    self.log(f"Redis pending task removal failed (ignored): {redis_error}")
                self.log(f"Pending task '{task_key}' cancelled successfully in DB.")
            return success
        except Exception as e:
            if raise_on_error:
                raise
            self.log(f"Failed to cancel pending task: {e}")
            return False

    def cancel_running_task(self, task_key, *, raise_on_error=False):
        """실행 중인 특정 작업에 취소 요청 플래그를 설정합니다.

        Lazy-Scanner는 subprocess를 종료하고, 라이브러리 스캐너는
        협력적 취소 이벤트를 감지해 현재 작업을 안전하게 마무리합니다.
        """
        if not task_key or is_category_task_key(task_key):
            return False
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            success = ScannerQueueRepository.request_cancel_running_task(task_key)
            if success:
                self._invalidate_status_cache()
                self.log(f"Cancel flag set for running task '{task_key}'. Worker will stop it shortly.")
            return success
        except Exception as e:
            if raise_on_error:
                raise
            self.log(f"Failed to request cancel for running task: {e}")
            return False


def _recover_category_operations(sq, startup=False):
    """Queue the category steps that a durable library marker still asks for.

    A marked library (delete 1, move source 2) or a receiver whose source is gone (3) needs a
    queue row. At startup a failed row is queued again; later checks leave failed rows for the
    admin's retry. Only the exception type is logged.

    The markers are read under the category lock. A move request holds it from the moment it
    marks the source until the receiver exists or the library is back, so the check never
    queues a move that the request then answers as not started. A busy lock skips this round."""
    try:
        from repositories import category_lifecycle as lifecycle
        from repositories.scanner_queue_repository import ScannerQueueRepository
        from utils import category_operation_lock
        steps = []
        with category_operation_lock.operation_guard():
            for row in lifecycle.pending_operations():
                kind, state = row['db_type'], int(row['pending_delete'] or 0)
                options = dict(db_type=kind, library_id=int(row['id']), library_name=row.get('name'))
                if state == 1:
                    steps.append(('library_delete', options))
                elif state == 2 and kind in lifecycle.TRANSFER_KINDS:
                    options.update(to_type=lifecycle.other_transfer_kind(kind),
                                   target_library_id=row.get('transfer_target_id'))
                    steps.append(('library_transfer', options))
            for row in lifecycle.orphaned_receivers():
                steps.append(('library_transfer', dict(db_type=row['db_type'], library_id=int(row['id']),
                                                       to_type=row['to_type'],
                                                       target_library_id=int(row['target_library_id']),
                                                       library_name=row.get('name'))))
        # Queued outside the lock: the markers read under it were kept, not left in the middle of a request.
        for task_type, options in steps:
            options = {name: value for name, value in options.items() if value is not None}
            existing = ScannerQueueRepository.get_task_by_key(sq._get_task_key(task_type, options))
            if existing and (not startup or existing['status'] in ('pending', 'running', 'exit_pending')):
                continue
            sq.enqueue(task_type, **options)
    except Exception as error:
        sq.log(f'Category operation recovery check failed ({type(error).__name__})')


def _pause_before_category_retry(seconds):
    """Sleep before a waiting category step runs again. True when the worker is asked to stop meanwhile."""
    deadline = time.monotonic() + seconds
    while not stop_requested:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(left, _CATEGORY_WAIT_POLL_SECONDS))
    return True


def _process_category_operation(sq, task_id, task_type, kwargs):
    """Run one category delete or move. Returns the finished step's result (a dict), _CATEGORY_PAUSED
    when the worker is stopping, or the "<code> [<reference>]" line of a failure.

    A run that only waited too long runs again after a pause (_CATEGORY_WAIT_RETRY_SECONDS). Every run
    continues from what the earlier ones committed, as after a restart."""
    from repositories.scanner_queue_repository import ScannerQueueRepository
    from services.category_service import (
        CATEGORY_STAGE_DELETE, CATEGORY_STAGE_TRANSFER, CATEGORY_STAGE_WAITING, CategoryOperationPaused,
        CategoryService, category_failure_line, category_wait_error)
    counted = {'earlier': 0, 'now': 0}  # items removed or moved by earlier runs, and by this one

    def write_stage(stage):
        try:
            ScannerQueueRepository.update_task_stage(task_id, stage)
        except Exception as error:
            sq.log(f'Category stage update skipped ({type(error).__name__})')

    def report_stage(stage):
        kind, _, count = str(stage).partition(':')
        if kind in (CATEGORY_STAGE_DELETE, CATEGORY_STAGE_TRANSFER) and count.isdigit():
            # Each run counts from zero; the queue page keeps one count for the whole step.
            counted['now'] = int(count)
            stage = f"{kind}:{counted['earlier'] + counted['now']}"
        write_stage(stage)

    waits = 0
    while True:
        try:
            result = CategoryService.run_category_operation(
                task_type, kwargs.get('db_type'), kwargs.get('library_id'),
                to_type=kwargs.get('to_type'), target_library_id=kwargs.get('target_library_id'),
                content_kind=kwargs.get('content_kind'), report_stage=report_stage,
                should_stop=lambda: stop_requested)
        except CategoryOperationPaused:
            sq.log(f'Category step paused for shutdown: id={task_id}, type={task_type}')
            return _CATEGORY_PAUSED
        except Exception as error:
            if counted['now']:
                waits = 0  # this run finished a chunk before it had to wait
            counted['earlier'] += counted['now']
            counted['now'] = 0
            if not category_wait_error(error) or waits >= len(_CATEGORY_WAIT_RETRY_SECONDS):
                line = category_failure_line(error)
                sq.log(f'Category step failed: id={task_id}, type={task_type}, {line}')
                return line
            delay = _CATEGORY_WAIT_RETRY_SECONDS[waits]
            waits += 1
            sq.log(f'Category step waited too long: id={task_id}, type={task_type}, '
                   f'retry {waits}/{len(_CATEGORY_WAIT_RETRY_SECONDS)} in {delay} s ({type(error).__name__})')
            write_stage(CATEGORY_STAGE_WAITING)
            if _pause_before_category_retry(delay):
                sq.log(f'Category step paused for shutdown: id={task_id}, type={task_type}')
                return _CATEGORY_PAUSED
            continue
        return result or {}


def _space_reclaim_running():
    """A space reclaim (VACUUM) holds its database's write lock until it ends, and the queue lives in
    the general database. The worker takes no task while one runs in this process."""
    from services.db_tuning_service import is_any_db_tuning
    return is_any_db_tuning()


def _start_space_reclaim(sq, db_type):
    """Reclaim a deleted or moved library's space once its task's result and cache signals are written."""
    try:
        from services import category_service
        category_service._start_space_reclaim(db_type)
    except Exception as error:
        sq.log(f'Space reclaim skipped: db={db_type} ({type(error).__name__})')


def run_scanner_worker_loop():
    """
    독립된 백그라운드 프로세스에서 동작할 워커의 무한루프 진입점입니다.
    """
    if stop_requested:
        return
    try:
        from utils.logger import setup_rotating_logger
        setup_rotating_logger()
    except:
        pass

    sq = ScannerQueue()
    sq.log(f"Scanner worker process started. PID: {os.getpid()}")

    from repositories.scanner_queue_repository import ScannerQueueRepository

    # 부팅 시 이전 실행 중 고착(stale/hung)된 running/exit_pending 태스크 자동 정화 (OS 프로세스 생존 검사)
    try:
        cleaned_count = ScannerQueueRepository.cleanup_stale_tasks()
        if cleaned_count > 0:
            sq.log(f"Cleaned up {cleaned_count} stale/hung running tasks from queue.")
    except Exception as c_err:
        sq.log(f"Stale task cleanup warning: {c_err}")

    _recover_category_operations(sq, startup=True)

    if stop_requested:
        return
    from services.scan_delivery import running_dispatcher
    with running_dispatcher():
        _consume_scanner_tasks(sq, ScannerQueueRepository)


def _consume_scanner_tasks(sq, ScannerQueueRepository):
    global stop_requested
    last_stale_check = time.time()
    last_category_recovery = time.time()
    waiting_for_reclaim = False

    while True:
        if stop_requested:
            sq.log("Shutdown flag detected. Exiting scanner worker loop.")
            break

        if _space_reclaim_running():
            if not waiting_for_reclaim:
                sq.log("Space reclaim (VACUUM) running. The next task waits for it.")
                waiting_for_reclaim = True
            time.sleep(_SPACE_RECLAIM_POLL_SECONDS)
            continue
        waiting_for_reclaim = False

        # 5분 간격 주기적 고착 작업 자동 정화 (OS 프로세스 소멸 검사)
        now_ts = time.time()
        if now_ts - last_category_recovery > _CATEGORY_RECOVERY_SECONDS:
            _recover_category_operations(sq)
            last_category_recovery = now_ts
        if now_ts - last_stale_check > 300:
            try:
                ScannerQueueRepository.cleanup_stale_tasks()
            except Exception:
                pass
            last_stale_check = now_ts

        try:
            # Redis가 사용 가능한 경우 BRPOP으로 작업 대기
            task_key_popped = None
            try:
                from utils.redis_helper import redis_brpop
                task_key_popped = redis_brpop("queue:scanner", timeout=3)
            except Exception as r_pop_err:
                pass

            if stop_requested:
                break

            task = None
            if task_key_popped:
                task = ScannerQueueRepository.get_pending_task_by_key(task_key_popped)
                if task and task['task_type'] == 'lazy_scan' and ScannerQueueRepository.has_pending_priority_task():
                    task = None  # DB queue priority also applies to Redis wakeups.

            # Fallback
            if not task:
                task = ScannerQueueRepository.get_next_pending_task()

            if stop_requested:
                sq.log("Shutdown flag detected before task acquisition. Exiting scanner worker loop.")
                break
            
            if not task:
                from utils.redis_helper import get_redis_client
                if not get_redis_client():
                    time.sleep(3.0)
                else:
                    time.sleep(0.5)
                continue

            task_id = task['id']
            task_type = task['task_type']
            task_key = task['task_key']
            
            try:
                kwargs = json.loads(task['kwargs']) if task['kwargs'] else {}
            except Exception as j_err:
                kwargs = {}
                sq.log(f"Failed to parse kwargs JSON: {j_err}")

            # 2. Race Condition 방지를 위한 원자적 상태 변경 시도
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            success = ScannerQueueRepository.try_acquire_task(task_id, now_str)
            if not success:
                sq.log(f"Task acquire skipped: key={task_key}, id={task_id}, reason=already acquired by another worker")
                continue
                
            sq.log(f"🚀 [Worker-Acquire] Task STARTED: key={task_key}, type={task_type}, id={task_id}, kwargs={kwargs}")
            
            # 3. 작업 유형별 실행 분기
            error_message = None
            cancelled = False
            yielded = False
            requeue_stage = None
            reclaim_db_type = None
            selected_progress = None
            from services import scan_delivery
            # queue_source removes the generation before forwarding runtime arguments.
            selected_args = kwargs.copy() if task_type == 'batch_book_scan' else None
            origin = scan_delivery.queue_source(task, kwargs)
            try:
                try:
                    if task_type == 'lazy_scan':
                        yielded = _process_lazy_scan(sq, task_id, **kwargs) is True
                    elif task_type == 'batch_book_scan':
                        selected_progress = _process_batch_book_scan(
                            sq, task_id,
                            check_cancel=lambda: ScannerQueueRepository.is_cancel_requested(task_id),
                            check_shutdown=lambda: stop_requested,
                            **kwargs,
                        )
                        yielded = selected_progress is not None
                    elif task_type == 'library_scan':
                        _process_library_scan(sq, task_id, **kwargs)
                    elif task_type == 'folder_watch':
                        from services.folder_watch_service import execute_task
                        execute_task(task_id, **kwargs)
                    elif task_type == 'cover_scan':
                        _process_cover_scan(sq, **kwargs)
                    elif task_type == 'gdrive_copy':
                        _process_gdrive_copy(sq, task_id, **kwargs)
                    elif task_type in CATEGORY_TASK_TYPES:
                        outcome = _process_category_operation(sq, task_id, task_type, kwargs)
                        if outcome is _CATEGORY_PAUSED:
                            from services.category_service import CATEGORY_STAGE_PAUSED
                            yielded, requeue_stage = True, CATEGORY_STAGE_PAUSED
                        elif isinstance(outcome, str):
                            error_message = outcome
                        else:
                            reclaim_db_type = outcome.get('reclaim')
                    else:
                        error_message = f"Unknown task type: {task_type}"
                        sq.log(error_message)
                except ScanCancelledError as cancel_err:
                    cancelled = True
                    sq.log(f"🛑 Task cancelled by user request: key={task_key}, type={task_type}, id={task_id} ({cancel_err})")
                except LibraryNotWritable:
                    # A folder watch or a selected series scan reached a library that a
                    # category delete or move owns: it stops like a cancel, not a failure.
                    cancelled = True
                    sq.log(f"🛑 Task stopped: the library is being deleted or moved: key={task_key}, type={task_type}, id={task_id}")
                except Exception as work_err:
                    import traceback
                    tb_str = traceback.format_exc()
                    error_message = f"{work_err}\n{tb_str}"
                    sq.log(f"❌ Task processing crashed:\n{tb_str}")
            finally:
                scan_delivery.reset_source(origin)
                # 4. 작업 결과 반영 (예외 발생 시에도 반드시 실행 보장)
                finished_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                result_status = 'cancelled' if cancelled else ('failed' if error_message else ('pending' if yielded else 'completed'))
                sq.log(f"Task finishing: key={task_key}, type={task_type}, id={task_id}, status={result_status}")
                sq.log(f"Task result update begin: key={task_key}, type={task_type}, id={task_id}")
                from utils.redis_helper import redis_acquire_lock, redis_release_lock
                queue_gate_token = None
                try:
                    queue_gate_token = redis_acquire_lock("lock:db_write:general", ttl=60, wait_timeout=5.0)
                    if not queue_gate_token:
                        sq.log(f"Task result update gate busy: key={task_key}, type={task_type}, id={task_id}")
                        queue_gate_token = None
                    if yielded and not cancelled and not error_message:
                        requeue_options = {}
                        if selected_progress is not None:
                            requeue_options = {
                                'kwargs': {**selected_args, '_selected_book_results': selected_progress},
                                'stage': '서버 종료 · 선택 도서 스캔 재개 대기',
                            }
                        elif requeue_stage:
                            requeue_options = {'stage': requeue_stage}
                        if not ScannerQueueRepository.requeue_yielded_task(task_id, **requeue_options):
                            # A cancel request may arrive at the batch boundary.
                            cancelled = True
                            result_status = 'cancelled'
                            ScannerQueueRepository.mark_task_cancelled(task_id, finished_str)
                    elif cancelled:
                        ScannerQueueRepository.mark_task_cancelled(task_id, finished_str)
                    else:
                        ScannerQueueRepository.update_task_result(task_id, finished_str, error_message)
                except Exception as update_err:
                    sq.log(f"❌ ScannerQueueRepository result update failed: {update_err}")
                finally:
                    if queue_gate_token:
                        try:
                            redis_release_lock("lock:db_write:general", queue_gate_token)
                        except Exception:
                            pass
                sq.log(f"Task result update done: key={task_key}, type={task_type}, id={task_id}")

            # 다중 선택 스캔은 일부 항목이 실패해도 앞서 처리된 권의 DB 변경을 반영해야 한다.
            category_step = task_type in CATEGORY_TASK_TYPES
            if ((not error_message or task_type in ('batch_book_scan', 'folder_watch')) and not cancelled
                    and selected_progress is None and not (category_step and yielded)):
                # 스캔 완료 시 신규 추가 도서 대시보드 캐시 무효화
                try:
                    from utils.redis_helper import redis_delete_pattern
                    target_db = kwargs.get('db_type', 'general')
                    recent_added_db_types = ['general', 'adult', 'audiobook', 'video'] if task_type == 'lazy_scan' else [target_db]
                    if task_type == 'library_transfer' and kwargs.get('to_type') not in (None, target_db):
                        recent_added_db_types = [target_db, kwargs['to_type']]
                    for recent_added_db_type in recent_added_db_types:
                        redis_delete_pattern(f"cache:recent_added*:{recent_added_db_type}:*")
                    from services.system_health_service import SystemHealthService
                    # A category step already rebuilt the summaries of the stores it changed.
                    summary_db_types = [] if category_step else (
                        ['general', 'adult'] if task_type == 'lazy_scan' else [target_db])
                    for summary_db_type in summary_db_types:
                        if summary_db_type == 'audiobook':
                            continue
                        try:
                            started_at = time.perf_counter()
                            SystemHealthService.rebuild_series_summary(summary_db_type)
                            elapsed_ms = (time.perf_counter() - started_at) * 1000
                            sq.log(
                                f"Series summary rebuilt: db={summary_db_type}, "
                                f"elapsed_ms={elapsed_ms:.1f}"
                            )
                        except Exception as summary_err:
                            sq.log(f"Series summary rebuild failed: db={summary_db_type}, error={summary_err}")
                    from services.series_service import SeriesService
                    # 이 워커는 core.py가 subprocess.Popen으로 띄운 별도 OS 프로세스라
                    # 로컬 clear()만으로는 실제 요청을 받는 웹(Flask) 프로세스의 캐시가
                    # 지워지지 않는다. db_type을 넘겨 공유 epoch를 올려야 웹 프로세스도
                    # 스스로 무효화를 감지한다 (series_service.py의 "크로스 프로세스
                    # 캐시 무효화 신호" 참고) - 그래야 스캔 직후 새 표지가 재스캔 없이도
                    # 보인다.
                    for bumped_db_type in recent_added_db_types:
                        SeriesService.invalidate_all_books_cache(db_type=bumped_db_type)
                except Exception as cache_err:
                    sq.log(f"Failed to invalidate recently_added cache: {cache_err}")

            if reclaim_db_type:
                _start_space_reclaim(sq, reclaim_db_type)
            sq.log(f"Task finished: key={task_key}, type={task_type}, id={task_id}, status={result_status}")
            
        except Exception as loop_err:
            sq.log(f"Error in worker loop: {loop_err}")
            time.sleep(5.0)

    sq.log("Scanner worker process terminated gracefully.")


active_subprocess = None

# 실행 중인 subprocess를 취소 요청 감지 후 얼마나 자주 폴링할지 (초)
_CANCEL_POLL_INTERVAL = 2.0


def _lazy_scan_should_yield_to_priority_task(sq, sub_batch_count):
    """다음 lazy scan 서브-배치를 이어서 돌리기 전에, 라이브러리 스캔 등 우선순위가
    높은 작업이 대기 중인지 확인한다. 큐가 단일 워커라 실행 중인 서브-배치를 가로챌
    수는 없지만, 서브-배치 사이 이 지점에서는 양보할 수 있다 - 안 그러면 lazy scan이
    (커버 리사이즈 백필처럼 원래 몇 시간씩 걸리는 작업 포함) 큐를 계속 점유해서 사용자가
    요청한 스캔이 한참 뒤로 밀린다. 여기서 양보해도 lazy scan 쪽 진행 상황(체크포인트)은
    그대로 보존되어 있어 다음 기회에 정확히 이어서 진행된다."""
    try:
        from repositories.scanner_queue_repository import ScannerQueueRepository
        if ScannerQueueRepository.has_pending_priority_task():
            sq.log(f"⏸️ 대기 중인 우선순위 작업(라이브러리 스캔 등) 감지 - lazy scan 세션 #{sub_batch_count}에서 양보. 다음 기회에 이어서 진행됩니다.")
            return True
    except Exception as yield_err:
        sq.log(f"[Lazy-Scanner] 우선순위 작업 확인 실패 (무시하고 계속 진행): {yield_err}")
    return False


def _process_lazy_scan(sq, task_id, **kwargs):
    global active_subprocess, stop_requested
    from repositories.scanner_queue_repository import ScannerQueueRepository

    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script_path = os.path.join(BASE_DIR, 'tools', 'lazy_scanner.py')

    command = [sys.executable, script_path]
    command.extend(['--task-id', str(int(task_id))])
    db_type = kwargs.get('db_type')
    if db_type is not None:
        if db_type not in ('general', 'adult', 'audiobook'):
            raise ValueError(f"Unsupported Lazy-Scanner database type: {db_type}")
        command.extend(['--db-type', str(db_type)])

    book_ids = kwargs.get('book_ids')
    library_id = kwargs.get('library_id')
    series_name = kwargs.get('series_name')
    if book_ids is not None and (library_id is not None or series_name is not None):
        raise ValueError('Lazy-Scanner task cannot combine book IDs with a library or series target.')
    if series_name is not None and library_id is None:
        raise ValueError('Lazy-Scanner series target requires a library ID.')
    if book_ids is not None:
        if not isinstance(book_ids, list) or not book_ids:
            raise ValueError('Lazy-Scanner book_ids must be a non-empty list.')
        if db_type not in ('general', 'adult', 'audiobook'):
            raise ValueError('A supported db_type is required for targeted Lazy-Scanner tasks.')
        command.append('--book-ids')
        command.extend(str(int(book_id)) for book_id in book_ids)
    elif library_id is not None:
        if db_type not in ('general', 'adult', 'audiobook'):
            raise ValueError('A supported db_type is required for targeted Lazy-Scanner tasks.')
        command.extend(['--library-id', str(int(library_id))])
        if series_name is not None:
            series_name = str(series_name).strip()
            if not series_name:
                raise ValueError('Lazy-Scanner series_name must not be empty.')
            command.extend(['--series-name', series_name])

    sub_batch_count = 0
    env = os.environ.copy()
    env['PYTHONPATH'] = BASE_DIR + (os.pathsep + env.get('PYTHONPATH', ''))

    while not stop_requested:
        sub_batch_count += 1
        if sub_batch_count > 1:
            sq.log(f"🔄 RAM 환수 쿨다운(3초) 후 서브-배치 세션 #{sub_batch_count} 이어서 기동 중...")
            time.sleep(3.0)
            if stop_requested:
                return True

        active_subprocess = subprocess.Popen(
            command,
            cwd=BASE_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # text=True만 쓰면 이 파이프를 부모 프로세스의 로캘 기본 인코딩(한국어
            # Windows에서는 CP949)으로 디코딩한다 - 자식 쪽에서 UTF-8을 강제해도 이
            # 디코딩 단계는 별개라 stderr 중계(크래시 로그) 텍스트가 깨질 수 있었다.
            encoding='utf-8',
            errors='replace'
        )
        stdout_data = ""
        stderr_data = ""
        cancelled_now = False
        elapsed = 0.0
        try:
            # stdout은 lazy_scanner.py 자체가 setup_lazy_scanner_logging()으로 이미
            # logs/lazy_scanner.log에 전부 기록하므로, 여기서 media_server.log에 그대로
            # 다시 찍으면 같은 내용이 두 로그 파일에 중복된다. stderr(핸들링되지 않은
            # 예외/트레이스백처럼 lazy_scanner.log에 안 남을 수 있는 크래시)만 중계한다.
            # communicate(timeout=...)를 짧은 간격으로 반복 호출(폴링)하여, 최대 2시간까지
            # 블로킹 대기하는 대신 그 사이에도 취소 요청/서버 종료 플래그를 주기적으로 확인한다.
            # (TimeoutExpired 이후 communicate()를 다시 호출하는 것은 CPython에서 공식적으로
            # 지원하는 패턴이며, 이전까지 읽은 stdout/stderr 버퍼가 유실 없이 이어서 누적된다.)
            while True:
                try:
                    stdout_data, stderr_data = active_subprocess.communicate(timeout=_CANCEL_POLL_INTERVAL)
                    returncode = active_subprocess.returncode
                    break
                except subprocess.TimeoutExpired:
                    elapsed += _CANCEL_POLL_INTERVAL
                    if stop_requested or ScannerQueueRepository.is_cancel_requested(task_id):
                        cancelled_now = True
                        sq.log(f"🛑 취소 요청 감지. Lazy-Scanner subprocess(PID: {active_subprocess.pid}) 강제 종료 중...")
                        active_subprocess.terminate()
                        try:
                            stdout_data, stderr_data = active_subprocess.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            active_subprocess.kill()
                            stdout_data, stderr_data = active_subprocess.communicate(timeout=5)
                        returncode = active_subprocess.returncode
                        break
                    if elapsed >= 7200:
                        raise subprocess.TimeoutExpired(script_path, 7200)
            if stderr_data:
                for line in stderr_data.splitlines():
                    if line.strip():
                        sq.log(f"[Lazy-Scanner-Err] {line}")
        except subprocess.TimeoutExpired as te:
            sq.log(f"⏱️ Lazy-Scanner subprocess timed out (7200s): {te}")
            try:
                active_subprocess.kill()
                outs, errs = active_subprocess.communicate()
                if outs:
                    stdout_data = (stdout_data or "") + outs
                if errs:
                    stderr_data = (stderr_data or "") + errs
                    for line in errs.splitlines():
                        if line.strip():
                            sq.log(f"[Lazy-Scanner-Err] {line}")
            except Exception as kill_err:
                sq.log(f"[Lazy-Scanner] Error while terminating timed out process: {kill_err}")
            returncode = 'TIMEOUT'
        except Exception as pe:
            sq.log(f"Subprocess wait error: {pe}")
            try:
                active_subprocess.kill()
            except Exception:
                pass
            returncode = -1
        finally:
            active_subprocess = None

        if cancelled_now:
            if stop_requested and not ScannerQueueRepository.is_cancel_requested(task_id):
                return True
            raise ScanCancelledError(f"사용자 요청으로 lazy scan이 중지되었습니다 (서브-배치 #{sub_batch_count}).")

        if returncode == 'TIMEOUT':
            # 2시간 타임아웃은 스캔이 실패한 게 아니라 대상 도서 수가 많거나(원격 마운트 등으로)
            # 처리 속도가 느려 세션 예산을 다 못 채운 것뿐이므로, RAM 환수(코드 10)와 동일하게
            # 다음 서브-배치를 이어서 기동한다. 예전에는 여기서 RuntimeError를 던져 태스크 전체를
            # failed로 마킹하고 멈춰버렸다(자동 재개 없음) - 대량/원격 라이브러리에서 실제로 발생 확인됨.
            sq.log(f"⏱️ 세션 시간 한도(7200초) 도달로 서브-배치 세션 #{sub_batch_count} 강제 종료. 다음 분량을 계속 처리합니다.")
            try:
                from repositories.scanner_queue_repository import ScannerQueueRepository
                ScannerQueueRepository.update_task_status(
                    task_id, 'exit_pending', stage=f'시간 한도 재기동 (배치 #{sub_batch_count})'
                )
            except Exception as st_err:
                sq.log(f"[Lazy-Scanner] Intermediate status update warning: {st_err}")
            if _lazy_scan_should_yield_to_priority_task(sq, sub_batch_count):
                return True
            continue
        elif returncode == 10:
            sq.log(f"⚡ 서브-배치 세션 #{sub_batch_count} 마감 (RAM 환수 완료). 다음 분량을 계속 처리합니다.")
            try:
                from repositories.scanner_queue_repository import ScannerQueueRepository
                ScannerQueueRepository.update_task_status(
                    task_id, 'exit_pending', stage=f'RAM 환수 재기동 (배치 #{sub_batch_count})'
                )
            except Exception as st_err:
                sq.log(f"[Lazy-Scanner] Intermediate status update warning: {st_err}")
            if _lazy_scan_should_yield_to_priority_task(sq, sub_batch_count):
                return True
            continue
        elif returncode == 0:
            sq.log(f"✅ lazy_scanner completed gracefully (code: {returncode})")
            return False
        else:
            if stop_requested:
                return True  # Worker shutdown is not scan completion.
            err_msg = f"lazy_scanner failed with exit code {returncode}. Stderr: {stderr_data}"
            sq.log(f"❌ {err_msg}")
            raise RuntimeError(err_msg)

    return bool(stop_requested)

def _process_library_scan(sq, task_id, **kwargs):
    from services.scheduler_service import run_scan_job
    # 가변 인자 딕셔너리를 그대로 포워딩하여 호출
    run_scan_job(task_id=task_id, **kwargs)


def _update_batch_book_scan_stage(sq, task_id, stage):
    try:
        from repositories.scanner_queue_repository import ScannerQueueRepository
        ScannerQueueRepository.update_task_stage(task_id, stage)
    except Exception as error:
        sq.log(f"Failed to update batch book scan progress: {error}")


def queue_scanned_books_metadata_hooks(db_type, book_ids_by_library):
    """Queue narrow metadata collection after an explicit book rescan succeeds."""
    try:
        from tools.scanner.engine import _dispatch_scan_completed_to_plugin_hooks
    except Exception as error:
        print(f"[Queue] Could not load metadata scan hook: {error}")
        return 0

    queued = 0
    for raw_library_id, raw_book_ids in (book_ids_by_library or {}).items():
        try:
            library_id = int(raw_library_id)
        except (TypeError, ValueError, OverflowError):
            continue
        if library_id <= 0:
            continue
        book_ids = []
        for raw_book_id in raw_book_ids or ():
            try:
                book_id = int(raw_book_id)
            except (TypeError, ValueError, OverflowError):
                continue
            if book_id > 0 and book_id not in book_ids:
                book_ids.append(book_id)
        if not book_ids:
            continue
        event_payload = {
            'db_type': db_type,
            'library_id': library_id,
            'book_ids': book_ids,
            'new_books_count': 0,
            'sample_titles': [],
        }
        if db_type in ('general', 'adult'):
            event_payload['_rabbit_durable_delivery'] = True
        try:
            threading.Thread(
                target=_dispatch_scan_completed_to_plugin_hooks,
                args=(db_type, event_payload),
                daemon=True,
            ).start()
            queued += len(book_ids)
        except Exception as error:
            print(f"[Queue] Could not start metadata scan hook for library {library_id}: {error}")
    return queued


def _process_batch_book_scan(
    sq,
    task_id,
    db_type='general',
    book_ids=None,
    scan_mode=None,
    target_path=None,
    db_path=None,
    library_id=None,
    series_name=None,
    path_scope=None,
    gdrive_subpath=None,
    force=False,
    check_cancel=None,
    check_shutdown=None,
    _selected_book_results=None,
    **_kwargs,
):
    """선택 도서를 재스캔하며 현재 순번/작품명을 큐 진행 단계에 기록한다.

    PDF는 도서마다 프로세스를 따로 띄우지 않고 배치 안의 PDF 전부를 격리 프로세스 한 번으로 묶어
    표지를 추출한다(시리즈 스캔이 PDF 수만큼 동시 프로세스를 만들지 않도록). 나머지는 순차 처리한다.
    """
    from repositories.book_scan_repository import BookScanRepository
    from services.book_scan_service import BookScanService
    from utils.drive_helper import is_remote_path

    def require_active_selection():
        if check_cancel and check_cancel():
            raise ScanCancelledError('Selected book scan cancelled.')

    require_active_selection()
    if scan_mode == 'force_series_path':
        if check_shutdown and check_shutdown():
            return {}
        if not target_path or not db_path or library_id is None:
            raise ValueError('시리즈 폴더 강제 스캔에 필요한 경로 정보가 없습니다.')
        display_name = str(series_name or '시리즈').strip() or '시리즈'
        _update_batch_book_scan_stage(
            sq,
            task_id,
            f'시리즈 폴더 강제 스캔 중 · {display_name} · 신규 권/메타데이터 탐색',
        )
        from tools.scanner.core import scan_library_path
        scan_options = {}
        if path_scope is not None:
            scan_options['path_scope'] = path_scope
        if gdrive_subpath is not None:
            scan_options['gdrive_subpath'] = gdrive_subpath
        scan_library_path(db_path, int(library_id), target_path, force=True, **scan_options)
        summary = f'시리즈 폴더 강제 스캔 완료 · {display_name} · 신규 권 검색 및 기존 권 갱신 완료'
        _update_batch_book_scan_stage(sq, task_id, summary)
        sq.log(summary)
        return

    ids = []
    for raw_id in book_ids or []:
        try:
            book_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if book_id > 0 and book_id not in ids:
            ids.append(book_id)
    if not ids:
        raise ValueError('다중 스캔 작업에 유효한 도서 ID가 없습니다.')

    total = len(ids)
    recorded = _selected_book_results if isinstance(_selected_book_results, dict) else {}
    selected_keys = {str(book_id) for book_id in ids}
    results = {
        key: failure for key, failure in recorded.items()
        if key in selected_keys and (failure is None or failure is False or isinstance(failure, str))
    }
    shown_failures = sum(bool(failure) for failure in results.values())

    def record_failure(book_id, message):
        nonlocal shown_failures
        # Keep every outcome, but bound stored text for the queue's MariaDB TEXT column.
        results[str(book_id)] = message[:512] if shown_failures < 5 else ''
        shown_failures += 1
        sq.log(f"Batch scan failed: {message}")

    books = {}
    for book_id in ids:
        if check_shutdown and check_shutdown() and len(results) < total:
            return results
        try:
            if db_type == 'audiobook':
                from repositories.audiobook_repository import AudiobookRepository
                books[book_id] = AudiobookRepository.get_audiobook_by_id(book_id) or {}
                continue
            books[book_id] = BookScanRepository.get_book_basic_info_raw(db_type, book_id) or {}
        except Exception as lookup_error:
            books[book_id] = {}
            sq.log(f"Batch scan title lookup failed for book_id={book_id}: {lookup_error}")

    def get_title(book_id):
        return str((books.get(book_id) or {}).get('title') or '').strip() or f'도서 ID {book_id}'

    document_ids = []
    for book_id in ids:
        if str(book_id) in results:
            continue
        book = books.get(book_id) or {}
        file_path = str(book.get('file_path') or '')
        file_format = str(book.get('file_format') or '').lower()
        is_pdf = file_format == 'pdf' or file_path.lower().endswith('.pdf')
        is_epub = file_format == 'epub' or file_path.lower().endswith('.epub')
        try:
            is_remote = bool(int(book.get('library_is_remote') or 0))
        except (TypeError, ValueError):
            from utils.drive_helper import is_remote_path
            is_remote = is_remote_path(file_path)
        if is_pdf or (is_epub and is_remote):
            document_ids.append(book_id)

    if document_ids:
        require_active_selection()
        if check_shutdown and check_shutdown():
            return results
        document_label = 'PDF'
        if any(
            str((books.get(book_id) or {}).get('file_format') or '').lower() == 'epub'
            or str((books.get(book_id) or {}).get('file_path') or '').lower().endswith('.epub')
            for book_id in document_ids
        ):
            document_label = 'EPUB/PDF'
        _update_batch_book_scan_stage(
            sq, task_id, f'EPUB/PDF 표지 일괄 추출 시작 · 0/{len(document_ids)}권'
        )
        try:
            document_options = {'check_shutdown': check_shutdown} if check_shutdown else {}
            _document_ok, document_message, document_covers = BookScanService.scan_document_books(
                db_type, document_ids, task_id=task_id, **document_options
            )
            sq.log(f"Isolated PDF batch scan finished: {document_message}")
            for book_id in document_ids:
                if (document_covers or {}).get(book_id):
                    results[str(book_id)] = None
                else:
                    record_failure(book_id, f'{get_title(book_id)}: {document_label} 표지를 추출하지 못했습니다.')
        except DocumentScanPaused as paused:
            require_active_selection()
            for book_id, cover in paused.covers.items():
                if cover:
                    results[str(book_id)] = None
            if len(results) < total:
                return results
        except Exception as scan_error:
            for book_id in document_ids:
                record_failure(book_id, f'{get_title(book_id)}: {scan_error}')

    for index, book_id in enumerate(ids, start=1):
        require_active_selection()
        result_key = str(book_id)
        if result_key in results:
            continue
        if check_shutdown and check_shutdown():
            return results
        title = get_title(book_id)
        _update_batch_book_scan_stage(
            sq,
            task_id,
            f'선택 도서 스캔 {index}/{total} · {title} (완료 {len(results)}/{total})',
        )
        try:
            outcome = {}
            success, message, _cover_image = BookScanService.scan_single_book(db_type, book_id, outcome=outcome)
            if success:
                results[result_key] = False if outcome.get('unchanged') else None
            else:
                record_failure(book_id, f'{title}: {message or "스캔 실패"}')
        except LibraryNotWritable:
            raise  # the worker ends the task as cancelled, as for a selected series scan
        except Exception as scan_error:
            record_failure(book_id, f'{title}: {scan_error}')

    require_active_selection()
    succeeded_book_ids = [int(key) for key, failure in results.items() if failure is None]
    unchanged = sum(value is False for value in results.values())
    succeeded = len(succeeded_book_ids) + unchanged
    failed = len(results) - succeeded
    single_title = f' · {get_title(ids[0])}' if total == 1 else ''
    summary = f'선택 도서 스캔 완료{single_title} · 성공 {succeeded}/{total}, 실패 {failed}'
    if unchanged:
        summary += f', 변경 없음 {unchanged}'
    _update_batch_book_scan_stage(sq, task_id, summary)
    sq.log(summary)
    if succeeded_book_ids:
        books_by_library = {}
        for book_id in succeeded_book_ids:
            book = books.get(book_id) or {}
            target_library_id = book.get('library_id') or library_id
            if target_library_id is None:
                continue
            books_by_library.setdefault(int(target_library_id), []).append(book_id)
        if books_by_library:
            queued = queue_scanned_books_metadata_hooks(db_type, books_by_library)
            if queued:
                sq.log(
                    f"Automatic metadata hooks queued for {queued} scanned books "
                    f"in {len(books_by_library)} libraries."
                )
    if failed:
        failures = [message for message in results.values() if message][:5]
        failure_details = '; '.join(failures)
        if failed > len(failures):
            failure_details += f'; 외 {failed - len(failures)}건'
        raise RuntimeError(f'{summary}: {failure_details}')
    
def _process_cover_scan(sq, **kwargs):
    from services.cover_scan_service import CoverScanService
    CoverScanService.run_cover_scan_job(**kwargs)

def _process_gdrive_copy(sq, task_id, **kwargs):
    from services.gdrive_copy_service import GdriveCopyService
    GdriveCopyService.run_gdrive_copy_job(sq, task_id, **kwargs)


# 하위 호환성 유지를 위한 전역 싱글톤 인스턴스
scanner_queue = ScannerQueue()
