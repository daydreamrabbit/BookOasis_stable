# -*- coding: utf-8 -*-
"""
tts_routes.py - 브라우저 TTS("음성으로 듣기"): 플레이어 화면, 런타임/모델 자산, 듣기 위치 저장 /
읽기↔듣기 위치 동기화 API. 합성 자체는 전부 클라이언트에서 한다.
"""
import time

from flask import Blueprint, request, jsonify, session, render_template, make_response, send_from_directory, Response

from api.auth import login_required, check_adult_permission, check_book_rating_permission
from api.helpers.validation import parse_media_id
from api.query_errors import database_busy
from repositories.book_transfer_map import BookGone
from services import tts_asset_service as assets
from services.tts_progress_service import TTSProgressInputError, TTSProgressService
from utils.http_errors import failure_response, protect_reference, request_rejection
from utils.request_reference import request_reference

tts_bp = Blueprint('tts', __name__)

# TTS 대상은 TXT/EPUB 도서뿐이라 도서 DB만 허용한다
_BOOK_DB_TYPES = ('general', 'adult')


def _check_access(db_type, book_id):
    if db_type not in _BOOK_DB_TYPES:
        return request_rejection(400, 'invalid_media_type', 'api.err_invalid_media_type', invalid_field='db_type')
    if not check_adult_permission(db_type):
        return request_rejection(403, 'tts_adult_access_forbidden', 'api.err_no_adult_access')
    if not check_book_rating_permission(db_type, book_id):
        return request_rejection(403, 'tts_rating_access_forbidden', 'api.err_no_rating_access')
    return None


def _position_failure(error, operation):
    if database_busy(error):
        return failure_response(error, 503, 'tts_position_busy', 'api.err_query_busy')
    return failure_response(error, 500, f'tts_position_{operation}_failed', f'api.tts_position.{operation}_failed')


@tts_bp.route('/api/media/tts/position', methods=['GET'])
@login_required
def get_tts_position():
    db_type = request.args.get('db_type', 'general')
    book_id = parse_media_id(request.args.get('book_id'))
    if book_id is None:
        return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required', invalid_field='book_id')
    denied = _check_access(db_type, book_id)
    if denied:
        return denied
    try:
        state = TTSProgressService.get_sync_state(db_type, book_id, session.get('user_id'))
    except Exception as error:
        return _position_failure(error, 'read')
    response = jsonify(success=True, state=state, server_now_ms=int(time.time() * 1000))
    return protect_reference(response, request_reference())


@tts_bp.route('/api/media/tts/position', methods=['POST'])
@login_required
def save_tts_position():
    # 페이지를 떠날 때 sendBeacon으로도 오므로 Content-Type에 관계없이 JSON으로 읽는다
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type = payload.get('db_type', 'general')
    book_id = parse_media_id(payload.get('book_id'))
    if book_id is None:
        return request_rejection(400, 'invalid_book_id', 'api.err_book_id_required', invalid_field='book_id')
    denied = _check_access(db_type, book_id)
    if denied:
        return denied
    try:
        updated_ms = TTSProgressService.save(db_type, book_id, session.get('user_id'), payload)
    except TTSProgressInputError as error:
        return request_rejection(400, 'tts_position_invalid', f'api.tts_position.{error.field}',
                                 invalid_field=error.field)
    except BookGone:
        # A category delete removed the book or is removing it.
        return request_rejection(404, 'tts_book_not_found', 'api.err_book_not_found')
    except Exception as error:
        return _position_failure(error, 'save')
    return protect_reference(jsonify(success=True, updated_ms=updated_ms), request_reference())


@tts_bp.route('/listen', methods=['GET'])
@login_required
def tts_player():
    """듣기 화면: 본문을 스크롤로 보여 주며 읽는 문장을 강조한다."""
    book_id = parse_media_id(request.args.get('book_id'))
    if book_id is not None:
        denied = _check_access(request.args.get('db_type', 'general'), book_id)
        if denied:
            return denied
    response = make_response(render_template(
        'tts_player.html',
        embed_mode=request.args.get('embed') == '1',
    ))
    response.headers['Cache-Control'] = 'no-store'
    return assets.cross_origin_isolate(response)


@tts_bp.route('/tts/ort/<name>', methods=['GET'])
@login_required
def tts_ort_file(name):
    """ORT 워커 스크립트도 COEP 헤더가 있어야 격리된 페이지에서 뜨므로 static 대신 여기서 내준다."""
    if name not in assets.ORT_FILES:
        return Response(status=404)
    # 모듈 스크립트/wasm은 MIME이 틀리면 브라우저가 거부하므로 OS mimetypes 설정에 맡기지 않는다
    mimetype = 'application/wasm' if name.endswith('.wasm') else 'text/javascript'
    response = send_from_directory(assets.ORT_DIR, name, mimetype=mimetype, max_age=86400 * 30)
    response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    return assets.cross_origin_isolate(response)


@tts_bp.route('/tts/model/onnx/<name>', methods=['GET'])
@login_required
def tts_model_file(name):
    """HF 직접 다운로드가 CORS로 막힌 브라우저용 모델 가중치. Range를 지원해 이어받기가 된다."""
    if name not in assets.MODEL_FILES:
        return Response(status=404)
    try:
        assets.ensure_model(name)
    except Exception as error:
        return failure_response(error, 502, 'tts_model_unavailable', 'api.tts_position.model_unavailable')
    return send_from_directory(assets.MODEL_DIR, name, mimetype='application/octet-stream',
                               max_age=86400 * 30, conditional=True)
