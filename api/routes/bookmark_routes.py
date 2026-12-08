from flask import Blueprint, g, jsonify, request

from api.helpers.reader_notes import (
    prepare_reader_notes_request, private_reader_notes, reader_note_book_gone, reject_reader_note,
)
from api.query_errors import query_failure
from repositories.book_transfer_map import BookGone
from utils.http_errors import request_rejection
from utils.reader_note_errors import ReaderNoteInputError
from services.bookmark_service import BookmarkService


bookmark_bp = Blueprint('bookmarks', __name__)
bookmark_bp.before_request(prepare_reader_notes_request)
bookmark_bp.after_request(private_reader_notes)


@bookmark_bp.route('/api/v1/books/<int:book_id>/bookmarks', methods=['GET'])
def get_book_bookmarks(book_id):
    db_type, user_id = g.reader_note_access
    try:
        bookmarks = BookmarkService.get_book_bookmarks(db_type, book_id, user_id)
        return jsonify(success=True, bookmarks=bookmarks)
    except Exception as error:
        return query_failure(error)


@bookmark_bp.route('/api/v1/books/<int:book_id>/bookmarks', methods=['POST'])
def create_bookmark(book_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    _, user_id = g.reader_note_access
    db_type, book_id = g.reader_note_book
    try:
        bookmark_id = BookmarkService.create_bookmark(
            db_type, book_id, user_id,
            format=payload.get('format'),
            chapter_idx=payload.get('chapter_idx'),
            percent=payload.get('percent'),
            label=payload.get('label'),
        )
        if bookmark_id is None:
            return request_rejection(404, 'reader_note_book_not_found', 'api.err_book_not_found')
        return jsonify(success=True, bookmark_id=bookmark_id)
    except ReaderNoteInputError as error:
        return reject_reader_note(error)
    except BookGone:
        return reader_note_book_gone()
    except Exception as error:
        return query_failure(error)


@bookmark_bp.route('/api/v1/bookmarks/<int:bookmark_id>', methods=['DELETE'])
def delete_bookmark(bookmark_id):
    db_type, user_id = g.reader_note_access
    try:
        success = BookmarkService.delete_bookmark(db_type, bookmark_id, user_id)
        return jsonify(success=success)
    except Exception as error:
        return query_failure(error)
