"""Request validation and cache headers for the administrative Drive endpoints."""
import os

from flask import request

from utils.http_errors import request_rejection
from utils.media_types import MEDIA_DB_TYPES


def drive_mode_enabled():
    return os.environ.get('DEVELOP', 'false').lower() == 'true'


def drive_rejection(status, key):
    return request_rejection(status, f'drive_{key}', f'api.drive_copy.{key}')


def drive_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def drive_media_type(value):
    kind = str(value or 'general').strip().lower()
    return kind if kind in MEDIA_DB_TYPES else None


def private_drive_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response
