# -*- coding: utf-8 -*-
"""Basic-auth 실패 제한: IP와 사용자명을 함께 묶어 공유망의 다른 계정을 보호한다."""
import threading
import time
from collections import deque

MAX_FAILURES = 10
WINDOW_SECONDS = 300
BLOCK_SECONDS = 300
_MAX_TRACKED = 10000

_lock = threading.Lock()
_failures = {}  # (ip, normalized username) -> deque[timestamp]
_blocked = {}   # (ip, normalized username) -> unblock timestamp


def _key(ip, username):
    normalized = str(username or '').strip().casefold()[:160]
    return (str(ip or ''), normalized) if ip and normalized else None


def _prune(now):
    for key in [key for key, until in _blocked.items() if until <= now]:
        _blocked.pop(key, None)
    if len(_failures) > _MAX_TRACKED:
        for key, queue in list(_failures.items()):
            if not queue or queue[-1] < now - WINDOW_SECONDS:
                _failures.pop(key, None)
        while len(_failures) > _MAX_TRACKED:
            _failures.pop(next(iter(_failures)))


def retry_after(ip, username, now=None):
    key = _key(ip, username)
    if key is None:
        return 0
    now = time.time() if now is None else now
    with _lock:
        until = _blocked.get(key)
        if until is None:
            return 0
        if until <= now:
            _blocked.pop(key, None)
            return 0
        return max(1, int(until - now + 0.999))


def record_failure(ip, username, where='', now=None):
    key = _key(ip, username)
    if key is None:
        return False
    now = time.time() if now is None else now
    with _lock:
        _prune(now)
        queue = _failures.setdefault(key, deque())
        queue.append(now)
        while queue and queue[0] < now - WINDOW_SECONDS:
            queue.popleft()
        if len(queue) >= MAX_FAILURES and key not in _blocked:
            _blocked[key] = now + BLOCK_SECONDS
            queue.clear()
            # 사용자명은 로그에 남기지 않고, 실제 차단 범위는 개별 계정/IP 조합이다.
            print(f"[AUTH-THROTTLE] blocked client for {BLOCK_SECONDS}s after {MAX_FAILURES} failed logins within {WINDOW_SECONDS}s ({where or '-'})")
            return True
    return False


def record_success(ip, username):
    key = _key(ip, username)
    if key is None:
        return
    with _lock:
        _failures.pop(key, None)


def reset():
    with _lock:
        _failures.clear()
        _blocked.clear()


def abort_if_blocked(where='', username=''):
    from flask import Response, abort, request
    wait = retry_after(request.remote_addr, username)
    if wait:
        response = Response('Too many failed logins. Try again later.\n', status=429,
                            mimetype='text/plain; charset=utf-8')
        response.headers['Retry-After'] = str(wait)
        response.headers['Cache-Control'] = 'no-store'
        abort(response)


def note_result(ok, where='', username=''):
    from flask import request
    if ok:
        record_success(request.remote_addr, username)
    else:
        record_failure(request.remote_addr, username, where=f"{where} {request.path}".strip())
