# -*- coding: utf-8 -*-
"""
scanner_queue_repository.py – 백그라운드 스캐너 작업 대기열(scanner_tasks) 삽입, 처리, 갱신 트랜잭션 전담 데이터 액세스 레이어
"""
import datetime
import json
import database
from repositories.scan_queue_status import read_queue_status, read_recent_scans

class ScannerQueueRepository:
    @staticmethod
    def startup_cleanup_ghost_tasks():
        """
        프로세스가 종료된 running/exit_pending 태스크만 pending으로 복원합니다.
        웹 프로세스만 재시작된 경우 살아 있는 스캐너 작업은 그대로 보존합니다.
        """
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT id, worker_pid, task_type, kwargs FROM scanner_tasks WHERE status IN ('running', 'exit_pending')"
            )
            restored_count = 0
            interrupted_libraries = []
            from utils.process_helper import is_scanner_worker_pid_alive
            for row in cursor.fetchall():
                pid = row['worker_pid']
                is_alive = is_scanner_worker_pid_alive(pid)

                if is_alive:
                    continue

                cursor.execute(
                    """
                    UPDATE scanner_tasks
                    SET status = 'pending', stage = '워커 재기동 후 자동 이어서 수행', worker_pid = NULL
                    WHERE id = ? AND status IN ('running', 'exit_pending') AND worker_pid IS ?
                    """,
                    (row['id'], pid)
                )
                if not cursor.rowcount:
                    continue
                restored_count += 1

                if row['task_type'] == 'library_scan' and row['kwargs']:
                    try:
                        kwargs = json.loads(row['kwargs'])
                        interrupted_libraries.append((kwargs.get('db_type', 'general'), kwargs.get('library_id')))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        pass

            conn.commit()

            for db_type, library_id in interrupted_libraries:
                if library_id is None:
                    continue
                try:
                    library_conn = database.get_connection(db_type)
                    library_cursor = library_conn.cursor()
                    library_cursor.execute(
                        "UPDATE libraries SET scan_status = 'interrupted' WHERE id = ? AND scan_status = 'scanning'",
                        (library_id,)
                    )
                    library_conn.commit()
                except Exception as library_error:
                    print(f"[Queue-Startup WARNING] Failed to mark library {library_id} interrupted: {library_error}")
                finally:
                    if 'library_conn' in locals():
                        library_conn.close()
                        del library_conn

            print(f"[Queue-Startup] Restored {restored_count} stale tasks to pending for auto-resume.")
            return restored_count
        except Exception as e:
            conn.rollback()
            print(f"[Queue-Startup WARNING] Failed to restore scan queue on worker startup: {e}")
            return 0
        finally:
            conn.close()

    @staticmethod
    def cleanup_stale_tasks(timeout_seconds=None):
        """
        시간 기반 타임아웃이 아닌, OS 상에서 실제 워커 프로세스(worker_pid)의 생존 여부(Process Alive Check)를
        직접 검사하여 프로세스가 이미 소멸한 유령(Orphan/Stale) 태스크만 안전하게 정화합니다.
        PID 정보가 누락되었거나 소멸된 running/exit_pending 태스크를 즉시 pending으로 정화합니다.
        """
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("SELECT id, worker_pid FROM scanner_tasks WHERE status IN ('running', 'exit_pending')")
            rows = cursor.fetchall()
            cleaned_count = 0

            from utils.process_helper import is_scanner_worker_pid_alive
            for row in rows:
                pid = row['worker_pid']
                is_alive = is_scanner_worker_pid_alive(pid)

                # PID 정보가 없거나 프로세스가 OS에서 완전히 소멸된 경우 pending 상태로 복구하여 자동 재개(Auto-Resume) 보장
                if not is_alive:
                    cursor.execute(
                        """
                        UPDATE scanner_tasks 
                        SET status = 'pending', stage = 'Worker restarted (Auto-Resumed)', worker_pid = NULL
                        WHERE id = ? AND status IN ('running', 'exit_pending') AND worker_pid IS ?
                        """,
                        (row['id'], pid)
                    )
                    cleaned_count += cursor.rowcount

            conn.commit()
            return cleaned_count
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()





    @staticmethod
    def get_watch_task_result(task_key):
        """Queue rows are ephemeral; terminal results live in scan_history."""
        conn = database.get_connection('general')
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT status FROM scanner_tasks WHERE task_key = ? ORDER BY id DESC LIMIT 1", (task_key,))
            row = cursor.fetchone()
            if row is None:
                cursor.execute("SELECT status FROM scan_history WHERE task_key = ? ORDER BY id DESC LIMIT 1", (task_key,))
                row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_task_by_key(task_key):
        """특정 작업 키에 대응하는 태스크 정보 조회 (동일 키 중 최신 행 우선 반환)"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            # [버그픽스] ORDER BY id DESC LIMIT 1: 동일 task_key 레코드가 여러 개 쌓인 경우
            # 과거의 completed/failed 행이 먼저 반환되어 중복 판정이 오염되는 것을 방지.
            cursor.execute(
                "SELECT id, status, started_at FROM scanner_tasks WHERE task_key = ? ORDER BY id DESC LIMIT 1",
                (task_key,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_task_kwargs(task_id):
        """작업의 JSON 인자를 조회합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT kwargs FROM scanner_tasks WHERE id = ?", (task_id,))
            row = cursor.fetchone()
            if not row or not row['kwargs']:
                return {}
            try:
                value = json.loads(row['kwargs'])
                return value if isinstance(value, dict) else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                return {}
        finally:
            conn.close()

    @staticmethod
    def update_task_kwargs(task_id, kwargs):
        """실행 중 작업의 JSON 인자를 갱신합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET kwargs = ? WHERE id = ? AND status IN ('running', 'exit_pending')",
                (json.dumps(kwargs, ensure_ascii=False), task_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def insert_task(task_type, task_key, kwargs_json, now_str, *, connection=None):
        """신규 태스크 대기열 추가"""
        owns_connection = connection is None
        conn = database.get_connection('general') if owns_connection else connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO scanner_tasks (task_type, task_key, status, kwargs, enqueue_at)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (task_type, task_key, kwargs_json, now_str)
            )
            if owns_connection:
                conn.commit()
            return cursor.rowcount > 0
        except Exception:
            if owns_connection:
                conn.rollback()
            raise
        finally:
            if owns_connection:
                conn.close()

    @staticmethod
    def update_task_to_pending(task_id, task_type, kwargs_json, now_str, force_requeue=False, *, connection=None):
        """완료/취소된 태스크만 재등록한다. 강제 요청도 진행 중인 작업을 보존한다."""
        owns_connection = connection is None
        conn = database.get_connection('general') if owns_connection else connection
        cursor = conn.cursor()
        try:
            where_clause = "WHERE id = ? AND status NOT IN ('pending', 'running', 'exit_pending')"

            cursor.execute(
                f"""
                UPDATE scanner_tasks
                SET task_type = ?,
                    status = 'pending',
                    kwargs = ?,
                    stage = NULL,
                    enqueue_at = ?,
                    started_at = NULL,
                    finished_at = NULL,
                    worker_pid = NULL,
                    cancel_requested = 0,
                    error_message = NULL
                {where_clause}
                """,
                (task_type, kwargs_json, now_str, task_id)
            )
            if owns_connection:
                conn.commit()
            return cursor.rowcount > 0
        except Exception:
            if owns_connection:
                conn.rollback()
            raise
        finally:
            if owns_connection:
                conn.close()

    @staticmethod
    def _run_schedule_transaction(write):
        with database.connection('general') as conn:
            cursor = conn.cursor()
            try:
                cursor.execute('BEGIN IMMEDIATE')
                result = write(conn, cursor)
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

    @classmethod
    def get_or_create_schedule_baseline(cls, now_epoch):
        """Keep the first scheduler start time in the reserved empty-key row."""
        if type(now_epoch) is not int or now_epoch < 0:
            raise ValueError('now_epoch must be a nonnegative UTC epoch integer')
        select = "SELECT last_accepted_epoch FROM schedule_watermark WHERE task_key = ''"
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(select)
            row = cursor.fetchone()
        if row is not None:
            return row['last_accepted_epoch']

        def create(_conn, cursor):
            cursor.execute(
                "INSERT INTO schedule_watermark (task_key, last_accepted_epoch) VALUES ('', ?) "
                "ON CONFLICT (task_key) DO NOTHING",
                (now_epoch,),
            )
            cursor.execute(select)
            return cursor.fetchone()['last_accepted_epoch']

        return cls._run_schedule_transaction(create)

    @classmethod
    def enqueue_scheduled_task(cls, task_type, task_key, kwargs_json, now_str, scheduled_at_epoch):
        """Atomically accept a fresh occurrence and enqueue or merge it."""
        if not isinstance(task_key, str) or not task_key.strip():
            raise ValueError('a scheduled task must have a nonempty task_key')
        if type(scheduled_at_epoch) is not int or scheduled_at_epoch < 0:
            raise ValueError('scheduled_at_epoch must be a nonnegative UTC epoch integer')

        def enqueue(conn, cursor):
            cursor.execute('SELECT last_accepted_epoch FROM schedule_watermark WHERE task_key = ?', (task_key,))
            previous = cursor.fetchone()
            if previous is not None and previous['last_accepted_epoch'] >= scheduled_at_epoch:
                return 'duplicate_or_stale'

            cursor.execute('SELECT id, status FROM scanner_tasks WHERE task_key = ? ORDER BY id DESC LIMIT 1', (task_key,))
            task = cursor.fetchone()
            result = 'queued'
            if task is None:
                cls.insert_task(task_type, task_key, kwargs_json, now_str, connection=conn)
            elif task['status'] in ('pending', 'running', 'exit_pending'):
                result = 'coalesced'
            else:
                cls.update_task_to_pending(task['id'], task_type, kwargs_json, now_str, connection=conn)

            cursor.execute(
                'INSERT INTO schedule_watermark (task_key, last_accepted_epoch) VALUES (?, ?) '
                'ON CONFLICT (task_key) DO UPDATE SET last_accepted_epoch = excluded.last_accepted_epoch',
                (task_key, scheduled_at_epoch),
            )
            return result

        return cls._run_schedule_transaction(enqueue)

    @staticmethod
    def update_task_status(task_id, status, stage=None, error_message=None):
        """태스크 상태(예: exit_pending, pending 등) 임의 변경"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET status = ?, stage = ?, error_message = ? WHERE id = ?",
                (status, stage, error_message, task_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_task_stage(task_id, stage):
        """실행 중 태스크의 진행 단계만 갱신합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET stage = ? WHERE id = ? AND status IN ('running', 'exit_pending')",
                (stage, task_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def fetch_queue_status():
        import time

        for attempt in range(1, 6):
            try:
                with database.connection('general') as conn:
                    original_timeout = int(conn.execute('PRAGMA busy_timeout').fetchone()[0])
                    if original_timeout <= 10000:
                        return read_queue_status(conn, '?')
                    conn.execute('PRAGMA busy_timeout = 10000')
                    try:
                        return read_queue_status(conn, '?')
                    finally:
                        conn.execute(f'PRAGMA busy_timeout = {original_timeout}')
            except Exception as error:
                if attempt == 5 or not database.is_sqlite_busy_error(error):
                    raise
                time.sleep(0.2 * attempt)

    @staticmethod
    def fetch_recent_batch_book_scans(limit=5):
        return read_recent_scans(('batch_book_scan',), limit, '?')

    @staticmethod
    def fetch_recent_library_scans(limit=5):
        return read_recent_scans(('library_scan', 'cover_scan', 'folder_watch'), limit, '?')

    @staticmethod
    def clear_pending_tasks(now_str):
        """대기열에 적재된 모든 pending 작업을 cancelled로 일괄 취소"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                # A category delete or move cannot be cleared away: its library already waits for it.
                "UPDATE scanner_tasks SET status = 'cancelled', finished_at = ? "
                "WHERE status = 'pending' AND task_type NOT IN ('library_delete', 'library_transfer')",
                (now_str,)
            )
            count = cursor.rowcount
            conn.commit()
            return count
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def cancel_task(task_key, now_str):
        """특정 대기 태스크를 취소하고 이력으로 이동합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, task_type, kwargs, enqueue_at, started_at
                FROM scanner_tasks
                WHERE task_key = ? AND status IN ('pending', 'exit_pending')
                ORDER BY id DESC
                LIMIT 1
                """,
                (task_key,)
            )
            row = cursor.fetchone()
            if not row:
                return False

            task_id = row['id']
            cursor.execute(
                """
                UPDATE scanner_tasks
                SET status = 'cancelled', finished_at = ?
                WHERE id = ? AND status IN ('pending', 'exit_pending')
                """,
                (now_str, task_id)
            )
            success = cursor.rowcount > 0
            conn.commit()
            if not success:
                return False

            try:
                archived = ScannerQueueRepository.record_scan_history(
                    row['task_type'], task_key, 'cancelled', row['kwargs'],
                    row['enqueue_at'], row['started_at'], now_str, "User cancelled pending scan from queue UI"
                )
                if archived:
                    ScannerQueueRepository._delete_terminal_task(cursor, task_id, 'cancelled', now_str, row['kwargs'])
                    conn.commit()
            except Exception as history_error:
                print(f"[Queue-Cancel Warning] Failed to archive cancelled task: {history_error}")

            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def request_cancel_running_task(task_key):
        """실행(running/exit_pending) 중인 태스크에 취소 플래그를 설정합니다. 워커가 자체적으로 확인 후 안전 중단합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET cancel_requested = 1 WHERE task_key = ? AND status IN ('running', 'exit_pending')",
                (task_key,)
            )
            success = cursor.rowcount > 0
            conn.commit()
            return success
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def is_cancel_requested(task_id):
        """워커 루프가 주기적으로 폴링하여 사용자 취소 요청 여부를 확인합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT cancel_requested FROM scanner_tasks WHERE id = ?", (task_id,))
            row = cursor.fetchone()
            return bool(row and row['cancel_requested'])
        finally:
            conn.close()

    @staticmethod
    def mark_task_cancelled(task_id, finished_str, message="사용자 요청으로 중지되었습니다."):
        """실행 도중 취소 요청을 받아 중단된 태스크를 이력(cancelled)으로 이동합니다."""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT task_type, task_key, kwargs, enqueue_at, started_at FROM scanner_tasks WHERE id = ?", (task_id,))
            row = cursor.fetchone()

            cursor.execute(
                "UPDATE scanner_tasks SET status = 'cancelled', finished_at = ? WHERE id = ?",
                (finished_str, task_id)
            )
            conn.commit()

            if row:
                archived = ScannerQueueRepository.record_scan_history(
                    row['task_type'], row['task_key'], 'cancelled', row['kwargs'],
                    row['enqueue_at'], row['started_at'], finished_str, message
                )
                if archived:
                    ScannerQueueRepository._delete_terminal_task(cursor, task_id, 'cancelled', finished_str, row['kwargs'])

            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_pending_task_by_key(task_key):
        """특정 작업 키의 pending/exit_pending 태스크 상세 조회"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, task_type, task_key, kwargs, enqueue_at
                FROM scanner_tasks
                WHERE task_key = ? AND status IN ('pending', 'exit_pending')
                ORDER BY id DESC LIMIT 1
                """,
                (task_key,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_next_pending_task():
        """우선순위에 맞추어 대기 중인 다음 첫 번째 태스크 가져오기"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, task_type, task_key, kwargs, enqueue_at
                FROM scanner_tasks
                WHERE status IN ('pending', 'exit_pending')
                ORDER BY CASE WHEN status = 'exit_pending' THEN 1 ELSE 2 END,
                         CASE WHEN task_type = 'lazy_scan' THEN 2 ELSE 1 END, id ASC
                LIMIT 1
                """
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def has_pending_priority_task():
        """lazy_scan이 아닌 다른(우선순위 높은) 대기 중 작업이 있는지 확인한다.
        긴 lazy_scan 서브배치 루프(커버 리사이즈 백필 등) 도중에도, 사용자가 요청한
        라이브러리 스캔 같은 작업이 대기 중이면 lazy_scan이 즉시 양보할 수 있게 하기 위함
        (single-worker 큐라 실행 중인 작업을 가로챌 수는 없고, 다음 서브-배치로 넘어가기
        전에 스스로 확인해서 양보하는 방식)."""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM scanner_tasks WHERE status = 'pending' AND task_type != 'lazy_scan' LIMIT 1"
            )
            row = cursor.fetchone()
        return row is not None

    @staticmethod
    def requeue_yielded_task(task_id, *, kwargs=None, stage='우선순위 작업 양보 · 자동 이어서 처리 대기'):
        """Save progress and release the same task atomically unless cancellation won."""
        conn = database.get_connection('general')
        try:
            cursor = conn.cursor()
            saved = json.dumps(kwargs, ensure_ascii=False) if kwargs is not None else None
            cursor.execute(
                """UPDATE scanner_tasks SET status='pending', worker_pid=NULL,
                   kwargs=COALESCE(?,kwargs), stage=?
                   WHERE id=? AND status IN ('running','exit_pending')
                   AND COALESCE(cancel_requested,0)=0""", (saved, stage, task_id))
            conn.commit()
            return cursor.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def try_acquire_task(task_id, now_str):
        """경합 선점을 극복하여 태스크를 running 상태로 원자적 갱신 시도 (워커 PID 함께 기록)"""
        import os
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            # Reserve the writer before checking the single-worker queue.
            cursor.execute("BEGIN IMMEDIATE")
            # 방어선: 이미 실행(running) 중인 다른 작업이 존재하는 경우 동시 선점 금지 (Single-Worker Lock 보장)
            from utils.process_helper import is_scanner_worker_pid_alive
            worker_pid = os.getpid()
            cursor.execute("SELECT id, status, worker_pid FROM scanner_tasks WHERE status IN ('running','exit_pending')")
            stale_peers = []
            for row in cursor.fetchall():
                same_task = row['id'] == task_id
                if same_task and row['status'] == 'running':
                    conn.rollback()
                    return False
                # A lazy sub-batch can continue under its existing owner after a memory restart.
                if same_task and row['worker_pid'] == worker_pid:
                    continue
                if is_scanner_worker_pid_alive(row['worker_pid']):
                    conn.rollback()
                    return False
                if not same_task:
                    stale_peers.append((row['id'],))
            if stale_peers:
                cursor.executemany("UPDATE scanner_tasks SET status='pending', worker_pid=NULL WHERE id=?", stale_peers)

            cursor.execute(
                "UPDATE scanner_tasks SET status = 'running', started_at = ?, worker_pid = ? WHERE id = ? AND status IN ('pending', 'exit_pending')",
                (now_str, worker_pid, task_id)
            )
            success = cursor.rowcount > 0
            conn.commit()
            return success
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def record_scan_history(task_type, task_key, status, kwargs_str, enqueue_at, started_at, finished_at, error_message=None):
        """독립된 scan_history 영구 이력 테이블에 스캔 결과 기록"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 10000;")
            cursor.execute(
                """
                INSERT INTO scan_history (task_type, task_key, status, kwargs, enqueue_at, started_at, finished_at, error_message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_type, task_key, status, kwargs_str, enqueue_at, started_at, finished_at, error_message)
            )
            conn.commit()
            return True
        except Exception as error:
            conn.rollback()
            print(f"[Queue-History Warning] Failed to record scan_history: {type(error).__name__}")
            return False
        finally:
            conn.close()

    @staticmethod
    def update_task_result(task_id, finished_str, error_message=None):
        """스캔 성공(completed) 또는 실패(failed) 상태 기록 및 영구 scan_history 이력 저장"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 10000;")
            cursor.execute("SELECT task_type, task_key, kwargs, enqueue_at, started_at FROM scanner_tasks WHERE id = ?", (task_id,))
            row = cursor.fetchone()

            status = 'failed' if error_message else 'completed'
            if error_message:
                cursor.execute(
                    "UPDATE scanner_tasks SET status = 'failed', finished_at = ?, error_message = ? WHERE id = ?",
                    (finished_str, error_message, task_id)
                )
            else:
                cursor.execute(
                    "UPDATE scanner_tasks SET status = 'completed', finished_at = ? WHERE id = ?",
                    (finished_str, task_id)
                )
            conn.commit()

            if row:
                archived = ScannerQueueRepository.record_scan_history(
                    row['task_type'], row['task_key'], status, row['kwargs'],
                    row['enqueue_at'], row['started_at'], finished_str, error_message
                )
                # A failed category delete or move stays in the queue for the admin to retry
                # (CategoryService.retry_category_operation).
                keep_failed_category_step = (
                    status == 'failed' and row['task_type'] in ('library_delete', 'library_transfer'))
                if archived and not keep_failed_category_step:
                    ScannerQueueRepository._delete_terminal_task(cursor, task_id, status, finished_str, row['kwargs'])

            conn.commit()

            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def _delete_terminal_task(cursor, task_id, status, finished_at, kwargs_str):
        # An enqueue can reuse the row after the terminal state is committed.
        cursor.execute(
            "DELETE FROM scanner_tasks WHERE id = ? AND status = ? AND finished_at = ? AND kwargs IS ?",
            (task_id, status, finished_at, kwargs_str),
        )

    @staticmethod
    def get_scan_history(limit=20):
        from repositories.scan_history import read_scan_history

        return read_scan_history(limit, '?')
