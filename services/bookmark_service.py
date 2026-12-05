from repositories.bookmark_repository import BookmarkRepository
from utils.reader_note_errors import ReaderNoteInputError, reader_position

VALID_FORMATS = ('epub', 'txt', 'pdf', 'zip', 'cbz', 'imgdir')
MAX_LABEL_LEN = 200

class BookmarkService:
    @staticmethod
    def create_bookmark(db_type, book_id, user_id, format, chapter_idx, percent=0, label=None):
        format = str(format or '').strip().lower()
        if format not in VALID_FORMATS:
            raise ReaderNoteInputError('bookmark_format_invalid')

        chapter_idx = reader_position(chapter_idx, 'bookmark_position_invalid')

        try:
            percent = int(percent)
        except (TypeError, ValueError, OverflowError):
            percent = 0
        percent = max(0, min(100, percent))

        label = str(label or '').strip()[:MAX_LABEL_LEN] or None

        return BookmarkRepository.create_bookmark(db_type, book_id, user_id, format, chapter_idx, percent, label)

    @staticmethod
    def get_book_bookmarks(db_type, book_id, user_id):
        return BookmarkRepository.get_book_bookmarks(db_type, book_id, user_id)

    @staticmethod
    def delete_bookmark(db_type, bookmark_id, user_id):
        return BookmarkRepository.delete_bookmark(db_type, bookmark_id, user_id)
