import atexit
import logging
import os
from datetime import datetime

from repositories.reading_progress_repository import ReadingProgressRepository
from services.webhook_dispatcher import (
    build_book_event_payload,
    dispatch_standard_book_event,
    _to_unix_timestamp,
)
from utils.redis_helper import get_redis_client, make_key
from services import progress_queue

logger = logging.getLogger("kiwiki")


def get_progress_flush_interval_seconds():
    try:
        return max(1, int(os.environ.get('PROGRESS_FLUSH_INTERVAL_SEC', '2') or '2'))
    except (TypeError, ValueError):
        return 2

class ReadingProgressService:
    @staticmethod
    def record_progress(db_type: str, book_id, page_idx: int, total_pages: int, user_id=1,
                        epub_session=None, flush_immediately=False, _hops=0):
        """Queue a shared reader position or commit it directly if Redis is unavailable.

        Returns None when the book is gone: a category delete removed it after the request
        found it. A book that a category move took to the other database is saved there."""
        redis_client = get_redis_client()
        member = f'{db_type}:{user_id}:{book_id}'
        pending = progress_queue.read(redis_client, member)
        book_row = ReadingProgressRepository.get_progress_state(db_type, book_id, user_id)
        if book_row is None:
            from repositories.book_transfer_map import MAX_HOPS, locate
            moved = locate(db_type, book_id) if _hops < MAX_HOPS else None
            if moved is None:
                logger.info('Reader progress dropped: the book was removed')
                return None
            return ReadingProgressService.record_progress(
                moved[0], moved[1], page_idx, total_pages, user_id=user_id, epub_session=epub_session,
                flush_immediately=flush_immediately, _hops=_hops + 1)
        state = book_row

        try:
            page_idx = int(page_idx)
        except Exception:
            page_idx = 0

        try:
            total_pages = int(total_pages)
        except Exception:
            total_pages = 0

        file_format = (book_row['file_format'] or '').lower() if book_row else ''
        is_epub = file_format == 'epub'

        # EPUB은 저장 단위를 0~100 퍼센트로 정규화하여 크로스 디바이스 오차를 줄인다.
        if is_epub:
            raw_total = max(1, total_pages)
            raw_idx = max(0, page_idx)
            try:
                precise_percent = (epub_session or {}).get('percent')
                normalized_percent = int(round(float(precise_percent))) if precise_percent is not None else int(round(((raw_idx + 1) / raw_total) * 100))
            except (ValueError, TypeError, OverflowError):
                normalized_percent = int(round(((raw_idx + 1) / raw_total) * 100))
            normalized_percent = max(0, min(100, normalized_percent))
            total_pages = 100
            page_idx = max(0, normalized_percent - 1)

        # 실제 프론트엔드에서 전달된 총 페이지(챕터) 수를 기반으로 DB 업데이트
        if total_pages > 0 and book_row and book_row['total_pages'] != total_pages:
            ReadingProgressRepository.update_book_total_pages(db_type, book_id, total_pages)

        pages_read = normalized_percent if is_epub else page_idx + 1
        is_completed = 0
        if total_pages > 0:
            if (pages_read / total_pages) >= 0.95 or pages_read >= total_pages:
                is_completed = 1

        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        epub_session = epub_session or {}
        last_epub_cfi = epub_session.get('cfi')
        last_epub_href = epub_session.get('href')
        last_epub_spine_index = epub_session.get('index')
        last_epub_percent = epub_session.get('percent')
        last_epub_fingerprint = epub_session.get('fingerprint')

        if is_epub:
            if last_epub_percent is None:
                last_epub_percent = max(0, min(100, int(page_idx + 1)))
            else:
                try:
                    last_epub_percent = int(round(float(last_epub_percent)))
                except Exception:
                    last_epub_percent = max(0, min(100, int(page_idx + 1)))
                last_epub_percent = max(0, min(100, last_epub_percent))

        has_epub_pointer_update = (
            last_epub_cfi is not None
            or last_epub_href is not None
            or last_epub_spine_index is not None
            or last_epub_percent is not None
            or last_epub_fingerprint is not None
        )
        last_epub_updated_at = now_str if has_epub_pointer_update else None

        # 사용자의 최근 읽은 도서 캐시 무효화 (대시보드 실시간 반영)
        previous = progress_queue.visible(pending, state) or state
        old_pages = previous.get('pages_read') or 0
        old_completed = previous.get('is_completed') or 0

        if old_completed == 1:
            is_completed = 1

        delta = max(0, pages_read - old_pages)

        progress_payload = {
            'pages_read': pages_read,
            'is_completed': is_completed,
            'last_read_at': now_str,
            'last_epub_cfi': last_epub_cfi,
            'last_epub_href': last_epub_href,
            'last_epub_spine_index': last_epub_spine_index,
            'last_epub_percent': last_epub_percent,
            'last_epub_fingerprint': last_epub_fingerprint,
            'last_epub_updated_at': last_epub_updated_at,
            'delta': delta
        }

        queued = False
        if redis_client and not flush_immediately:
            try:
                progress_queue.publish(redis_client, member, progress_payload, state)
                queued = True
            except Exception as error:
                from repositories.progress_write_order import BARRIER, ProgressBookGone, number
                if isinstance(error, ProgressBookGone):
                    # A category step removed the book meanwhile; the direct write follows it.
                    logger.info('Reader progress book left during the save; writing directly')
                else:
                    logger.warning('Redis progress queue unavailable: %s', type(error).__name__)
                progress_payload['_publish_epoch'] = number(state.get('reserved_token'), BARRIER)
        if not queued:
            # A direct commit is immediately visible to every worker. Its epoch
            # also prevents an older Redis entry from returning after an outage.
            try:
                ReadingProgressRepository.batch_flush_progress_items(
                    db_type, [{**progress_payload, 'user_id': user_id, 'book_id': book_id,
                               '_reader_direct': True, '_previous_pending': pending}]
                )
            except Exception:
                if not flush_immediately:
                    raise
                # The existing explicit-save contract reports a retryable 503.
                # If Redis is available, keep the position for a later flush.
                if redis_client:
                    try:
                        progress_queue.publish(redis_client, member, progress_payload, state)
                    except Exception as error:
                        logger.warning('Could not queue deferred progress: %s', type(error).__name__)
                return False

        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:{user_id}:*")
        except Exception:
            pass

        # 표준 이벤트 웹훅(book.read / book.finish) 발행
        try:
            account_name = f"user-{user_id}"
            try:
                username = ReadingProgressRepository.get_username_by_id(db_type, user_id)
                if username:
                    account_name = str(username)
            except Exception:
                pass

            effective_total_pages = total_pages if total_pages > 0 else (book_row['total_pages'] if book_row else 0)
            if effective_total_pages and effective_total_pages > 0:
                progress_percent = max(0, min(100, int(round((pages_read / effective_total_pages) * 100))))
            else:
                progress_percent = 0

            fmt = (book_row['file_format'] or '').lower() if book_row else ''
            location = None
            if fmt == 'epub':
                if last_epub_href:
                    location = last_epub_href
                elif last_epub_cfi:
                    location = last_epub_cfi
                elif last_epub_spine_index is not None:
                    location = f"spine:{last_epub_spine_index}"
            elif fmt == 'txt':
                location = f"chunk:{max(1, page_idx + 1)}"
            elif pages_read > 0:
                location = f"page:{pages_read}"

            metadata = {
                'type': 'book',
                'format': fmt,
                'title': (book_row['title'] if book_row else '') or '',
                'author': (book_row['author'] if book_row else '') or '',
                'publisher': (book_row['publisher'] if book_row else '') or '',
                'series': (book_row['series_name'] if book_row else '') or None,
                'seriesIndex': None,
                'progress': progress_percent,
                'totalPages': int(effective_total_pages) if effective_total_pages and effective_total_pages > 0 else None,
                'currentLocation': location,
                'addedAt': _to_unix_timestamp(book_row['created_at'] if book_row else None),
            }

            account = {
                'id': int(user_id),
                'title': account_name,
            }

            should_emit_read = delta > 0
            should_emit_finish = old_completed == 0 and is_completed == 1

            if should_emit_read:
                payload = build_book_event_payload('book.read', account=account, metadata=metadata, user=True)
                dispatch_standard_book_event(payload)

            if should_emit_finish:
                payload = build_book_event_payload('book.finish', account=account, metadata=metadata, user=True)
                dispatch_standard_book_event(payload)
        except Exception as webhook_err:
            print(f"[Progress Webhook] dispatch skipped due to error: {webhook_err}")

        return True

    @staticmethod
    def get_progress_state(db_type: str, book_id, user_id=1):
        # Read pending first. If a flush ends between these reads, the DB
        # already contains it; if still in flight the pending value is visible.
        pending = progress_queue.read(get_redis_client(), f'{db_type}:{user_id}:{book_id}')
        row = ReadingProgressRepository.get_progress_state(db_type, book_id, user_id)
        if not row:
            return None

        pending_visible = progress_queue.visible(pending, row)
        if pending_visible:
            row.update(pending_visible)
            row['reset_to_start'] = 0
        file_format = (row['file_format'] or '').lower()
        total_pages = row['total_pages'] if row['total_pages'] is not None else 0
        pages_read = row['pages_read'] if row['pages_read'] is not None else 0
        last_read_at = row['last_read_at']
        last_epub_cfi = row['last_epub_cfi']
        last_epub_href = row['last_epub_href']
        last_epub_spine_index = row['last_epub_spine_index']
        last_epub_percent = row['last_epub_percent'] if row['last_epub_percent'] is not None else 0
        last_epub_fingerprint = row['last_epub_fingerprint']
        last_epub_updated_at = row['last_epub_updated_at']

        # 로드 시점에는 DB를 변경하지 않고, 응답 값만 비파괴 정규화
        if file_format == 'epub':
            normalized_total = 100
            normalized_pages = pages_read

            if last_epub_percent:
                normalized_pages = last_epub_percent

            try:
                normalized_pages = int(normalized_pages)
            except Exception:
                normalized_pages = 0

            normalized_pages = max(0, min(100, normalized_pages))

            total_pages = normalized_total
            pages_read = normalized_pages

        return {
            'total_pages': total_pages,
            'pages_read': pages_read,
            'last_read_at': last_read_at,
            'reset_to_start': bool(row.get('reset_to_start')),
            'epub_session': {
                'cfi': last_epub_cfi,
                'href': last_epub_href,
                'index': last_epub_spine_index,
                'percent': last_epub_percent,
                'fingerprint': last_epub_fingerprint,
                'updatedAt': last_epub_updated_at,
            },
        }

    @staticmethod
    def mark_unread(db_type: str, book_id, user_id=1, series_name=None, library_id=None,
                    return_book_ids=False):
        if series_name and library_id is not None:
            book_ids = ReadingProgressRepository.delete_user_progress_by_series(
                db_type, series_name, library_id, user_id,
                representative_book_id=book_id if db_type in ('general', 'adult') else None
            )
        else:
            ReadingProgressRepository.delete_user_progress_by_book(db_type, book_id, user_id)
            book_ids = [book_id]

        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:{user_id}:*")
        except Exception:
            pass

        if db_type == 'audiobook':
            client = get_redis_client()
            if client:
                try:
                    for target in book_ids:
                        client.delete(make_key(f'user:audiobook_progress:{user_id}:{target}'))
                except Exception as error:
                    logger.warning('Could not clear audiobook progress cache: %s', type(error).__name__)

        return book_ids if return_book_ids else len(book_ids)

    @staticmethod
    def mark_read(db_type: str, book_id, user_id=1, series_name=None, library_id=None):
        """도서(또는 시리즈 전체)를 현재 사용자 기준 완독(100%) 처리 - mark_unread의 대칭 동작.
        video는 완독 처리 인프라가 아직 없어 지원하지 않는다 (호출측에서 사전에 걸러야 함)."""
        if series_name and library_id is not None:
            book_ids = ReadingProgressRepository.get_book_ids_by_series(db_type, series_name, library_id)
        else:
            book_ids = [book_id]

        if not book_ids:
            return 0

        if db_type == 'audiobook':
            total = 0
            for target_id in book_ids:
                total += ReadingProgressService.mark_audiobook_completed(target_id, user_id=user_id, track_ids=[])
            return total

        return ReadingProgressService.mark_books_completed(db_type, book_ids, user_id=user_id)

    @staticmethod
    def mark_books_completed(db_type: str, book_ids, user_id=1):
        """여러 권을 현재 사용자 기준 완독 처리합니다."""
        if not book_ids:
            return 0

        normalized_ids = []
        for raw_id in book_ids:
            try:
                book_id = int(raw_id)
            except Exception:
                continue
            if book_id > 0:
                normalized_ids.append(book_id)

        if not normalized_ids:
            return 0

        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        items = []
        for book_id in sorted(set(normalized_ids)):
            book_row = ReadingProgressRepository.get_book_for_progress(db_type, book_id)
            if not book_row and db_type in ('general', 'adult'):
                # 카테고리 이동이 방금 옮긴 권: 저장은 batch_flush_progress_items가 새 행으로 보낸다.
                from repositories.book_transfer_map import locate
                moved = locate(db_type, book_id)
                book_row = ReadingProgressRepository.get_book_for_progress(*moved) if moved else None
            if not book_row:
                continue

            file_format = str(book_row.get('file_format') or '').lower()
            total_pages = int(book_row.get('total_pages') or 0)

            if file_format == 'epub':
                pages_read = 100
                last_epub_percent = 100
                last_epub_updated_at = now_str
            else:
                pages_read = max(1, total_pages)
                last_epub_percent = None
                last_epub_updated_at = None

            items.append({
                'book_id': book_id,
                'user_id': int(user_id),
                'pages_read': pages_read,
                'is_completed': 1,
                'last_read_at': now_str,
                'last_epub_cfi': None,
                'last_epub_href': None,
                'last_epub_spine_index': None,
                'last_epub_percent': last_epub_percent,
                'last_epub_fingerprint': None,
                'last_epub_updated_at': last_epub_updated_at,
                'delta': 0,
            })

        if not items:
            return 0

        synced = ReadingProgressRepository.batch_flush_progress_items(db_type, items)

        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{db_type}:{user_id}:*")
        except Exception:
            pass

        return synced

    @staticmethod
    def mark_audiobook_completed(audiobook_id, user_id=1, track_ids=None):
        """오디오북 1개를 현재 사용자 기준 100% 완독 처리합니다."""
        try:
            aid = int(audiobook_id)
        except Exception:
            return 0

        if aid <= 0:
            return 0

        from repositories.audiobook_repository import AudiobookRepository

        audiobook = AudiobookRepository.get_audiobook_by_id(aid)
        if not audiobook:
            return 0

        tracks = AudiobookRepository.get_audiobook_tracks(aid) or []

        normalized_track_ids = set()
        for raw_tid in (track_ids or []):
            try:
                tid = int(raw_tid)
            except Exception:
                continue
            if tid > 0:
                normalized_track_ids.add(tid)

        current_track_id = None
        if tracks:
            preferred = [t for t in tracks if int(t.get('id') or 0) in normalized_track_ids]
            target_tracks = preferred if preferred else tracks
            target_tracks = sorted(
                target_tracks,
                key=lambda t: (int(t.get('track_number') or 0), int(t.get('id') or 0))
            )
            current_track_id = int(target_tracks[-1].get('id') or 0) or None

        total_duration = float(audiobook.get('total_duration') or 0.0)
        if total_duration <= 0 and tracks:
            total_duration = float(sum(float(t.get('duration') or 0.0) for t in tracks))

        AudiobookRepository.save_audiobook_progress(
            aid,
            int(user_id),
            current_track_id,
            max(0.0, total_duration),
            100.0,
            1.0,
            1,
            track_progress=[
                (int(track['id']), float(track.get('duration') or 0.0), 100.0, 1)
                for track in tracks
            ],
        )

        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern(f"cache:history*:{'audiobook'}:{user_id}:*")
        except Exception:
            pass
        try:
            from services.series_service import SeriesService
            SeriesService.invalidate_all_books_cache()
        except Exception:
            pass

        redis_client = get_redis_client()
        if redis_client:
            try:
                audio_progress_key = make_key(f"user:audiobook_progress:{user_id}:{aid}")
                redis_client.delete(audio_progress_key)
            except Exception as e:
                logger.warning(f"[Redis] mark_audiobook_completed cache invalidation failed: {e}")

        return 1

    @staticmethod
    def flush_progress_cache():
        chunk_size = max(1, int(os.environ.get('PROGRESS_FLUSH_CHUNK_SIZE', '200') or '200'))
        return progress_queue.flush(get_redis_client(), ReadingProgressRepository, chunk_size)


def _flush_on_exit():
    try:
        ReadingProgressService.flush_progress_cache()
    except Exception as error:
        logger.warning('Pending reader progress retained for the next worker: %s', type(error).__name__)


atexit.register(_flush_on_exit)
