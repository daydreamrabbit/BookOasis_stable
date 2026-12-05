"""Core settings operations. Dispatch is restricted to the built-in metadata implementation."""
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import os
import sqlite3
import stat
import re
import threading

from flask import current_app

from builtin_providers.rabbit import RabbitPluginsMetadataProvider, author_repair, series_refresh
from builtin_providers.rabbit import rabbit_plugins, ridi_http
from builtin_providers.rabbit.deferred_metadata import describe_hold
from services.metadata_collection_history import get_history
from utils import file_lock
from utils.i18n import _t


OPERATION_METHODS = {
    'series-status': 'GET', 'holds': 'GET', 'author-status': 'GET', 'history': 'GET',
    'series-refresh': 'POST', 'series-optimize': 'POST', 'hold-confirm': 'POST',
    'cover-restore': 'POST', 'author-scan': 'POST', 'author-apply': 'POST',
}
_FIELDS = {
    'history': {'page', 'q', 'status', 'run_id', 'library_id'},
    'hold-confirm': {'book_id'}, 'author-apply': {'book_ids'}, 'author-scan': {'library_id'},
}
_refresh_lock = threading.Lock()


class OperationError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def operation_method(name):
    if name in OPERATION_METHODS:
        return OPERATION_METHODS[name]
    raise OperationError(404, '등록되지 않은 메타데이터 작업입니다.')


def _positive(value, field, maximum=2**63 - 1):
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= maximum:
        raise OperationError(400, f'{field} 값이 올바르지 않습니다.')
    return value


def _parameters(name, data):
    if data.keys() - (_FIELDS.get(name, set()) | {'type'}):
        raise OperationError(400, '이 작업에서 지원하지 않는 인수가 있습니다.')
    result = dict(data)
    kind = result.pop('type', 'general' if OPERATION_METHODS[name] == 'GET' else None)
    supported = ('general',) if name.startswith('series-') else ('general', 'adult')
    if kind not in supported and not (name == 'holds' and kind == 'all'):
        raise OperationError(400, '도서 유형을 확인해 주세요.')
    if 'library_id' in result:
        result['library_id'] = _positive(result['library_id'], 'library_id')
    if name == 'hold-confirm':
        result['book_id'] = _positive(result.get('book_id'), 'book_id')
    if name == 'author-apply':
        ids = result.get('book_ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
            raise OperationError(400, '복구할 도서를 1개에서 500개까지 선택해 주세요.')
        result['book_ids'] = list(dict.fromkeys(_positive(i, 'book_ids') for i in ids))
    if name == 'history':
        result['page'] = _positive(result.get('page', 1), 'page', 100000)
        for field, size in (('run_id', 64), ('q', 200), ('status', 32)):
            value = result.get(field, '')
            if not isinstance(value, str) or len(value) > size:
                raise OperationError(400, f'{field} 값이 올바르지 않습니다.')
    return kind, result


def media_store_present(kind):
    import database
    return database.is_mariadb_mode() or Path(database.get_db_path(kind)).is_file()


def _history(kind, data):
    result = get_history(data.get('run_id', ''), data['page'], data.get('q', ''),
                         data.get('status', ''), data.get('library_id'), kind, scope_type=True)
    if result is None:
        raise OperationError(404, '요청한 도서 유형의 수집 이력을 찾지 못했습니다.')
    return {'success': True, **result}


def _holds(provider, kinds):
    result = {'success': True, 'holds': [], 'warnings': []}
    for kind in kinds:
        if not media_store_present(kind):
            continue
        try:
            gateway = provider.get_db_gateway(kind)
            config = provider.get_plugin_config(kind, {}) or {}
            entries = rabbit_plugins._metadata_hold_entries(gateway, kind)
            cooling = ridi_http.cooling_down()
            for entry in entries:
                entry['auto_status'] = describe_hold(entry, config, gateway, cooling)
            result['holds'].extend(entries)
        except Exception:
            if kind == 'adult' and len(kinds) > 1:
                result['warnings'].append('성인 도서 보류 목록을 읽지 못했습니다.')
            else:
                raise
    return result


def _enabled():
    from services.media_settings_service import MediaSettingsService
    return MediaSettingsService.is_enabled()


# These are the columns used by the built-in provider's manual Series search.
_SEARCH_COLUMNS = frozenset((
    'id', 'title', 'native_title', 'secondary_titles_ko', 'titles', 'type', 'links',
    'authors', 'artists', 'cover_raw_url', 'status', 'content_rating',
))


@lru_cache(maxsize=16)
def _inspect_series_dump(path, identity):
    # The fingerprint keys the cache across replacements and in-place updates.
    # This is a schema probe for search, including valid zero-row catalogs.
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            columns = {str(row[1]).casefold() for row in db.execute('PRAGMA table_info(Series)')}
    except sqlite3.OperationalError:
        raise  # Retry transient open or I/O failures on the next request.
    except sqlite3.DatabaseError:
        return 'error'
    return 'available' if _SEARCH_COLUMNS.issubset(columns) else 'error'


def _dump_status(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'error'
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        return 'error'
    try:
        # An immutable reader would miss uncheckpointed WAL rows or a hot
        # journal. Leave these live files to the normal search connection.
        for suffix in ('-wal', '-journal'):
            try:
                if path.with_name(path.name + suffix).stat().st_size:
                    return 'unchecked'
            except FileNotFoundError:
                pass
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return _inspect_series_dump(path, identity)
    except (OSError, sqlite3.Error):
        return 'error'


def _optimize(provider):
    path = provider._series_db_path()
    if not path.is_file():
        return {'success': False, 'database_path': str(path), 'error': 'Series 덤프 파일을 찾지 못했습니다.'}
    # A refresh publishes and may retire the active file. Do not compact it concurrently.
    with (path.parent / '.rabbit-series-refresh.lock').open('a+b') as guard:
        try:
            file_lock.flock(guard.fileno(), file_lock.LOCK_EX | file_lock.LOCK_NB)
        except BlockingIOError:
            raise OperationError(409, 'Series 덤프를 갱신 중입니다. 완료 후 최적화해 주세요.')
        try:
            return {**provider._optimize_series_db(), 'database_path': str(path)}
        finally:
            file_lock.flock(guard.fileno(), file_lock.LOCK_UN)


def _refresh(provider):
    result = series_refresh.status(provider)
    if not _refresh_lock.acquire(blocking=False):
        return {**result, 'queued': False}
    lease = None
    try:
        # Reserve the interprocess lock before reporting that a job was queued.
        lease = series_refresh.claim_refresh_lock(provider._series_db_path().parent, file_lock, create=True)
        if lease is None:
            _refresh_lock.release()
            return {**result, 'queued': False}
        app = current_app._get_current_object()

        def worker():
            try:
                with lease, app.app_context():
                    series_refresh.run_once(provider, file_lock, force=True, is_allowed=_enabled, claimed_lock=lease)
            except Exception as error:
                app.logger.warning('Metadata Series refresh failed (%s)', type(error).__name__)
            finally:
                _refresh_lock.release()

        threading.Thread(target=worker, name='metadata-series-refresh', daemon=True).start()
    except BaseException:
        if lease is not None:
            lease.close()
        _refresh_lock.release()
        raise
    return {**result, 'queued': True}


def dispatch(name, data, permitted):
    method = operation_method(name)
    kind, params = _parameters(name, data)
    if kind == 'adult' and not permitted('adult'):
        raise OperationError(403, '성인 도서에 접근할 권한이 없습니다.')
    if method == 'POST' and not _enabled():
        raise OperationError(409, '통합 메타데이터 기능을 켠 뒤 다시 시도해 주세요.')
    if name == 'history':
        return _history(kind, params), 200
    if name == 'author-status' and not media_store_present(kind):
        return {'success': True, 'status': 'idle', 'items': []}, 200

    provider = RabbitPluginsMetadataProvider()
    provider.start_refresh_on_request = False
    if name == 'series-status':
        result = series_refresh.status(provider)
        result['schedule'] = _t('api.series_refresh_schedule', time=result['schedule_time'])
        result['dump_status'] = _dump_status(Path(result['active_path']))
        result['enabled'] = result['enabled'] and _enabled()
    elif name == 'series-refresh':
        result = _refresh(provider)
        return result, 202
    elif name == 'series-optimize':
        result = _optimize(provider)
    elif name == 'holds':
        kinds = [kind]
        if kind == 'all':
            kinds = ['general', 'adult'] if permitted('adult') else ['general']
        result = _holds(provider, kinds)
    elif name == 'hold-confirm':
        result = provider._confirm_same_work(kind, params['book_id'])
    elif name == 'cover-restore':
        changed = rabbit_plugins._reconcile_external_covers(provider, kind)
        if changed:
            from services.series_service import SeriesService
            SeriesService.invalidate_all_books_cache(kind)
        result = {'success': True, 'updated_books': changed}
    elif name == 'author-status':
        result = author_repair.status(provider, kind, read_only=True)
    elif name == 'author-scan':
        result = author_repair.scan(provider, kind, params)
    else:  # author-apply
        result = author_repair.apply(provider, kind, params)
    if not result.get('success'):
        return {**result, 'error': result.get('error') or result.get('message') or '작업을 완료하지 못했습니다.'}, 409
    return result, 202 if name == 'author-scan' and result.get('status') == 'running' else 200
