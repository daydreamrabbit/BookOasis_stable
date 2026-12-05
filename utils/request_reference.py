"""Assign and return an opaque reference for each request reaching BookOasis."""

from uuid import uuid4

from flask import current_app, has_request_context, request


_REFERENCE_KEY = 'bookoasis.request_reference'


def request_reference():
    if not has_request_context():
        return uuid4().hex[:12]

    # The WSGI environment belongs to this request, even if app contexts are reused.
    reference = request.environ.get(_REFERENCE_KEY)
    if reference is None:
        reference = uuid4().hex[:12]
        request.environ[_REFERENCE_KEY] = reference
    return reference


def add_request_reference(response):
    reference = request_reference()
    if response.status_code >= 500 and 'X-Request-ID' not in response.headers:
        rule = request.url_rule.rule if request.url_rule is not None else '-'
        current_app.logger.error(
            'HTTP %s [%s] %s %s', response.status_code, reference, request.method, rule,
        )
    response.headers['X-Request-ID'] = reference
    return response
