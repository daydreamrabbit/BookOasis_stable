from repositories.annotation_repository import AnnotationRepository
from utils.reader_note_errors import ReaderNoteInputError, reader_position

VALID_FORMATS = ('epub', 'txt')
MAX_QUOTE_LEN = 2000
MAX_CONTEXT_LEN = 64
MAX_NOTE_LEN = 2000
DEFAULT_COLOR = '#fbbf24'

def _annotation_color(value, default=DEFAULT_COLOR):
    color = str(value or default).strip() or DEFAULT_COLOR
    if len(color) > 20:
        raise ReaderNoteInputError('annotation_color_invalid')
    return color


class AnnotationService:
    @staticmethod
    def create_annotation(db_type, book_id, user_id, format, chapter_idx, start_offset,
                           end_offset, quote, prefix=None, suffix=None, color=None, note=None):
        format = str(format or '').strip().lower()
        if format not in VALID_FORMATS:
            raise ReaderNoteInputError('annotation_format_invalid')

        start_offset = reader_position(start_offset, 'annotation_range_invalid')
        end_offset = reader_position(end_offset, 'annotation_range_invalid')
        if end_offset < start_offset:
            raise ReaderNoteInputError('annotation_range_invalid')

        quote = str(quote or '').strip()
        if not quote:
            raise ReaderNoteInputError('annotation_quote_required')
        if len(quote) > MAX_QUOTE_LEN:
            quote = quote[:MAX_QUOTE_LEN]

        prefix = str(prefix or '')[:MAX_CONTEXT_LEN] or None
        suffix = str(suffix or '')[:MAX_CONTEXT_LEN] or None

        chapter_idx = reader_position(chapter_idx, 'annotation_chapter_invalid') if format == 'epub' else None

        color = _annotation_color(color)
        note = str(note or '').strip()[:MAX_NOTE_LEN] or None

        return AnnotationRepository.create_annotation(
            db_type, book_id, user_id, format, chapter_idx, start_offset, end_offset,
            quote, prefix, suffix, color, note
        )

    @staticmethod
    def get_book_annotations(db_type, book_id, user_id):
        return AnnotationRepository.get_book_annotations(db_type, book_id, user_id)

    @staticmethod
    def update_annotation(db_type, annotation_id, user_id, color=None, note=None):
        existing = AnnotationRepository.get_annotation_by_id(db_type, annotation_id, user_id)
        if not existing:
            raise ReaderNoteInputError('annotation_not_found')

        color = _annotation_color(color, existing.get('color') or DEFAULT_COLOR)
        note = str(note or '').strip()[:MAX_NOTE_LEN] or None
        return AnnotationRepository.update_annotation(db_type, annotation_id, user_id, color, note)

    @staticmethod
    def delete_annotation(db_type, annotation_id, user_id):
        return AnnotationRepository.delete_annotation(db_type, annotation_id, user_id)
