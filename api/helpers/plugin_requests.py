"""Validation shared by the web plugin menu and widget entry points."""

from flask import request, session

from api.auth import check_adult_permission
from api.reader_requests import ReaderInput, integer, selected_book
from utils.http_errors import request_rejection
from utils.media_types import MEDIA_DB_TYPES
from utils.provider_paths import validate_provider_id


class PluginRequestError(ValueError):
    def __init__(self, code, key, status=400):
        self.code, self.key, self.status = code, key, status

    def response(self):
        return request_rejection(self.status, self.code, self.key)


def plugin_json(*, allow_empty=False):
    payload = request.get_json(silent=True)
    if allow_empty and payload is None and not request.get_data(cache=True):
        return {}
    if not isinstance(payload, dict):
        raise PluginRequestError('expected_json_object', 'api.expected_json_object')
    return payload


def plugin_media_type(value):
    if not isinstance(value, str) or value not in MEDIA_DB_TYPES:
        raise PluginRequestError('invalid_media_type', 'api.err_invalid_media_type')
    if not check_adult_permission(value):
        raise PluginRequestError('plugin_library_forbidden', 'api.err_no_adult_access', 403)
    return value


def plugin_id_from(value):
    if value is None or isinstance(value, str) and not value.strip():
        raise PluginRequestError('plugin_id_required', 'api.err_plugin_id_missing')
    try:
        return validate_provider_id(value.strip() if isinstance(value, str) else value)
    except ValueError as error:
        raise PluginRequestError('plugin_id_invalid', 'api.plugin_request.invalid_id') from error


def plugin_provider(plugin_id):
    from services.metadata_factory import MetadataFactory, ProviderUnavailable

    try:
        provider = MetadataFactory.get_provider_by_id(plugin_id, allow_fallback=False)
    except ProviderUnavailable as error:
        status = 404 if error.reason == 'not_found' else 400
        raise PluginRequestError(f'plugin_{error.reason}', f'api.plugin_request.{error.reason}', status) from error
    if getattr(provider, 'admin_only', False) and session.get('role') != 'admin':
        raise PluginRequestError('admin_required', 'api.admin_required', 403)
    return provider


def plugin_context(payload, kind, *, annotation=False):
    context = payload.get('context')
    if context is None:
        context = {}
    if not isinstance(context, dict):
        raise PluginRequestError('plugin_context_invalid', 'api.plugin_request.invalid_context')
    context = dict(context)
    user_id = session.get('user_id')
    if annotation and context.get('annotation_id') is not None:
        from repositories.annotation_repository import AnnotationRepository

        annotation_id = _context_id(context['annotation_id'])
        saved = AnnotationRepository.get_annotation_by_id(kind, annotation_id, user_id)
        if not saved:
            raise PluginRequestError('plugin_annotation_not_found', 'api.plugin_request.annotation_not_found', 404)
        context['annotation_id'] = annotation_id
        context['book_id'] = saved['book_id']
    if context.get('book_id') is not None:
        try:
            book_id, book = selected_book(kind, user_id, context['book_id'])
        except ReaderInput as error:
            raise PluginRequestError('plugin_book_unavailable', error.key, error.status) from error
        context['book_id'] = book_id
        if book.get('library_id') is not None:
            context['library_id'] = book['library_id']
    return context


def _context_id(value):
    try:
        return integer(value)
    except ReaderInput as error:
        raise PluginRequestError('plugin_context_invalid', 'api.plugin_request.invalid_context') from error


def plugin_action_from(payload):
    action = payload.get('action_id')
    if not isinstance(action, str) or not action.strip():
        raise PluginRequestError('plugin_action_required', 'api.plugin_request.action_required')
    return plugin_id_from(payload.get('plugin_id')), action.strip()
