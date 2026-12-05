# -*- coding: utf-8 -*-
"""시리즈 DB 데이터와 BookOasis 생성 이미지만 안전하게 삭제한다."""
import os

from repositories.series_delete_repository import SeriesDeleteRepository
from services.cover_storage_service import get_covers_dir
from services.series_service import SeriesService
from utils.http_errors import failure_details
from utils.i18n import _t
from utils.redis_helper import (
    redis_acquire_lock,
    redis_delete_pattern,
    redis_release_lock,
)


class SeriesDeleteInputError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class SeriesDeleteBusy(RuntimeError):
    """Another writer holds the catalog lock."""


class SeriesDeleteService:
    SUPPORTED_DB_TYPES = ('general', 'adult')

    @classmethod
    def delete_series_batch(cls, db_type, targets):
        if db_type not in cls.SUPPORTED_DB_TYPES:
            raise SeriesDeleteInputError('invalid_type', '일반 도서 또는 성인 도서 시리즈만 삭제할 수 있습니다.')
        if not isinstance(targets, list) or not 1 <= len(targets) <= 100:
            raise SeriesDeleteInputError('invalid_count', '한 번에 1~100개 시리즈를 선택해 주세요.')
        normalized = []
        for target in targets:
            if not isinstance(target, dict) or any(
                type(target.get(key)) is not int or not 0 < target[key] <= 2**63 - 1
                for key in ('book_id', 'library_id')
            ):
                raise SeriesDeleteInputError('invalid_target', '올바른 도서 및 라이브러리 ID가 필요합니다.')
            normalized.append({'book_id': target['book_id'], 'library_id': target['library_id']})
        lock_key = f'lock:db_write:{db_type}'
        token = redis_acquire_lock(lock_key, ttl=120, wait_timeout=10.0)
        if not token:
            raise SeriesDeleteBusy('다른 데이터베이스 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요.')
        try:
            result = SeriesDeleteRepository.delete_series_batch(db_type, normalized)
            from services.problem_service import ProblemService
            for library_id in {item['result']['library_id'] for item in result['results'] if item['success']}:
                ProblemService.on_books_deleted(db_type, library_id=library_id)
            deleted, warnings = cls._delete_generated_media(result.pop('unreferenced_media', []))
        finally:
            redis_release_lock(lock_key, token)
        if any(item['success'] for item in result['results']):
            SeriesService.invalidate_all_books_cache(db_type=db_type)
            for pattern in (f'cache:history*:{db_type}:*', f'cache:recent_added*:{db_type}:*',
                            f'cache:recommendations*:{db_type}:*'):
                redis_delete_pattern(pattern)
        result.update(deleted_media_count=len(deleted), warnings=warnings)
        return result

    @staticmethod
    def _delete_generated_media(media_paths):
        deleted = []
        warnings = []

        try:
            from services.generated_media_service import reference_snapshot, normalized_reference
            covers_root = os.path.realpath(get_covers_dir())
            references, _ = reference_snapshot()
        except Exception as exc:
            warning = failure_details(exc, 'series_delete_image_references_failed', 'api.series_delete.image_references_failed')
            return [], [warning['error']]

        for media_path in media_paths or []:
            raw_path = str(media_path or '').strip().replace('\\', '/')
            clean_path = raw_path.lstrip('/')
            if clean_path.startswith('covers/'):
                clean_path = clean_path[len('covers/'):]
            if not clean_path:
                continue

            try:
                if normalized_reference(media_path) in references:
                    continue
                candidate = os.path.realpath(os.path.join(covers_root, clean_path.replace('/', os.sep)))
                contained = os.path.commonpath((covers_root, candidate)) == covers_root
            except (OSError, ValueError):
                contained = False
            if not contained:
                warnings.append(_t('api.series_delete.image_path_skipped'))
                continue

            try:
                if os.path.isfile(candidate):
                    os.remove(candidate)
                    deleted.append(raw_path)
                    parent = os.path.dirname(candidate)
                    while parent != covers_root and os.path.commonpath((covers_root, parent)) == covers_root:
                        try:
                            os.rmdir(parent)
                        except OSError:
                            break
                        parent = os.path.dirname(parent)
            except OSError as exc:
                warning = failure_details(exc, 'series_delete_image_cleanup_failed', 'api.series_delete.image_cleanup_failed')
                warnings.append(warning['error'])

        return deleted, warnings

    @classmethod
    def delete_series_data(cls, db_type, book_id, library_id=None):
        db_type = str(db_type or '').strip().lower()
        if db_type not in cls.SUPPORTED_DB_TYPES:
            raise SeriesDeleteInputError('invalid_type', '일반 도서 또는 성인 도서 시리즈만 삭제할 수 있습니다.')

        lock_key = f'lock:db_write:{db_type}'
        lock_token = redis_acquire_lock(lock_key, ttl=120, wait_timeout=10.0)
        if not lock_token:
            raise SeriesDeleteBusy('다른 데이터베이스 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요.')

        try:
            result = SeriesDeleteRepository.delete_series_by_anchor(
                db_type,
                int(book_id),
                int(library_id) if library_id is not None else None,
            )
        finally:
            redis_release_lock(lock_key, lock_token)

        if not result:
            return None

        from services.problem_service import ProblemService
        ProblemService.on_books_deleted(db_type, library_id=result['library_id'])

        deleted_media, warnings = cls._delete_generated_media(result.get('unreferenced_media'))
        SeriesService.invalidate_all_books_cache(db_type=db_type)
        for pattern in (
            f'cache:history*:{db_type}:*',
            f'cache:recent_added*:{db_type}:*',
            f'cache:recommendations*:{db_type}:*',
        ):
            redis_delete_pattern(pattern)

        return {
            **result,
            'deleted_media_count': len(deleted_media),
            'warnings': warnings,
        }
