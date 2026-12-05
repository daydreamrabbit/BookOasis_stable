# -*- coding: utf-8 -*-
"""관리자 테이블 뷰 API - 시리즈 표 조회 / 셀 저장 / CSV 내보내기 (일반·성인 도서)."""
from datetime import datetime

from flask import Blueprint, Response, request, jsonify, stream_with_context

from api.auth import admin_required, check_adult_permission
from api.helpers.validation import parse_media_id
from services.series_metadata_patch import SeriesMetadataError
from services.series_table_service import SeriesTableService, SummaryNotReady, validate_db_type
from utils.http_errors import failure_response, request_rejection

series_table_bp = Blueprint('media_series_table_routes', __name__)

@series_table_bp.after_request
def private_table_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _table_type(value):
    try:
        db_type = validate_db_type(value)
    except SeriesMetadataError as error:
        return None, _input_error(error)
    if not check_adult_permission(db_type):
        return None, request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')
    return db_type, None


def _input_error(error):
    return request_rejection(400, f'series_table_{error.reason}', f'api.series_table.{error.reason}')


def _not_ready(error):
    return failure_response(error, 503, 'series_table_not_ready', 'api.series_table.not_ready')


def _unexpected_error(error):
    return failure_response(error, 500, 'series_table_failed', 'api.err_internal')


def _split(raw):
    return [token.strip() for token in str(raw or '').split(',') if token.strip()]


def _filters_from_args():
    return {
        'library_id': request.args.get('library_id'),
        'sort': request.args.get('sort'),
        'direction': request.args.get('dir'),
        'missing': _split(request.args.get('missing')),
        'search': request.args.get('search', '').strip(),
        'genres': _split(request.args.get('genres')),
        'tags': _split(request.args.get('tags')),
        'filter_mode': 'or' if request.args.get('filter_mode', '').strip().lower() == 'or' else 'and',
    }


@series_table_bp.route('/api/admin/series-table', methods=['GET'])
@admin_required
def get_series_table():
    db_type, rejection = _table_type(request.args.get('type', 'general'))
    if rejection is not None:
        return rejection
    try:
        page = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', 100))
    except ValueError:
        page, limit = 1, 100
    try:
        result = SeriesTableService.list_rows(db_type, page=page, limit=limit, **_filters_from_args())
        return jsonify({'success': True, **result})
    except SummaryNotReady as error:
        return _not_ready(error)
    except SeriesMetadataError as error:
        return _input_error(error)
    except Exception as error:
        return _unexpected_error(error)


@series_table_bp.route('/api/admin/series-table/cell', methods=['POST'])
@admin_required
def save_series_table_cell():
    if request.is_json:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    else:
        data = request.form
    db_type, rejection = _table_type(data.get('type', 'general'))
    if rejection is not None:
        return rejection
    raw_anchor = data.get('representative_book_id')
    anchor = parse_media_id(raw_anchor) if raw_anchor is not None else None
    if raw_anchor is not None and anchor is None:
        return request_rejection(400, 'series_table_target_invalid', 'api.series_table.target_invalid')
    try:
        result = SeriesTableService.save_cell(
            db_type, data.get('series_name'), data.get('field'), data.get('value'),
            library_id=data.get('library_id'), representative_book_id=anchor,
        )
        return jsonify({'success': True, **result})
    except SeriesMetadataError as error:
        return _input_error(error)
    except Exception as error:
        return _unexpected_error(error)


@series_table_bp.route('/api/admin/series-table/export', methods=['GET'])
@admin_required
def export_series_table():
    db_type, rejection = _table_type(request.args.get('type', 'general'))
    if rejection is not None:
        return rejection
    try:
        chunks = SeriesTableService.iter_csv(db_type, columns=_split(request.args.get('columns')), **_filters_from_args())
    except SummaryNotReady as error:
        return _not_ready(error)
    except SeriesMetadataError as error:
        return _input_error(error)
    except Exception as error:
        return _unexpected_error(error)

    filename = f"bookoasis_series_{db_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        stream_with_context(chunk.encode('utf-8') for chunk in chunks),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}"', 'Cache-Control': 'no-store'},
    )
