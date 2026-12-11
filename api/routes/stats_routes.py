# -*- coding: utf-8 -*-
"""Built-in statistics view: GET /api/stats/summary?type=<library type>."""
from flask import Blueprint, jsonify, request, session

from api.auth import check_adult_permission, login_required
from api.query_errors import database_busy
from services.stats_service import STATS_DB_TYPES, StatsService, stats_enabled
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection
from utils.media_types import MEDIA_DB_TYPES

stats_bp = Blueprint('stats_api', __name__)


@stats_bp.after_request
def stats_personal_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


@stats_bp.route('/api/stats/summary', methods=['GET'])
@login_required
def get_stats_summary():
    if not stats_enabled():
        return request_rejection(403, 'stats_disabled', 'stats.err_disabled')

    db_type = (request.args.get('type') or 'general').strip()
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'stats_type_invalid', 'stats.err_type_invalid')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'stats_type_forbidden', 'stats.err_type_forbidden')
    if db_type not in STATS_DB_TYPES:
        return request_rejection(400, 'stats_type_unsupported', 'stats.err_type_unsupported')

    try:
        if is_postgresql_mode():
            from services.catalog.dashboard import get_stats

            summary = get_stats(
                db_type, session['user_id'], adult_access=session.get('has_adult_access') == 1,
                audiobook_access=session.get('has_audiobook_access') == 1,
            )
            return jsonify(success=True, **summary)
        summary = StatsService.get_summary(
            db_type,
            session['user_id'],
            session.get('content_rating_max', 18),
            adult_access=session.get('has_adult_access') == 1,
            audiobook_access=session.get('has_audiobook_access') == 1,
        )
    except Exception as error:
        if database_busy(error):
            return failure_response(error, 503, 'stats_busy', 'api.err_query_busy')
        return failure_response(error, 500, 'stats_summary_failed', 'stats.err_load_failed')
    return jsonify(success=True, **summary)
