"""Correlate a localized client error with a diagnostic that omits exception values."""
import logging
import traceback

from flask import current_app, has_request_context, jsonify, request

from utils.i18n import _t
from utils.request_reference import request_reference


def failure_details(error, code, message_key):
    reference = request_reference()
    frames = traceback.extract_tb(error.__traceback__, limit=-1)
    origin = f'{frames[0].name}:{frames[0].lineno}' if frames else '-'
    logger = current_app.logger if has_request_context() else logging.getLogger(__name__)
    endpoint = request.endpoint if has_request_context() else '-'
    logger.error('%s [%s] at %s in %s (%s)', code, reference, endpoint, origin, type(error).__name__)
    return {'error': f'{_t(message_key)} [{reference}]', 'error_code': code, 'error_id': reference}


def protect_reference(response, reference):
    response.headers['X-Request-ID'] = reference
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def failure_response(error, status, code, message_key, **data):
    details = failure_details(error, code, message_key)
    response = jsonify({**data, 'success': False, **details})
    response.status_code = status
    if status == 503:
        response.headers['Retry-After'] = '1'
    return protect_reference(response, details['error_id'])


def request_rejection(status, code, message_key, *, invalid_field=None, **message_values):
    reference = request_reference()
    message = _t(message_key, **message_values)
    body = {'success': False, 'error': message, 'error_code': code, 'error_id': reference}
    if invalid_field:
        body['field_errors'] = {invalid_field: message}
    response = jsonify(body)
    response.status_code = status
    return protect_reference(response, reference)


def provider_action_failure(result, default_status):
    """A provider may explicitly defer an unsuccessful action for a later attempt."""
    error = result.get('error') or result.get('message') or _t('detail.request_failed')
    body = {**result, 'error': error}
    if result.get('retryable') is not True:
        return jsonify(body), default_status

    reference = request_reference()
    body.update(message=result.get('message') or error, error_id=reference)
    current_app.logger.warning('provider_action_deferred [%s] at %s', reference, request.endpoint)
    response = jsonify(body)
    response.status_code = 503
    response.headers['Retry-After'] = '1'
    return protect_reference(response, reference)
