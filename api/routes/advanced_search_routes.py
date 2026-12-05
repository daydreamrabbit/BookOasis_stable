import json
from flask import Blueprint, jsonify, request, session
from api.auth import login_required, check_adult_permission
from api.helpers.validation import parse_media_id
from api.query_errors import query_failure
from services import advanced_search_service as search
from services.series_service import normalize_title_sort
from utils.http_errors import request_rejection

advanced_search_bp = Blueprint('advanced_search', __name__)


@advanced_search_bp.after_request
def private_search_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _search_rejection(status, code):
    return request_rejection(status, f'search_{code}', f'api.search_{code}')


def _filters():
    raw = request.args.get('filters')
    if raw is None:
        raw = json.dumps({
            'series': request.args.get('search', ''),
            'genre': [v.strip() for v in request.args.get('genres', '').split(',') if v.strip()],
            'tags': [v.strip() for v in request.args.get('tags', '').split(',') if v.strip()],
            'genre_mode': request.args.get('filter_mode', 'and'),
            'tags_mode': request.args.get('filter_mode', 'and'),
        })
    if len(raw) > 16000:
        raise search.SearchInputError('filters_too_long', '검색 조건이 너무 깁니다.')
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise search.SearchInputError('filters_invalid', '검색 조건의 형식이 잘못되었습니다.') from None
    filters = search.normalize(data)
    if 'read_filter' in request.args:
        filters['read_filter'] = request.args.get('read_filter') if request.args.get('read_filter') in ('only_read', 'exclude_read') else ''
    return filters


def _pagination():
    try:
        limit = max(1, min(200, int(request.args.get('limit', 30))))
        page = max(1, int(request.args.get('page', 1)))
    except ValueError:
        raise search.SearchInputError('pagination_invalid', '페이지 또는 표시 개수가 올바르지 않습니다.') from None
    if page > 2**63 - 1 or (page - 1) * limit > 2**63 - 1:
        raise search.SearchInputError('pagination_invalid', '페이지 또는 표시 개수가 올바르지 않습니다.')
    return page, limit


@advanced_search_bp.route('/api/media/advanced-search/<action>')
@login_required
def advanced_search(action):
    db_type = request.args.get('type', 'general')
    if db_type not in ('general', 'adult') or not check_adult_permission(db_type):
        return _search_rejection(403, 'media_forbidden')
    try:
        filters = _filters()
        user = session['user_id']
        rating = session.get('content_rating_max', 18)
        if action == 'options':
            fields = request.args.getlist('fields')
            options = search.options(db_type, user, rating, filters['categories'],
                                     fields=','.join(fields) if fields else None,
                                     exclude_categories=filters['exclude_categories'])
            return jsonify(success=True, options=options)
        page, limit = _pagination()
        sort = normalize_title_sort(request.args.get('sort', 'asc'))
        include_metadata = request.args.get('include_has_metadata','').lower() in ('1','true','yes')
        if sort not in ('asc', 'desc', 'date_asc', 'date_desc', 'score_desc', 'rating_desc', 'rating_asc'):
            return _search_rejection(400, 'sort_invalid')
        kw = dict(library_id=request.args.get('library_id', 'all'), limit=limit, sort=sort)
        if action == 'totals':
            return jsonify(success=True, **search.search(db_type, user, rating, filters, totals=True, **kw))
        if action in ('jump', 'selection-range'):
            from services.series_service import _get_initial, _strip_leading_bracket_tags
            if action == 'selection-range':
                targets = [(parse_media_id(request.args.get(side + '_id')),
                            parse_media_id(request.args.get(side + '_library_id'))) for side in ('start', 'end')]
                if any(None in target for target in targets):
                    return _search_rejection(400, 'selection_invalid')
            rows = search.search(db_type, user, rating, filters, index=True, **kw)
            if action == 'selection-range':
                positions = []
                for wanted in targets:
                    pos = next((i for i,r in enumerate(rows) if (r['id'],r['library_id']) == wanted), None)
                    if pos is None:
                        return _search_rejection(400, 'selection_missing')
                    positions.append(pos)
                a,b = sorted(positions)
                return jsonify(success=True, targets=[dict(id=r['id'], libraryId=r['library_id'], title=r['title_alias'] or r['title'], seriesName=r['series_name'], fileFormat=r['file_format'], markUnreadScope='series', isVolumeDetail=False) for r in rows[a:b+1]])
            found = next((i for i,r in enumerate(rows) if _get_initial(_strip_leading_bracket_tags(r['series_name'])) == request.args.get('char')), -1)
            if found < 0:
                return jsonify(success=True, found=False, total=len(rows))
            page = found // limit + 1
            result = search.search(db_type, user, rating, filters, page=page, **kw)
            return jsonify(success=True, found=True, total=len(rows), index=found, page=page, offset_in_page=found % limit, series=search.entries(db_type,result[:limit]), has_more=len(result)>limit)
        if action != 'list':
            return _search_rejection(404, 'action_unknown')
        rows = search.search(db_type, user, rating, filters, page=page, **kw)
        from services.series_service import SeriesService
        return jsonify(success=True, series=SeriesService.annotate_recent_additions(db_type,search.entries(db_type, rows[:limit], include_metadata)), has_more=len(rows)>limit)
    except search.SearchInputError as error:
        return _search_rejection(400, error.code)
    except Exception as error:
        return query_failure(error)
