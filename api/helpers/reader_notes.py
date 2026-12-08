"""Shared access and response rules for annotations and bookmarks."""

from flask import g, request, session

from api.auth import check_adult_permission, check_book_rating_permission
from api.helpers.validation import parse_media_id
from api.query_errors import query_failure
from repositories.opds_visibility import book_file, progress_target
from utils.http_errors import request_rejection


def prepare_reader_notes_request():
    user_id = session.get('user_id')
    if not user_id and isinstance(session.get('user'), dict):
        user_id = session['user'].get('id')
    if not user_id:
        return request_rejection(401, 'login_required', 'api.login_required')

    kind = request.args.get('db_type', 'general')
    if kind not in ('general', 'adult'):
        kind = 'general'
    view_args = request.view_args or {}
    if any(parse_media_id(value) is None for value in view_args.values()):
        return request_rejection(400, 'reader_note_id_invalid', 'api.reader_note_id_invalid')

    book_id = view_args.get('book_id')
    if book_id is not None:
        if not check_adult_permission(kind):
            return request_rejection(403, 'reader_note_library_forbidden', 'api.err_no_adult_access')
        try:
            if request.method in ('GET', 'HEAD'):
                target = (kind, book_id) if book_file(kind, book_id, user_id) else None
            else:
                # A new note follows its book like a progress save: through a category
                # move, and while the library is being moved.
                target = progress_target(kind, book_id, user_id)
            if target is None:
                return request_rejection(404, 'reader_note_book_not_found', 'api.err_book_not_found')
            if not check_adult_permission(target[0]):
                return request_rejection(403, 'reader_note_library_forbidden', 'api.err_no_adult_access')
            if not check_book_rating_permission(*target):
                return request_rejection(403, 'reader_note_rating_forbidden', 'api.err_no_rating_access')
        except Exception as error:
            return query_failure(error)
        g.reader_note_book = target
    # A note addressed by its ID is still limited to the owner by the repository.
    g.reader_note_access = (kind, user_id)


def private_reader_notes(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


def reject_reader_note(error):
    return request_rejection(400, error.code, f'api.{error.code}')


def reader_note_book_gone():
    """A category delete removed the book after the request found it."""
    return request_rejection(404, 'reader_note_book_not_found', 'api.err_book_not_found')
