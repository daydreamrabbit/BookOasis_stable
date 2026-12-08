"""Resolve OPDS file and page access using the account's current permissions."""
from typing import NamedTuple

from flask import after_this_request, g, jsonify, request, session

from api.helpers.credential_attempts import CredentialAttemptLimited
from api.opds_common.auth import authenticate_basic_auth_user, opds_rate_limited
from repositories.opds_visibility import book_file, progress_target
from repositories.user_repository import UserRepository
from services.content_rating_service import ContentRatingService, get_user_content_rating_max
from services.opds_service import _catalog_media_path, _guess_mime_type
from utils.i18n import _t


class SignedEpubDownload(NamedTuple):
    user_id: int
    session_version: int


def _adult_denied(db_type, account):
    return db_type == 'adult' and (account['role'] != 'admin' or not account['has_adult_access'])


def authorize_book(db_type, book_id, unauthorized, *, signed_user_id=None, signed_epub=None, download=False,
                   progress=False):
    """Return (account, row, error). With progress=True the row names the book a progress
    save writes to: {'db_type', 'book_id'}, following a book that a category move took to
    the other database (repositories/opds_visibility.progress_target)."""
    @after_this_request
    def private_book_response(response):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.update(('Authorization', 'Cookie'))
        return response

    if db_type not in ('general', 'adult'):
        return None, None, (jsonify(error=_t('api.err_book_not_found')), 404)

    try:
        auth = request.authorization
        using_epub_link = False
        if auth and auth.username and auth.password:
            account = authenticate_basic_auth_user(auth.username, auth.password)
        elif session.get('user_id'):
            from api.auth import _refresh_content_rating_session
            error = _refresh_content_rating_session()
            if error is not None:
                return None, None, error
            account = g.get('auth_account')
        elif download and signed_epub is not None:
            account = UserRepository.find_by_id('general', signed_epub.user_id)
            if account and account.get('session_version', 0) != signed_epub.session_version:
                return None, None, unauthorized()
            using_epub_link = True
        elif signed_user_id:
            account = UserRepository.find_by_id('general', signed_user_id)
        else:
            account = None
        if not account:
            return None, None, unauthorized()
        if account['is_default_password']:
            return None, None, (jsonify(error=_t('api.default_pw_change_required')), 403)
        if _adult_denied(db_type, account):
            return None, None, (jsonify(error=_t('api.err_no_adult_access')), 403)
        if download and not account['has_download_access']:
            return None, None, (jsonify(error=_t('api.err_no_download_access')), 403)

        if progress:
            target = progress_target(db_type, book_id, account['id'])
            if target is None:
                return None, None, (jsonify(error=_t('api.err_book_not_found')), 404)
            db_type, book_id = target
            if _adult_denied(db_type, account):
                return None, None, (jsonify(error=_t('api.err_no_adult_access')), 403)
            limit = get_user_content_rating_max(account)
            if not ContentRatingService.can_view_book(db_type, book_id, limit):
                return None, None, (jsonify(error=_t('api.err_no_rating_access')), 403)
            return account, {'db_type': db_type, 'book_id': book_id}, None

        # Library grants apply to the reader identified by the credential, including administrators.
        row = book_file(db_type, book_id, account['id'])
        if not row or (
            using_epub_link and _guess_mime_type(_catalog_media_path(row['file_path'])) != 'application/epub+zip'
        ):
            return None, None, (jsonify(error=_t('api.err_book_not_found')), 404)
        limit = get_user_content_rating_max(account)
        if not ContentRatingService.can_view_book(db_type, book_id, limit):
            return None, None, (jsonify(error=_t('api.err_no_rating_access')), 403)
        return account, row, None
    except CredentialAttemptLimited as error:
        return None, None, opds_rate_limited(error)
    except Exception:
        from api.auth import _auth_read_unavailable
        return None, None, _auth_read_unavailable()
