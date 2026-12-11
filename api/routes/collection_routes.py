# -*- coding: utf-8 -*-
from flask import Blueprint, current_app, request, jsonify, session
from werkzeug.exceptions import BadRequest, HTTPException, UnsupportedMediaType
from api.helpers.validation import parse_media_id
from api.query_errors import query_failure
from services.collection_service import CollectionService, collection_account
from utils.collection_errors import CollectionError
from utils.db_engine import is_postgresql_mode
from utils.http_errors import request_rejection

collection_bp = Blueprint('collections', __name__)

def _get_current_user_id():
    user_id = session.get('user_id')
    if not user_id and isinstance(session.get('user'), dict):
        user_id = session['user'].get('id')
    return user_id


def _collection_service():
    if is_postgresql_mode():
        from services.catalog.collection_service import NativeCollectionService

        return NativeCollectionService
    return CollectionService


def _get_target_db():
    return request.args.get('db_type', 'general')


@collection_bp.after_request
def private_collection_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def _json_body():
    body = request.get_json()
    if not isinstance(body, dict):
        raise BadRequest()
    return body


@collection_bp.errorhandler(Exception)
def _collection_error(error):
    if isinstance(error, (BadRequest, UnsupportedMediaType)):
        return request_rejection(error.code, 'collection_invalid_body', 'api.expected_json_object')
    if isinstance(error, HTTPException):
        return error
    if isinstance(error, CollectionError):
        status = {'library_forbidden': 403, 'not_found': 404, 'item_not_found': 404}.get(error.code, 400)
        return request_rejection(status, f'collection_{error.code}', f'api.collection_request.{error.code}')
    return query_failure(error)


@collection_bp.before_request
def authorize_collection_request():
    if request.method == 'OPTIONS':
        return current_app.make_default_options_response()
    user_id = _get_current_user_id()
    if not user_id:
        return request_rejection(401, 'login_required', 'api.login_required')
    collection_account(_get_target_db(), user_id)
    if any(parse_media_id(value) is None for value in (request.view_args or {}).values()):
        raise CollectionError('invalid_id')


@collection_bp.route('/api/v1/collections', methods=['GET'])
def get_collections():
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    colls = _collection_service().get_user_collections(db_type, user_id)
    return jsonify({'success': True, 'collections': colls})

@collection_bp.route('/api/v1/collections', methods=['POST'])
def create_collection():
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    data = _json_body()
    name = data.get('name')
    description = data.get('description')
    color = data.get('color', '#7c3aed')

    coll_id = _collection_service().create_collection(db_type, user_id, name, description, color)
    return jsonify({'success': True, 'collection_id': coll_id})

@collection_bp.route('/api/v1/collections/<int:collection_id>', methods=['GET'])
def get_collection_detail(collection_id):
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    detail = _collection_service().get_collection_detail(db_type, collection_id, user_id)
    return jsonify({'success': True, 'collection': detail})

@collection_bp.route('/api/v1/collections/<int:collection_id>', methods=['PUT'])
def update_collection(collection_id):
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    data = _json_body()
    name = data.get('name')
    description = data.get('description')
    color = data.get('color', '#7c3aed')

    success = _collection_service().update_collection(db_type, collection_id, user_id, name, description, color)
    return jsonify({'success': success})

@collection_bp.route('/api/v1/collections/<int:collection_id>', methods=['DELETE'])
def delete_collection(collection_id):
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    success = _collection_service().delete_collection(db_type, collection_id, user_id)
    return jsonify({'success': success})

@collection_bp.route('/api/v1/collections/<int:collection_id>/items', methods=['POST'])
def add_collection_item(collection_id):
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    data = _json_body()
    book_id = data.get('book_id')
    series_name = data.get('series_name')
    audiobook_id = data.get('audiobook_id')
    video_id = data.get('video_id')

    item_id = _collection_service().add_item(db_type, collection_id, user_id, book_id, series_name, audiobook_id, video_id)
    return jsonify({'success': True, 'item_id': item_id})

@collection_bp.route('/api/v1/collections/<int:collection_id>/items/by-author', methods=['POST'])
def add_collection_items_by_author(collection_id):
    """작가별 모음 카드 - 정규화된 작가 키에 매칭되는 모든 작품을 컬렉션에 일괄 추가"""
    user_id = _get_current_user_id()

    db_type = _get_target_db()
    data = _json_body()
    result = _collection_service().add_items_by_author(db_type, collection_id, user_id, data.get('author_key'))
    return jsonify({'success': True, 'added_count': result['added'], 'skipped_count': result['skipped']})

@collection_bp.route('/api/v1/collections/<int:collection_id>/items/<int:item_id>', methods=['DELETE'])
def remove_collection_item(collection_id, item_id):
    user_id = _get_current_user_id()
    
    db_type = _get_target_db()
    success = _collection_service().remove_item(db_type, collection_id, user_id, item_id)
    return jsonify({'success': success})
