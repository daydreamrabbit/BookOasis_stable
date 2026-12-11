# -*- coding: utf-8 -*-
from flask import Blueprint, g, jsonify, request, session

from api.auth import check_adult_permission, check_book_rating_permission
from api.helpers.reader_notes import native_reader_note_target
from api.query_errors import query_failure
from repositories.book_transfer_map import BookGone
from repositories.opds_visibility import book_file, progress_target
from services.image_drawing_service import DrawingInputError, ImageDrawingService
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection


image_drawing_bp = Blueprint('image_drawings', __name__)


def _current_user_id():
    user_id = session.get('user_id')
    if not user_id and isinstance(session.get('user'), dict):
        user_id = session['user'].get('id')
    return user_id


def _db_type():
    value = str(request.args.get('db_type', 'general') or 'general').lower()
    return value if value in {'general', 'adult'} else 'general'


@image_drawing_bp.before_request
def _authorize_drawing_book():
    user_id = _current_user_id()
    if not user_id:
        return request_rejection(401, 'login_required', 'api.login_required')

    kind = _db_type()
    if not check_adult_permission(kind):
        return request_rejection(403, 'drawing_library_forbidden', 'api.err_no_adult_access')
    book_id = request.view_args['book_id']
    postgresql = is_postgresql_mode()
    try:
        if postgresql:
            target = native_reader_note_target(kind, book_id, user_id)
        elif request.method in ('GET', 'HEAD'):
            target = (kind, book_id) if book_file(kind, book_id, user_id) else None
        else:
            # A drawing follows its book like a progress save: through a category move,
            # and while the library is being moved.
            target = progress_target(kind, book_id, user_id)
        if target is None:
            return _drawing_book_gone()
        if not check_adult_permission(target[0]):
            return request_rejection(403, 'drawing_library_forbidden', 'api.err_no_adult_access')
        if not postgresql and not check_book_rating_permission(*target):
            return request_rejection(403, 'drawing_rating_forbidden', 'api.err_no_rating_access')
    except Exception as error:
        return query_failure(error)
    g.drawing_book_access = (*target, user_id)


def _drawing_book_gone():
    return request_rejection(404, 'drawing_book_not_found', 'api.err_book_not_found')


@image_drawing_bp.after_request
def _private_drawings(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


@image_drawing_bp.route('/api/v1/books/<int:book_id>/drawings', methods=['GET'])
def get_book_drawings(book_id):
    try:
        drawings = ImageDrawingService.get_book_drawings(*g.drawing_book_access)
        return jsonify(success=True, drawings=drawings)
    except Exception as error:
        return failure_response(error, 500, 'drawing_read_failed', 'api.drawings.read_failed')


@image_drawing_bp.route('/api/v1/books/<int:book_id>/drawings', methods=['PUT'])
def save_book_drawing(book_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    page_key = payload.get('page_key')
    try:
        strokes = ImageDrawingService.save_page_drawing(*g.drawing_book_access, page_key, payload.get('strokes'))
        return jsonify(success=True, page_key=page_key, strokes=strokes)
    except DrawingInputError as error:
        return request_rejection(400, 'drawing_input_invalid', error.key)
    except BookGone:  # a category delete removed the book after the request found it
        return _drawing_book_gone()
    except Exception as error:
        return failure_response(error, 500, 'drawing_write_failed', 'api.drawings.write_failed')


@image_drawing_bp.route('/api/v1/books/<int:book_id>/drawings', methods=['DELETE'])
def delete_book_drawing(book_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    try:
        deleted = ImageDrawingService.delete_page_drawing(*g.drawing_book_access, payload.get('page_key'))
        return jsonify(success=True, deleted=deleted)
    except DrawingInputError as error:
        return request_rejection(400, 'drawing_input_invalid', error.key)
    except BookGone:
        return _drawing_book_gone()
    except Exception as error:
        return failure_response(error, 500, 'drawing_write_failed', 'api.drawings.write_failed')
