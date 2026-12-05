"""Apply the shared login attempt policy to credential-based library clients."""
from flask import current_app, has_request_context

from services.login_throttle import login_throttle


class CredentialAttemptLimited(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after
        super().__init__('Too many authentication attempts')

    def protect_response(self, response):
        response.status_code = 429
        response.headers['Retry-After'] = str(self.retry_after)
        response.cache_control.no_store = True
        return response


def verify_credential_attempt(namespace, username, check):
    if not has_request_context():
        return check()

    from api.auth import request_login_source

    attempt, wait = login_throttle.reserve(current_app.secret_key, request_login_source(),
                                            username, namespace=namespace)
    if wait:
        raise CredentialAttemptLimited(wait)
    try:
        verified = check()
    except Exception:
        login_throttle.finish(attempt, 'cancel')
        raise
    login_throttle.finish(attempt, 'success' if verified else 'failure')
    return verified
