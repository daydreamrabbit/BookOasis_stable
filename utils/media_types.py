"""Media stores available in both database engines."""

MEDIA_DB_TYPES = ('general', 'adult', 'audiobook', 'video')
UNSPECIFIED_LIBRARY_KIND = 'unspecified'
DEFAULT_LIBRARY_KINDS = frozenset(('manga', 'novel', 'lightnovel', 'webnovel', 'book', 'manhwa'))


def validate_media_db_type(value):
    if value not in MEDIA_DB_TYPES:
        raise ValueError('지원하지 않는 도서 유형입니다.')
    return value
