"""Administrator endpoints for built-in metadata maintenance."""
from flask import Blueprint, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from api.auth import admin_required, check_adult_permission
from utils.http_errors import provider_action_failure
from services.media_settings_operations import OPERATION_METHODS, OperationError, dispatch, media_store_present


metadata_operations_bp = Blueprint('metadata_operations', __name__)
MAX_BODY = 32768


@metadata_operations_bp.after_request
def prevent_operation_caching(response):
    response.cache_control.no_store = True
    return response


@admin_required
def metadata_operation(operation):
    try:
        if request.method in ('GET', 'HEAD'):
            if any(len(values) != 1 for _, values in request.args.lists()):
                raise OperationError(400, '중복된 조회 조건입니다.')
            data = request.args.to_dict()
        else:
            if request.args or not request.is_json:
                raise OperationError(400, '작업 인수는 JSON 객체로 보내 주세요.')
            request.max_content_length = min(request.max_content_length or MAX_BODY, MAX_BODY)
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise OperationError(400, 'JSON 객체가 필요합니다.')
        result, status = dispatch(operation, data, check_adult_permission)
        if operation == 'hold-confirm' and status == 409:
            return provider_action_failure(result, 409)
        if operation == 'history':
            from api.routes.system_routes import get_library_name
            rows = [result['run']] if 'run' in result else result['items']
            for row in rows + result.get('libraries', []):
                if not row.get('library_name') and row.get('library_id') and media_store_present(row['db_type']):
                    row['library_name'] = get_library_name(row['db_type'], row['library_id']) or ''
    except RequestEntityTooLarge:
        result, status = {'success': False, 'error': '작업 요청이 너무 큽니다.'}, 413
    except OperationError as error:
        result, status = {'success': False, 'error': str(error)}, error.status
    except Exception:
        # Provider errors can contain configured paths, URLs or credentials.
        result, status = {'success': False, 'error': '메타데이터 작업을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.'}, 503
    return jsonify(result), status


for _operation, _method in OPERATION_METHODS.items():
    metadata_operations_bp.add_url_rule(
        '/api/settings/metadata/operations/' + _operation, view_func=metadata_operation,
        defaults={'operation': _operation}, methods=[_method, 'OPTIONS'], provide_automatic_options=True,
    )
