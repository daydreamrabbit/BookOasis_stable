# -*- coding: utf-8 -*-
"""
db_retry.py – 일시적 DB 잠금 판별과 쓰기 재시도 공용 헬퍼.

run_write_with_retry: execute 단계에서 잠금이 나거나(SQLite) MariaDB 데드락·잠금 대기 초과로
트랜잭션이 되돌려진 경우, 롤백한 뒤 작업(work) 전체를 처음부터 다시 실행한다. work는 다시 실행해도
결과가 같아야 한다.

COMMIT만 다시 시도하는 헬퍼는 두지 않는다. MariaDB는 데드락(1213) 때 트랜잭션을 이미 되돌리므로,
롤백 없이 COMMIT만 다시 하면 빈 트랜잭션이 '성공'으로 끝나 쓰기가 조용히 사라질 수 있다.
tools/scanner/engine.py의 _commit_with_retry가 MariaDB에서 바로 예외를 올리는 것도 같은 이유다.
"""
import sqlite3
import time


def is_db_locked_error(exc):
    """SQLite 잠금과 MariaDB 1020·1205·1213을 트랜잭션 전체를 다시 실행할 수 있는 경합으로 본다."""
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
                # MariaDB snapshot isolation rolls back ER_CHECKREAD (1020) like a deadlock.
                return code in (1020, 1205, 1213) or 'lock' in msg
        except ImportError:
            pass
        return False
    except Exception:
        return False


def _backoff(attempt, cap=3.0):
    return min(cap, 0.2 * (2 ** (attempt - 1)))


def _safe_rollback(conn):
    try:
        conn.rollback()
    except Exception:
        pass


def run_write_with_retry(conn, work, context_label, max_attempts=5, sleep=None):
    """work(conn)으로 쓰기를 실행하고 커밋한다. 잠금 오류면 롤백 후 work를 처음부터 다시 실행한다.
    work는 다시 실행해도 결과가 같아야 한다(조건부 UPDATE, 지운 뒤 다시 넣기 등). work의 반환값을 돌려준다.
    끝내 실패하거나 잠금이 아닌 예외면 롤백하고 예외를 올린다 - 반쯤 쓴 트랜잭션을 남기지 않는다.
    0행 UPDATE도 커밋하므로 쓰기 트랜잭션을 열어 둔 채 다음 작업으로 넘어가지 않는다."""
    for attempt in range(1, max_attempts + 1):
        try:
            result = work(conn)
            conn.commit()
            return result
        except Exception as e:
            _safe_rollback(conn)
            if not is_db_locked_error(e) or attempt >= max_attempts:
                raise
            wait_sec = _backoff(attempt)
            print(f"[DB-Retry] {context_label} write locked (attempt {attempt}/{max_attempts}). Retrying in {wait_sec:.2f}s...")
            (sleep or time.sleep)(wait_sec)
    return None
