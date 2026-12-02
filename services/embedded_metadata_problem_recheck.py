# -*- coding: utf-8 -*-
"""Bounded background rechecks for scanner embedded-metadata problems."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from repositories.problem_repository import ProblemRepository
from services.problem_service import ProblemService, now_ms

MIN_AGE_MS = 2 * 60 * 1000
RECHECK_INTERVAL_MS = 60 * 1000
RETRY_AFTER_MS = 6 * 60 * 60 * 1000
MAX_CANDIDATES = 30
MAX_PENDING = 1

_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='embedded-metadata-recheck')
_pending = set()
_attempted_at = {}
_last_query_ms = 0
_candidate_offset = 0


def _is_embedded_message(message):
    return str(message or '').startswith('EmbeddedMetadataRead:')


def _parse_metadata(path, file_format):
    fmt = str(file_format or '').lower().lstrip('.')
    status = {}
    if fmt in ('epub', 'pdf'):
        from tools.scanner.metadata import parse_embedded_metadata
        parse_embedded_metadata(path, fmt, is_remote=False, status_out=status)
    elif fmt in ('cbz', 'zip'):
        from tools.scanner.metadata import parse_comicinfo_from_cbz
        parse_comicinfo_from_cbz(path, is_remote=False, status_out=status)
    else:
        return False, f'지원하지 않는 파일 형식: {fmt or "알 수 없음"}'
    if status.get('parsed'):
        return True, ''
    return False, str(status.get('error') or '내장 메타데이터를 읽지 못했습니다')


def _safe_reason(reason, path):
    text = str(reason or '').strip()
    for value in (path, os.path.basename(path or '')):
        if value:
            text = text.replace(value, '[파일]')
    return text[:300] or '내장 메타데이터를 읽지 못했습니다'


def _same_occurrence(candidate):
    current = ProblemRepository.get(
        candidate.get('code'), candidate.get('db_type'), 'book', str(candidate.get('target_id'))
    )
    return bool(
        current
        and current.get('status') == 'open'
        and int(current.get('id') or 0) == int(candidate.get('id') or 0)
        and int(current.get('last_seen_ms') or 0) == int(candidate.get('last_seen_ms') or 0)
        and _is_embedded_message(current.get('message'))
    )


def _recheck(candidate, key):
    try:
        if not _same_occurrence(candidate):
            return
        db_type = str(candidate.get('db_type') or 'general').lower()
        target_id = str(candidate.get('target_id') or '')
        if db_type not in ('general', 'adult') or not target_id.isdigit():
            return

        from services.book_diagnosis_service import FS_TIMEOUT_SECONDS, _load_book, _with_timeout
        book = _load_book(db_type, int(target_id))
        if not book or book.get('is_deleted'):
            return
        path = str(book.get('file_path') or '')
        if not path or path.startswith(('gdrive:', 'gdrive://', 'http://', 'https://')):
            return
        target_path = str(candidate.get('target_path') or '')
        if target_path:
            from tools.scanner.path_utils import canonical_path
            if canonical_path(target_path) != canonical_path(path):
                return

        file_format = str(book.get('file_format') or os.path.splitext(path)[1]).lower().lstrip('.')
        done, value = _with_timeout(
            lambda: _parse_metadata(path, file_format),
            seconds=FS_TIMEOUT_SECONDS,
            key=('embedded-metadata-recheck', path, file_format),
        )
        if not _same_occurrence(candidate):
            return
        if done and value and value[0]:
            if ProblemService.resolve_occurrence_if_unchanged(
                candidate.get('id'), candidate.get('last_seen_ms')
            ):
                print(f"[EmbeddedMetadataRecheck] resolved occurrence {candidate.get('id')}")
            return

        reason = f'파일 읽기 시간 초과 ({FS_TIMEOUT_SECONDS}초)' if not done else _safe_reason(value[1], path)
        message = f'EmbeddedMetadataRead: {file_format.upper()} 내장 메타데이터 재확인 실패: {reason}'
        ProblemService.update_occurrence_message_if_unchanged(
            candidate.get('id'), candidate.get('last_seen_ms'), message
        )
    except Exception as e:
        print(f"[EmbeddedMetadataRecheck] occurrence {candidate.get('id')} failed: {e}")
    finally:
        with _lock:
            _pending.discard(key)


def schedule_rechecks():
    """Schedule at most one stale item per process per minute."""
    global _last_query_ms, _candidate_offset
    now = now_ms()
    with _lock:
        if now - _last_query_ms < RECHECK_INTERVAL_MS or _pending:
            return
        _last_query_ms = now
    try:
        candidates = ProblemRepository.list_embedded_metadata_candidates(
            now - MIN_AGE_MS, limit=MAX_CANDIDATES, offset=_candidate_offset
        )
    except Exception as e:
        print(f"[EmbeddedMetadataRecheck] candidate lookup failed: {e}")
        return
    with _lock:
        _candidate_offset = _candidate_offset + len(candidates) if candidates else 0

    for candidate in candidates:
        key = (int(candidate.get('id') or 0), int(candidate.get('last_seen_ms') or 0))
        with _lock:
            attempted = _attempted_at.get(key, 0)
            if now - attempted < RETRY_AFTER_MS or len(_pending) >= MAX_PENDING:
                continue
            _pending.add(key)
            _attempted_at[key] = now
            if len(_attempted_at) > 2048:
                expired = [k for k, stamp in _attempted_at.items() if now - stamp > 7 * 24 * 60 * 60 * 1000]
                for old_key in expired:
                    _attempted_at.pop(old_key, None)
        try:
            _executor.submit(_recheck, candidate, key)
        except Exception:
            with _lock:
                _pending.discard(key)
                _attempted_at.pop(key, None)
            raise
        break
