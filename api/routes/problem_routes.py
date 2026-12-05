# -*- coding: utf-8 -*-
"""
problem_routes.py – 알림센터 문제 카드 조회/조치 API (관리자 전용)

재스캔은 기존 스캔 API(/api/media/libraries/<id>/scan, /scan-path, /api/media/books/scan-batch)를 그대로 쓴다.
여기에는 카드 상세 조회, 알고 있음(음소거), 대량 사라짐 확인 후 휴지통 이동, [해결됨], 도서 [진단]을 둔다.
예외로 [관리자에게 알리기](사용자 신고)는 로그인 사용자 누구나 부를 수 있다.
"""
from flask import Blueprint, jsonify, request, session

from api.auth import admin_required, check_adult_permission, login_required
from api.helpers.validation import parse_media_id
from api.query_errors import database_busy, query_failure
from utils.http_errors import failure_response, protect_reference, request_rejection
from utils.i18n import _t
from utils.request_reference import request_reference

problem_bp = Blueprint('problems', __name__)


@problem_bp.after_request
def protect_problem_responses(response):
    endpoint = (request.endpoint or '').rsplit('.', 1)[-1]
    if endpoint in ('diagnose_book', 'get_problem_card', 'get_problem_card_items', 'user_report',
                    'mute_problem_card', 'confirm_trash_problem_card', 'resolve_problem_card'):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


def _group_key(payload=None):
    if payload is None:
        payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return None
    key = request.args.get('group_key') or payload.get('group_key') or ''
    if not isinstance(key, str):
        return None
    key = key.strip()
    parts = key.split('|')
    if len(key) > 255 or len(parts) != 3 or not all(parts):
        return None
    return key


def _card_rejection(code, status=400):
    return request_rejection(status, f'problem_card_{code}', f'api.problem_card.{code}')


def _resolved_card_response():
    reference = request_reference()
    response = jsonify(success=False, error=_t('api.problem_card.resolved'), error_code='problem_card_resolved',
                       error_id=reference, resolved=True)
    response.status_code = 404
    return protect_reference(response, reference)


def _card_action_failure(error):
    if database_busy(error):
        return failure_response(error, 503, 'problem_card_busy', 'api.err_query_busy')
    return failure_response(error, 500, 'problem_card_action_failed', 'api.problem_card.action_failed')


def _int_arg(name, default):
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@problem_bp.route('/api/problems/card', methods=['GET'])
@admin_required
def get_problem_card():
    key = _group_key()
    if not key:
        return _card_rejection('invalid_key')
    from services.problem_card_service import get_card
    try:
        data = get_card(key, offset=_int_arg('offset', 0), limit=_int_arg('limit', 50))
    except Exception as error:
        return query_failure(error)
    if data is None:
        return _resolved_card_response()
    return jsonify({'success': True, **data})


@problem_bp.route('/api/problems/card/items', methods=['GET'])
@admin_required
def get_problem_card_items():
    key = _group_key()
    if not key:
        return _card_rejection('invalid_key')
    from services.problem_card_service import get_card_items
    try:
        data = get_card_items(key, series_key=request.args.get('series_key') or None,
                              offset=_int_arg('offset', 0), limit=_int_arg('limit', 50))
    except Exception as error:
        return query_failure(error)
    if data is None:
        return _resolved_card_response()
    return jsonify({'success': True, **data})


@problem_bp.route('/api/problems/card/mute', methods=['POST'])
@admin_required
def mute_problem_card():
    payload = request.get_json(silent=True)
    if request.is_json and not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    payload = payload or {}
    key = _group_key(payload)
    if not key:
        return _card_rejection('invalid_key')
    from services.problem_service import ProblemService
    flag = str(payload.get('unmute', False)).strip().lower()
    if flag not in ('true', 'false', '1', '0'):
        return _card_rejection('invalid_mute_flag')
    try:
        if flag in ('true', '1'):
            ProblemService.unmute_card(key)
        elif not ProblemService.mute_card(key):
            return _resolved_card_response()
    except Exception as error:
        return _card_action_failure(error)
    return jsonify({'success': True})


@problem_bp.route('/api/problems/card/confirm-trash', methods=['POST'])
@admin_required
def confirm_trash_problem_card():
    payload = request.get_json(silent=True)
    if request.is_json and not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    key = _group_key(payload or {})
    if not key:
        return _card_rejection('invalid_key')
    from services.problem_service import ProblemCardActionRejected
    from services.scan_problem_service import confirm_trash
    try:
        result = confirm_trash(key)
    except ProblemCardActionRejected as error:
        return _card_rejection(error.code, error.status)
    except Exception as error:
        return _card_action_failure(error)
    return jsonify({'success': True, **result})


@problem_bp.route('/api/problems/card/resolve', methods=['POST'])
@admin_required
def resolve_problem_card():
    """[해결됨]: 사용자 신고 카드처럼 스캐너가 자동 해제할 수 없는 카드를 관리자가 닫는다."""
    payload = request.get_json(silent=True)
    if request.is_json and not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    key = _group_key(payload or {})
    if not key:
        return _card_rejection('invalid_key')
    from services.problem_service import ProblemCardActionRejected, ProblemService
    try:
        resolved = ProblemService.resolve_card(key)
    except ProblemCardActionRejected as error:
        return _card_rejection(error.code, error.status)
    except Exception as error:
        return _card_action_failure(error)
    return jsonify({'success': True, 'resolved': resolved})


@problem_bp.route('/api/problems/diagnose', methods=['GET'])
@admin_required
def diagnose_book():
    """도서 1권 [진단] 체크리스트 (services/book_diagnosis_service.py, MCP diagnose_book과 같은 결과)."""
    from services.book_diagnosis_service import diagnose_book as run
    db_type = request.args.get('type', 'general')
    if db_type not in ('general', 'adult'):
        return request_rejection(400, 'diagnosis_invalid_type', 'api.err_invalid_media_type')
    book_id = parse_media_id(request.args.get('book_id'))
    if book_id is None:
        return request_rejection(400, 'diagnosis_invalid_book_id', 'api.scan_request.invalid_book_id')
    try:
        return jsonify(success=True, **run(db_type, book_id))
    except Exception as error:
        return query_failure(error)


@problem_bp.route('/api/problems/user-report', methods=['POST'])
@login_required
def user_report():
    """[관리자에게 알리기]: 뷰어 오류 자리에서 일반 사용자가 보낸 신고를 문제 카드로 남긴다."""
    from services.user_problem_report_service import ReportRejected, report_book_problem
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = str(payload.get('type') or 'general').strip().lower()
    if db_type == 'adult' and not check_adult_permission(db_type):
        return request_rejection(403, 'problem_report_access_denied', 'api.err_no_adult_access')
    book_id = parse_media_id(payload.get('book_id'))
    if book_id is None:
        return request_rejection(400, 'problem_report_invalid_book_id', 'api.scan_request.invalid_book_id')
    try:
        result = report_book_problem(
            user_id=session.get('user_id'), username=session.get('username'), role=session.get('role'),
            db_type=db_type, book_id=book_id, where=payload.get('where') or 'viewer',
            message=payload.get('message') or '', file_format=payload.get('format') or '',
        )
    except ReportRejected as error:
        if error.__cause__ is not None:
            return failure_response(error.__cause__, error.status, error.code, error.message_key)
        return request_rejection(error.status, error.code, error.message_key)
    except Exception as error:
        return query_failure(error)
    return jsonify({'success': True, **result})
