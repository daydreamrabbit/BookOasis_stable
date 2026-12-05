# -*- coding: utf-8 -*-
"""Shared auth helpers for OPDS and App OPDS endpoints."""

import hashlib
import hmac
import secrets

from flask import Response, abort, current_app, g, request, session
from api.helpers.credential_attempts import CredentialAttemptLimited, verify_credential_attempt
from utils.lru_cache import LRUCache
from werkzeug.security import check_password_hash


# Cache only the expensive password comparison. Account flags come from the current row.
_verified = LRUCache(256)
_credential_key = secrets.token_bytes(32)


def get_basic_auth_user(username: str):
    if not username:
        return None

    from repositories.user_repository import UserRepository
    return UserRepository.find_by_username('general', username, include_password_hash=True)


def authenticate_basic_auth_user(username: str, password: str, require_admin: bool = False):
    if not username or not password:
        return None

    user = get_basic_auth_user(username)
    if not user:
        return verify_credential_attempt('opds', username, lambda: None)
    verifier = user['password_hash']
    key = (verifier, hmac.digest(_credential_key, password.encode('utf-8'), hashlib.sha256))
    if not _verified.get(key):
        if not verify_credential_attempt('opds', username, lambda: check_password_hash(verifier, password)):
            return None
        _verified.put(key, True)
    if require_admin and user['role'] != 'admin':
        return None
    return {key: value for key, value in user.items() if key != 'password_hash'}


def current_opds_account(is_adult=False):
    """Read one authoritative account per request; adult OPDS also requires the administrator role."""
    if 'opds_account' not in g:
        auth = request.authorization
        if auth is not None:
            try:
                account = authenticate_basic_auth_user(auth.username, auth.password)
            except CredentialAttemptLimited as error:
                abort(opds_rate_limited(error))
            except Exception:
                from api.auth import _auth_read_unavailable
                abort(current_app.make_response(_auth_read_unavailable()))
        elif session.get('user_id'):
            from api.auth import _refresh_content_rating_session
            error = _refresh_content_rating_session()
            if error is not None:
                abort(current_app.make_response(error))
            account = g.get('auth_account')
        else:
            account = None
        g.opds_account = account
    account = g.opds_account
    if not account or account.get('is_default_password'):
        return None
    if is_adult and (account.get('role') != 'admin' or not account.get('has_adult_access')):
        return None
    return account


def verify_basic_auth_credentials(username: str, password: str, require_admin: bool = False) -> bool:
    return authenticate_basic_auth_user(username, password, require_admin=require_admin) is not None


def opds_rate_limited(error):
    response = error.protect_response(Response(str(error), mimetype='text/plain'))
    response.vary.update(('Authorization', 'Cookie'))
    return response


def unauthorized_response(realm: str) -> Response:
    return Response(
        "Unauthorized",
        status=401,
        headers={'WWW-Authenticate': f'Basic realm="{realm}"'}
    )
