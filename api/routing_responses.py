"""HTTP routing responses for the API namespace."""
from flask import current_app, request
from werkzeug.exceptions import MethodNotAllowed, NotFound


def _api_routing_error():
    if request.path == '/api' or request.path.startswith('/api/'):
        error = request.routing_exception
        if isinstance(error, (NotFound, MethodNotAllowed)):
            return error
    return None


def serve_routing_response():
    # Flask matches the URL before before_request hooks. Routing failures and
    # protocol-only OPTIONS do not need account, provider or database access.
    error = _api_routing_error()
    if error is not None:
        return current_app.handle_http_exception(error)
    if request.method == 'OPTIONS' and request.blueprint:
        if request.blueprint.rsplit('.', 1)[-1] in ('metadata_operations', 'native_media_settings', 'collections'):
            return current_app.make_default_options_response()


def format_routing_error(response):
    error = _api_routing_error()
    if error is None or response.status_code != error.code:
        return response
    if not response.is_json:
        message = '등록되지 않은 API 경로입니다.' if error.code == 404 else '이 경로에서 지원하지 않는 요청 방식입니다.'
        response.set_data(current_app.json.dumps({'success': False, 'error': message}))
        response.mimetype = 'application/json'
    if isinstance(error, MethodNotAllowed) and error.valid_methods:
        response.allow = error.valid_methods
    response.cache_control.no_store = True
    return response
