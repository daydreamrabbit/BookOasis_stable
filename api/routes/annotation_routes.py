from flask import Blueprint, g, jsonify, request

from api.helpers.reader_notes import (
    prepare_reader_notes_request, private_reader_notes, reader_note_book_gone, reject_reader_note,
)
from api.query_errors import query_failure
from repositories.book_transfer_map import BookGone
from utils.http_errors import request_rejection
from utils.reader_note_errors import ReaderNoteInputError
from services.annotation_service import AnnotationService


annotation_bp = Blueprint('annotations', __name__)
annotation_bp.before_request(prepare_reader_notes_request)
annotation_bp.after_request(private_reader_notes)


@annotation_bp.route('/api/v1/books/<int:book_id>/annotations', methods=['GET'])
def get_book_annotations(book_id):
    db_type, user_id = g.reader_note_access
    try:
        annotations = AnnotationService.get_book_annotations(db_type, book_id, user_id)
        return jsonify(success=True, annotations=annotations)
    except Exception as error:
        return query_failure(error)


@annotation_bp.route('/api/v1/books/<int:book_id>/annotations', methods=['POST'])
def create_annotation(book_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    _, user_id = g.reader_note_access
    db_type, book_id = g.reader_note_book
    try:
        annotation_id = AnnotationService.create_annotation(
            db_type, book_id, user_id,
            format=payload.get('format'),
            chapter_idx=payload.get('chapter_idx'),
            start_offset=payload.get('start_offset'),
            end_offset=payload.get('end_offset'),
            quote=payload.get('quote'),
            prefix=payload.get('prefix'),
            suffix=payload.get('suffix'),
            color=payload.get('color'),
            note=payload.get('note'),
        )
        return jsonify(success=True, annotation_id=annotation_id)
    except ReaderNoteInputError as error:
        return reject_reader_note(error)
    except BookGone:
        return reader_note_book_gone()
    except Exception as error:
        return query_failure(error)


@annotation_bp.route('/api/v1/annotations/<int:annotation_id>', methods=['PUT'])
def update_annotation(annotation_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return request_rejection(400, 'expected_json_object', 'api.expected_json_object')
    db_type, user_id = g.reader_note_access
    try:
        success = AnnotationService.update_annotation(
            db_type, annotation_id, user_id, color=payload.get('color'), note=payload.get('note'),
        )
        return jsonify(success=success)
    except ReaderNoteInputError as error:
        return reject_reader_note(error)
    except Exception as error:
        return query_failure(error)


@annotation_bp.route('/api/v1/annotations/<int:annotation_id>', methods=['DELETE'])
def delete_annotation(annotation_id):
    db_type, user_id = g.reader_note_access
    try:
        success = AnnotationService.delete_annotation(db_type, annotation_id, user_id)
        return jsonify(success=success)
    except Exception as error:
        return query_failure(error)
