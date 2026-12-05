# -*- coding: utf-8 -*-
"""
scanner_worker.py – 독립 백그라운드 스캐너 워커 기동 스크립트
"""
import os
import signal
import sys

# 현재 파일의 상위 상위 디렉토리를 sys.path에 추가하여 모듈 참조 보장
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# core.py와 별도의 OS 프로세스이므로 여기서도 개별적으로 호출해야 한다 - 자세한
# 이유는 utils/encoding_helper.py 참고 (Windows CP949 콘솔 한글/이모지 깨짐 방지).
from utils.encoding_helper import force_utf8_stdio
force_utf8_stdio()

import database
from services import scanner_queue


def _request_shutdown(_signum, _frame):
    scanner_queue.stop_requested = True

def main():
    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    try:
        # ─── .env 환경 변수 로드 ───
        try:
            from dotenv import load_dotenv
            env_path = os.path.join(BASE_DIR, '.env')
            load_dotenv(env_path)
        except Exception as env_err:
            print(f"[Scanner-Worker] .env 로드 실패: {env_err}")

        # ─── 유령 태스크 및 고착 스캔 상태 부팅 시점 자동 정화 ───
        try:
            from repositories.scanner_queue_repository import ScannerQueueRepository
            ScannerQueueRepository.startup_cleanup_ghost_tasks()
        except Exception as clean_err:
            print(f"[Scanner-Worker] 부팅 시점 유령 태스크 정화 실패: {clean_err}")

        from services.folder_watch_service import running_watch_thread
        if not scanner_queue.stop_requested:
            with running_watch_thread():
                scanner_queue.run_scanner_worker_loop()
    finally:
        # SQLite WAL checkpoints can wait on a different process; the scanner
        # only needs explicit shutdown for its Python-managed MariaDB sockets.
        if database.is_mariadb_mode():
            database.shutdown_all_pools()


if __name__ == '__main__':
    main()
