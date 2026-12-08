# -*- coding: utf-8 -*-
"""
scanner_queue_repository.py – MariaDB 전용 백그라운드 스캐너 작업 대기열(scanner_tasks) 및 이력(scan_history) 데이터 액세스 레이어
"""
import datetime
import json
import time
import database
from repositories.scan_queue_status import read_queue_status, read_recent_scans

class ScannerQueueRepository:
    @staticmethod
    def startup_cleanup_ghost_tasks():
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
                    WHERE id = %s AND status IN ('running', 'exit_pending') AND worker_pid <=> %s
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
                        "UPDATE libraries SET scan_status = 'interrupted' WHERE id = %s AND scan_status = 'scanning'",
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
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT id, worker_pid FROM scanner_tasks WHERE status IN ('running', 'exit_pending')")
            rows = cursor.fetchall()
            cleaned_count = 0

            from utils.process_helper import is_scanner_worker_pid_alive
            for row in rows:
                pid = row['worker_pid']
                is_alive = is_scanner_worker_pid_alive(pid)

                if not is_alive:
                    cursor.execute(
                        """
                        UPDATE scanner_tasks 
                        SET status = 'pending', stage = 'Worker restarted (Auto-Resumed)', worker_pid = NULL
                        WHERE id = %s AND status IN ('running', 'exit_pending') AND worker_pid <=> %s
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
    def get_task_by_key(task_key):
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, status, started_at FROM scanner_tasks WHERE task_key = %s ORDER BY id DESC LIMIT 1",
                (task_key,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_watch_task_result(task_key):
        """Queue rows are ephemeral; terminal results live in scan_history."""
        conn = database.get_connection('general')
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT status FROM scanner_tasks WHERE task_key = %s ORDER BY id DESC LIMIT 1", (task_key,))
            row = cursor.fetchone()
            if row is None:
                cursor.execute("SELECT status FROM scan_history WHERE task_key = %s ORDER BY id DESC LIMIT 1", (task_key,))
                row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_task_kwargs(task_id):
        cursor = None
        conn = database.get_connection('general')
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT kwargs FROM scanner_tasks WHERE id = %s", (task_id,))
            row = cursor.fetchone()
            if not row or not row['kwargs']:
                return {}
            try:
                value = json.loads(row['kwargs'])
                return value if isinstance(value, dict) else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                return {}
        finally:
            if cursor:
                cursor.close()
            conn.close()

    @staticmethod
    def update_task_kwargs(task_id, kwargs):
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET kwargs = %s WHERE id = %s AND status IN ('running', 'exit_pending')",
                (json.dumps(kwargs, ensure_ascii=False), task_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()

    @staticmethod
    def insert_task(task_type, task_key, kwargs_json, now_str, *, connection=None):
        owns_connection = connection is None
        conn = database.get_connection('general') if owns_connection else connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO scanner_tasks (task_type, task_key, status, kwargs, enqueue_at)
                VALUES (%s, %s, 'pending', %s, %s)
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
        owns_connection = connection is None
        conn = database.get_connection('general') if owns_connection else connection
        cursor = conn.cursor()
        try:
            # Force may restart a finished job, never overwrite a live worker.
            where_clause = "WHERE id = %s AND status NOT IN ('pending', 'running', 'exit_pending')"

            cursor.execute(
                f"""
                UPDATE scanner_tasks
                SET task_type = %s,
                    status = 'pending',
                    kwargs = %s,
                    stage = NULL,
                    enqueue_at = %s,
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
        for attempt in range(3):
            try:
                with database.connection('general') as conn:
                    cursor = conn.cursor()
                    try:
                        cursor.execute('START TRANSACTION')
                        result = write(conn, cursor)
                        conn.commit()
                        return result
                    except Exception:
                        conn.rollback()
                        raise
            except Exception as exc:
                if attempt == 2 or not exc.args or exc.args[0] not in (1205, 1213):
                    raise
                time.sleep(0.02 * (attempt + 1))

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
                "INSERT INTO schedule_watermark (task_key, last_accepted_epoch) VALUES ('', %s) "
                'ON DUPLICATE KEY UPDATE last_accepted_epoch = last_accepted_epoch',
                (now_epoch,),
            )
            cursor.execute(select + ' FOR UPDATE')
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
            # Materialize a lockable row even when no occurrence has been accepted.
            cursor.execute(
                'INSERT INTO schedule_watermark (task_key, last_accepted_epoch) VALUES (%s, -1) '
                'ON DUPLICATE KEY UPDATE last_accepted_epoch = last_accepted_epoch',
                (task_key,),
            )
            cursor.execute(
                'SELECT last_accepted_epoch FROM schedule_watermark WHERE task_key = %s FOR UPDATE',
                (task_key,),
            )
            if cursor.fetchone()['last_accepted_epoch'] >= scheduled_at_epoch:
                return 'duplicate_or_stale'

            cursor.execute(
                'SELECT id, status FROM scanner_tasks WHERE task_key = %s ORDER BY id DESC LIMIT 1 FOR UPDATE',
                (task_key,),
            )
            task = cursor.fetchone()
            result = 'queued'
            if task is None:
                cls.insert_task(task_type, task_key, kwargs_json, now_str, connection=conn)
            elif task['status'] in ('pending', 'running', 'exit_pending'):
                result = 'coalesced'
            else:
                cls.update_task_to_pending(task['id'], task_type, kwargs_json, now_str, connection=conn)

            cursor.execute(
                'UPDATE schedule_watermark SET last_accepted_epoch = %s WHERE task_key = %s',
                (scheduled_at_epoch, task_key),
            )
            return result

        return cls._run_schedule_transaction(enqueue)

    @staticmethod
    def update_task_status(task_id, status, stage=None, error_message=None):
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE scanner_tasks SET status = %s, stage = %s, error_message = %s WHERE id = %s",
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
                "UPDATE scanner_tasks SET stage = %s WHERE id = %s AND status IN ('running', 'exit_pending')",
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
        with database.connection('general') as conn:
            return read_queue_status(conn, '%s')

    @staticmethod
    def fetch_recent_batch_book_scans(limit=5):
        return read_recent_scans(('batch_book_scan',), limit, '%s')

    @staticmethod
    def fetch_recent_library_scans(limit=5):
        return read_recent_scans(('library_scan', 'cover_scan', 'folder_watch'), limit, '%s')

    @staticmethod
    def clear_pending_tasks(now_str):
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                # A category delete or move cannot be cleared away: its library already waits for it.
                "UPDATE scanner_tasks SET status = 'cancelled', finished_at = %s "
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
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, task_type, kwargs, enqueue_at, started_at
                FROM scanner_tasks
                WHERE task_key = %s AND status IN ('pending', 'exit_pending')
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
                SET status = 'cancelled', finished_at = %s
                WHERE id = %s AND status IN ('pending', 'exit_pending')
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
                "UPDATE scanner_tasks SET cancel_requested = 1 WHERE task_key = %s AND status IN ('running', 'exit_pending')",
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
            cursor.execute("SELECT cancel_requested FROM scanner_tasks WHERE id = %s", (task_id,))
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
            cursor.execute("SELECT task_type, task_key, kwargs, enqueue_at, started_at FROM scanner_tasks WHERE id = %s", (task_id,))
            row = cursor.fetchone()

            cursor.execute(
                "UPDATE scanner_tasks SET status = 'cancelled', finished_at = %s WHERE id = %s",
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
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, task_type, task_key, kwargs, enqueue_at
                FROM scanner_tasks
                WHERE task_key = %s AND status IN ('pending', 'exit_pending')
                ORDER BY id DESC LIMIT 1
                """,
                (task_key,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_next_pending_task():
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
                   kwargs=COALESCE(%s,kwargs), stage=%s
                   WHERE id=%s AND status IN ('running','exit_pending')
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
        import os
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            # Contenders for different tasks must acquire the same queue row first.
            cursor.execute("SELECT id FROM scanner_tasks ORDER BY id LIMIT 1 FOR UPDATE")
            if cursor.fetchone() is None:
                conn.rollback()
                return False
            from utils.process_helper import is_scanner_worker_pid_alive
            worker_pid = os.getpid()
            cursor.execute("SELECT id, status, worker_pid FROM scanner_tasks WHERE status IN ('running','exit_pending') FOR UPDATE")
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
                cursor.executemany("UPDATE scanner_tasks SET status='pending', worker_pid=NULL WHERE id=%s", stale_peers)

            cursor.execute(
                "UPDATE scanner_tasks SET status = 'running', started_at = %s, worker_pid = %s WHERE id = %s AND status IN ('pending', 'exit_pending')",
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
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO scan_history (task_type, task_key, status, kwargs, enqueue_at, started_at, finished_at, error_message)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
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
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT task_type, task_key, kwargs, enqueue_at, started_at FROM scanner_tasks WHERE id = %s", (task_id,))
            row = cursor.fetchone()

            status = 'failed' if error_message else 'completed'
            if error_message:
                cursor.execute(
                    "UPDATE scanner_tasks SET status = 'failed', finished_at = %s, error_message = %s WHERE id = %s",
                    (finished_str, error_message, task_id)
                )
            else:
                cursor.execute(
                    "UPDATE scanner_tasks SET status = 'completed', finished_at = %s WHERE id = %s",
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
            "DELETE FROM scanner_tasks WHERE id = %s AND status = %s AND finished_at = %s AND kwargs <=> %s",
            (task_id, status, finished_at, kwargs_str),
        )

    @staticmethod
    def get_scan_history(limit=20):
        from repositories.scan_history import read_scan_history

        return read_scan_history(limit, '%s')
