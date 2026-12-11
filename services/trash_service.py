# -*- coding: utf-8 -*-
from repositories.trash_repository import TrashRepository
from utils.db_engine import is_postgresql_mode


def _native_source_exists(row):
    from services.catalog.book_files import resolve_local_book_path

    if row["source_type"] != "local":
        return False
    is_image_directory = row["file_format"] in ("imgdir", "img")
    if is_image_directory:
        from pathlib import Path, PurePosixPath
        from tools.scanner.tasks import IMGDIR_VIRTUAL_FILENAME, SUPPORTED_IMAGE_FORMATS
        from utils.folder_sidecar import page_image_files

        relative = PurePosixPath(row["relative_path"])
        if relative.name == IMGDIR_VIRTUAL_FILENAME:
            row = {**row, "relative_path": relative.parent.as_posix()}
        folder = resolve_local_book_path(row, directory=True)
        if folder is None:
            return False
        try:
            return bool(page_image_files(
                (entry.name for entry in Path(folder).iterdir() if not entry.is_symlink() and entry.is_file()),
                SUPPORTED_IMAGE_FORMATS,
            ))
        except OSError:
            return False
    return resolve_local_book_path(row, directory=row["media_type"] != "book") is not None

class TrashService:
    @staticmethod
    def get_counts_by_library(db_type):
        if is_postgresql_mode():
            from repositories.catalog.trash_repository import TrashRepository as NativeTrashRepository

            return NativeTrashRepository.get_counts_by_library(db_type)
        import database
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT library_id,COUNT(*) AS count FROM books WHERE is_deleted=1 GROUP BY library_id')
            return {int(r['library_id']): int(r['count']) for r in cursor.fetchall() if r['library_id'] is not None}

    @staticmethod
    def get_deleted_books(db_type, library_id=None):
        """물리적으로 사라져서 휴지통(is_deleted=1)에 들어있는 도서 목록을 카테고리 정보와 함께 조회"""
        if is_postgresql_mode():
            from repositories.catalog.trash_repository import TrashRepository as NativeTrashRepository

            return NativeTrashRepository.get_deleted_books(db_type, library_id)
        rows = TrashRepository.get_deleted_books(db_type)
        if library_id is not None:
            rows = [r for r in rows if int(r['library_id'] or 0) == int(library_id)]
        return [
            {
                'id': r['id'],
                'title': r['title'],
                'file_path': r['file_path'],
                'deleted_at': r['deleted_at'],
                'library_id': r['library_id'],
                'library_name': r['library_name'] or '미지정 카테고리'
            }
            for r in rows
        ]

    @staticmethod
    def restore_books(db_type, book_ids):
        """휴지통에 들어있는 특정 도서 목록을 다시 일반 상태(is_deleted=0)로 복구"""
        if is_postgresql_mode():
            from repositories.catalog.trash_repository import TrashRepository as NativeTrashRepository
            from werkzeug.exceptions import Conflict

            restored = NativeTrashRepository.restore_books(db_type, book_ids, source_exists=_native_source_exists)
            if restored is None:
                from utils.i18n import _t

                raise Conflict(_t("trash_file_missing"))
            return restored
        if not book_ids:
            return True
        try:
            restored = TrashRepository.restore_books(db_type, book_ids)
            if restored and db_type not in ('audiobook', 'video'):
                from services.series_service import SeriesService
                from services.system_health_service import SystemHealthService

                try:
                    SystemHealthService.rebuild_series_summary(db_type)
                finally:
                    # The restore is already committed even if summary repair fails.
                    SeriesService.invalidate_all_books_cache(db_type)
            return restored
        except Exception as e:
            print(f"[TrashService ERROR] Failed to restore books: {e}")
            return False

    @staticmethod
    def empty_trash(db_type, library_id=None, book_ids=None):
        """휴지통 비우기 (일괄 또는 선택적 영구 삭제)"""
        if is_postgresql_mode():
            from repositories.catalog.trash_repository import TrashRepository as NativeTrashRepository

            return NativeTrashRepository.empty_trash(db_type, library_id, book_ids)
        try:
            # 1. 대상 도서 ID 목록 확보
            if book_ids is not None:
                target_ids = book_ids
            elif library_id is not None:
                target_ids = TrashRepository.get_deleted_book_ids_by_library(db_type, library_id)
            else:
                target_ids = TrashRepository.get_all_deleted_book_ids(db_type)
                
            if not target_ids:
                return True
                
            from utils.redis_helper import redis_acquire_lock, redis_release_lock

            # 2. 관련 진척도 및 로그 데이터 하드 딜리트 트랜잭션 구동
            # 청크마다 게이트 락을 새로 잡아, 대량 삭제 시 락 보유 시간이 TTL을 넘겨
            # 만료된 락을 다른 프로세스가 잡고 동시 쓰기를 시도하는 상황(1205 Lock wait timeout)을 방지한다.
            for i in range(0, len(target_ids), 900):
                chunk = target_ids[i:i+900]

                gate_token = None
                try:
                    gate_token = redis_acquire_lock(f"lock:db_write:{db_type}", ttl=120, wait_timeout=10.0)
                except Exception:
                    gate_token = None

                try:
                    # A cover can be shared across all four media databases.
                    # The scheduled generated-image cleanup checks every reference
                    # and file ownership; the trash request only deletes DB rows.
                    TrashRepository.hard_delete_books_transaction(db_type, chunk)
                    from services.problem_service import ProblemService
                    ProblemService.on_books_deleted(db_type, chunk)
                finally:
                    if gate_token:
                        try:
                            redis_release_lock(f"lock:db_write:{db_type}", gate_token)
                        except Exception:
                            pass
            print(f"[TrashService] Successfully hard deleted {len(target_ids)} books from the trash database.")
            return True
        except Exception as e:
            print(f"[TrashService ERROR] Failed to empty trash: {e}")
            return False
