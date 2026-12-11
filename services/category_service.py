# -*- coding: utf-8 -*-
import re
import threading
import database
from repositories.category_repository import CategoryRepository
from utils.bounded_cache import BoundedCache
from utils.db_engine import is_postgresql_mode
from utils.library_errors import LibraryFormError
from utils.media_types import DEFAULT_LIBRARY_KINDS, UNSPECIFIED_LIBRARY_KIND
from utils.i18n import _t

# 서재 배지의 작품·권수. 볼 수 있는 책을 모두 세는 무거운 쿼리라, 열 수 있는 서재 묶음·연령 상한·성인 키워드·
# 도서 캐시 신호(BOOKS_CACHE_EPOCH)가 같은 계정끼리 결과를 나눠 쓴다. 책이 바뀌면 신호가 바뀌어 다시 센다.
# 신호를 바꾸지 않는 쓰기는 10분 뒤에 반영된다(상세검색 선택값과 같은 방식: services/advanced_search_service.py).
_READER_COUNTS_TTL = 10 * 60
_READER_COUNTS = BoundedCache(ttl=_READER_COUNTS_TTL, max_bytes=4 * 1024 * 1024, max_items=256)
_READER_COUNTS_LOCK = threading.Lock()


def _reader_library_counts(db_type, user_id, rating):
    from repositories.rated_series_page import library_counts_for_reader
    try:
        from services.advanced_search_service import _permitted_libraries
        from services.content_rating_service import ContentRatingService
        from services.series_service import read_durable_books_cache_epoch
        permitted = _permitted_libraries(db_type, user_id)
        epoch = read_durable_books_cache_epoch(db_type)
        keywords = tuple(sorted(set(ContentRatingService.get_adult_keywords()))) if rating < 20 else ()
    except Exception:
        # Without a verified key the live count stays the answer.
        return library_counts_for_reader(db_type, user_id, rating)
    key = (db_type, int(rating), permitted, epoch, keywords)
    with _READER_COUNTS_LOCK:
        cached = _READER_COUNTS.get(key)
    if cached is None:
        cached = library_counts_for_reader(db_type, user_id, rating)
        # A permission change during the count answers this request but is not kept for the profile.
        try:
            keep = _permitted_libraries(db_type, user_id) == permitted
        except Exception:
            keep = False
        if keep:
            with _READER_COUNTS_LOCK:
                _READER_COUNTS[key] = cached
    return {library_id: dict(counts) for library_id, counts in cached.items()}


def _refresh_series_summaries(*db_types):
    from services.series_service import SeriesService
    from services.system_health_service import SystemHealthService

    affected = tuple(dict.fromkeys(db_types))
    try:
        for db_type in affected:
            if db_type != 'audiobook':
                SystemHealthService.rebuild_series_summary(db_type)
    finally:
        for db_type in affected:
            SeriesService.invalidate_all_books_cache(db_type)


# Category deletes and moves run in the scanner queue (services/scanner_queue.py): the request marks
# the library and queues the steps; the worker runs them (CategoryService.run_category_operation).
CATEGORY_TASK_TYPES = ('library_delete', 'library_transfer')
CATEGORY_STAGE_DELETE = 'category_delete'
CATEGORY_STAGE_TRANSFER = 'category_transfer'
CATEGORY_STAGE_PREFLIGHT = 'category_preflight'
CATEGORY_STAGE_PAUSED = 'category_paused'
CATEGORY_STAGE_WAITING = 'category_waiting'
_CATEGORY_COUNT_STAGE = re.compile(r'(category_delete|category_transfer):(\d{1,12})')
_CATEGORY_STAGE_KEYS = {
    CATEGORY_STAGE_DELETE: 'queue.stage_category_delete',
    CATEGORY_STAGE_TRANSFER: 'queue.stage_category_transfer',
    CATEGORY_STAGE_PREFLIGHT: 'queue.stage_category_preflight',
    CATEGORY_STAGE_PAUSED: 'queue.stage_category_paused',
    CATEGORY_STAGE_WAITING: 'queue.stage_category_waiting',
}
# Messages for the codes a failed category step keeps (repositories/category_lifecycle.failed_operations).
_CATEGORY_FAILURE_KEYS = {
    'category_operation_failed': 'api.library_operation.failed',
    'category_operation_state_changed': 'api.library_operation.state_changed',
    'category_transfer_conflict': 'api.library_operation.transfer_conflict',
    'category_transfer_inconsistent': 'api.library_operation.inconsistent',
    'category_operation_incomplete': 'api.library_operation.incomplete',
    'library_pending': 'api.library_operation.pending',
    'library_transfer_types': 'api.library_operation.transfer_types',
    'library_not_found': 'api.err_library_not_found',
    'library_name_exists': 'api.err_library_name_exists',
    'invalid_content_kind': 'api.library_mutation.invalid_content_kind',
    'library_busy': 'api.err_query_busy',
}


class CategoryOperationPaused(Exception):
    """The worker is stopping. The step ended between two chunks and continues on the next run."""


def category_stage_text(stage):
    """The progress line of a category step in the reader's language, or None for other stages."""
    text = str(stage or '').strip()
    match = _CATEGORY_COUNT_STAGE.fullmatch(text)
    if match:
        return _t(_CATEGORY_STAGE_KEYS[match.group(1)], count=f'{int(match.group(2)):,}')
    if text in (CATEGORY_STAGE_PREFLIGHT, CATEGORY_STAGE_PAUSED, CATEGORY_STAGE_WAITING):
        return _t(_CATEGORY_STAGE_KEYS[text])
    return None


def category_failure_message(code):
    return _t(_CATEGORY_FAILURE_KEYS.get(code, 'api.library_operation.failed'))


def category_wait_error(error):
    """Whether a category step stopped only because it waited too long: for the category lock, a busy
    SQLite database or pool, a MariaDB lock wait or deadlock, or a full MariaDB pool or server."""
    from utils.category_operation_lock import CategoryOperationBusy
    if isinstance(error, (CategoryOperationBusy, database.DatabasePoolTimeout)):
        return True
    if database.is_sqlite_busy_error(error):
        return True
    try:
        from pymysql.constants import ER
        from pymysql.err import OperationalError
    except ImportError:
        return False
    return (isinstance(error, OperationalError) and bool(error.args)
            and error.args[0] in (ER.LOCK_WAIT_TIMEOUT, ER.LOCK_DEADLOCK, ER.CON_COUNT_ERROR))


def category_failure_line(error):
    """Log why a category step failed, without the exception text, and return the
    "<code> [<reference>]" line that the queue keeps for the admin page."""
    from repositories.category_lifecycle import FAILURE_CODE, failure_line
    from utils.http_errors import failure_details
    if isinstance(error, LibraryFormError):
        code, key = error.code, error.key
    elif category_wait_error(error):
        code, key = 'library_busy', 'api.err_query_busy'
    else:
        code, key = FAILURE_CODE, 'api.library_operation.failed'
    return failure_line(code, failure_details(error, code, key)['error_id'])


def _task_targets_library(item, kind, library_id):
    """Whether a queued or running task works on this library. Category steps are not scans:
    the library marker decides about them."""
    if not item or item.get('type') in CATEGORY_TASK_TYPES:
        return False
    options = item.get('kwargs') or {}
    if item.get('type') == 'lazy_scan' and options.get('library_id') is None and not options.get('book_ids'):
        # A lazy scan of every library does not block. It runs in the worker's one task slot, as the
        # category steps do, and gives way to a queued step when its sub-batch ends; the next sub-batch
        # reads the books again. So it never writes while a delete or move step runs.
        return False
    if options.get('db_type', 'general') != kind:
        return False
    if options.get('library_id') is not None:
        return str(options['library_id']) == str(library_id)
    ids = list(options.get('book_ids') or [])
    if not ids:
        return False
    with database.connection(kind) as conn:
        cursor = conn.cursor()
        for start in range(0, len(ids), 300):
            chunk = ids[start:start + 300]
            cursor.execute(f'SELECT id FROM books WHERE library_id=? AND id IN ({",".join("?" for _ in chunk)}) LIMIT 1',
                           [library_id] + chunk)
            if cursor.fetchone():
                return True
    return False


def _require_no_library_scan(db_type, library_id, library):
    """Refuse while a scan of the library is queued or running. A scan status left over from an
    interrupted scan, with no task behind it, goes back to ready."""
    from services.scanner_queue import scanner_queue
    status = scanner_queue.get_queue_status(raise_on_error=True) or {}
    tasks = [status.get('running')] + list(status.get('pending') or [])
    if any(_task_targets_library(task, db_type, library_id) for task in tasks):
        raise LibraryFormError('library_scan_active', 'api.library_mutation.scan_active')
    if library.get('scan_status') in ('scanning', 'cancelling'):
        CategoryRepository.update_library_scan_status(db_type, library_id, 'ready')


def _queue_category_step(task_type, **kwargs):
    from services.scanner_queue import scanner_queue
    queued = scanner_queue.enqueue(task_type, **kwargs)
    if not queued:
        # The library marker is durable: the worker's recovery check queues the step within a minute.
        print(f"[CategoryService] {task_type} left to queue recovery: {kwargs['db_type']}/{kwargs['library_id']}")
    return queued


def _move_marker_stayed(db_type, library_id):
    """Whether the library still carries the move-source marker (2) after a failed request step.
    It reads the row again, so a commit whose answer was lost counts by its real result."""
    try:
        library = CategoryRepository.get_library_by_id(db_type, library_id)
    except Exception as error:
        print(f'[CategoryService] Move marker check failed ({type(error).__name__})')
        return False
    return bool(library) and int(library.get('pending_delete') or 0) == 2


def _after_library_removed(db_type, library_id):
    """Forget what only the removed library used. The library is already gone, so a failure here is
    logged and does not fail the step."""
    try:
        from services.problem_service import ProblemService
        ProblemService.on_library_deleted(db_type, library_id)
    except Exception as error:
        print(f'[CategoryService] Problem card cleanup deferred ({type(error).__name__})')
    try:
        from utils.redis_helper import redis_del
        redis_del(f'status:scan:stage:library_scan_{db_type}_{library_id}')
    except Exception:
        pass


def _start_space_reclaim(db_type):
    """VACUUM once after a whole delete or move, in the background. Nothing else gives SQLite space back.

    The scanner worker starts it after it has written the task's result (services/scanner_queue.py):
    VACUUM holds the database's write lock until it ends, and the queue lives in the general database."""
    thread = threading.Thread(target=database.optimize_database, args=(db_type,), daemon=True,
                              name=f'category-space-{db_type}')
    thread.start()
    return thread


def apply_running_scan_status(libraries, db_type, queue_status):
    """큐에서 실행 중인 스캔을 라이브러리 상태 목록에 우선 반영한다."""
    running = (queue_status or {}).get('running')
    if not running or running.get('type') not in ('library_scan', 'cover_scan'):
        return libraries

    kwargs = running.get('kwargs') or {}
    if str(kwargs.get('db_type', 'general')) != str(db_type):
        return libraries

    try:
        running_library_id = int(kwargs.get('library_id'))
    except (TypeError, ValueError):
        return libraries

    for library in libraries:
        try:
            is_running_library = int(library.get('id')) == running_library_id
        except (TypeError, ValueError):
            is_running_library = False
        if is_running_library:
            library['scan_status'] = 'scanning'
            break

    return libraries


LIBRARY_KIND_CODE_PATTERN = re.compile(r'^[a-z][a-z0-9_-]{0,23}$')
MAX_LIBRARY_KIND_NAME_LENGTH = 25
MUSIC_LIBRARY_KIND = 'music'
COVER_ASPECT_RATIOS = ('4:3', '16:9', '1:1')


def _registration_repository():
    if is_postgresql_mode():
        from repositories.catalog.category_repository import CategoryRepository as PostgresCategories

        return PostgresCategories
    return CategoryRepository


class CategoryService:
    # 설치 직후 항상 제공되는 기본 작품 유형. 사용자 정의 유형과 기존 설치의
    # 레거시 유형은 아래 목록에 없더라도 library_kinds에 등록돼 있으면 허용한다.
    LIBRARY_CONTENT_KINDS = DEFAULT_LIBRARY_KINDS

    @staticmethod
    def get_library_kinds(db_type):
        return _registration_repository().get_library_kinds(db_type)

    @staticmethod
    def is_music_library(library_id):
        """오디오북 세션 카테고리 중 속성이 '음악'인지. 음악 모드(폴더=앨범, 곡 태그 표시, 진행 저장 없음)의 단일 판단식."""
        if not library_id:
            return False
        try:
            lib = CategoryRepository.get_library_by_id('audiobook', int(library_id))
        except Exception:
            return False
        return bool(lib) and str(lib.get('content_kind') or '').strip().lower() == MUSIC_LIBRARY_KIND

    @staticmethod
    def _clean_library_kind_name(name):
        clean_name = str(name or '').strip()
        if not clean_name:
            raise LibraryFormError('library_kind_name_required', 'api.library_kind.name_required')
        if len(clean_name) > MAX_LIBRARY_KIND_NAME_LENGTH:
            raise LibraryFormError('library_kind_name_too_long', 'api.library_kind.name_too_long',
                                   max_length=MAX_LIBRARY_KIND_NAME_LENGTH)
        return clean_name

    @staticmethod
    def add_library_kind(db_type, code, name):
        clean_code = str(code or '').strip().lower()
        if not LIBRARY_KIND_CODE_PATTERN.match(clean_code) or clean_code == UNSPECIFIED_LIBRARY_KIND:
            raise LibraryFormError('library_kind_code_invalid', 'api.library_kind.invalid_code')
        clean_name = CategoryService._clean_library_kind_name(name)
        existing = CategoryService.get_library_kinds(db_type)
        if any(kind['code'] == clean_code for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        if any(kind['name'] == clean_name for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        _registration_repository().add_library_kind(db_type, clean_code, clean_name)
        return clean_code

    @staticmethod
    def edit_library_kind(db_type, code, name):
        clean_code = str(code or '').strip().lower()
        clean_name = CategoryService._clean_library_kind_name(name)
        existing = CategoryService.get_library_kinds(db_type)
        if any(kind['name'] == clean_name and kind['code'] != clean_code for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        _registration_repository().edit_library_kind(db_type, clean_code, clean_name)

    @staticmethod
    def delete_library_kind(db_type, code):
        _registration_repository().delete_library_kind(db_type, str(code or '').strip().lower())

    @staticmethod
    def ensure_library_kind(db_type, code, name=None):
        """다른 DB로 카테고리를 옮기거나 가져올 때, 그 DB의 속성 목록에 없는 코드를 사용자 정의 속성으로 만들어
        속성이 조용히 사라지지 않게 한다. 코드 형식이 올바르지 않으면 '미지정'으로 돌려 보낸다."""
        clean_code = str(code or '').strip().lower()
        if clean_code in ('', UNSPECIFIED_LIBRARY_KIND) or not LIBRARY_KIND_CODE_PATTERN.match(clean_code):
            return UNSPECIFIED_LIBRARY_KIND
        existing = CategoryService.get_library_kinds(db_type)
        if any(kind['code'] == clean_code for kind in existing):
            return clean_code
        base_name = str(name or '').strip()[:MAX_LIBRARY_KIND_NAME_LENGTH] or clean_code
        used_names = {kind['name'] for kind in existing}
        unique_name = base_name
        if unique_name in used_names:
            unique_name = f"{base_name[:MAX_LIBRARY_KIND_NAME_LENGTH - len(clean_code) - 3]} ({clean_code})"
        _registration_repository().add_library_kind(db_type, clean_code, unique_name)
        return clean_code

    @staticmethod
    def _normalize_content_kind(db_type, content_kind, keep_when_missing=False):
        """라이브러리에 저장할 속성 코드를 검증한다. None이면(keep_when_missing) 기존 값 유지를 뜻하는 None을 그대로
        돌려주고, 빈 값/'unspecified'는 '미지정'으로, 그 외에는 이 세션의 속성 목록에 있는 코드여야 한다."""
        if content_kind is None:
            if keep_when_missing:
                return None
            return UNSPECIFIED_LIBRARY_KIND
        value = str(content_kind).strip().lower()
        if value in ('', UNSPECIFIED_LIBRARY_KIND):
            return UNSPECIFIED_LIBRARY_KIND
        if not is_postgresql_mode() and value in CategoryService.LIBRARY_CONTENT_KINDS:
            return value
        if not any(kind['code'] == value for kind in CategoryService.get_library_kinds(db_type)):
            raise LibraryFormError('invalid_content_kind', 'api.library_mutation.invalid_content_kind')
        return value

    @staticmethod
    def get_library_groups(db_type):
        return _registration_repository().get_library_groups(db_type)

    @staticmethod
    def add_library_group(db_type, name):
        clean_name = str(name or '').strip()
        if not clean_name:
            raise ValueError('그룹 이름은 비워둘 수 없습니다.')
        if len(clean_name) > 25:
            raise ValueError('그룹 이름은 25자를 초과할 수 없습니다.')
        return _registration_repository().add_library_group(db_type, clean_name)

    @staticmethod
    def edit_library_group(db_type, group_id, name):
        clean_name = str(name or '').strip()
        if not clean_name:
            raise ValueError('그룹 이름은 비워둘 수 없습니다.')
        if len(clean_name) > 25:
            raise ValueError('그룹 이름은 25자를 초과할 수 없습니다.')
        _registration_repository().edit_library_group(db_type, group_id, clean_name)

    @staticmethod
    def delete_library_group(db_type, group_id):
        _registration_repository().delete_library_group(db_type, group_id)

    @staticmethod
    def move_library_groups(db_type, items):
        if not isinstance(items, list) or not items:
            raise ValueError('이동할 그룹 정보가 없습니다.')

        existing_ids = {int(group['id']) for group in CategoryService.get_library_groups(db_type)}
        normalized = []
        seen_ids = set()
        for sort_order, item in enumerate(items, start=1):
            try:
                group_id = int(item.get('id'))
            except (AttributeError, TypeError, ValueError):
                raise ValueError('올바르지 않은 그룹입니다.')
            if group_id not in existing_ids or group_id in seen_ids:
                raise ValueError('그룹 이동 정보가 올바르지 않습니다.')
            normalized.append({'id': group_id, 'sort_order': sort_order})
            seen_ids.add(group_id)

        if seen_ids != existing_ids:
            raise ValueError('모든 그룹의 이동 정보가 필요합니다.')
        _registration_repository().move_library_groups(db_type, normalized)

    @staticmethod
    def get_plugin_group_assignments(db_type):
        rows = CategoryRepository.get_plugin_group_assignments(db_type)
        return {row['plugin_id']: row['group_id'] for row in rows}

    @staticmethod
    def assign_plugin_groups(db_type, items):
        if not isinstance(items, list) or not items:
            raise LibraryFormError('plugin_group_items_invalid', 'api.library_kind.plugin_group_items_invalid')

        valid_group_ids = {int(group['id']) for group in CategoryRepository.get_library_groups(db_type)}
        normalized = []
        seen_ids = set()
        group_positions = {}
        for item in items:
            if not isinstance(item, dict):
                raise LibraryFormError('plugin_group_item_invalid', 'api.library_kind.plugin_group_item_invalid')
            plugin_id = str(item.get('plugin_id') or '').strip()
            if not plugin_id or plugin_id in seen_ids:
                raise LibraryFormError('plugin_group_item_invalid', 'api.library_kind.plugin_group_item_invalid')
            group_id = item.get('group_id')
            if group_id in (None, '', 'null'):
                group_id = None
            else:
                try:
                    group_id = int(group_id)
                except (TypeError, ValueError):
                    raise LibraryFormError('plugin_group_target_invalid', 'api.library_kind.plugin_group_target_invalid')
                if group_id not in valid_group_ids:
                    raise LibraryFormError('plugin_group_target_missing', 'api.library_kind.plugin_group_target_missing')

            position_key = group_id if group_id is not None else 'ungrouped'
            sort_order = group_positions.get(position_key, 1)
            group_positions[position_key] = sort_order + 1
            normalized.append({'plugin_id': plugin_id, 'group_id': group_id, 'sort_order': sort_order})
            seen_ids.add(plugin_id)

        CategoryRepository.assign_plugin_groups(db_type, normalized)

    @staticmethod
    def get_libraries(db_type, user_id=None, role=None, *, kinds=None, content_rating_max=None,
                      include_counts=True, section_id=None):
        if is_postgresql_mode() and include_counts:
            raise NotImplementedError('PostgreSQL library badge counts need series rating parity')
        repository = _registration_repository()
        scope = {"section_id": section_id} if is_postgresql_mode() and section_id is not None else {}
        if user_id:
            rows = repository.get_libraries_by_user_permissions(db_type, user_id, **scope)
        else:
            rows = repository.get_all_libraries(db_type, **scope)

        totals_by_library = {}
        if include_counts and rows:
            if user_id and db_type in ('general', 'adult') and content_rating_max is not None:
                totals_by_library = _reader_library_counts(db_type, user_id, content_rating_max)
            else:
                from services.series_service import SeriesService
                totals_by_library = SeriesService.get_library_totals_bulk(db_type)
        if kinds is None:
            kinds = CategoryService.get_library_kinds(db_type)
        kind_names = {kind['code']: kind['name'] for kind in kinds}
        trash_counts = None
        if include_counts and role == 'admin':
            try:
                from services.trash_service import TrashService
                trash_counts = TrashService.get_counts_by_library(db_type)
            except Exception as error:
                print(f'[Libraries] Trash counts unavailable: {error}')

        return [{
            'id': r['id'],
            'name': r['name'],
            'physical_path': r['physical_path'],
            **({'section_id': r['section_id']} if r.get('section_id') is not None else {}),
            **({
                'series_count': totals_by_library.get(int(r['id']), {}).get('series_count', 0),
                'book_count': totals_by_library.get(int(r['id']), {}).get('book_count', 0),
            } if include_counts else {}),
            **({'trash_count': trash_counts.get(int(r['id']), 0)} if trash_counts is not None else {}),
            'is_remote': r['is_remote'] or 0,
            'vfs_refresh_before_scan': r['vfs_refresh_before_scan'] or 0,
            'rclone_rc_url': r['rclone_rc_url'] or '',
            'icon': r['icon'] or 'fa-book',
            'color': r['color'] or '#94a3b8',
            'hide_cover': r['hide_cover'] or 0,
            'hide_title': r.get('hide_title') or 0,
            'use_folder_cover': r.get('use_folder_cover') or 0,
            'cover_aspect_ratio': r.get('cover_aspect_ratio') or '4:3',
            'content_kind': r.get('content_kind') or UNSPECIFIED_LIBRARY_KIND,
            'content_kind_name': kind_names.get(r.get('content_kind') or UNSPECIFIED_LIBRARY_KIND, ''),
            'group_id': r.get('group_id'),
            'sort_order': r.get('sort_order') or 0,
            'gdrive_copy_remote': r.get('gdrive_copy_remote') or '',
            'gdrive_view_local_mirror_path': r.get('gdrive_view_local_mirror_path') or '',
        } for r in rows]

    @staticmethod
    def get_library_by_id(db_type, library_id):
        return _registration_repository().get_library_by_id(db_type, library_id)

    @staticmethod
    def move_libraries(db_type, items, *, section_id=None):
        if not isinstance(items, list) or not items:
            raise ValueError('이동할 카테고리 정보가 없습니다.')

        repository = _registration_repository()
        scope = {'section_id': section_id} if is_postgresql_mode() and section_id is not None else {}
        existing_ids = {int(library['id']) for library in repository.get_all_libraries(db_type, **scope)}
        valid_group_ids = {int(group['id']) for group in repository.get_library_groups(db_type)}
        normalized = []
        seen_ids = set()
        group_positions = {}
        for item in items:
            try:
                library_id = int(item.get('id'))
            except (AttributeError, TypeError, ValueError):
                raise ValueError('올바르지 않은 카테고리입니다.')
            if library_id not in existing_ids or library_id in seen_ids:
                raise ValueError('카테고리 이동 정보가 올바르지 않습니다.')
            group_id = item.get('group_id')
            if group_id in (None, '', 'null'):
                group_id = None
            else:
                try:
                    group_id = int(group_id)
                except (TypeError, ValueError):
                    raise ValueError('올바르지 않은 그룹입니다.')
                if group_id not in valid_group_ids:
                    raise ValueError('선택한 그룹을 찾을 수 없습니다.')

            position_key = group_id if group_id is not None else 'ungrouped'
            sort_order = group_positions.get(position_key, 1)
            group_positions[position_key] = sort_order + 1
            normalized.append({'id': library_id, 'group_id': group_id, 'sort_order': sort_order})
            seen_ids.add(library_id)

        if seen_ids != existing_ids:
            raise ValueError('모든 카테고리의 이동 정보가 필요합니다.')
        repository.move_libraries(db_type, normalized, **scope)

    @staticmethod
    def _normalize_group_id(db_type, group_id):
        if group_id in (None, '', 'null'):
            return None
        try:
            normalized = int(group_id)
        except (TypeError, ValueError):
            raise LibraryFormError('invalid_group_id', 'api.library_group.invalid_id') from None
        valid_ids = {int(group['id']) for group in CategoryService.get_library_groups(db_type)}
        if normalized not in valid_ids:
            raise LibraryFormError('library_group_not_found', 'api.library_group.not_found')
        return normalized

    @staticmethod
    def _clean_physical_path(raw_path):
        if not raw_path: return ""
        lines = [line.strip() for line in str(raw_path).replace('\r', '').split('\n')]
        return '\n'.join([line for line in lines if line])

    @staticmethod
    def _normalize_cover_aspect_ratio(cover_aspect_ratio):
        """카테고리 그리드 커버 비율. 임의 커스텀 비율은 지원하지 않고 정해진 값(기본/와이드/정사각)만 허용한다."""
        value = str(cover_aspect_ratio or '4:3').strip()
        return value if value in COVER_ASPECT_RATIOS else '4:3'

    @staticmethod
    def _validate_gdrive_requirements(physical_path, gdrive_copy_remote, gdrive_view_local_mirror_path):
        """공유 링크가 포함된 카테고리는 책을 열 때마다 그 1권만 개인 드라이브로
        복사해 보여주는 뷰어 전용 용도로만 쓰인다 — 폴더 전체를 미리 복사해두는
        일괄 복사는 카테고리와 무관한 별개 동작으로 분리됐다(gdrive_copy_service.py,
        환경설정 쪽 "Drive에서 복사해오기"). 그래서 카테고리 저장 시점엔 리모트와,
        책을 서빙할 때 필요한 로컬 마운트 루트만 확보돼 있으면 된다 — 마운트 루트를
        열람 때마다 실시간으로 알아낼 방법이 없어(로컬 디스크 경로를 읽어 서빙해야 함)
        여기서 반드시 막아야 한다."""
        from utils.drive_helper import has_gdrive_share_line
        if not has_gdrive_share_line(physical_path):
            return
        if not gdrive_copy_remote:
            raise LibraryFormError('gdrive_remote_required', 'api.library_mutation.gdrive_remote_required')
        if not gdrive_view_local_mirror_path:
            raise LibraryFormError('gdrive_mount_required', 'api.library_mutation.gdrive_mount_required')

    @staticmethod
    def add_library(db_type, name, physical_path, is_remote=0, rclone_rc_url=None, icon='fa-book', color='#94a3b8', hide_cover=0, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind=None, use_folder_cover=0, grant_existing_users=False, *, initial_scan_requested_by=None, section_id=None):
        name = str(name or '').strip()
        if not name:
            raise ValueError('카테고리 이름은 비워둘 수 없습니다.')
        if len(name) > 25:
            raise ValueError('카테고리 이름은 25자를 초과할 수 없습니다.')
        CategoryService._validate_gdrive_requirements(physical_path, gdrive_copy_remote, gdrive_view_local_mirror_path)
        physical_path = CategoryService._clean_physical_path(physical_path)
        group_id = CategoryService._normalize_group_id(db_type, group_id)
        cover_aspect_ratio = CategoryService._normalize_cover_aspect_ratio(cover_aspect_ratio)
        content_kind = CategoryService._normalize_content_kind(db_type, content_kind)
        use_folder_cover = 1 if str(use_folder_cover).strip().lower() in ('1', 'true', 'on', 'yes') else 0
        initial_scan = {}
        if is_postgresql_mode():
            initial_scan["initial_scan_requested_by"] = initial_scan_requested_by
            initial_scan["section_id"] = section_id
        return _registration_repository().add_library(
            db_type, name, physical_path, is_remote, rclone_rc_url, icon, color,
            hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path,
            cover_aspect_ratio, hide_title, content_kind,
            use_folder_cover=use_folder_cover,
            grant_existing_users=grant_existing_users,
            **initial_scan,
        )

    @staticmethod
    def edit_library(db_type, library_id, name, physical_path, is_remote=0, rclone_rc_url=None, icon='fa-book', color='#94a3b8', hide_cover=0, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind=None, use_folder_cover=0, *, rescan_requested_by=None):
        name = str(name or '').strip()
        if not name:
            raise ValueError('카테고리 이름은 비워둘 수 없습니다.')
        if len(name) > 25:
            raise ValueError('카테고리 이름은 25자를 초과할 수 없습니다.')
        CategoryService._validate_gdrive_requirements(physical_path, gdrive_copy_remote, gdrive_view_local_mirror_path)
        physical_path = CategoryService._clean_physical_path(physical_path)
        group_id = CategoryService._normalize_group_id(db_type, group_id)
        cover_aspect_ratio = CategoryService._normalize_cover_aspect_ratio(cover_aspect_ratio)
        # content_kind를 넘기지 않으면(None) 기존 속성을 유지한다.
        content_kind = CategoryService._normalize_content_kind(db_type, content_kind, keep_when_missing=True)
        use_folder_cover = 1 if str(use_folder_cover).strip().lower() in ('1', 'true', 'on', 'yes') else 0
        if is_postgresql_mode():
            return _registration_repository().edit_library(
                db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color,
                hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path,
                cover_aspect_ratio, hide_title, content_kind, use_folder_cover=use_folder_cover,
                rescan_requested_by=rescan_requested_by,
            )
        from utils.category_operation_lock import operation_guard
        # Under the category lock, so a delete or move cannot mark the library between
        # this check and the write.
        with operation_guard():
            current = CategoryRepository.get_library_by_id(db_type, library_id)
            if not current:
                raise LibraryFormError('library_not_found', 'api.err_library_not_found')
            if int(current.get('pending_delete') or 0):
                raise LibraryFormError('library_pending', 'api.library_operation.pending')
            CategoryRepository.edit_library(db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, content_kind, use_folder_cover=use_folder_cover)

    @staticmethod
    def delete_library(db_type, library_id):
        """Mark the library for deletion and queue the steps that remove it. Returns whether the step
        was queued now; if not, the queue recovery check adds it."""
        if is_postgresql_mode():
            return _registration_repository().delete_library(db_type, library_id)
        from repositories import category_lifecycle as lifecycle
        library = CategoryRepository.get_library_by_id(db_type, library_id)
        if not library:
            raise LibraryFormError('library_not_found', 'api.err_library_not_found')
        state = int(library.get('pending_delete') or 0)
        if state not in (0, 1):
            raise LibraryFormError('library_pending', 'api.library_operation.pending')
        if state == 0:
            _require_no_library_scan(db_type, library_id, library)
        lifecycle.mark_delete(db_type, library_id)
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache(db_type)
        return _queue_category_step('library_delete', db_type=db_type, library_id=int(library_id),
                                    library_name=library['name'])

    @staticmethod
    def move_library(from_type, to_type, library_id):
        """Move a library between the general and adult stores: mark it, create its receiver and queue
        the copy steps. Returns the receiver's id, or None when the worker has to find it.

        Raises only while the move has not started. Once the source stays marked, the worker's
        recovery check finishes the move even if a later step here fails, so the request is queued."""
        from repositories import category_lifecycle as lifecycle
        from utils.category_operation_lock import CategoryOperationBusy
        if from_type not in lifecycle.TRANSFER_KINDS or to_type != lifecycle.other_transfer_kind(from_type):
            raise LibraryFormError('library_transfer_types', 'api.library_operation.transfer_types')
        library = CategoryRepository.get_library_by_id(from_type, library_id)
        if not library:
            raise LibraryFormError('library_not_found', 'api.err_library_not_found')
        if int(library.get('pending_delete') or 0):
            raise LibraryFormError('library_pending', 'api.library_operation.pending')
        _require_no_library_scan(from_type, library_id, library)
        if CategoryRepository.check_duplicate_name(to_type, library['name']):
            raise LibraryFormError('library_name_exists', 'api.err_library_name_exists')
        # A kind code that the destination lacks becomes a custom kind of the same name there.
        content_kind = library.get('content_kind') or UNSPECIFIED_LIBRARY_KIND
        if content_kind != UNSPECIFIED_LIBRARY_KIND:
            names = {kind['code']: kind['name'] for kind in CategoryRepository.get_library_kinds(from_type)}
            content_kind = CategoryService.ensure_library_kind(to_type, content_kind, names.get(content_kind))
        try:
            target_id = lifecycle.prepare_transfer(from_type, to_type, library_id, content_kind=content_kind)
        except (LibraryFormError, CategoryOperationBusy):
            raise  # nothing changed, or the library is back to normal
        except Exception as error:
            # prepare_transfer clears a marker it set while no receiver was committed. A marker that
            # stayed means the move goes on, so the request is queued and not failed.
            if not _move_marker_stayed(from_type, library_id):
                raise
            print(f'[CategoryService] Move of {from_type}/{library_id} left to the worker ({type(error).__name__})')
            target_id = None
        try:
            from services.series_service import SeriesService
            SeriesService.invalidate_all_books_cache(from_type)
            SeriesService.invalidate_all_books_cache(to_type)
        except Exception as error:
            # The finished move clears both stores' caches again.
            print(f'[CategoryService] Book cache refresh after a move request deferred ({type(error).__name__})')
        options = dict(db_type=from_type, to_type=to_type, library_id=int(library_id),
                       library_name=library['name'], content_kind=content_kind)
        if target_id:
            options['target_library_id'] = int(target_id)
        _queue_category_step('library_transfer', **options)
        return target_id

    @staticmethod
    def retry_category_operation(task_key):
        """Queue a failed category step again. A step that can no longer run leaves the list."""
        from repositories import category_lifecycle as lifecycle
        task = lifecycle.category_task(task_key)
        if task is not None and task['status'] in ('pending', 'running', 'exit_pending'):
            raise LibraryFormError('category_operation_active', 'api.library_operation.retry_active')
        if task is None or task['status'] not in ('failed', 'cancelled'):
            raise LibraryFormError('category_operation_missing', 'api.library_operation.retry_missing')
        options, task_type = task['options'], task['task_type']
        kind, to_type = options.get('db_type'), options.get('to_type')
        try:
            library_id = int(options.get('library_id'))
        except (TypeError, ValueError):
            library_id = 0
        valid = (kind in lifecycle.KINDS and library_id > 0 and f'{task_type}_{kind}_{library_id}' == task_key
                 and (task_type == 'library_delete'
                      or (kind in lifecycle.TRANSFER_KINDS and to_type == lifecycle.other_transfer_kind(kind))))
        outcome, target_id = lifecycle.retry_target(task_type, kind, library_id, to_type) if valid else ('changed', None)
        if outcome != 'run':
            lifecycle.forget_failed_task(task_key)
            if outcome == 'done':
                raise LibraryFormError('category_operation_already_done', 'api.library_operation.retry_done')
            raise LibraryFormError('category_operation_state_changed', 'api.library_operation.retry_state_changed')
        kwargs = {name: options[name] for name in ('library_name', 'content_kind') if options.get(name) is not None}
        kwargs.update(db_type=kind, library_id=library_id)
        if task_type == 'library_transfer':
            kwargs['to_type'] = to_type
            if target_id:
                kwargs['target_library_id'] = target_id
        from services.scanner_queue import scanner_queue
        if not scanner_queue.enqueue(task_type, raise_on_error=True, **kwargs):
            raise LibraryFormError('category_operation_active', 'api.library_operation.retry_active')
        return True

    @staticmethod
    def run_category_operation(task_type, db_type, library_id, *, to_type=None, target_library_id=None,
                               content_kind=None, report_stage=None, should_stop=None):
        """Run a queued category delete or move to its end, in the scanner worker.

        Every step commits on its own, so a failure or a stop leaves a state that the next run
        continues from. Reports, images and problem cards follow only a finished operation. The result
        names the database whose space the worker reclaims (VACUUM, once) after it wrote the result."""
        from repositories import category_lifecycle as lifecycle
        from services import folder_watch_store
        report = report_stage or (lambda stage: None)
        stopping = should_stop or (lambda: False)
        library_id = int(library_id)
        total = 0
        if task_type == 'library_transfer':
            if db_type not in lifecycle.TRANSFER_KINDS or to_type != lifecycle.other_transfer_kind(db_type):
                raise LibraryFormError('library_transfer_types', 'api.library_operation.transfer_types')
            library = CategoryRepository.get_library_by_id(db_type, library_id)
            if library:
                if int(library.get('pending_delete') or 0) != 2:
                    raise LibraryFormError('category_operation_state_changed', 'api.library_operation.state_changed')
                # The read above had no lock: a request may put the library back while this step waits for it.
                target_library_id = lifecycle.prepare_transfer(db_type, to_type, library_id, content_kind=content_kind,
                                                               resume=True)
                report(CATEGORY_STAGE_PREFLIGHT)
                try:
                    lifecycle.preflight_transfer(db_type, to_type, library_id, target_library_id)
                except LibraryFormError:
                    # A conflict found before anything was copied puts the library back.
                    if lifecycle.rollback_empty_transfer(db_type, to_type, library_id, target_library_id):
                        _refresh_series_summaries(db_type, to_type)
                    raise
                while True:
                    count = lifecycle.transfer_chunk(db_type, to_type, library_id, target_library_id)
                    if not count:
                        break
                    total += count
                    report(f'{CATEGORY_STAGE_TRANSFER}:{total}')
                    if stopping():
                        raise CategoryOperationPaused()
                # Before the source grants go: accounts created during the move may hold only those.
                lifecycle.carry_new_grants(db_type, to_type, library_id, target_library_id)
                lifecycle.carry_scan_deliveries(db_type, to_type, library_id, target_library_id)
                # While the markers stay, so that a failure here is retried.
                folder_watch_store.move(f'{db_type}:{library_id}', f'{to_type}:{int(target_library_id)}')
                lifecycle.finalize_delete(db_type, library_id)
            elif not target_library_id:
                # A retry can get here after the receiver opened but before cleanup finished.
                outcome, target_library_id = lifecycle.retry_target(task_type, db_type, library_id, to_type)
                if not target_library_id and outcome != 'done':
                    raise LibraryFormError('category_operation_state_changed', 'api.library_operation.state_changed')
            if target_library_id:
                lifecycle.finish_transfer(to_type, int(target_library_id), library_id)
            _refresh_series_summaries(db_type, to_type)
        elif task_type == 'library_delete':
            if db_type not in lifecycle.KINDS:
                raise LibraryFormError('category_operation_state_changed', 'api.library_operation.state_changed')
            library = CategoryRepository.get_library_by_id(db_type, library_id)
            if library and int(library.get('pending_delete') or 0) != 1:
                raise LibraryFormError('category_operation_state_changed', 'api.library_operation.state_changed')
            while True:
                count = lifecycle.delete_chunk(db_type, library_id)
                if not count:
                    break
                total += count
                report(f'{CATEGORY_STAGE_DELETE}:{total}')
                if stopping():
                    raise CategoryOperationPaused()
            # While the marker stays, so that a failure here is retried.
            folder_watch_store.forget(f'{db_type}:{library_id}')
            lifecycle.finalize_delete(db_type, library_id)
            _refresh_series_summaries(db_type)
            try:
                from utils.report_helper import delete_all_reports
                delete_all_reports(library_id, db_type)
            except Exception as report_error:
                print(f'[CategoryService] Report cleanup deferred ({type(report_error).__name__})')
            # Only after the rows are gone: a failed reference check keeps the files.
            try:
                from services.generated_media_service import cleanup_library_images
                cleanup_library_images(library_id, deleted_category=True, min_age=0)
            except Exception as cleanup_error:
                print(f'[CategoryService] Image cleanup deferred ({type(cleanup_error).__name__})')
        else:
            raise ValueError('unknown category step')
        _after_library_removed(db_type, library_id)
        return {'processed': total, 'reclaim': db_type}

    @staticmethod
    def check_duplicate_path_warnings():
        """일반도서와 성인도서의 카테고리 경로들을 전수 조사하여 중복된 물리 경로가 존재하는 경우 경고 문자열 목록을 반환합니다."""
        warnings = []
        try:
            libs_gen = CategoryRepository.get_libraries_name_and_path('general')
            libs_ad = CategoryRepository.get_libraries_name_and_path('adult')
            
            # 경로 파싱 도우미 (윈도우/리눅스 경로 표준화 및 소문자 정렬)
            def parse_paths(raw_path):
                if not raw_path: return []
                return [line.strip().replace('\\', '/').lower().rstrip('/') for line in str(raw_path).replace('\r', '').split('\n') if line.strip()]
                
            path_map_gen = {}
            for lib in libs_gen:
                paths = parse_paths(lib["physical_path"])
                for p in paths:
                    if p:
                        path_map_gen[p] = lib["name"]
                        
            for lib in libs_ad:
                paths = parse_paths(lib["physical_path"])
                for p in paths:
                    if p and p in path_map_gen:
                        gen_name = path_map_gen[p]
                        warnings.append(
                            f"등록한 카테고리에 중복된 경로가 (일반/성인) 카테고리에 존재합니다. 검토해주세요. "
                            f"(일반도서 {gen_name} 카테고리 | 성인도서 {lib['name']} 카테고리 중복)"
                        )
        except Exception as e:
            print(f"[Warning Check ERROR] Failed to check duplicate paths: {e}")
            
        return warnings
