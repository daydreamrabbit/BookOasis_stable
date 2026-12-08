# -*- coding: utf-8 -*-
import os
import re
import hashlib
import json
import time
import threading
from functools import wraps
from concurrent.futures import ThreadPoolExecutor
from utils.cover_helper import get_cover_image_with_t, resolve_series_cover
from repositories.series_repository import SeriesRepository
from repositories import rated_series_page
from services import series_list_snapshot
from services import series_read_filter
from services.series_coverage import has_numbered_parts
from utils.bounded_cache import BoundedCache
from utils.series_paths import comparison_dir_for_book

class SelectionChanged(ValueError):
    """A range endpoint disappeared between display and selection."""


_CHOSEONG = [
    'ㄱ', 'ㄲ', 'ㄴ', 'ㄷ', 'ㄸ', 'ㄹ', 'ㅁ',
    'ㅂ', 'ㅃ', 'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅉ',
    'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ',
]

_LEADING_TAG_RE = re.compile(r'^\s*(?:(?:\[[^\]]+\]|\{[^}]+\})\s*)+')


def _strip_leading_bracket_tags(value):
    """static/js/series_display.js의 stripLeadingBracketTags와 동일 규칙.

    정렬/초성판정 모두 이 결과를 기준으로 삼아야 한다 - 둘 중 하나만 태그를 떼면
    정렬 순서와 판정 기준이 어긋나 초성 바로가기가 엉뚱한 위치로 튄다(대괄호 `[`가
    영문 Z와 한글 사이 코드포인트라 태그 있는 제목들이 그 사이에 무더기로 끼어듦)."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    stripped = _LEADING_TAG_RE.sub('', raw).strip()
    return stripped or raw


def _get_initial(text):
    """static/js/index_scrollbar.js의 getInitial()과 동일한 초성/알파벳 분류 규칙."""
    text = (text or '').strip()
    if not text:
        return '#'
    ch = text[0]
    code = ord(ch)
    if 0xAC00 <= code <= 0xD7A3:
        return _CHOSEONG[(code - 0xAC00) // 588]
    if 0x3131 <= code <= 0x314E:
        return ch
    if ('a' <= ch <= 'z') or ('A' <= ch <= 'Z'):
        return ch.upper()
    return '#'

def _comparison_dir_for_book(file_path, file_format):
    return comparison_dir_for_book(file_path, file_format)


def _normalize_library_id(library_id):
    if isinstance(library_id, str):
        library_id = library_id.strip()
        token = library_id.lower()
        if token in ('all', 'favorite', 'history', 'home'):
            return token
    try:
        if library_id is not None and library_id not in ('all', 'favorite', 'history', 'home'):
            return int(library_id)
    except (ValueError, TypeError):
        pass
    return library_id


def _normalize_content_rating_max(value):
    """세션의 콘텐츠 등급 상한을 안전한 정수로 정규화한다.

    API 세션에 값이 없는 구버전 세션은 안전한 기본값(18세 이상)으로
    취급한다. 서비스 단위 테스트처럼 명시적으로 값을 넘기지 않은 내부
    호출은 기존 동작을 유지하기 위해 ``None``을 그대로 둔다.
    """
    if value is None:
        return None
    try:
        return max(0, min(20, int(value)))
    except (TypeError, ValueError):
        return 18


def _content_rating_filter_active(db_type, content_rating_max):
    from services.content_rating_service import LEVEL_PORN
    max_level = _normalize_content_rating_max(content_rating_max)
    return db_type in ('general', 'adult') and max_level is not None and max_level <= LEVEL_PORN


def _row_value(row, key, default=''):
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _filter_rows_by_content_rating(db_type, rows, content_rating_max):
    """검색으로 일부 권만 조회해도 시리즈 전체의 최고 등급으로 제한한다."""
    max_level = _normalize_content_rating_max(content_rating_max)
    if not _content_rating_filter_active(db_type, max_level):
        return rows

    levels = rated_series_page.levels_for_libraries(db_type, [_row_value(r, 'library_id') for r in (rows or [])])
    return [
        dict(row, series_level=levels.get((_row_value(row, 'library_id'), _row_value(row, 'series_name') or '기타 단행본',
                                         _comparison_dir_for_book(_row_value(row, 'file_path'), _row_value(row, 'file_format'))), 20))
        for row in (rows or [])
        if levels.get((_row_value(row, 'library_id'), _row_value(row, 'series_name') or '기타 단행본',
                       _comparison_dir_for_book(_row_value(row, 'file_path'), _row_value(row, 'file_format'))), 20) <= max_level
    ]


def _apply_series_reading_progress(db_type, entries, user_id):
    """시리즈 카드가 도서별 읽기 진행을 컨텍스트 메뉴에 전달하도록 보강한다.

    일반/성인 목록의 기존 요약 쿼리는 대표 도서만 반환하고 ``user_progress``를
    포함하지 않았다. 그 결과 시리즈의 모든 권을 완독해도 카드가 미독으로
    판정됐다. 한 번의 집계 쿼리로 해당 시리즈의 모든 권을 확인해
    ``is_completed``(전체 완독), ``has_progress``(일부라도 진행),
    ``has_unfinished_siblings``를 채운다.
    """
    if db_type not in ('general', 'adult') or not entries or user_id is None:
        return entries
    try:
        safe_user_id = int(user_id)
    except (TypeError, ValueError):
        return entries
    if safe_user_id <= 0:
        return entries

    # Entries already carry the normalized grouping key used by this service.
    # Keep the raw series name so a real series named "기타 단행본" is not
    # confused with books whose series_name is blank.
    keys = []
    for entry in entries:
        keys.append((
            entry.get('library_id'),
            entry.get('_source_series_name'),
            entry.get('anchor_dir') or '',
        ))
    keys = list(dict.fromkeys(keys))
    if not keys:
        return entries

    import database
    placeholder = '%s' if database.is_mariadb_mode() else '?'
    params = [safe_user_id]

    # A normal page has only a few series, so restrict the query to those
    # series. For a preloaded all-series view, one library-level predicate is
    # shorter and avoids generating a very large OR expression.
    clauses = []
    for library_id, raw_series_name, _comp_dir in keys:
        if library_id is None:
            continue
        try:
            lib_id = int(library_id)
        except (TypeError, ValueError):
            continue
        if raw_series_name:
            clauses.append(f"(b.library_id = {placeholder} AND b.series_name = {placeholder})")
            params.extend([lib_id, raw_series_name])
        else:
            clauses.append(
                f"(b.library_id = {placeholder} AND (b.series_name IS NULL OR b.series_name = ''))"
            )
            params.append(lib_id)
    if not clauses:
        return entries

    if len(clauses) > 100:
        library_ids = list(dict.fromkeys(
            int(library_id) for library_id, _raw, _comp in keys
            if str(library_id).isdigit()
        ))
        if not library_ids:
            return entries
        lib_placeholders = ','.join([placeholder] * len(library_ids))
        where = f"b.library_id IN ({lib_placeholders})"
        params = [safe_user_id] + library_ids
    else:
        where = ' OR '.join(clauses)

    sql = f"""
        SELECT b.library_id, b.series_name, b.file_path, b.file_format,
               COALESCE(b.total_pages, 0) AS total_pages,
               COALESCE(p.pages_read, 0) AS pages_read,
               COALESCE(p.is_completed, 0) AS is_completed
        FROM books b
        LEFT JOIN user_progress p
          ON p.book_id = b.id AND p.user_id = {placeholder}
        WHERE (b.is_deleted = 0 OR b.is_deleted IS NULL)
          AND ({where})
    """
    conn = None
    try:
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        cursor.execute(sql, tuple(params))
        rows = cursor.fetchall()
        conn.close()
    except Exception as exc:
        # Older databases can be missing the progress table. The list should
        # still render; the existing conservative menu behavior is safer than
        # failing the whole series response.
        print(f"[SeriesService] reading progress aggregation skipped: {exc}")
        try:
            conn.close()
        except Exception:
            pass
        return entries

    stats = {}
    for row in rows:
        raw_name = row['series_name'] or ''
        key = (
            row['library_id'],
            raw_name,
            _comparison_dir_for_book(row['file_path'], row['file_format']),
        )
        stat = stats.setdefault(key, {'count': 0, 'completed': 0, 'has_progress': False})
        stat['count'] += 1
        pages_read = int(row['pages_read'] or 0)
        total_pages = int(row['total_pages'] or 0)
        completed = int(row['is_completed'] or 0) == 1 or (
            total_pages > 0 and pages_read >= total_pages
        )
        if completed:
            stat['completed'] += 1
        if completed or pages_read > 0:
            stat['has_progress'] = True

    for entry in entries:
        stat_key = (
            entry.get('library_id'),
            entry.get('_source_series_name') or '',
            entry.get('anchor_dir') or '',
        )
        stat = stats.get(stat_key)
        if not stat:
            continue
        all_completed = stat['count'] > 0 and stat['completed'] == stat['count']
        entry['is_completed'] = 1 if all_completed else 0
        entry['has_progress'] = 1 if stat['has_progress'] else 0
        entry['has_unfinished_siblings'] = 1 if not all_completed else 0
    return entries


def _strip_series_entry_internal_fields(entries):
    for entry in entries:
        entry.pop('_source_series_name', None)
        if 'anchor_dir' in entry:
            # Readers use this label for card titles. Keep the full path through progress lookup.
            directory = str(entry['anchor_dir'] or '').replace('\\', '/').rstrip('/')
            entry['anchor_dir'] = directory.rsplit('/', 1)[-1]
    return entries


def _visible_list_page(db_type, entries, offset, limit, user_id):
    # Cache metadata, not reading progress. Copy before hydration so one reader's
    # current page and response cleanup cannot mutate the reusable index.
    page = [dict(entry) for entry in entries[offset:offset + limit + 1]] if limit > 0 else []
    if db_type in ('general', 'adult'):
        _apply_series_reading_progress(db_type, page, user_id)
    return _strip_series_entry_internal_fields(page)


_LIST_BUILD_LOCKS = [threading.RLock() for _ in range(32)]


def _single_list_build(fn):
    @wraps(fn)
    def wrapped(db_type, library_id, *args, **kwargs):
        if kwargs.get('_refresh_index'):
            # A background rebuild must not hold the foreground request lock.
            return fn(db_type, library_id, *args, **kwargs)
        # Fixed-size lock table: concurrent list/count requests reuse one build.
        with _LIST_BUILD_LOCKS[hash((db_type, str(library_id))) % len(_LIST_BUILD_LOCKS)]:
            return fn(db_type, library_id, *args, **kwargs)
    return wrapped


def _list_security_scope(db_type, user_id):
    """Revalidate access before using a long-lived metadata index."""
    from services.content_rating_service import ContentRatingService
    keywords = tuple(ContentRatingService.get_adult_keywords())
    if not user_id:
        return ((), keywords)
    import database
    conn = None
    try:
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        placeholder = '%s' if database.is_mariadb_mode() else '?'
        cursor.execute(f'SELECT library_id FROM user_category_permissions WHERE user_id = {placeholder} AND has_access = 1', (int(user_id),))
        return (tuple(sorted(int(row['library_id']) for row in cursor.fetchall())), keywords)
    except Exception:
        # No cached authorization decision if the permission lookup fails.
        return (time.time_ns(), keywords)
    finally:
        if conn is not None:
            conn.close()


def _store_list_index(key, entries, generation=None):
    if generation is not None and generation != _INDEX_GENERATION:
        return
    # Bound memory even when many users/searches build large indexes.
    now = time.time()
    for old_key, (created, _) in list(_LIST_QUERY_CACHE.items()):
        if now - created >= _LIST_QUERY_CACHE_TTL:
            _LIST_QUERY_CACHE.pop(old_key, None)
    while len(_LIST_QUERY_CACHE) >= 8 and key not in _LIST_QUERY_CACHE:
        _LIST_QUERY_CACHE.pop(next(iter(_LIST_QUERY_CACHE)), None)
    _LIST_QUERY_CACHE[key] = (now, entries)


def _find_count_index(db_type, library_id, search, genres, tags, user_id, role, rating, scope):
    for key, (created, entries) in list(_LIST_QUERY_CACHE.items()):
        if (time.time() - created < _LIST_QUERY_CACHE_TTL
                and key[:3] == (db_type, library_id, str(search or ''))
                and key[4:] == (tuple(genres), tuple(tags), int(user_id) if user_id else 0,
                                str(role or ''), '', '', False, rating, scope)):
            return entries
    return None


_INDEX_REFRESH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='series-index')
_INDEX_REFRESH_PENDING = set()
_INDEX_REFRESH_LOCK = threading.Lock()


def _refresh_list_index_later(key, created, kwargs):
    if time.time() - created < 120:
        return
    with _INDEX_REFRESH_LOCK:
        if key in _INDEX_REFRESH_PENDING or len(_INDEX_REFRESH_PENDING) >= 2:
            return
        _INDEX_REFRESH_PENDING.add(key)

    def refresh():
        try:
            SeriesService.get_books_list(**kwargs, _refresh_index=True)
        except Exception as error:
            print(f'[SeriesService] background index refresh failed: {type(error).__name__}')
        finally:
            with _INDEX_REFRESH_LOCK:
                _INDEX_REFRESH_PENDING.discard(key)

    try:
        _INDEX_REFRESH_POOL.submit(refresh)
    except RuntimeError:
        with _INDEX_REFRESH_LOCK:
            _INDEX_REFRESH_PENDING.discard(key)


def _build_series_entries(db_type, rows, user_id=None):
    from services.content_rating_service import ContentRatingService

    # 성인 키워드 설정은 시리즈마다 DB에서 다시 읽지 않고 여기서 한 번만 읽는다 (전체 목록/초성 이동처럼
    # 수만 시리즈를 한 번에 만들 때 설정 조회가 빌드 시간의 절반을 차지했다).
    adult_keywords = ContentRatingService.get_adult_keywords() if db_type in ('general', 'adult') else None

    groups = {}
    order = []

    for row in rows:
        series_name = row['series_name'] or '기타 단행본'
        comp_dir = _comparison_dir_for_book(row['file_path'], row['file_format'])
        key = (row['library_id'], series_name, comp_dir)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    from services.cover_storage_service import get_covers_dir
    covers_dir = get_covers_dir()

    entries = []
    for key in order:
        lib_id, series_name, comp_dir = key
        books = groups[key]
        representative = min(books, key=lambda r: r['id'])

        from repositories.series_metadata_utils import select_series_cover_row
        first_with_cover = select_series_cover_row(books)
        db_cover = first_with_cover['cover_image'] if first_with_cover else None
        updated_at = first_with_cover['cover_updated_at'] if first_with_cover else None
        # 카드에 실제로 뜨는 커버(first_with_cover)의 정렬값을 써야 그리드에서도
        # 상세 페이지 권 목록에서 설정한 것과 동일하게 보인다.
        cover_align = (first_with_cover or {}).get('cover_align') or 'center'

        final_cover = resolve_series_cover(
            series_name=series_name,
            lib_id=lib_id,
            db_cover=db_cover,
            covers_dir=covers_dir,
            conn=None,
            candidates_rows=books,
            allow_series_cover=False,
            db_type=db_type
        )

        # SQL이 이미 시리즈 단위 MAX(created_at)을 집계해 내려준 경우(series_latest_added)엔
        # 그걸 그대로 쓴다 - representative 행만 반환되는 페이지네이션 경로에서는 해당 행의
        # created_at만으로는 시리즈 내 다른 권의 추가일을 반영하지 못하기 때문.
        series_latest_added = next((b.get('series_latest_added') for b in books if b.get('series_latest_added')), None)
        latest_added = series_latest_added or max((b['created_at'] for b in books if b['created_at']), default='')
        any_favorite = 1 if any((b['is_favorite'] or 0) == 1 for b in books) else 0
        any_locked = 1 if any((b.get('metadata_locked') or 0) == 1 for b in books) else 0
        # 목록 SQL은 has_metadata를 NULL로 내려준다(상관 EXISTS가 대형 카테고리에서 수 초 걸려 제거).
        # 응답 키는 계약 유지를 위해 남기고, SQL이 값을 채워줄 때만 집계한다. 상세화면은
        # book_detail_service가 단건으로 따로 계산한다.
        has_metadata = None
        if db_type in ('general', 'adult') and any(b.get('has_metadata') is not None for b in books):
            has_metadata = 1 if any(int(b.get('has_metadata') or 0) == 1 for b in books) else 0
        author = next((b['author'] for b in books if b['author']), '')
        genre = next((b['genre'] for b in books if b['genre']), '')
        tags = next((b['tags'] for b in books if b['tags']), '')
        books_lv = next((b.get('books_lv') for b in books if b.get('books_lv')), '')
        publication_status = next((
            b['publication_status'] for b in books if b.get('publication_status') not in (None, '')
        ), '')
        publication_label = {'0': '연재', '1': '휴재', '2': '완결'}.get(str(publication_status).strip())
        if publication_label is None and db_type in ('general', 'adult'):
            if any(book.get('series_has_numbered_parts') for book in books) or has_numbered_parts(books):
                publication_label = '연재'
        series_alias = next((b['series_alias'] for b in books if b.get('series_alias')), '')
        total_tracks = 0
        is_completed = 0
        if db_type in ('audiobook', 'video'):
            total_tracks = max((int(b.get('total_tracks') or 0) for b in books), default=0)
            is_completed = 1 if any(int(b.get('is_completed') or 0) == 1 for b in books) else 0
        series_key = hashlib.md5(f"{lib_id}|{series_name}|{comp_dir}".encode('utf-8')).hexdigest()[:16]

        book_count = sum(int(b.get('series_book_count') or b.get('book_count') or 1) for b in books)

        entry = {
            'series_key': f"{lib_id}:{series_key}",
            'series_name': series_name,
            'series_alias': series_alias,
            'display_name': series_alias if series_alias else series_name,
            'representative_title': representative.get('title_alias') or representative['title'] or '',
            'file_format': representative.get('file_format') or '',
            'author': author,
            'book_count': book_count,
            'total_tracks': total_tracks,
            'is_completed': is_completed,
            'cover_image': get_cover_image_with_t(final_cover, updated_at, kind=db_type,
                book_id=(first_with_cover or representative).get('cover_book_id') or (first_with_cover or representative)['id']),
            'cover_align': cover_align,
            'is_favorite': any_favorite,
            'metadata_locked': any_locked,
            'has_metadata': has_metadata,
            'latest_added': latest_added,
            'representative_book_id': representative['id'],
            'score': representative.get('score') or 0,
            'plugin_rating': representative.get('plugin_rating'),
            'library_id': lib_id,
            'genre': genre,
            'tags': tags,
            'books_lv': books_lv,
            'content_rating_level': max((int(b['series_level']) if b.get('series_level') is not None else ContentRatingService.compute_effective_level(b.get('books_lv'), b.get('genre'), b.get('tags'), adult_keywords) for b in books), default=0) if db_type in ('general', 'adult') else 0,
            'publication_status': publication_status,
            'publication_status_label': publication_label or '알 수 없음',
            'anchor_dir': comp_dir,
            '_source_series_name': representative.get('series_name') or '',
        }
        if representative.get('epub_count') is not None:
            entry['epub_count'] = int(representative['epub_count'])
        entries.append(entry)

    if user_id is not None:
        entries = _apply_series_reading_progress(db_type, entries, user_id)
        _strip_series_entry_internal_fields(entries)
    return entries


def _build_series_jump_entries(rows):
    """초성 바로가기용 경량 시리즈 인덱스를 만든다.

    초성 위치를 계산할 때 카드에 필요한 표지 경로, 등급, 즐겨찾기 등의 정보를
    만들 필요는 없다. 이 단계에서는 정렬에 필요한 제목과 실제 목적 페이지를
    나중에 완성할 원본 행만 보관한다.
    """
    groups = {}
    order = []
    for row in rows:
        series_name = row.get('series_name') or '기타 단행본'
        comp_dir = _comparison_dir_for_book(row.get('file_path'), row.get('file_format'))
        key = (row.get('library_id'), series_name, comp_dir)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    entries = []
    for library_id, series_name, comp_dir in order:
        books = groups[(library_id, series_name, comp_dir)]
        representative = min(books, key=lambda row: row.get('id') or 0)
        entries.append({
            'series_name': series_name,
            'representative_title': representative.get('title_alias') or representative.get('title') or '',
            '_representative_id': representative.get('id'),
            '_source_rows': books,
        })
    return entries


def _rows_for_jump_entries(entries):
    rows = []
    for entry in entries:
        rows.extend(entry.get('_source_rows') or [])
    return rows


def _build_jump_page_entries(db_type, entries, library_id, search_query, genre_filters,
                             tag_filters, favorite_only, user_id, role):
    """초성 이동 대상 페이지의 카드 데이터만 저장소에서 보강한다."""
    representative_ids = [
        entry.get('_representative_id')
        for entry in entries
        if entry.get('_representative_id') is not None
    ]
    full_rows = []
    fetch_by_ids = getattr(SeriesRepository, 'fetch_books_by_ids', None)
    if fetch_by_ids and representative_ids:
        full_rows = fetch_by_ids(
            db_type,
            representative_ids,
            user_id=user_id,
            role=role,
        ) or []

    rows_by_id = {row.get('id'): row for row in full_rows}
    missing_ids = [book_id for book_id in representative_ids if book_id not in rows_by_id]
    if missing_ids:
        # 검색/장르/태그 필터가 걸린 경우에는 필터 결과의 대표 행이 전역
        # series_summary 대표 행과 다를 수 있다. 이 경우에만 기존 필터 조회로
        # 누락된 카드 정보를 보충한다.
        filtered_rows = SeriesRepository.fetch_books_for_grouping(
            db_type,
            library_id,
            search_query=search_query or '',
            favorite_only=favorite_only,
            genre_filters=genre_filters,
            tag_filters=tag_filters,
            user_id=user_id,
            role=role,
            limit=None,
            offset=None,
        ) or []
        rows_by_id.update({row.get('id'): row for row in filtered_rows})

    ordered_rows = []
    for entry in entries:
        representative_id = entry.get('_representative_id')
        row = rows_by_id.get(representative_id)
        if row is None:
            source_rows = entry.get('_source_rows') or []
            row = next((candidate for candidate in source_rows if candidate.get('id') == representative_id), None)
        if row is not None:
            ordered_rows.append(row)

    # 저장소가 대표 ID 조회를 제공하지 않는 특수 구현에서도 기존 동작을 유지한다.
    if not ordered_rows and entries:
        ordered_rows = _rows_for_jump_entries(entries)
    entries = _build_series_entries(db_type, ordered_rows)
    entries = _apply_series_reading_progress(db_type, entries, user_id)
    return _strip_series_entry_internal_fields(entries)


def _build_author_entries(db_type, rows):
    """작가별 모음 그리드용 엔트리 생성. 정규화된 작가명(normalize_author_key)으로 묶고,
    카드 렌더링은 기존 시리즈 카드(createBookCard)를 그대로 재사용할 수 있도록
    _build_series_entries와 동일한 필드 이름을 채운다."""
    from repositories.series_search_query import normalize_author_key

    groups = {}
    order = []

    for row in rows:
        author_key = normalize_author_key(row['author'])
        if not author_key:
            continue
        if author_key not in groups:
            groups[author_key] = []
            order.append(author_key)
        groups[author_key].append(row)

    entries = []
    for author_key in order:
        books = groups[author_key]
        display_author = next((b['author'] for b in books if b['author']), '') or author_key

        first_with_cover = next((b for b in books if b['cover_image']), None)
        cover_image = first_with_cover['cover_image'] if first_with_cover else None
        updated_at = first_with_cover['cover_updated_at'] if first_with_cover else None

        representative = min(books, key=lambda r: r['id'])
        latest_added = max((b['created_at'] for b in books if b['created_at']), default='')
        any_favorite = 1 if any((b['is_favorite'] or 0) == 1 for b in books) else 0
        any_locked = 1 if any((b.get('metadata_locked') or 0) == 1 for b in books) else 0
        book_count = sum(int(b.get('series_book_count') or b.get('book_count') or 1) for b in books)

        # 카드 제목에 "이현세 (22)"처럼 붙일 시리즈 수(권수가 아니라 시리즈 개수) —
        # _build_series_entries와 동일한 (library_id, series_name, comp_dir) 그룹핑 기준 재사용.
        distinct_series = {
            (b['library_id'], b['series_name'] or '기타 단행본', _comparison_dir_for_book(b['file_path'], b['file_format']))
            for b in books
        }
        series_count = len(distinct_series)

        entries.append({
            'series_key': f"author:{author_key}",
            'series_name': display_author,
            'series_alias': '',
            'display_name': f"{display_author} ({series_count})",
            'representative_title': display_author,
            'file_format': representative.get('file_format') or '',
            'author': display_author,
            'book_count': book_count,
            'cover_image': get_cover_image_with_t(cover_image, updated_at, kind=db_type,
                book_id=(first_with_cover or representative).get('cover_book_id') or (first_with_cover or representative)['id']),
            'is_favorite': any_favorite,
            'metadata_locked': any_locked,
            'latest_added': latest_added,
            'representative_book_id': representative['id'],
            'library_id': representative['library_id'],
            'genre': '',
            'tags': '',
            'anchor_dir': '',
            'author_key': author_key,
            'is_author_group': True,
        })

    return entries


def normalize_title_sort(sort):
    """Allow the published title aliases to use the same SQL, jump and filter order."""
    return {'title_asc': 'asc', 'title_desc': 'desc'}.get(sort, sort)


def _sort_entries(entries, sort='asc', db_type=None, user_id=None):
    sort_key = (sort or 'asc').lower()
    if sort_key in ('rating_desc', 'rating_asc'):
        from services.plugin_rating_sort import effective_sort, sort_entries
        sort_key = effective_sort(db_type, sort_key)
        if sort_key in ('rating_desc', 'rating_asc'):
            sort_entries(entries, sort_key, db_type, user_id)
            return
    if sort_key == 'score_desc':
        # Legacy text/author search returns a lightweight metadata projection.
        # Fetch only scores for its representatives, never reopen media files.
        if db_type in ('general', 'adult', 'audiobook') and entries:
            from database import get_connection
            conn = get_connection(db_type)
            try:
                cur = conn.cursor()
                table = 'audiobooks' if db_type == 'audiobook' else 'books'
                column = 'ratings * 20' if db_type == 'audiobook' else 'score'
                ids = [int(entry['representative_book_id']) for entry in entries]
                scores = {}
                for offset in range(0, len(ids), 500):
                    batch = ids[offset:offset + 500]
                    cur.execute(f"SELECT id,{column} AS score FROM {table} WHERE id IN ({','.join('?' for _ in batch)})", tuple(batch))
                    scores.update((row['id'], row['score']) for row in cur.fetchall())
                for entry in entries:
                    entry['score'] = scores.get(entry['representative_book_id']) or 0
            finally:
                conn.close()
        def score(entry):
            try:
                value = float(entry.get('score') or 0)
                return value if 0 <= value <= 100 else 0
            except (TypeError, ValueError):
                return 0
        entries.sort(key=lambda entry: (-score(entry), int(entry.get('representative_book_id') or 0)))
        return
    if sort_key in ('asc', 'desc'):
        reverse = (sort_key == 'desc')
        entries.sort(
            key=lambda x: (
                _strip_leading_bracket_tags(x.get('series_name') or ''),
                _strip_leading_bracket_tags(x.get('representative_title') or ''),
            ),
            reverse=reverse,
        )
        return

    if sort_key == 'date_asc':
        entries.sort(key=lambda x: str(x.get('latest_added') or ''))
        return

    # default: latest first
    entries.sort(key=lambda x: str(x.get('latest_added') or ''), reverse=True)


_ALL_BOOKS_CACHE = BoundedCache(ttl=60)
_ALL_BOOKS_CACHE_TTL = 60.0  # 60초 인메모리 캐싱
_LIST_QUERY_CACHE = BoundedCache(ttl=120)
_INDEX_GENERATION = 0
_LIST_QUERY_CACHE_TTL = 120.0
_JUMP_INDEX_CACHE = BoundedCache(ttl=120)
_TOTALS_CACHE = BoundedCache(ttl=30, max_bytes=2 * 1024 * 1024, max_items=256)
_TOTALS_CACHE_TTL = 30.0
_TOTALS_REDIS_TTL = 300
_RECENT_ADDED_WINDOW_DAYS = 7
_RECENT_ADDED_CACHE = BoundedCache(ttl=60, max_bytes=2 * 1024 * 1024, max_items=256)

# ── [크로스 프로세스 캐시 무효화 신호] ──
# 스캐너는 core.py의 start_scanner_worker_process()가 subprocess.Popen으로 띄우는
# 완전히 별도의 OS 프로세스라, 스캔이 끝나서 이 워커 프로세스 안에서 위 3개
# 전역 dict를 clear()해도 실제 요청을 받는 웹(Flask) 프로세스의 캐시는 그대로
# 남는다 - 이게 "스캔 직후 커버가 안 보이다가 재스캔하면 보인다"는 버그의 원인이었다.
# 그렇다고 캐시 자체(수천 건짜리 시리즈 목록)를 통째로 Redis에 올리면 Redis 미설정
# 배포(REDIS_URL 없음 - utils/redis_helper.py 참고)에서는 무효화가 여전히 안 되고,
# Redis가 있어도 매 요청마다 큰 payload 직렬화 비용만 늘어난다. 대신 "값이 바뀌었다"는
# 신호(epoch)만 아주 저렴하게(Redis 있으면 Redis, 없으면 항상 존재하는 settings
# 테이블) 공유하고, 각 웹 프로세스가 몇 초에 한 번씩만 그 신호를 확인해 필요할 때만
# 자기 로컬 캐시를 비운다.
_BOOKS_CACHE_EPOCH_CHECK_INTERVAL = 3.0
_local_epoch_seen = {}
_local_epoch_checked_at = {}


def _books_cache_epoch_settings_key(db_type):
    return f'BOOKS_CACHE_EPOCH_{db_type}'


def read_durable_books_cache_epoch(db_type):
    # Read the saved generation even after Redis reconnects with an older value.
    from repositories.settings_repository import SettingsRepository

    return SettingsRepository.get_value(_books_cache_epoch_settings_key(db_type)) or ''


def _read_shared_books_cache_epoch(db_type):
    """Redis가 있으면 Redis에서, 없으면 항상 단일 general DB로 고정되는 settings
    테이블(SettingsRepository 참고)에서 공유 epoch 값을 읽는다."""
    try:
        from utils.redis_helper import redis_get
        val = redis_get(f'cache:books_epoch:{db_type}')
        if val is not None:
            return val
    except Exception:
        pass
    try:
        return read_durable_books_cache_epoch(db_type)
    except Exception:
        return ''


def _bump_shared_books_cache_epoch(db_type):
    """스캐너 워커 등 다른 프로세스에서 도서 목록이 바뀌었음을 알릴 때 호출한다."""
    new_epoch = str(time.time())
    try:
        from utils.redis_helper import redis_set
        redis_set(f'cache:books_epoch:{db_type}', new_epoch, ex=86400)
    except Exception:
        pass
    try:
        from services.settings_service import SettingsService
        SettingsService.set(_books_cache_epoch_settings_key(db_type), new_epoch)
    except Exception:
        pass
    _local_epoch_seen[db_type] = new_epoch
    _local_epoch_checked_at[db_type] = time.time()

    try:
        from services.library_events import publish_library_change
        publish_library_change(db_type, new_epoch)
    except Exception as error:
        print(f'[LibraryEvents] publish failed: {type(error).__name__}')


def _sync_local_books_cache_with_shared_epoch(db_type):
    """이 프로세스의 로컬 캐시가 다른 프로세스의 무효화를 놓치지 않았는지 확인한다.
    매 요청마다 확인하면 로컬 캐시를 두는 의미가 없어지므로
    _BOOKS_CACHE_EPOCH_CHECK_INTERVAL 간격으로만 저렴하게 확인(스로틀링)한다."""
    global _INDEX_GENERATION
    now = time.time()
    if now - _local_epoch_checked_at.get(db_type, 0.0) < _BOOKS_CACHE_EPOCH_CHECK_INTERVAL:
        return
    _local_epoch_checked_at[db_type] = now
    current_epoch = _read_shared_books_cache_epoch(db_type)
    seen_epoch = _local_epoch_seen.get(db_type)
    if seen_epoch is not None and seen_epoch != current_epoch:
        _INDEX_GENERATION += 1
        _ALL_BOOKS_CACHE.clear()
        _LIST_QUERY_CACHE.clear()
        _JUMP_INDEX_CACHE.clear()
        _TOTALS_CACHE.clear()
        _RECENT_ADDED_CACHE.clear()
    _local_epoch_seen[db_type] = current_epoch


def books_cache_generation(db_type):
    """The list-cache generation after taking in other processes' invalidations.

    Caches derived from the book lists (for example the statistics view) key on it so a
    scan, deletion or metadata change anywhere drops them together with the list caches.
    """
    _sync_local_books_cache_with_shared_epoch(db_type)
    return _INDEX_GENERATION


def _rated_snapshot_membership(db_type, library_id, user_id, content_rating_max):
    """Snapshot family (account + scope) and membership key (+ durable epoch, generation)."""
    family = series_list_snapshot.family_key(db_type, library_id, user_id, content_rating_max,
                                             _list_security_scope(db_type, user_id))
    try:
        epoch = read_durable_books_cache_epoch(db_type)
    except Exception:
        # Without a readable epoch nothing may be reused.
        epoch = f'unreadable:{time.time_ns()}'
    return family, series_list_snapshot.membership_key(family, epoch, _INDEX_GENERATION)


def _rated_snapshot_page(db_type, library_id, user_id, content_rating_max, sort, page, offset, limit, token):
    """Rows of one rated list page sliced from an ordered snapshot.

    A first page without a token always reads a fresh order, so opening or refreshing a list
    never shows an older state than before this cache existed. Later pages reuse the order
    of their first page (token), or the newest order of the current epoch. A new order has a
    new token (series_list_snapshot._token), which tells the client to refresh what it shows."""
    family, membership = _rated_snapshot_membership(db_type, library_id, user_id, content_rating_max)
    found = series_list_snapshot.by_token(token, family, sort) if token else None
    if found is None and page > 1:
        found = series_list_snapshot.latest(membership, sort)
    if found is not None:
        token, snapshot = found
        try:
            rows = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, sort=sort,
                                           anchor_ids=list(snapshot[2][offset:offset + limit]), anchors_must_exist=True)
            return token, rows, offset + limit < len(snapshot[2])
        except rated_series_page.AnchorsGone:
            # A book the order points at was purged (trash emptied), so the order can no longer
            # name its series: read a fresh order below instead of leaving that series out.
            pass
    order = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, sort=sort, order_only=True)
    token = _store_rated_snapshot(membership, family, sort, order)
    # Without a token (too large for the cache budget) the page still comes from the order just read.
    rows = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, sort=sort,
                                   anchor_ids=[item[0] for item in order[offset:offset + limit]])
    return token, rows, offset + limit < len(order)


def _store_rated_snapshot(membership, family, sort, order):
    """Keep an order and return its token, or None when the cache could not keep it."""
    token = series_list_snapshot.store(membership, family, sort, order)
    return token if series_list_snapshot.by_token(token, family, sort) is not None else None


class SeriesService:
    @staticmethod
    def annotate_epub_counts(db_type, entries, account):
        """Fill edition counts on cards whose legacy query only returned filtered volumes."""
        if db_type not in ('general', 'adult'):
            return entries
        ids = list(dict.fromkeys(
            entry['representative_book_id'] for entry in entries
            if not entry.get('is_author_group') and 'epub_count' not in entry
            and entry.get('representative_book_id')
        ))
        if not ids:
            return entries
        from repositories.book_card_info import visible_card_epub_counts
        try:
            counts = visible_card_epub_counts(db_type, account, ids)
        except Exception as error:
            # This optional hint must not hide the list during a DB transition.
            print(f'[SeriesService] EPUB count lookup skipped: {type(error).__name__}')
            return entries
        return [dict(entry, epub_count=counts[entry['representative_book_id']])
                if 'epub_count' not in entry and not entry.get('is_author_group')
                and entry.get('representative_book_id') in counts else entry
                for entry in entries]

    @staticmethod
    def annotate_recent_additions(db_type, entries):
        """Annotate a visible page without modifying cached list entries."""
        if db_type not in ('general', 'adult') or not entries:
            return entries
        def badge_book_id(entry):
            return int(entry.get('representative_book_id') or entry.get('book_id') or entry.get('id') or 0)
        book_ids = sorted({badge_book_id(entry) for entry in entries
                           if not entry.get('is_author_group') and badge_book_id(entry)})
        if not book_ids:
            return entries
        _sync_local_books_cache_with_shared_epoch(db_type)
        cache_key = (db_type, _INDEX_GENERATION, tuple(book_ids))
        try:
            data = _RECENT_ADDED_CACHE.get(cache_key)
            if data is None:
                from repositories.recent_additions import fetch
                data = fetch(db_type, _RECENT_ADDED_WINDOW_DAYS, book_ids)
                _RECENT_ADDED_CACHE[cache_key] = data
        except Exception as error:
            print(f'[SeriesService] recent-additions lookup failed (badges skipped): {error}')
            return entries
        result = []
        for entry in entries:
            item = dict(entry)
            for field in ('recent_added_count', 'is_new_series', 'recent_window_days'):
                item.pop(field, None)
            stat = data['series'].get(badge_book_id(entry))
            if stat and not entry.get('is_author_group'):
                count = int(stat['recent_count'] or 0)
                if count > 0:
                    item.update(recent_added_count=count,
                                is_new_series=count == int(stat['total_count']),
                                recent_window_days=_RECENT_ADDED_WINDOW_DAYS)
            result.append(item)
        return result

    @staticmethod
    def invalidate_all_books_cache(db_type=None):
        """도서 목록 캐시를 비운다. db_type을 넘기면 다른 프로세스(스캐너 워커 등)에도
        전달되도록 공유 epoch를 갱신한다 - 위 "크로스 프로세스 캐시 무효화 신호" 참고."""
        global _ALL_BOOKS_CACHE, _LIST_QUERY_CACHE, _JUMP_INDEX_CACHE, _TOTALS_CACHE, _INDEX_GENERATION
        _INDEX_GENERATION += 1
        _ALL_BOOKS_CACHE.clear()
        _LIST_QUERY_CACHE.clear()
        _JUMP_INDEX_CACHE.clear()
        _TOTALS_CACHE.clear()
        _RECENT_ADDED_CACHE.clear()
        try:
            from utils.redis_helper import redis_delete_pattern
            redis_delete_pattern('cache:series_totals:*')
        except Exception:
            pass
        if db_type:
            _bump_shared_books_cache_epoch(db_type)

    @staticmethod
    def get_books_page(*args, snapshot=None, **kwargs):
        """One list page as (series, has_more, snapshot_token). The token is None when the
        list is not served from an ordered snapshot (see services/series_list_snapshot.py)."""
        result = SeriesService.get_books_list(*args, return_has_more=True, snapshot=snapshot,
                                              return_snapshot=True, **kwargs)
        return result if len(result) == 3 else (result[0], result[1], None)

    @staticmethod
    @_single_list_build
    def get_books_list(db_type, library_id, page, limit, search_query, sort='asc', genre_filters=None, tag_filters=None, user_id=None, role=None, group_by=None, author_key=None, include_has_metadata=False, return_has_more=False, content_rating_max=None, _refresh_index=False, _totals_only=False, read_filter='', snapshot=None, return_snapshot=False):
        import time
        t0 = time.perf_counter()
        sort = normalize_title_sort(sort)
        _sync_local_books_cache_with_shared_epoch(db_type)
        index_generation = _INDEX_GENERATION
        library_id = _normalize_library_id(library_id)
        favorite_only = library_id == 'favorite'
        normalized_genres = [str(v).strip() for v in (genre_filters or []) if str(v).strip()]
        normalized_tags = [str(v).strip() for v in (tag_filters or []) if str(v).strip()]
        group_by = (group_by or '').strip().lower()
        author_key = (author_key or '').strip()
        content_rating_max = _normalize_content_rating_max(content_rating_max)
        rating_filter_active = _content_rating_filter_active(db_type, content_rating_max)

        read_filter = series_read_filter.normalize(read_filter) if db_type != 'video' else ''
        # Completion can change after every reader close. Never reuse a filtered
        # legacy index built from an older progress snapshot.
        _refresh_index = _refresh_index or bool(read_filter) or sort in ('rating_desc', 'rating_asc')

        offset = max(0, (page - 1) * limit)
        if rated_series_page.supported(db_type, content_rating_max, search_query,
                                      normalized_genres, normalized_tags, group_by, author_key) and not include_has_metadata and sort in ('asc', 'desc', 'date_asc', 'date_desc', 'score_desc', 'rating_desc', 'rating_asc'):
            if _totals_only:
                return rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, totals=True, read_filter=read_filter)
            token = None
            if series_list_snapshot.cacheable(library_id, sort, read_filter, limit):
                token, rows, has_more = _rated_snapshot_page(db_type, library_id, user_id, content_rating_max,
                                                             sort, page, offset, limit, snapshot)
            else:
                rows = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max,
                                              limit=limit + 1 if limit > 0 else 0, offset=offset, sort=sort, read_filter=read_filter)
                has_more = len(rows) > limit
            entries = _build_series_entries(db_type, rows)
            progress_by_id = {r['id']: r for r in rows}
            for entry in entries:
                progress = progress_by_id[entry['representative_book_id']]
                entry['is_completed'] = int(progress['all_completed'] or 0)
                entry['has_progress'] = int(progress['has_progress'] or 0)
                entry['has_unfinished_siblings'] = int(not entry['is_completed'])
            _strip_series_entry_internal_fields(entries)
            if return_snapshot:
                return entries, has_more, token
            return (entries, has_more) if return_has_more else entries
        # 작가별 그룹핑/작가 드릴다운은 인덱스 없는 파이썬 그룹핑이라 항상 전체스캔 경로를 탄다.
        # date_asc/date_desc(최신/과거 추가순)는 SQL의 series_latest_added(MAX(created_at))
        # 집계로 ORDER BY + LIMIT/OFFSET을 걸 수 있으므로 asc/desc와 동일하게 SQL 페이지네이션
        # 경로를 탄다 - 예전엔 이 정렬만 전체 라이브러리를 무제한으로 읽어와 파이썬에서
        # 정렬했는데, 그 무거운 동기 작업이 gunicorn 1-worker/4-thread의 GIL을 오래 붙잡아
        # 같은 워커에서 처리 중인 다른 요청들까지 pending 상태로 줄줄이 밀리는 원인이었다.
        requires_full_scan = (
            bool(search_query)
            or (sort not in ('asc', 'desc', 'date_asc', 'date_desc'))
            or bool(group_by)
            or bool(author_key)
            or rating_filter_active
            or bool(read_filter)
        )

        now = time.time()
        cache_key = (
            db_type,
            library_id,
            str(search_query or ''),
            str(sort or 'asc'),
            tuple(normalized_genres),
            tuple(normalized_tags),
            int(user_id) if user_id else 0,
            str(role or ''),
            group_by,
            author_key,
            bool(include_has_metadata),
            content_rating_max if rating_filter_active else None,
            _list_security_scope(db_type, user_id),
        )

        # Revalidate aged metadata off the request path. Permission/rating scope
        # and shared mutation epoch have already been checked above.
        cached_index = _LIST_QUERY_CACHE.get(cache_key)
        if cached_index and not _refresh_index:
            _refresh_list_index_later(cache_key, cached_index[0], dict(
                db_type=db_type, library_id=library_id, page=1, limit=0,
                search_query=search_query, sort=sort, genre_filters=normalized_genres,
                tag_filters=normalized_tags, user_id=user_id, role=role,
                group_by=group_by, author_key=author_key,
                include_has_metadata=include_has_metadata, content_rating_max=content_rating_max))

        if not requires_full_scan:
            # find_jump_position()이 남긴 신선한 전체스캔 캐시가 있으면 그걸 그대로 슬라이스해서
            # 쓴다 - _sort_entries()가 대괄호 태그를 뗀 제목 기준으로 정렬하는데, 아래 SQL
            # ORDER BY는 원본 제목 기준이라 서로 순서가 다르다. 점프 직후 이 캐시를 안 쓰면
            # 초성 바로가기가 계산해준 page/offset과 실제로 렌더링되는 카드가 어긋난다.
            cached = _LIST_QUERY_CACHE.get(cache_key)
            if cached and not _refresh_index and (now - cached[0] < _LIST_QUERY_CACHE_TTL):
                entries = cached[1]
                if _totals_only:
                    return {'total_series_count': len(entries), 'total_book_count': sum(int(e.get('book_count') or 0) for e in entries)}
                paged = _visible_list_page(db_type, entries, offset, limit, user_id)
                return (paged, len(paged) > limit) if return_has_more else paged

            # 초성 이동이 먼저 실행된 경우에는 전체 카드 데이터를 다시 만들지 않고,
            # 초성용 경량 인덱스에서 요청 페이지의 원본 행만 카드 데이터로 완성한다.
            jump_cached = _JUMP_INDEX_CACHE.get(cache_key)
            if jump_cached and (now - jump_cached[0] < _LIST_QUERY_CACHE_TTL):
                index_entries = jump_cached[1]
                page_entries = index_entries[offset:offset + limit + 1]
                paged = _build_jump_page_entries(
                    db_type,
                    page_entries,
                    library_id,
                    search_query,
                    normalized_genres,
                    normalized_tags,
                    favorite_only,
                    user_id,
                    role,
                )
                return (paged, len(page_entries) > limit) if return_has_more else paged
        else:
            cached = _LIST_QUERY_CACHE.get(cache_key)
            if cached and not _refresh_index and (now - cached[0] < _LIST_QUERY_CACHE_TTL):
                entries = cached[1]
                if _totals_only:
                    return {'total_series_count': len(entries), 'total_book_count': sum(int(e.get('book_count') or 0) for e in entries)}
                paged = _visible_list_page(db_type, entries, offset, limit, user_id)
                t_cached = time.perf_counter()
                print(f"[PERF-PROFILE] get_books_list(lib={library_id}, page={page}) QUERY-CACHE HIT ({len(entries)}entries): {(t_cached-t0)*1000:.1f}ms")
                return (paged, len(paged) > limit) if return_has_more else paged

            t1 = time.perf_counter()
            rows = SeriesRepository.fetch_books_for_grouping(
                db_type,
                library_id,
                # author_key 드릴다운은 정규화 매칭이라 자유텍스트 검색(LIKE)은 적용하지 않고
                # 스코프(라이브러리/즐겨찾기/장르/태그) 안 전체 행을 가져와 파이썬에서 직접 거른다.
                search_query=('' if author_key else (search_query or '')),
                favorite_only=favorite_only,
                genre_filters=normalized_genres,
                tag_filters=normalized_tags,
                user_id=user_id,
                role=role,
                limit=None,
                offset=None,
                include_has_metadata=include_has_metadata,
                include_all_rows=rating_filter_active,
            )
            t2 = time.perf_counter()

            rows = _filter_rows_by_content_rating(db_type, rows, content_rating_max)
            rows = series_read_filter.filter_rows(db_type, rows, library_id, user_id, content_rating_max, read_filter)

            if author_key:
                from repositories.series_search_query import normalize_author_key
                rows = [r for r in rows if normalize_author_key(r['author']) == author_key]
                entries = _build_series_entries(db_type, rows)
            elif group_by == 'author':
                entries = _build_author_entries(db_type, rows)
            else:
                entries = _build_series_entries(db_type, rows)
            t3 = time.perf_counter()

            _sort_entries(entries, sort=sort, db_type=db_type, user_id=user_id)
            t4 = time.perf_counter()

            if not read_filter:
                _store_list_index(cache_key, entries, index_generation)
            if _totals_only:
                return {'total_series_count': len(entries), 'total_book_count': sum(int(e.get('book_count') or 0) for e in entries)}
            paged = _visible_list_page(db_type, entries, offset, limit, user_id)
            print(f"[PERF-PROFILE] get_books_list(lib={library_id}, page={page}) FULL-SCAN CACHE BUILD TOTAL: {(t4-t0)*1000:.1f}ms | SQL-Fetch({len(rows)}rows): {(t2-t1)*1000:.1f}ms | BuildSeries({len(entries)}entries): {(t3-t2)*1000:.1f}ms | Sort: {(t4-t3)*1000:.1f}ms")
            return (paged, len(paged) > limit) if return_has_more else paged

        sql_limit = limit + 1
        sql_offset = offset

        t1 = time.perf_counter()
        rows = SeriesRepository.fetch_books_for_grouping(
            db_type,
            library_id,
            search_query=search_query or '',
            favorite_only=favorite_only,
            genre_filters=normalized_genres,
            tag_filters=normalized_tags,
            user_id=user_id,
            role=role,
            limit=sql_limit,
            offset=sql_offset,
            sort=sort,
            include_has_metadata=include_has_metadata
        )
        t2 = time.perf_counter()

        entries = _build_series_entries(db_type, rows)
        entries = _apply_series_reading_progress(db_type, entries, user_id)
        _strip_series_entry_internal_fields(entries)
        t3 = time.perf_counter()

        _sort_entries(entries, sort=sort, db_type=db_type, user_id=user_id)
        t4 = time.perf_counter()

        paged = entries if sql_limit is not None else entries[offset:offset + limit + 1]
        
        print(f"[PERF-PROFILE] get_books_list(lib={library_id}, page={page}) TOTAL: {(t4-t0)*1000:.1f}ms | SQL-Fetch({len(rows)}rows): {(t2-t1)*1000:.1f}ms | BuildSeries({len(entries)}entries): {(t3-t2)*1000:.1f}ms | Sort: {(t4-t3)*1000:.1f}ms")
        # Grouping can collapse several raw rows into one series. Pagination must
        # use the raw query's extra row, not the number of grouped cards.
        return (paged, len(rows) > limit) if return_has_more else paged

    @staticmethod
    def find_jump_position(db_type, library_id, search_query, sort, target_char, limit,
                            genre_filters=None, tag_filters=None, user_id=None, role=None,
                            content_rating_max=None, selection_anchors=None, read_filter=''):
        """
        가나다(초성) 바로가기: 전체 목록을 동일한 정렬 기준으로 구성한 뒤 target_char로
        시작하는 첫 항목의 절대 인덱스를 찾아 페이지/오프셋으로 환산합니다.
        get_books_list()의 전체스캔(full-scan) 경로와 동일한 fetch+build+sort 로직 및
        캐시(_LIST_QUERY_CACHE)를 재사용하여, 반복 점프 시 재계산 비용을 없앱니다.
        """
        import time
        _sync_local_books_cache_with_shared_epoch(db_type)
        library_id = _normalize_library_id(library_id)
        favorite_only = library_id == 'favorite'
        normalized_genres = [str(v).strip() for v in (genre_filters or []) if str(v).strip()]
        normalized_tags = [str(v).strip() for v in (tag_filters or []) if str(v).strip()]
        content_rating_max = _normalize_content_rating_max(content_rating_max)
        rating_filter_active = _content_rating_filter_active(db_type, content_rating_max)
        sort_key = normalize_title_sort((sort or 'asc').lower())
        if sort_key not in ('asc', 'desc', 'date_asc', 'date_desc', 'score_desc', 'rating_desc', 'rating_asc'):
            sort_key = 'asc'

        read_filter = series_read_filter.normalize(read_filter) if db_type != 'video' else ''

        if rated_series_page.supported(db_type, content_rating_max, search_query, normalized_genres, normalized_tags):
            # The jump page is cut from the very order the position was found in (kept as a list
            # snapshot), so the target card is where offset_in_page says even while a scan changes
            # the library, and the list keeps paging through that order with its token.
            keep_order = selection_anchors is None and series_list_snapshot.cacheable(library_id, sort_key, read_filter, limit)
            if keep_order:
                # Read the epoch before the order, so an order is never kept under a newer epoch.
                family, membership = _rated_snapshot_membership(db_type, library_id, user_id, content_rating_max)
            rows = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, sort=sort_key, index=True, read_filter=read_filter)
            if selection_anchors is not None:
                positions = []
                for anchor in selection_anchors:
                    position = next((i for i, row in enumerate(rows) if str(row['id']) == str(anchor['id'])
                                     and str(row['library_id']) == str(anchor['libraryId'])), None)
                    if position is None:
                        raise SelectionChanged('선택한 작품이 현재 목록에서 변경되었습니다. 다시 선택해 주세요.')
                    positions.append(position)
                first, last = sorted(positions)
                return {'targets': [dict(id=r['id'], libraryId=r['library_id'], title=r['title_alias'] or r['title'],
                                        seriesName=r['series_name'], fileFormat=r['file_format'],
                                        markUnreadScope='series', isVolumeDetail=False) for r in rows[first:last + 1]]}
            found = next((i for i, row in enumerate(rows) if _get_initial(_strip_leading_bracket_tags(row['series_name'])) == str(target_char).strip()), -1)
            total = len(rows)
            if found < 0:
                return {'found': False, 'total': total}
            safe_limit = max(1, int(limit or 1))
            page = found // safe_limit + 1
            token = None
            if keep_order:
                token = _store_rated_snapshot(membership, family, sort_key,
                                              [(row['id'], row['series_book_count']) for row in rows])
            del rows
            entries, _, token = SeriesService.get_books_page(db_type, library_id, page, safe_limit, '', sort_key,
                                                             user_id=user_id, role=role, content_rating_max=content_rating_max,
                                                             read_filter=read_filter, snapshot=token)
            result = {'found': True, 'index': found, 'page': page, 'offset_in_page': found % safe_limit,
                      'total': total, 'series': entries[:safe_limit], 'has_more': page * safe_limit < total}
            if token:
                result['snapshot'] = token
            return result

        now = time.time()
        cache_key = (
            db_type,
            library_id,
            str(search_query or ''),
            sort_key,
            tuple(normalized_genres),
            tuple(normalized_tags),
            int(user_id) if user_id else 0,
            str(role or ''),
            '',  # group_by: 초성 인덱스는 시리즈 기본 목록 기준
            '',  # author_key: 작가 드릴다운 목록은 초성 인덱스를 사용하지 않음
            False,  # include_has_metadata: jump index is a lightweight base-list cache
            content_rating_max if rating_filter_active else None,
            _list_security_scope(db_type, user_id),
        )
        cached = _LIST_QUERY_CACHE.get(cache_key)
        if cached and not read_filter and sort_key not in ('rating_desc', 'rating_asc') and (now - cached[0] < _LIST_QUERY_CACHE_TTL):
            entries = cached[1]
            lightweight = False
        elif rating_filter_active or read_filter or sort_key in ('rating_desc', 'rating_asc'):
            rows = SeriesRepository.fetch_books_for_grouping(
                db_type,
                library_id,
                search_query=search_query or '',
                favorite_only=favorite_only,
                genre_filters=normalized_genres,
                tag_filters=normalized_tags,
                user_id=user_id,
                role=role,
                limit=None,
                offset=None,
                lightweight=False,
                include_all_rows=True,
            )
            rows = _filter_rows_by_content_rating(db_type, rows, content_rating_max)
            rows = series_read_filter.filter_rows(db_type, rows, library_id, user_id, content_rating_max, read_filter)
            entries = _build_series_entries(db_type, rows)
            _sort_entries(entries, sort=sort_key, db_type=db_type, user_id=user_id)
            if not read_filter:
                _store_list_index(cache_key, entries)
            lightweight = False
        else:
            jump_cached = _JUMP_INDEX_CACHE.get(cache_key)
            if jump_cached and (now - jump_cached[0] < _LIST_QUERY_CACHE_TTL):
                index_entries = jump_cached[1]
                lightweight = True
            else:
                t_fetch = time.perf_counter()
                rows = SeriesRepository.fetch_books_for_grouping(
                    db_type,
                    library_id,
                    search_query=search_query or '',
                    favorite_only=favorite_only,
                    genre_filters=normalized_genres,
                    tag_filters=normalized_tags,
                    user_id=user_id,
                    role=role,
                    limit=None,
                    offset=None,
                    lightweight=True,
                )
                index_entries = _build_series_jump_entries(rows)
                _sort_entries(index_entries, sort=sort_key)
                _JUMP_INDEX_CACHE[cache_key] = (now, index_entries)
                lightweight = True
                print(
                    f"[PERF-PROFILE] GET /api/media/list/jump index-build "
                    f"rows={len(rows)} entries={len(index_entries)} "
                    f"total={(time.perf_counter() - t_fetch) * 1000:.1f}ms"
                )

        if lightweight:
            entries = index_entries
        else:
            index_entries = None
        total = len(entries)

        if selection_anchors is not None:
            # Use the same permission-filtered, sorted snapshot as initial-bar navigation.
            targets = []
            for entry in entries:
                source = min(entry.get('_source_rows') or [{}], key=lambda row: row.get('id') or 0)
                targets.append({
                    'id': entry.get('representative_book_id') or entry.get('_representative_id'),
                    'libraryId': entry.get('library_id') or source.get('library_id'),
                    'title': entry.get('representative_title') or entry.get('series_name') or '',
                    'seriesName': entry.get('series_name') or '',
                    'fileFormat': entry.get('file_format') or source.get('file_format') or '',
                    'coverAlign': entry.get('cover_align') or source.get('cover_align') or 'center',
                    'markUnreadScope': 'series',
                    'isVolumeDetail': False,
                })
            positions = []
            for anchor in selection_anchors:
                position = next((i for i, item in enumerate(targets)
                                 if str(item['id']) == str(anchor['id'])
                                 and str(item['libraryId']) == str(anchor['libraryId'])), None)
                if position is None:
                    raise SelectionChanged('선택한 작품이 현재 목록에서 변경되었습니다. 다시 선택해 주세요.')
                positions.append(position)
            first, last = sorted(positions)
            return {'targets': targets[first:last + 1]}

        target = str(target_char or '').strip()
        found_index = -1
        for idx, entry in enumerate(entries):
            # _sort_entries()가 대괄호 태그를 뗀 제목 기준으로 정렬하므로, 여기서도 반드시
            # 같은 기준(뗀 제목)으로 초성을 판정해야 한다. 판정 기준이 정렬 기준과 어긋나면
            # 계산된 page/offset이 실제 그리드가 보여주는 위치와 어긋난다.
            title = _strip_leading_bracket_tags(entry.get('series_name') or entry.get('representative_title') or '')
            if _get_initial(title) == target:
                found_index = idx
                break

        if found_index == -1:
            return {'found': False, 'total': total}

        safe_limit = max(1, int(limit or 1))
        page_start = (found_index // safe_limit) * safe_limit
        page_end = page_start + safe_limit
        if lightweight:
            page_series = _build_jump_page_entries(
                db_type,
                entries[page_start:page_end],
                library_id,
                search_query,
                normalized_genres,
                normalized_tags,
                favorite_only,
                user_id,
                role,
            )
        else:
            page_series = _visible_list_page(db_type, entries, page_start, safe_limit, user_id)[:safe_limit]
        return {
            'found': True,
            'index': found_index,
            'page': (found_index // safe_limit) + 1,
            'offset_in_page': found_index % safe_limit,
            'total': total,
            # 초성 위치 계산 후 실제 목적 페이지 카드만 반환한다.
            'series': page_series,
            'has_more': total > page_end,
        }

    @staticmethod
    @_single_list_build
    def get_books_totals(db_type, library_id, search_query='', genre_filters=None, tag_filters=None, user_id=None, role=None, content_rating_max=None, read_filter=''):
        import time
        if series_read_filter.normalize(read_filter) and db_type != 'video':
            return SeriesService.get_books_list(db_type, library_id, 1, 0, search_query,
                genre_filters=genre_filters, tag_filters=tag_filters, user_id=user_id, role=role,
                content_rating_max=content_rating_max, read_filter=read_filter, _totals_only=True)
        _sync_local_books_cache_with_shared_epoch(db_type)
        library_id = _normalize_library_id(library_id)
        favorite_only = library_id == 'favorite'
        normalized_genres = [str(value).strip() for value in (genre_filters or []) if str(value).strip()]
        normalized_tags = [str(value).strip() for value in (tag_filters or []) if str(value).strip()]
        content_rating_max = _normalize_content_rating_max(content_rating_max)
        rating_filter_active = _content_rating_filter_active(db_type, content_rating_max)
        if rated_series_page.supported(db_type, content_rating_max, search_query, normalized_genres, normalized_tags):
            if series_list_snapshot.cacheable(library_id, 'asc'):
                # The list page just read the same membership; count it instead of aggregating again.
                _, membership = _rated_snapshot_membership(db_type, library_id, user_id, content_rating_max)
                found = series_list_snapshot.latest(membership)
                if found is not None:
                    return series_list_snapshot.totals(found[1])
            totals = rated_series_page.fetch(db_type, library_id, user_id, content_rating_max, totals=True)
            return {key: int(value or 0) for key, value in totals.items()}
        scope = _list_security_scope(db_type, user_id)
        cache_payload = json.dumps({
            'db_type': db_type,
            'library_id': library_id,
            'search': str(search_query or ''),
            'genres': normalized_genres,
            'tags': normalized_tags,
            'user_id': int(user_id) if user_id else 0,
            'role': str(role or ''),
            'rating_policy': 'series-max-v1',
            'content_rating_max': content_rating_max if rating_filter_active else None,
            'access_scope': scope,
        }, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        cache_digest = hashlib.sha256(cache_payload.encode('utf-8')).hexdigest()
        cache_key = f"cache:series_totals:{db_type}:{cache_digest}"

        redis_available = False
        try:
            from utils.redis_helper import get_redis_client, redis_get
            redis_available = get_redis_client() is not None
            if redis_available:
                cached_json = redis_get(cache_key)
                if cached_json:
                    cached_totals = json.loads(cached_json)
                    return {
                        'total_series_count': int(cached_totals.get('total_series_count') or 0),
                        'total_book_count': int(cached_totals.get('total_book_count') or 0),
                    }
        except Exception:
            redis_available = False

        now = time.time()
        if not redis_available:
            cached = _TOTALS_CACHE.get(cache_key)
            if cached and now - cached[0] < _TOTALS_CACHE_TTL:
                return cached[1]

        if rating_filter_active:
            entries = _find_count_index(db_type, library_id, search_query, normalized_genres,
                                       normalized_tags, user_id, role, content_rating_max, scope)
            if entries is None:
                totals = SeriesService.get_books_list(
                    db_type, library_id, 1, 0, search_query,
                    genre_filters=normalized_genres, tag_filters=normalized_tags,
                    user_id=user_id, role=role, content_rating_max=content_rating_max, _totals_only=True)
            else:
                totals = {
                    'total_series_count': len(entries),
                    'total_book_count': sum(int(entry.get('book_count') or 0) for entry in entries),
                }
        else:
            totals = SeriesRepository.fetch_grouping_totals(
                db_type,
                library_id,
                search_query=search_query or '',
                favorite_only=favorite_only,
                genre_filters=normalized_genres,
                tag_filters=normalized_tags,
                user_id=user_id,
                role=role,
            )

        if redis_available:
            try:
                from utils.redis_helper import redis_set
                redis_set(cache_key, json.dumps(totals, ensure_ascii=False), ex=_TOTALS_REDIS_TTL)
            except Exception:
                pass
        else:
            _TOTALS_CACHE[cache_key] = (now, totals)
        return totals

    @staticmethod
    def get_library_totals_bulk(db_type):
        """사이드바에 모든 라이브러리의 시리즈 수/도서 권수 뱃지를 한 번에 채우기 위한
        일괄 조회 - 라이브러리마다 개별 요청을 보내면 사이드바 로드 시 왕복이 카테고리
        수만큼 쌓여 느려지므로, 리포지토리에서 GROUP BY로 한 번에 가져온다."""
        try:
            return SeriesRepository.fetch_library_totals_bulk(db_type)
        except Exception:
            return {}

    @staticmethod
    def get_all_books_list(db_type, library_id, user_id=None, role=None, content_rating_max=None):
        """Kavita 방식의 선로드를 위해 특정 라이브러리의 전체 시리즈 목록을 페이징 없이 경량 조회"""
        import time
        t0 = time.perf_counter()
        _sync_local_books_cache_with_shared_epoch(db_type)
        library_id = _normalize_library_id(library_id)
        favorite_only = library_id == 'favorite'
        content_rating_max = _normalize_content_rating_max(content_rating_max)
        rating_filter_active = _content_rating_filter_active(db_type, content_rating_max)
        
        now = time.time()
        # 즐겨찾기 카테고리는 유저별 개별 데이터이므로 글로벌 통캐시에서 제외하거나 유저 키 적용
        rating_cache_key = content_rating_max if rating_filter_active else 'unrestricted'
        cache_key = f"user:{user_id}:{db_type}:{library_id}:{rating_cache_key}" if favorite_only else f"global:{db_type}:{library_id}:{rating_cache_key}"
        cached = _ALL_BOOKS_CACHE.get(cache_key) if not favorite_only else None
        if cached is not None:
            cache_ts, cached_entries = cached
            if now - cache_ts < 300.0:
                print(f"[PERF-PROFILE] get_all_books_list(lib={library_id}) GLOBAL IN-MEMORY CACHE HIT! ({len(cached_entries)} entries) - {(time.perf_counter()-t0)*1000:.1f}ms")
                return cached_entries

        t1 = time.perf_counter()
        rows = SeriesRepository.fetch_books_for_grouping(
            db_type,
            library_id,
            search_query='',
            favorite_only=favorite_only,
            user_id=user_id,
            role=role,
            include_all_rows=rating_filter_active,
        )
        t2 = time.perf_counter()

        rows = _filter_rows_by_content_rating(db_type, rows, content_rating_max)

        entries = _build_series_entries(db_type, rows)
        entries = _apply_series_reading_progress(db_type, entries, user_id)
        _strip_series_entry_internal_fields(entries)
        t3 = time.perf_counter()

        _sort_entries(entries, sort='asc')
        t4 = time.perf_counter()

        _ALL_BOOKS_CACHE[cache_key] = (now, entries)
        print(f"[PERF-PROFILE] get_all_books_list(lib={library_id}) TOTAL: {(t4-t0)*1000:.1f}ms | SQL-Fetch({len(rows)}rows): {(t2-t1)*1000:.1f}ms | BuildSeries({len(entries)}entries): {(t3-t2)*1000:.1f}ms | Sort: {(t4-t3)*1000:.1f}ms")
        return entries
