from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import BadRequest, HTTPException, UnsupportedMediaType

from api.auth import ACCOUNT_DB_TYPES, admin_required
from services.trash_service import TrashService
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response


trash_bp = Blueprint('admin_trash', __name__)
_TRASH_PATH = '/api/admin/trash'
_TRASH_PATHS = {_TRASH_PATH, _TRASH_PATH + '/restore', _TRASH_PATH + '/empty'}


@trash_bp.errorhandler(HTTPException)
def trash_request_error(error):
    return jsonify(success=False, error=error.description), error.code


@trash_bp.errorhandler(Exception)
def trash_service_error(_error):
    if is_postgresql_mode():
        return failure_response(_error, 500, 'trash_service_failed', 'api.err_internal')
    current_app.logger.exception('Trash service failed')
    return jsonify(success=False, error='휴지통 요청을 처리하지 못했습니다.'), 500


@trash_bp.after_app_request
def trash_response_headers(response):
    # Flask resolves a wrong method before selecting the blueprint. Preserve
    # its Allow header while providing the same JSON contract on these URLs.
    if request.path in _TRASH_PATHS:
        response.cache_control.no_store = True
        if response.status_code == 405:
            response.set_data(current_app.json.dumps(dict(success=False, error='지원하지 않는 요청 방식입니다.')))
            response.mimetype = 'application/json'
    return response


def _multidict_fields(values):
    fields = {}
    for name, entries in values.lists():
        if name == 'book_ids':
            fields[name] = entries
        elif len(entries) == 1:
            fields[name] = entries[0]
        else:
            raise BadRequest('요청 항목이 중복되었습니다.')
    return fields


def _parameters(allowed):
    fields = _multidict_fields(request.args)
    if request.method == 'POST':
        body = {}
        if request.is_json:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise BadRequest('올바른 JSON 객체가 필요합니다.')
        elif request.mimetype in ('application/x-www-form-urlencoded', 'multipart/form-data'):
            body = _multidict_fields(request.form)
            if request.files:
                raise BadRequest('휴지통 요청에는 파일을 첨부할 수 없습니다.')
            if request.content_length and not body:
                raise BadRequest('폼 요청 내용을 읽을 수 없습니다.')
        elif request.mimetype or request.content_length or request.get_data():
            raise UnsupportedMediaType('JSON 또는 폼 형식이 필요합니다.')
        if fields.keys() & body.keys():
            raise BadRequest('쿼리와 본문에 같은 항목을 중복 지정할 수 없습니다.')
        fields.update(body)
    if fields.keys() - allowed:
        raise BadRequest('지원하지 않는 요청 항목입니다.')
    if 'db_type' in fields and fields['db_type'] not in ACCOUNT_DB_TYPES:
        raise BadRequest('지원하지 않는 도서 유형입니다.')
    if 'library_id' in fields:
        fields['library_id'] = _positive_id(fields['library_id'], '올바른 카테고리가 필요합니다.')
    if 'book_ids' in fields:
        ids = fields['book_ids']
        if not isinstance(ids, list) or not ids:
            raise BadRequest('선택한 도서 ID 목록이 필요합니다.')
        fields['book_ids'] = list(dict.fromkeys(_positive_id(value, '올바른 도서 ID가 필요합니다.') for value in ids))
    return fields


def _positive_id(value, message):
    # SQLite rowid and MariaDB BIGINT both use signed 64-bit identifiers.
    if isinstance(value, str):
        digits = value.strip().lstrip('0')
        if not digits.isascii() or not digits.isdecimal() or len(digits) > 19:
            raise BadRequest(message)
        value = int(digits)
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise BadRequest(message)
    return value


@trash_bp.route('/api/admin/trash', methods=['GET'])
@admin_required
def get_trash_books():
    """관리자에게 보관함별 휴지통 목록을 반환한다."""
    fields = _parameters({'db_type', 'library_id'})
    db_type = fields.get('db_type')
    library_id = fields.get('library_id')
    if db_type is not None:
        return jsonify(success=True, **{db_type: TrashService.get_deleted_books(db_type, library_id)})
    if library_id is not None:
        raise BadRequest('카테고리 조회에는 도서 유형이 필요합니다.')
    return jsonify(success=True, **{kind: TrashService.get_deleted_books(kind) for kind in ACCOUNT_DB_TYPES})


@trash_bp.route('/api/admin/trash/restore', methods=['POST'])
@admin_required
def restore_trash_books():
    """선택한 도서를 휴지통에서 복구한다."""
    fields = _parameters({'db_type', 'book_ids'})
    if 'book_ids' not in fields:
        raise BadRequest('복구할 도서가 선택되지 않았습니다.')
    book_ids = fields['book_ids']
    restored = TrashService.restore_books(fields.get('db_type', 'general'), book_ids)
    if restored is False:
        return jsonify(success=False, error='도서 복구 처리에 실패했습니다.'), 500
    if restored is True:
        return jsonify(success=True, message=f'{len(book_ids)}권의 도서가 성공적으로 복구되었습니다.')
    return jsonify(success=True, message=f'{restored}권의 도서가 성공적으로 복구되었습니다.', restored_count=restored)


@trash_bp.route('/api/admin/trash/empty', methods=['POST'])
@admin_required
def empty_trash_books():
    """선택한 도서·카테고리 또는 명시한 보관함의 휴지통을 비운다."""
    fields = _parameters({'db_type', 'library_id', 'book_ids'})
    if not fields:
        raise BadRequest('비울 휴지통의 범위를 지정하세요.')
    if 'library_id' in fields and 'book_ids' in fields:
        raise BadRequest('카테고리와 도서 목록은 함께 지정할 수 없습니다.')
    book_ids = fields.get('book_ids')
    deleted = TrashService.empty_trash(fields.get('db_type', 'general'), library_id=fields.get('library_id'), book_ids=book_ids)
    if deleted is False:
        return jsonify(success=False, error='휴지통 비우기 처리에 실패했습니다.'), 500
    if deleted is True:
        count = len(book_ids) if book_ids else '선택한 모든'
        return jsonify(success=True, message=f'휴지통에서 {count} 도서가 영구 삭제되었습니다.')
    return jsonify(success=True, message=f'휴지통에서 {deleted} 도서가 영구 삭제되었습니다.', deleted_count=deleted)
