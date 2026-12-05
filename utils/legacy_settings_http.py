"""Responses and logging policy for legacy settings routes that handle credentials."""
from flask import request

from utils.http_errors import failure_response

_PATHS = frozenset({
    '/api/media/settings',
    '/api/media/settings/user',
    '/api/media/settings/public',
    '/api/media/metadata/plugins/sample-update',
    '/api/media/metadata/plugins/install-from-sample',
    '/api/media/metadata/plugins',
    '/api/media/metadata/plugins/manage',
    '/api/media/metadata/plugins/toggle',
    '/api/media/metadata/plugins/save-config',
})


def is_legacy_settings_request():
    return request.path in _PATHS


def protect_legacy_settings_response(response):
    if is_legacy_settings_request():
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


def legacy_settings_storage_error(error):
    return failure_response(error, 500, 'settings_storage_failed', 'api.err_settings_storage')
