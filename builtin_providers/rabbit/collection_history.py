"""Persistent per-series automatic collection history; manual searches bypass it."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from .runtime_user import runtime_user_id
import hashlib
import json
from pathlib import Path
import tempfile
import time

priority_failed = ContextVar('rabbit_metadata_priority_failed', default='')
fetch_failed = ContextVar('rabbit_metadata_fetch_failed', default=False)
# Set by an automatic search that used the other providers in place of an
# unavailable priority Ridi. Such a result only fills empty fields.
ridi_fallback = ContextVar('rabbit_metadata_ridi_fallback', default=False)
# The earliest time a retry can reach a skipped provider (the end of a Ridi
# cooldown). A retry before it would only repeat the other providers' search.
retry_not_before = ContextVar('rabbit_metadata_retry_not_before', default=0.0)


@dataclass
class DeliveryAttempt:
    delivery_id: str
    retry_needed: bool = False
    retry_at: float | None = None
    scheduled_retries: int = 0

    def keep_retry(self, retry_at=0.0):
        self.retry_needed = True
        if self.retry_at is None or retry_at < self.retry_at:
            self.retry_at = retry_at

    def record_retry(self, state, *, scheduler_enabled):
        if scheduler_enabled and state.get('book_id') and state.get('library_id') and state.get('series_name'):
            self.scheduled_retries += 1
        else:
            self.keep_retry(float(state.get('retry_at') or 0))


_delivery = ContextVar('rabbit_scan_delivery', default=None)


@contextmanager
def track_delivery(delivery_id):
    """Collect outcomes from both regular metadata and completion-field attempts."""
    current = DeliveryAttempt(delivery_id)
    token = _delivery.set(current)
    try:
        yield current
    finally:
        _delivery.reset(token)


def fingerprint(files, config, kind):
    raw = json.dumps([files, config, kind], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _series_identity(db_type, library_id, series):
    return hashlib.sha256(json.dumps([db_type, library_id, series.casefold()],
                                     ensure_ascii=False).encode()).hexdigest()


def _saved_attempt(gateway, key):
    saved = gateway.get_setting(key)
    if isinstance(saved, dict):
        saved = saved.get('value')
    try:
        state = json.loads(saved or '{}')
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _completion_key(db_type, library_id, series):
    return 'rabbit_plugins:completion-history:v1:' + _series_identity(db_type, library_id, series)


def saved_completion(gateway, db_type, library_id, series, signature):
    saved = _saved_attempt(gateway, _completion_key(db_type, library_id, series))
    return saved if saved.get('signature') == signature else {}


def remember_confirmation(gateway, db_type, library_id, series, history, fields):
    # Retain the confirmed values before row-level gateway commits so a
    # restarted worker can finish the remaining volumes without another search.
    history['confirmed'] = fields
    gateway.set_setting(_completion_key(db_type, library_id, series), json.dumps(history))


@contextmanager
def attempt(gateway, db_type, library_id, series, signature, flock, book_id=None, config=None,
            *, completion=False):
    identity = _series_identity(db_type, library_id, series)
    key = (_completion_key(db_type, library_id, series) if completion
           else 'rabbit_plugins:collection-history:v1:' + identity)
    user = runtime_user_id()
    delivery = _delivery.get()
    from .deferred_metadata import delay_seconds
    configured_delay = delay_seconds(config or {})
    # The scheduled collector reads regular series history only. Completion
    # attempts still need their scan IDs, including final-volume markers.
    scheduler_enabled = bool(configured_delay) and not completion
    path = Path(tempfile.gettempdir()) / ('rabbit-collection-' + user + '-' + identity + '.lock')
    with path.open('a+b') as lock:
        try:
            flock.flock(lock.fileno(), flock.LOCK_EX | flock.LOCK_NB)
        except BlockingIOError:
            if delivery is not None:
                delivery.keep_retry()
            yield None
            return
        priority_token = priority_failed.set('')
        token = fetch_failed.set(False)
        fallback_token = ridi_fallback.set(False)
        not_before_token = retry_not_before.set(0.0)
        state = None
        try:
            saved = _saved_attempt(gateway, key)
            same_delivery_finished = (
                delivery is not None and saved.get('delivery_id') == delivery.delivery_id
                and saved.get('status') in ('applied', 'no_match', 'hold')
            )
            if (saved.get('signature') == signature and
                    (same_delivery_finished or (completion and saved.get('status') == 'applied') or
                     float(saved.get('retry_at') or 0) > time.time())):
                if delivery is not None and saved.get('status') == 'retry':
                    delivery.record_retry(saved, scheduler_enabled=scheduler_enabled)
                yield None
                return
            state = {'signature': signature, 'status': 'retry', 'book_id': book_id,
                     'library_id': library_id, 'series_name': series}
            if completion and saved.get('signature') == signature and isinstance(saved.get('confirmed'), dict):
                state['confirmed'] = saved['confirmed']
            yield state
        finally:
            try:
                if state is not None:
                    if fetch_failed.get():
                        state['status'] = 'retry'
                    if delivery is not None:
                        state['delivery_id'] = delivery.delivery_id
                    state['checked_at'] = time.time()
                    # A valid response with absent fields is not a network
                    # failure. Revisit unchanged works at most once a day.
                    delay = configured_delay or 300
                    state['retry_at'] = state['checked_at'] + (delay if state['status'] == 'retry' else 86400)
                    if state['status'] == 'retry':
                        state['retry_at'] = max(state['retry_at'], float(retry_not_before.get() or 0))
                    gateway.set_setting(key, json.dumps(state))
                    # Acknowledge the scan chunk only after saving the retry
                    # record that the scheduled collector will use.
                    if delivery is not None and state['status'] == 'retry':
                        delivery.record_retry(state, scheduler_enabled=scheduler_enabled)
            finally:
                priority_failed.reset(priority_token)
                fetch_failed.reset(token)
                ridi_fallback.reset(fallback_token)
                retry_not_before.reset(not_before_token)
                flock.flock(lock.fileno(), flock.LOCK_UN)
