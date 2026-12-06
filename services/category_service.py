# -*- coding: utf-8 -*-
import re
import database
from repositories.category_repository import CategoryRepository
from utils.library_errors import LibraryFormError
from utils.media_types import DEFAULT_LIBRARY_KINDS, UNSPECIFIED_LIBRARY_KIND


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


def _task_targets_library(item, kind, library_id):
    if not item:
        return False
    options = item.get('kwargs') or {}
    if item.get('type') == 'lazy_scan' and not options.get('library_id') and not options.get('book_ids'):
        return True
    if options.get('db_type', 'general') != kind:
        return False
    if options.get('library_id') is not None:
        return str(options['library_id']) == str(library_id)
    ids = options.get('book_ids') or []
    if ids:
        with database.connection(kind) as conn:
            q = conn.cursor()
            for start in range(0, len(ids), 300):
                chunk = ids[start:start+300]
                q.execute(f'SELECT id FROM books WHERE library_id=? AND id IN ({",".join("?" for _ in chunk)}) LIMIT 1', [library_id]+list(chunk))
                if q.fetchone():
                    return True
    return False


class CategoryService:
    # 설치 직후 항상 제공되는 기본 작품 유형. 사용자 정의 유형과 기존 설치의
    # 레거시 유형은 아래 목록에 없더라도 library_kinds에 등록돼 있으면 허용한다.
    LIBRARY_CONTENT_KINDS = DEFAULT_LIBRARY_KINDS

    @staticmethod
    def get_library_kinds(db_type):
        return CategoryRepository.get_library_kinds(db_type)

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
        existing = CategoryRepository.get_library_kinds(db_type)
        if any(kind['code'] == clean_code for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        if any(kind['name'] == clean_name for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        CategoryRepository.add_library_kind(db_type, clean_code, clean_name)
        return clean_code

    @staticmethod
    def edit_library_kind(db_type, code, name):
        clean_code = str(code or '').strip().lower()
        clean_name = CategoryService._clean_library_kind_name(name)
        existing = CategoryRepository.get_library_kinds(db_type)
        if any(kind['name'] == clean_name and kind['code'] != clean_code for kind in existing):
            raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate')
        CategoryRepository.edit_library_kind(db_type, clean_code, clean_name)

    @staticmethod
    def delete_library_kind(db_type, code):
        CategoryRepository.delete_library_kind(db_type, str(code or '').strip().lower())

    @staticmethod
    def ensure_library_kind(db_type, code, name=None):
        """다른 DB로 카테고리를 옮기거나 가져올 때, 그 DB의 속성 목록에 없는 코드를 사용자 정의 속성으로 만들어
        속성이 조용히 사라지지 않게 한다. 코드 형식이 올바르지 않으면 '미지정'으로 돌려 보낸다."""
        clean_code = str(code or '').strip().lower()
        if clean_code in ('', UNSPECIFIED_LIBRARY_KIND) or not LIBRARY_KIND_CODE_PATTERN.match(clean_code):
            return UNSPECIFIED_LIBRARY_KIND
        existing = CategoryRepository.get_library_kinds(db_type)
        if any(kind['code'] == clean_code for kind in existing):
            return clean_code
        base_name = str(name or '').strip()[:MAX_LIBRARY_KIND_NAME_LENGTH] or clean_code
        used_names = {kind['name'] for kind in existing}
        unique_name = base_name
        if unique_name in used_names:
            unique_name = f"{base_name[:MAX_LIBRARY_KIND_NAME_LENGTH - len(clean_code) - 3]} ({clean_code})"
        CategoryRepository.add_library_kind(db_type, clean_code, unique_name)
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
        if value in CategoryService.LIBRARY_CONTENT_KINDS:
            return value
        if not any(kind['code'] == value for kind in CategoryRepository.get_library_kinds(db_type)):
            raise LibraryFormError('invalid_content_kind', 'api.library_mutation.invalid_content_kind')
        return value

    @staticmethod
    def get_library_groups(db_type):
        return CategoryRepository.get_library_groups(db_type)

    @staticmethod
    def add_library_group(db_type, name):
        clean_name = str(name or '').strip()
        if not clean_name:
            raise ValueError('그룹 이름은 비워둘 수 없습니다.')
        if len(clean_name) > 25:
            raise ValueError('그룹 이름은 25자를 초과할 수 없습니다.')
        return CategoryRepository.add_library_group(db_type, clean_name)

    @staticmethod
    def edit_library_group(db_type, group_id, name):
        clean_name = str(name or '').strip()
        if not clean_name:
            raise ValueError('그룹 이름은 비워둘 수 없습니다.')
        if len(clean_name) > 25:
            raise ValueError('그룹 이름은 25자를 초과할 수 없습니다.')
        CategoryRepository.edit_library_group(db_type, group_id, clean_name)

    @staticmethod
    def delete_library_group(db_type, group_id):
        CategoryRepository.delete_library_group(db_type, group_id)

    @staticmethod
    def move_library_groups(db_type, items):
        if not isinstance(items, list) or not items:
            raise ValueError('이동할 그룹 정보가 없습니다.')

        existing_ids = {int(group['id']) for group in CategoryRepository.get_library_groups(db_type)}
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
        CategoryRepository.move_library_groups(db_type, normalized)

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
    def get_libraries(db_type, user_id=None, role=None, *, kinds=None, content_rating_max=None, include_counts=True):
        if user_id:
            rows = CategoryRepository.get_libraries_by_user_permissions(db_type, user_id)
            rows = [row for row in rows if not int(row.get('pending_delete') or 0)]
        else:
            rows = CategoryRepository.get_all_libraries(db_type)

        totals_by_library = {}
        if include_counts and rows:
            if user_id and db_type in ('general', 'adult') and content_rating_max is not None:
                from repositories.rated_series_page import library_counts_for_reader
                totals_by_library = library_counts_for_reader(db_type, user_id, content_rating_max)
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
    def move_libraries(db_type, items):
        if not isinstance(items, list) or not items:
            raise ValueError('이동할 카테고리 정보가 없습니다.')

        existing_ids = {int(library['id']) for library in CategoryRepository.get_all_libraries(db_type)}
        valid_group_ids = {int(group['id']) for group in CategoryRepository.get_library_groups(db_type)}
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
        CategoryRepository.move_libraries(db_type, normalized)

    @staticmethod
    def _normalize_group_id(db_type, group_id):
        if group_id in (None, '', 'null'):
            return None
        try:
            normalized = int(group_id)
        except (TypeError, ValueError):
            raise LibraryFormError('invalid_group_id', 'api.library_group.invalid_id') from None
        valid_ids = {int(group['id']) for group in CategoryRepository.get_library_groups(db_type)}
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
    def add_library(db_type, name, physical_path, is_remote=0, rclone_rc_url=None, icon='fa-book', color='#94a3b8', hide_cover=0, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind=None, use_folder_cover=0, grant_existing_users=False):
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
        return CategoryRepository.add_library(
            db_type, name, physical_path, is_remote, rclone_rc_url, icon, color,
            hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path,
            cover_aspect_ratio, hide_title, content_kind,
            use_folder_cover=use_folder_cover,
            grant_existing_users=grant_existing_users,
        )

    @staticmethod
    def edit_library(db_type, library_id, name, physical_path, is_remote=0, rclone_rc_url=None, icon='fa-book', color='#94a3b8', hide_cover=0, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind=None, use_folder_cover=0):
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
        from utils.category_operation_lock import operation_guard
        with operation_guard():
            current = CategoryRepository.get_library_by_id(db_type, library_id)
            if not current or int(current.get('pending_delete') or 0):
                raise ValueError('삭제·이동 중이거나 존재하지 않는 카테고리는 수정할 수 없습니다.')
            CategoryRepository.edit_library(db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, content_kind, use_folder_cover=use_folder_cover)

    @staticmethod
    def delete_library(db_type, library_id):
        # 1. 카테고리 정보 및 스캔 상태 검증
        lib = CategoryRepository.get_library_by_id(db_type, library_id)
        if not lib:
            raise ValueError("삭제하려는 카테고리를 찾을 수 없습니다.")

        from services.scanner_queue import scanner_queue
        q_status = scanner_queue.get_queue_status() or {}

        def _is_target_scan_task(task_item):
            return _task_targets_library(task_item, db_type, library_id)

        running = q_status.get('running')
        has_running_scan = _is_target_scan_task(running)
        has_pending_scan = any(_is_target_scan_task(item) for item in q_status.get('pending', []))
        has_active_scan_task = has_running_scan or has_pending_scan

        # [제약 조건] 스캔 상태 검증: 현재 카테고리가 스캔 중인 경우 삭제 차단
        if lib.get("scan_status") in ("scanning", "cancelling"):
            if has_active_scan_task:
                raise ValueError("현재 카테고리가 스캔 진행 중입니다. 스캔이 완료된 후 삭제해 주세요.")
            # 실제 큐에 활성 작업이 없으면 stale 상태로 판단하여 자동 복구
            try:
                CategoryRepository.update_library_scan_status(db_type, library_id, 'ready')
                lib['scan_status'] = 'ready'
            except Exception:
                # 상태 복구에 실패한 경우에는 보수적으로 삭제를 차단
                raise ValueError("카테고리 스캔 상태 복구에 실패했습니다. 잠시 후 다시 시도해 주세요.")

        # [제약 조건] 스캐너 큐 상태 검증: 현재 카테고리 스캔 작업이 실행/대기 중인 경우 삭제 차단
        if has_running_scan:
            raise ValueError("현재 카테고리에 대한 백그라운드 스캔이 진행 중입니다. 스캔 완료 후 다시 시도해 주세요.")

        if has_pending_scan:
            raise ValueError("현재 카테고리에 대한 스캔 작업이 대기열에 존재합니다. 스캔 완료 또는 취소 후 다시 시도해 주세요.")

        from repositories.category_lifecycle import mark_delete
        mark_delete(db_type, library_id)
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache(db_type)
        queued = scanner_queue.enqueue('library_delete', db_type=db_type, library_id=int(library_id), library_name=lib['name'])
        # A durable marker survives even if queue insertion temporarily fails.
        if not queued:
            print(f'[CategoryService] Delete marker saved; queue recovery will retry: {db_type}/{library_id}')
        return True

    @staticmethod
    def move_library(from_type, to_type, library_id):
        """한 DB(from_type)의 카테고리를 다른 DB(to_type)로 데이터 무결성을 보존하며 완전히 이전합니다."""
        if {from_type, to_type} != {'general', 'adult'}:
            raise ValueError('일반·성인 보관함 사이에서만 이동할 수 있습니다.')
            
        # 1. 원본 카테고리 정보 조회
        lib = CategoryRepository.get_library_by_id(from_type, library_id)
        if not lib:
            raise ValueError("이전할 원본 카테고리를 찾을 수 없습니다.")
        if int(lib.get('pending_delete') or 0):
            raise ValueError('이미 삭제·이동 중인 카테고리입니다.')
            
        # [제약 조건] 스캐너 큐 상태 검증: 현재 카테고리 스캔 작업이 실행/대기 중인 경우 이전 차단
        from services.scanner_queue import scanner_queue
        q_status = scanner_queue.get_queue_status()

        def _is_target_scan_task(task_item):
            return _task_targets_library(task_item, from_type, library_id)

        running = q_status.get('running')
        has_running_scan = _is_target_scan_task(running)
        has_pending_scan = any(_is_target_scan_task(item) for item in q_status.get('pending', []))
        has_active_scan_task = has_running_scan or has_pending_scan

        # [제약 조건] 스캔 상태 검증: scan_status가 scanning/cancelling이어도
        # 실제 큐에 활성 작업이 없으면 stale 상태로 보고 자동 복구한다.
        if lib.get("scan_status") in ("scanning", "cancelling"):
            if has_active_scan_task:
                raise ValueError("현재 카테고리가 백그라운드 스캔 중입니다. 스캔이 완료된 후 다시 시도해 주세요.")
            try:
                CategoryRepository.update_library_scan_status(from_type, library_id, 'ready')
                lib['scan_status'] = 'ready'
            except Exception:
                raise ValueError("카테고리 스캔 상태 복구에 실패했습니다. 잠시 후 다시 시도해 주세요.")

        if has_running_scan:
            raise ValueError("현재 카테고리에 대한 백그라운드 스캔이 진행 중입니다. 완료 후 다시 시도해 주세요.")

        if has_pending_scan:
            raise ValueError("현재 카테고리에 대한 스캔 작업이 큐에서 대기 중입니다. 완료 후 다시 시도해 주세요.")
                    
        # 2. 목적지 DB의 카테고리명 중복 검증
        if CategoryRepository.check_duplicate_name(to_type, lib["name"]):
            raise ValueError(f"이동하려는 대상에 이미 동일한 이름('{lib['name']}')의 카테고리가 존재합니다.")
            
        # 2-1. 카테고리 속성: 대상 DB의 속성 목록에 없는 코드는 같은 이름의 사용자 정의 속성으로 만들어 둔다
        # (트랜잭션이 libraries 행을 통째로 복사하므로 content_kind 코드가 그대로 따라간다).
        source_kind = lib.get('content_kind') or UNSPECIFIED_LIBRARY_KIND
        if source_kind != UNSPECIFIED_LIBRARY_KIND:
            source_names = {kind['code']: kind['name'] for kind in CategoryRepository.get_library_kinds(from_type)}
            lib['content_kind'] = CategoryService.ensure_library_kind(to_type, source_kind, source_names.get(source_kind))

        from repositories.category_lifecycle import prepare_transfer
        from utils.category_operation_lock import operation_guard
        with operation_guard():
            from services.reading_progress_service import ReadingProgressService
            ReadingProgressService.flush_progress_cache(require_complete=True)
            target_id = prepare_transfer(from_type, to_type, library_id)
        from services.series_service import SeriesService
        SeriesService.invalidate_all_books_cache(from_type)
        SeriesService.invalidate_all_books_cache(to_type)
        scanner_queue.enqueue('library_transfer', db_type=from_type, to_type=to_type,
                              library_id=int(library_id), target_library_id=int(target_id), library_name=lib['name'])
        return True

    @staticmethod
    def run_category_operation(task_type, db_type, library_id, to_type=None, target_library_id=None, report_stage=None):
        from repositories import category_lifecycle as lifecycle
        total = 0
        if task_type == 'library_transfer':
            lib = CategoryRepository.get_library_by_id(db_type, library_id)
            if lib:
                target_library_id = lifecycle.prepare_transfer(db_type, to_type, library_id)
                from services.reading_progress_service import ReadingProgressService
                ReadingProgressService.flush_progress_cache(require_complete=True)
                while True:
                    try:
                        count = lifecycle.transfer_chunk(db_type, to_type, library_id, target_library_id)
                    except ValueError:
                        lifecycle.rollback_empty_transfer(db_type, to_type, library_id, target_library_id)
                        _refresh_series_summaries(db_type, to_type)
                        raise
                    if not count:
                        break
                    total += count
                    if report_stage:
                        report_stage(f'카테고리 이동 중 · {total:,}권 (컬렉션 포함)')
                    from services.scanner_queue import stop_requested
                    if stop_requested:
                        raise RuntimeError('카테고리 이동을 안전하게 중단했습니다. 재시작 후 이어서 처리합니다.')
                # General/adult categories must not silently discard media of
                # an unexpected type during a transfer.
                lifecycle.finalize_delete(db_type, library_id)
            if not target_library_id:
                raise ValueError('복구할 이동 대상이 없습니다.')
            lifecycle.finish_transfer(to_type, target_library_id, library_id)
            from services.scheduler_service import SchedulerService
            SchedulerService.reload_all_jobs()
            _refresh_series_summaries(db_type, to_type)
        else:
            while True:
                count = lifecycle.delete_chunk(db_type, library_id)
                if not count:
                    break
                total += count
                if report_stage:
                    report_stage(f'카테고리 삭제 중 · {total:,}개 정리')
                from services.scanner_queue import stop_requested
                if stop_requested:
                    raise RuntimeError('카테고리 삭제를 안전하게 중단했습니다. 재시작 후 이어서 처리합니다.')
            lifecycle.finalize_delete(db_type, library_id)
            _refresh_series_summaries(db_type)
            try:
                from utils.report_helper import delete_all_reports
                delete_all_reports(library_id, db_type)
            except Exception as report_error:
                print(f'[CategoryService] Report cleanup deferred: {report_error}')
            # Run only after successful deletion; failed reference checks preserve files.
            try:
                from services.generated_media_service import cleanup_library_images
                cleanup_library_images(library_id, deleted_category=True, min_age=0)
            except Exception as cleanup_error:
                print(f'[CategoryService] Image cleanup deferred: {cleanup_error}')
        from services.problem_service import ProblemService
        ProblemService.on_library_deleted(db_type, library_id)
        return {'processed': total}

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
