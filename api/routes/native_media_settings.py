"""Administrator API for the integrated metadata features."""
from flask import Blueprint, jsonify, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from api.auth import admin_required
from services.media_settings_service import InvalidMediaSettings, MediaSettingsService, StoredSettingsError
from utils.http_errors import failure_response, request_rejection


native_media_settings_bp = Blueprint('native_media_settings', __name__)
_MAX_BODY = 32 * 1024


def _reject(status, reason, *, field=None):
    return request_rejection(
        status, f'metadata_settings_{reason}', f'api.native_metadata_settings.{reason}',
        invalid_field=field, field=field,
    )


@native_media_settings_bp.after_request
def prevent_settings_caching(response):
    response.cache_control.no_store = True
    return response


@native_media_settings_bp.route('/api/settings/metadata', methods=['GET', 'PATCH'])
@admin_required
def metadata_settings():
    if set(request.args) - {'type'} or len(request.args.getlist('type')) > 1:
        return _reject(400, 'query_invalid')
    kind = request.args.get('type', 'general')
    try:
        if request.method in ('GET', 'HEAD'):
            return jsonify(MediaSettingsService.get(kind))
        request.max_content_length = min(request.max_content_length or _MAX_BODY, _MAX_BODY)
        if request.content_length is not None and request.content_length > _MAX_BODY:
            raise RequestEntityTooLarge()
        if not request.is_json:
            return _reject(400, 'json_object_required')
        body = request.get_json()
        if not isinstance(body, dict):
            return _reject(400, 'json_object_required')
        return jsonify(MediaSettingsService.patch(kind, body))
    except RequestEntityTooLarge:
        return _reject(413, 'body_too_large')
    except (BadRequest, UnsupportedMediaType):
        return _reject(400, 'json_object_required')
    except InvalidMediaSettings as error:
        return _reject(422 if error.reason == 'postgresql_unavailable' else 400, error.reason, field=error.field)
    except StoredSettingsError as error:
        return failure_response(error, 409, 'metadata_settings_stored_invalid', 'api.native_metadata_settings.stored_invalid')
    except Exception as error:
        return failure_response(error, 503, 'settings_unavailable', 'api.err_settings_storage')
