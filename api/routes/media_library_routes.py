# -*- coding: utf-8 -*-
import time
from flask import Blueprint, request, jsonify, make_response, session

from services.category_service import CategoryService
from services.series_service import SelectionChanged, SeriesService
from services.book_detail_service import BookDetailService
from services.book_info_service import BookInfoService
from services.reading_history_service import ReadingHistoryService
from services.library_service import LibraryService
from services.recommendation_service import RecommendationService
from api.auth import login_required, check_adult_permission
from api.helpers.validation import parse_media_id
from api.helpers.media_detail import display_detail_book
from api.query_errors import database_busy, query_failure
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_details, protect_reference, request_rejection
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES

media_library_routes_bp = Blueprint('media_library_browse_routes', __name__)

_READER_LIBRARY_FIELDS = frozenset((
    'id', 'name', 'series_count', 'book_count', 'icon', 'color', 'hide_cover', 'hide_title',
    'use_folder_cover', 'cover_aspect_ratio', 'content_kind', 'content_kind_name', 'group_id', 'sort_order', 'section_id',
))


@media_library_routes_bp.before_request
def route_series_filter_mode():
    # One permission-aware SQL pipeline for AND/OR lists, totals, jumps and selection.
    actions = {'/api/media/list':'list', '/api/media/list-totals':'totals',
               '/api/media/list/jump':'jump', '/api/media/list/selection-range':'selection-range'}
    action = actions.get(request.path)
    if action and request.args.get('type','general') in ('general','adult') and (request.args.get('genres') or request.args.get('tags')):
        from api.routes.advanced_search_routes import advanced_search, private_search_response
        return private_search_response(make_response(advanced_search(action)))


def _parse_csv_filter_values(raw_value):
    if not raw_value:
        return []
    values = []
    for token in str(raw_value).split(','):
        normalized = token.strip()
        if normalized:
            values.append(normalized)
    return values

def _busy_library_response(error, **data):
    details = failure_details(error, 'library_busy', 'api.err_query_busy')
    response = jsonify(success=True, degraded=True, warning=details['error'],
                       error_code=details['error_code'], error_id=details['error_id'], **data)
    response.headers['Retry-After'] = '1'
    return protect_reference(response, details['error_id'])


@media_library_routes_bp.route('/api/media/libraries', methods=['GET'])
@login_required
def get_media_libraries():
    """라이브러리 카테고리 목록 조회"""
    db_type = request.args.get('type', 'general')
    if is_postgresql_mode() and db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    include_counts = request.args.get('counts', '1') not in ('0', 'false', 'no')
    scope = {}
    if is_postgresql_mode():
        raw_section = request.args.get('section_id')
        if raw_section is not None:
            section_id = parse_media_id(raw_section)
            if section_id is None:
                return request_rejection(400, 'invalid_library_section', 'api.invalid_catalog_query')
            scope['section_id'] = section_id
    try:
        user_id = session.get('user_id')
        role = session.get('role')
        kinds_busy = None
        try:
            kinds = CategoryService.get_library_kinds(db_type)
        except Exception as error:
            if is_postgresql_mode():
                raise
            # 속성 테이블이 아직 없는 DB(업그레이드 직후 마이그레이션 전)에서도 카테고리 목록은 보여야 한다.
            if database_busy(error):
                kinds_busy = error
            else:
                print(f"[Libraries] 카테고리 속성 목록 조회 실패: {type(error).__name__}")
            kinds = []
        # counts=0: the sidebar's first paint and the advanced search panel need names only. The per-library
        # series/book counts aggregate every visible book, so those callers ask for them separately.
        libraries = CategoryService.get_libraries(db_type, user_id=user_id, role=role, kinds=kinds,
                                                 content_rating_max=session.get('content_rating_max', 18),
                                                 include_counts=include_counts and not is_postgresql_mode(), **scope)
        if is_postgresql_mode() and include_counts and db_type in ('general', 'adult'):
            from repositories.catalog.library_overview import library_counts
            counts = library_counts(user_id, db_type, **scope)
            for library in libraries:
                library.update(counts.get(library['id'], {}))
        if role != 'admin':
            libraries = [{key: value for key, value in library.items() if key in _READER_LIBRARY_FIELDS}
                         for library in libraries]
        visible_group_ids = {library.get('group_id') for library in libraries if library.get('group_id') is not None}
        groups = [
            group for group in CategoryService.get_library_groups(db_type)
            if role == 'admin' or group.get('id') in visible_group_ids
        ]
        if kinds_busy is not None:
            return _busy_library_response(kinds_busy, libraries=libraries, groups=groups, kinds=kinds)
        response = jsonify({'success': True, 'libraries': libraries, 'groups': groups, 'kinds': kinds})
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    except Exception as error:
        if database_busy(error):
            return _busy_library_response(error, libraries=[])
        return query_failure(error)

def _postgresql_library_filter(value):
    if value in (None, '', 'all'):
        return None
    identifier = parse_media_id(value)
    if identifier is None:
        raise ValueError('invalid library identifier')
    return identifier


def _postgresql_section_filter():
    raw = request.args.get('section_id')
    if raw is None:
        return None
    value = parse_media_id(raw)
    if value is None:
        raise ValueError('invalid library section identifier')
    return value


def _postgresql_media_list(db_type, library_id, page, limit, search, sort):
    from repositories.catalog.browsing_repository import BrowsingRepository

    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if request.args.get('snapshot'):
        return request_rejection(409, 'catalog_snapshot_expired', 'api.invalid_catalog_query')
    try:
        if db_type in ('audiobook', 'video'):
            from api.catalog.playable_media import private, series_card
            from repositories.catalog.playable_media_repository import list_titles

            rows, has_more = list_titles(
                session['user_id'], db_type, _postgresql_library_filter(library_id),
                page=page, limit=limit, search=search, sort=sort, section_id=_postgresql_section_filter(),
            )
            return private(jsonify(success=True, series=[series_card(row) for row in rows], has_more=has_more))
        series, has_more = BrowsingRepository.list_series(
            session['user_id'], db_type, _postgresql_library_filter(library_id),
            page=page, limit=limit, search=search, sort=sort, section_id=_postgresql_section_filter(),
            read_filter=request.args.get('read_filter', ''),
            include_metadata=request.args.get('include_has_metadata', '').strip().lower() in ('1', 'true', 'yes'),
            group_by=request.args.get('group_by', '').strip(), author_key=request.args.get('author_key', '').strip(),
        )
    except ValueError:
        return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
    except Exception as error:
        return query_failure(error)
    return jsonify(success=True, series=series, has_more=has_more)


def _postgresql_list_navigation(action, db_type, library_id, search, sort, limit):
    from api.routes.advanced_search_routes import _postgresql_navigation
    from repositories.catalog.browsing_repository import BrowsingRepository

    def rejected(_status, code):
        if code == 'selection_invalid':
            return request_rejection(400, 'search_selection_invalid', 'api.err_selection_invalid')
        return request_rejection(400, 'search_selection_missing', 'api.err_selection_changed')

    try:
        scope = dict(
            search=search, sort=sort, limit=limit, section_id=_postgresql_section_filter(),
            read_filter=request.args.get('read_filter', ''),
        )
        catalog_id = _postgresql_library_filter(library_id)

        def load(**options):
            return BrowsingRepository.list_series(session['user_id'], db_type, catalog_id, **scope, **options)

        return _postgresql_navigation(action, limit, load, reject=rejected)
    except ValueError:
        return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
    except Exception as error:
        return query_failure(error)


def _postgresql_media_detail(db_type, library_id, series_name, representative_book_id):
    from repositories.catalog.browsing_repository import BrowsingRepository

    try:
        anchor = parse_media_id(representative_book_id) if representative_book_id else None
        if representative_book_id and anchor is None:
            raise ValueError('invalid representative book')
        if db_type in ('audiobook', 'video'):
            from api.catalog.playable_media import private, series_metadata, series_parts
            from repositories.catalog.playable_media_repository import get_parts, get_title

            user_id = session['user_id']
            row = get_title(user_id, db_type, item_id=anchor, library_id=_postgresql_library_filter(library_id),
                            name=series_name, section_id=_postgresql_section_filter())
            if row is None:
                return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
            return private(jsonify(success=True, meta=series_metadata(row),
                                   books=series_parts(row, get_parts(user_id, db_type, row['id']))))
        detail = BrowsingRepository.get_series_detail(
            session['user_id'], db_type, series_name=series_name,
            library_id=_postgresql_library_filter(library_id), representative_book_id=anchor,
            section_id=_postgresql_section_filter(),
        )
    except ValueError:
        return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
    except Exception as error:
        return query_failure(error)
    if detail is None:
        return request_rejection(404, 'book_not_found', 'api.err_book_not_found')
    return jsonify(success=True, **detail)


@media_library_routes_bp.route('/api/media/list', methods=['GET'])
@login_required
def get_media_list():
    """도서 보관함 시리즈 목록 조회 (무한 스크롤 페이지네이션 + 서버 검색)"""
    t_start = time.perf_counter()
    db_type    = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    library_id = request.args.get('library_id')
    search_query = request.args.get('search', '').strip()
    sort = request.args.get('sort', 'asc').strip().lower()
    genre_filters = _parse_csv_filter_values(request.args.get('genres', ''))
    tag_filters = _parse_csv_filter_values(request.args.get('tags', ''))
    group_by = request.args.get('group_by', '').strip()
    author_key = request.args.get('author_key', '').strip()
    # 목록에선 has_metadata를 기본 미계산(null) - 대형 카테고리에서 수 초가 걸리는 비용이라 플러그인 등이 명시적으로 요청할 때만 계산한다.
    include_has_metadata = request.args.get('include_has_metadata', '').strip().lower() in ('1', 'true', 'yes')
    user_id = session.get('user_id')
    role = session.get('role')
    content_rating_max = session.get('content_rating_max', 18)
    try:
        page  = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', 30))
    except ValueError:
        page, limit = 1, 30

    if is_postgresql_mode():
        return _postgresql_media_list(db_type, library_id, page, limit, search_query, sort)

    try:
        # snapshot: the token of this list's first page keeps later pages in the same order.
        series_list, has_more, snapshot = SeriesService.get_books_page(
            db_type,
            library_id,
            page,
            limit,
            search_query,
            sort,
            genre_filters=genre_filters,
            tag_filters=tag_filters,
            user_id=user_id,
            role=role,
            group_by=group_by,
            author_key=author_key,
            include_has_metadata=include_has_metadata,
            content_rating_max=content_rating_max,
            read_filter=request.args.get('read_filter', ''),
            snapshot=request.args.get('snapshot', '').strip() or None,
        )
        if has_more:
            series_list = series_list[:limit]
        account = {'id': user_id, 'role': role, 'content_rating_max': content_rating_max}
        series_list = SeriesService.annotate_epub_counts(db_type, series_list, account)
        series_list = SeriesService.annotate_recent_additions(db_type, series_list)
        t_end = time.perf_counter()
        print(f"[API-PROFILE] GET /api/media/list (type={db_type}, lib={library_id}, page={page}) -> TOTAL HTTP RESPONSE: {(t_end - t_start)*1000:.1f}ms")
        payload = {'success': True, 'series': series_list, 'has_more': has_more}
        if snapshot:
            payload['snapshot'] = snapshot
        return jsonify(payload)
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/list/selection-range', methods=['GET'])
@login_required
def get_media_selection_range():
    db_type = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    anchors = [
        {'id': parse_media_id(request.args.get(f'{side}_id')),
         'libraryId': parse_media_id(request.args.get(f'{side}_library_id'))}
        for side in ('start', 'end')
    ]
    if db_type not in ('general', 'adult') or any(None in anchor.values() for anchor in anchors):
        return request_rejection(400, 'search_selection_invalid', 'api.err_selection_invalid')
    if is_postgresql_mode():
        return _postgresql_list_navigation(
            'selection-range', db_type, request.args.get('library_id'),
            request.args.get('search', '').strip(), request.args.get('sort', 'asc'), 30,
        )
    try:
        result = SeriesService.find_jump_position(
            db_type, request.args.get('library_id'), request.args.get('search', '').strip(),
            request.args.get('sort', 'asc'), '', 30,
            genre_filters=_parse_csv_filter_values(request.args.get('genres')),
            tag_filters=_parse_csv_filter_values(request.args.get('tags')),
            user_id=session.get('user_id'), role=session.get('role'),
            content_rating_max=session.get('content_rating_max', 18), selection_anchors=anchors,
            read_filter=request.args.get('read_filter', ''),
        )
        return jsonify(success=True, **result)
    except SelectionChanged:
        return request_rejection(400, 'search_selection_missing', 'api.err_selection_changed')
    except Exception as error:
        return query_failure(error)


@media_library_routes_bp.route('/api/media/list/jump', methods=['GET'])
@login_required
def get_media_list_jump_position():
    """초성(가나다) 바로가기: 대상 글자로 시작하는 첫 항목의 페이지/오프셋을 계산해 반환"""
    t_start = time.perf_counter()
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    library_id = request.args.get('library_id')
    search_query = request.args.get('search', '').strip()
    sort = request.args.get('sort', 'asc').strip().lower()
    target_char = request.args.get('char', '').strip()
    genre_filters = _parse_csv_filter_values(request.args.get('genres', ''))
    tag_filters = _parse_csv_filter_values(request.args.get('tags', ''))
    user_id = session.get('user_id')
    role = session.get('role')
    content_rating_max = session.get('content_rating_max', 18)
    try:
        limit = int(request.args.get('limit', 30))
    except ValueError:
        limit = 30

    if not target_char:
        return request_rejection(400, 'search_jump_char_required', 'api.search_jump_char_required')

    if is_postgresql_mode() and db_type in ('general', 'adult'):
        return _postgresql_list_navigation('jump', db_type, library_id, search_query, sort, limit)

    try:
        result = SeriesService.find_jump_position(
            db_type,
            library_id,
            search_query,
            sort,
            target_char,
            limit,
            genre_filters=genre_filters,
            tag_filters=tag_filters,
            user_id=user_id,
            role=role,
            content_rating_max=content_rating_max,
            read_filter=request.args.get('read_filter', ''),
        )
        if result.get('series'):
            account = {'id': user_id, 'role': role, 'content_rating_max': content_rating_max}
            result['series'] = SeriesService.annotate_epub_counts(db_type, result['series'], account)
        print(
            f"[API-PROFILE] GET /api/media/list/jump "
            f"(type={db_type}, lib={library_id}, char={target_char}) -> "
            f"TOTAL HTTP RESPONSE: {(time.perf_counter() - t_start) * 1000:.1f}ms"
        )
        return jsonify({'success': True, **result})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/list-totals', methods=['GET'])
@login_required
def get_media_list_totals():
    """현재 목록 조건의 전체 시리즈/권 수를 목록 페이지 조회와 분리해 반환합니다."""
    db_type = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    library_id = request.args.get('library_id')
    search_query = request.args.get('search', '').strip()
    genre_filters = _parse_csv_filter_values(request.args.get('genres', ''))
    tag_filters = _parse_csv_filter_values(request.args.get('tags', ''))
    if is_postgresql_mode():
        from repositories.catalog.library_overview import list_totals

        try:
            if db_type in ('audiobook', 'video'):
                from api.catalog.playable_media import private
                from repositories.catalog.playable_media_repository import title_totals

                totals = title_totals(session['user_id'], db_type, _postgresql_library_filter(library_id),
                                      search=search_query, section_id=_postgresql_section_filter())
                return private(jsonify(success=True, **totals))
            totals = list_totals(
                session['user_id'], db_type, _postgresql_library_filter(library_id),
                search=search_query, section_id=_postgresql_section_filter(),
                read_filter=request.args.get('read_filter', ''),
            )
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        except Exception as error:
            return query_failure(error)
        return jsonify(success=True, **totals)

    try:
        totals = SeriesService.get_books_totals(
            db_type,
            library_id,
            search_query=search_query,
            genre_filters=genre_filters,
            tag_filters=tag_filters,
            user_id=session.get('user_id'),
            role=session.get('role'),
            content_rating_max=session.get('content_rating_max', 18),
            read_filter=request.args.get('read_filter', ''),
        )
        return jsonify({'success': True, **totals})
    except Exception as error:
        return query_failure(error)

@media_library_routes_bp.route('/api/media/all-list', methods=['GET'])
@login_required
def get_media_all_list():
    """Kavita 방식의 선로드를 위해 특정 라이브러리의 전체 시리즈 목록을 페이징 없이 경량 조회"""
    t_start = time.perf_counter()
    db_type    = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    library_id = request.args.get('library_id')
    if is_postgresql_mode():
        from api.catalog.catalog_stream import all_series_response

        if db_type not in MEDIA_DB_TYPES:
            return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
        library_key = (library_id or '').strip().lower()
        try:
            library_alias = library_key in {'', 'all', 'home', 'history', 'favorite'}
            catalog_id = None if library_alias else _postgresql_library_filter(library_id)
            section_id = _postgresql_section_filter()
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        return all_series_response(
            session['user_id'], db_type, catalog_id, section_id=section_id, favorite_only=library_key == 'favorite',
        )

    user_id = session.get('user_id', 1)
    role = session.get('role')
    content_rating_max = session.get('content_rating_max', 18)
    try:
        series_list = SeriesService.get_all_books_list(
            db_type,
            library_id,
            user_id=user_id,
            role=role,
            content_rating_max=content_rating_max,
        )
        t_end = time.perf_counter()
        print(f"[API-PROFILE] GET /api/media/all-list (type={db_type}, lib={library_id}) -> TOTAL HTTP RESPONSE: {(t_end - t_start)*1000:.1f}ms")
        return jsonify({'success': True, 'series': series_list})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/detail', methods=['GET'])
@login_required
def get_media_detail():
    """특정 시리즈 상세 정보 및 단행본 목록 조회"""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    series_name = request.args.get('series', '')
    library_id  = request.args.get('library_id', 'all')
    representative_book_id = request.args.get('representative_book_id')
    if is_postgresql_mode():
        return _postgresql_media_detail(db_type, library_id, series_name, representative_book_id)
    user_id     = session.get('user_id', 1)
    role        = session.get('role')

    try:
        detail = BookDetailService.get_media_detail_result(
            db_type,
            series_name,
            library_id,
            user_id=user_id,
            role=role,
            representative_book_id=representative_book_id,
            content_rating_max=session.get('content_rating_max', 18),
        )
        response = {**detail, "books": [display_detail_book(book) for book in detail["books"]]}
        if db_type in ('general', 'adult') and detail['books']:
            from repositories.series_search_query import normalize_author_key
            author = (detail.get('meta') or {}).get('author')
            response['detail_author_key'] = normalize_author_key(author) if author and author != '-' else ''
        return jsonify(success=True, **response)
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/detail/comments', methods=['GET', 'POST', 'DELETE'])
@login_required
def get_or_post_series_comments():
    from services.rating_service import RatingRefused, series_comments

    db_type = request.args.get('type', 'general')
    if db_type not in ('general', 'adult') or not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    submission = request.get_json(silent=True) if request.method == 'POST' else None
    if request.method == 'POST' and not isinstance(submission, dict):
        return request_rejection(400, 'invalid_series_comment', 'detail.comment_invalid')
    try:
        return jsonify(series_comments(db_type, request.args, submission, delete=request.method == 'DELETE'))
    except RatingRefused as error:
        return request_rejection(error.status, error.code, error.message_key)
    except Exception as error:
        return query_failure(error)


@media_library_routes_bp.after_request
def private_reader_response(response):
    endpoint = (request.endpoint or '').rsplit('.', 1)[-1]
    if endpoint in (
        'get_media_detail', 'get_or_post_series_comments', 'get_media_card_info', 'get_smart_recommendations',
        'get_media_list', 'get_media_list_totals', 'get_media_all_list',
        'get_media_selection_range', 'get_media_list_jump_position', 'get_media_history',
    ):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


@media_library_routes_bp.route('/api/media/card-info', methods=['GET'])
@login_required
def get_media_card_info():
    """그리드 카드 '...' 아이콘 클릭 시 표시할 읽기전용 정보(제목/실제경로/도서 수/파일 크기) 조회"""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    book_id = request.args.get('book_id')
    series_name = request.args.get('series_name', '')
    library_id = request.args.get('library_id')

    if book_id not in (None, ''):
        book_id = parse_media_id(book_id)
        if book_id is None:
            return request_rejection(400, 'card_book_invalid', 'api.card_book_invalid')
    else:
        book_id = None
    if library_id not in (None, '', 'all', 'home', 'history', 'favorite', '0'):
        library_id = parse_media_id(library_id)
        if library_id is None:
            return request_rejection(400, 'card_library_invalid', 'api.err_edition_context')
    else:
        library_id = None

    try:
        if is_postgresql_mode():
            from repositories.catalog.browsing_repository import BrowsingRepository

            if db_type not in ('general', 'adult'):
                from repositories.catalog.playable_media_repository import get_parts, get_title

                item = get_title(session['user_id'], db_type, item_id=book_id, library_id=library_id,
                                 name=series_name)
                info = None
                if item:
                    parts = get_parts(session['user_id'], db_type, item['id'])
                    info = dict(title='' if item['hide_title'] else item['title'], book_count=len(parts),
                                epub_count=0, total_size=sum(part['file_size'] or 0 for part in parts))
            else:
                info = BrowsingRepository.get_card_summary(
                    session['user_id'], db_type, book_id=book_id, series_name=series_name.strip(),
                    library_id=library_id, include_path=session.get('role') == 'admin',
                )
        else:
            account = {'id': session['user_id'], 'role': session.get('role'),
                       'content_rating_max': session.get('content_rating_max', 18)}
            info = BookInfoService.get_card_summary(db_type, book_id=book_id, series_name=series_name,
                                                    library_id=library_id, account=account)
        if not info:
            return request_rejection(404, 'card_book_not_found', 'api.err_book_not_found')
        return jsonify({'success': True, **info})
    except ValueError:
        return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/tags', methods=['GET'])
@login_required
def get_media_tags():
    """도서 보관함의 전체 유니크 태그 목록 조회"""
    db_type = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    library_id = request.args.get('library_id')
    if is_postgresql_mode():
        from repositories.catalog.search_options import metadata_values

        if db_type not in ('general', 'adult'):
            return request_rejection(503, 'catalog_media_unavailable', 'api.err_internal')
        try:
            values = metadata_values(
                session['user_id'], db_type, 'tags', library_id=_postgresql_library_filter(library_id),
                section_id=_postgresql_section_filter(),
            )
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        except Exception as error:
            return query_failure(error)
        return jsonify(success=True, tags=values)
    
    try:
        tags = LibraryService.get_media_tags(db_type, library_id, session.get('content_rating_max', 18), user_id=session.get('user_id'))
        return jsonify({'success': True, 'tags': tags})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/genres', methods=['GET'])
@login_required
def get_media_genres():
    """도서 보관함의 전체 유니크 장르 목록 조회"""
    db_type = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    library_id = request.args.get('library_id')
    if is_postgresql_mode():
        from repositories.catalog.search_options import metadata_values

        if db_type not in ('general', 'adult'):
            return request_rejection(503, 'catalog_media_unavailable', 'api.err_internal')
        try:
            values = metadata_values(
                session['user_id'], db_type, 'genre', library_id=_postgresql_library_filter(library_id),
                section_id=_postgresql_section_filter(),
            )
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        except Exception as error:
            return query_failure(error)
        return jsonify(success=True, genres=values)
    
    try:
        genres = LibraryService.get_media_genres(db_type, library_id, session.get('content_rating_max', 18), user_id=session.get('user_id'))
        return jsonify({'success': True, 'genres': genres})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/history', methods=['GET'])
@login_required
def get_media_history():
    """Return the authenticated reader's recent books and playback history."""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    user_id = session.get('user_id', 1)
    if is_postgresql_mode():
        from repositories.catalog.reading_history_repository import recent_history

        if db_type not in ('general', 'adult'):
            return request_rejection(503, 'catalog_media_unavailable', 'api.err_internal')
        try:
            history = recent_history(user_id, db_type, section_id=_postgresql_section_filter())
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        except Exception as error:
            return query_failure(error)
        response = jsonify(success=True, books=history)
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response

    try:
        history = ReadingHistoryService.get_history(
            db_type,
            user_id=user_id,
            content_rating_max=session.get('content_rating_max', 18),
        )
        history = SeriesService.annotate_recent_additions(db_type, history)
        return jsonify({'success': True, 'books': history})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/media/recommendations', methods=['GET'])
@login_required
def get_smart_recommendations():
    """읽은 시리즈 기준 장르/태그 겹침 스마트 추천"""
    db_type = request.args.get('type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'recommendation_invalid_type', 'api.err_invalid_media_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'adult_access_required', 'api.err_no_adult_access')
    series_name = request.args.get('series_name')
    if not series_name or not series_name.strip():
        return request_rejection(400, 'recommendation_series_required', 'api.err_series_name_required')
    library_id = request.args.get('library_id')
    if library_id in (None, '', 'all', 'home', 'history', 'favorite', '0'):
        library_id = None
    else:
        library_id = parse_media_id(library_id)
        if library_id is None:
            return request_rejection(400, 'recommendation_invalid_library', 'api.err_edition_context')
    try:
        account = {'id': session['user_id'], 'content_rating_max': session.get('content_rating_max', 18)}
        data = RecommendationService.get_similar_series(db_type, series_name, library_id, account=account)
        return jsonify(success=True, **data)
    except Exception as error:
        return query_failure(error)


@media_library_routes_bp.route('/api/media/recently-added', methods=['GET'])
@login_required
def get_media_recently_added():
    """신규 추가 도서 (최대 20건)"""
    db_type = request.args.get('type', 'general')
    if not check_adult_permission(db_type):
        return jsonify({'success': False, 'error': _t('api.err_no_adult_access')}), 403
    if is_postgresql_mode():
        from repositories.catalog.library_overview import recently_added

        if db_type not in ('general', 'adult'):
            return request_rejection(503, 'catalog_media_unavailable', 'api.err_internal')
        try:
            books = recently_added(session['user_id'], db_type, section_id=_postgresql_section_filter())
        except ValueError:
            return request_rejection(400, 'invalid_catalog_query', 'api.invalid_catalog_query')
        except Exception as error:
            return query_failure(error)
        return jsonify(success=True, books=books)

    try:
        user_id = session.get('user_id')
        role = session.get('role')
        books = ReadingHistoryService.get_recently_added(
            db_type,
            user_id=user_id,
            role=role,
            content_rating_max=session.get('content_rating_max', 18),
        )
        books = SeriesService.annotate_recent_additions(db_type, books)
        return jsonify({'success': True, 'books': books})
    except Exception as e:
        return query_failure(e)

@media_library_routes_bp.route('/api/category/test-gdrive-links', methods=['POST'])
@login_required
def test_gdrive_links_api():
    """구글 드라이브 공유 링크 테스트 엔드포인트"""
    data = request.get_json() or {}
    links = data.get('links', '')
    if not links.strip():
        return jsonify({'success': False, 'error': '테스트할 구글 드라이브 공유 링크를 입력해 주세요.'})
    
    import re
    folder_ids = []
    for line in links.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.search(r'folders/([a-zA-Z0-9_-]+)', line)
        if match:
            folder_ids.append(match.group(1))
        elif re.match(r'^[a-zA-Z0-9_-]{20,}$', line):
            folder_ids.append(line)
            
    if not folder_ids:
        return jsonify({'success': False, 'error': '유효한 구글 드라이브 폴더 링크나 ID를 찾지 못했습니다.'})
        
    return jsonify({
        'success': True,
        'message': f'{len(folder_ids)}개의 구글 드라이브 공유 폴더 ID가 감지되었습니다. (정상 감지)'
    })
