# -*- coding: utf-8 -*-
import mimetypes
import os
from services.scanned_artwork import scoped_reference
import re
from urllib.parse import quote

from repositories.opds_repository import OpdsRepository
from utils.drive_helper import is_gdrive_url, split_gdrive_file_id


EMPTY_SERIES_TOKEN = '__empty_series__'


def _catalog_media_path(path):
    """Drop a Drive file identifier before deriving a catalog filename or media type."""
    return split_gdrive_file_id(path)[0] if is_gdrive_url(path) else path


def _guess_mime_type(file_path: str) -> str:
    if not file_path:
        return 'application/octet-stream'
    ext = os.path.splitext(file_path)[1].lower()
    custom_mimes = {
        '.epub': 'application/epub+zip',
        '.cbz': 'application/vnd.comicbook+zip',    # Moon+ Reader 직접 열기 지원
        '.cbr': 'application/x-cbr',
        '.pdf': 'application/pdf',
        '.txt': 'text/plain',
        # .zip → CBZ와 동일 포맷이므로 comicbook+zip 사용
        # application/zip은 Moon+ Reader가 "다운로드 팝업"으로 처리함
        '.zip': 'application/vnd.comicbook+zip',
    }
    if ext in custom_mimes:
        return custom_mimes[ext]
    return mimetypes.guess_type(file_path)[0] or 'application/octet-stream'



def _encode_url_segment(value: str) -> str:
    return quote(str(value), safe='')


def _series_feed_href(prefix, library_id, name):
    # Path separators and dot segments can be normalized by a reader or HTTP proxy.
    if name and ('/' in name or name in ('.', '..', EMPTY_SERIES_TOKEN)):
        return f'{prefix}/{library_id}/{EMPTY_SERIES_TOKEN}?series_title={_encode_url_segment(name)}'
    return f'{prefix}/{library_id}/{_encode_url_segment(name or EMPTY_SERIES_TOKEN)}'


def resolve_series_feed(path_name, args):
    """Resolve the title and preserve its query parameter when paging a feed."""
    if path_name != EMPTY_SERIES_TOKEN:
        return path_name, {}
    name = args.get('series_title', '')
    return name, {'series_title': name} if name else {}


def _build_fallback_cover_href(title: str, file_format: str = 'text') -> str:
    safe_title = _encode_url_segment(title or 'Untitled')
    safe_format = _encode_url_segment(file_format or 'text')
    return f"/covers/fallback?title={safe_title}&format={safe_format}"


def _get_search_format_info(file_path: str, file_format: str = ''):
    raw_format = str(file_format or '').strip().lower()
    if not raw_format:
        raw_format = os.path.splitext(file_path or '')[1].lower().lstrip('.')

    if raw_format in ('zip', 'cbz', 'cbr', 'imgdir'):
        return '만화', raw_format.upper()
    if raw_format == 'epub':
        return 'EPUB', 'EPUB'
    if raw_format == 'pdf':
        return 'PDF', 'PDF'
    if raw_format in ('txt', 'text'):
        return '텍스트', 'TXT'
    if raw_format in ('audiobook', 'mp3', 'm4a', 'm4b', 'flac', 'ogg', 'opus'):
        return '오디오북', raw_format.upper()
    return (raw_format.upper() or '파일'), (raw_format.upper() or 'FILE')


def _extract_title_from_path(file_path: str) -> str:
    if not file_path:
        return ''
    filename = os.path.basename(file_path)
    filename = os.path.splitext(filename)[0]
    filename = re.sub(r'#\d+$', '', filename)
    return filename.strip()


def _is_corrupted_title(title: str) -> bool:
    if not title:
        return False
    return bool(re.match(r'^\d+\s*-\s*\d+$', title.strip()))


def get_library_list(db_type: str, *, account=None, include_counts=False):
    return OpdsRepository.get_library_list(db_type, account=account, include_counts=include_counts)


def get_series_entries(db_type: str, lib_id: int, prefix: str, urn_prefix: str, *, account=None):
    rows = OpdsRepository.get_series_entries(db_type, lib_id, account=account)
    return [
        {
            'id': f"urn:{urn_prefix}:series:{lib_id}:name:{_encode_url_segment(s['series_name'] or '')}",
            'title': s['series_name'] or '기타',
            'type': 'navigation',
            'href': _series_feed_href(prefix, lib_id, s['series_name']),
            'cover': scoped_reference(db_type, s.get('cover_book_id'), 'cover', s['cover_image']),
            'cover_url': None if s['cover_image'] else _build_fallback_cover_href(s['series_name'] or '기타', 'text'),
            'cover_mime': 'image/svg+xml' if not s['cover_image'] else None,
        }
        for s in rows
    ]


# ── OPDS-PSE (페이지 스트리밍) ─────────────────────────────────────────
# KOReader 등은 이 링크가 있으면 만화를 내려받지 않고 페이지 단위로 볼 수 있다(OPDS-PSE 1.1).
# {pageNumber}는 0부터. 페이지 이미지는 웹 뷰어와 같은 추출 경로(StreamPageService)를 쓰며,
# 압축/이미지 폴더 형식만 지원한다. 페이지 수(pse:count)를 아는 책에만 링크를 단다.
PSE_STREAM_EXTENSIONS = ('.zip', '.cbz', '.imgdir')


def pse_stream_href(db_type: str, book_id: int) -> str:
    return f"/opds/pse/{db_type}/{int(book_id)}/{{pageNumber}}"


def _attach_pse_links(db_type: str, entries: list, is_app_opds: bool) -> None:
    if is_app_opds:
        return
    candidates = [e for e in entries if e.get('type') == 'acquisition' and e.get('book_id')
                  and str(e.get('file_path') or '').lower().endswith(PSE_STREAM_EXTENSIONS)]
    if not candidates:
        return
    try:
        pages = OpdsRepository.get_total_pages(db_type, [e['book_id'] for e in candidates])
    except Exception as e:
        print(f"[OPDS-PSE] page count lookup failed ({db_type}): {e}")
        return
    for entry in candidates:
        count = pages.get(int(entry['book_id']), 0)
        if count > 0:
            entry['pse_href'] = pse_stream_href(db_type, entry['book_id'])
            entry['pse_count'] = count


def _app_stream_link(path: str, db_type: str, book_id: int, is_app_opds: bool) -> dict:
    if not is_app_opds:
        return {}
    ext = os.path.splitext(path or '')[1].lower()
    query = f'db_type={db_type}&book_id={book_id}'
    if ext in PSE_STREAM_EXTENSIONS or path.lower().endswith('.imgdir'):
        return {'stream_href': f'/app-opds/api/media/stream?{query}&page_idx=0&format=jpeg',
                'stream_mime': 'image/jpeg'}
    if ext == '.txt':
        return {'stream_href': f'/app-opds/api/media/txt?{query}'}
    if ext in ('.epub', '.pdf'):
        return {'stream_href': f'/app-opds/api/media/pdf?{query}'}
    return {}


def get_book_entries(db_type: str, lib_id: int, series_name: str, download_prefix: str, urn_prefix: str, limit: int = None, offset: int = 0, *, account=None):
    total = OpdsRepository.get_book_entries_count(db_type, lib_id, series_name, account=account)
    books = OpdsRepository.get_book_entries(db_type, lib_id, series_name, limit, offset, account=account)
    is_app_opds = 'app' in urn_prefix

    entries = []
    for b in books:
        media_path = _catalog_media_path(b['file_path']) or ''
        ext = os.path.splitext(media_path)[1].lower().replace('.', '') or 'text'
        mime = _guess_mime_type(media_path)
        entries.append({
            'id': f"urn:{urn_prefix}:book:{b['id']}",
            'title': b['title'],
            'summary': b['summary'],
            'type': 'acquisition',
            'href': f"{download_prefix}/{b['id']}",
            **_app_stream_link(media_path, db_type, b['id'], is_app_opds),
            'book_id': b['id'],
            'file_path': media_path,
            'author': b.get('author'),
            'mime': mime,
            'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
            'cover_url': None if b['cover_image'] else _build_fallback_cover_href(b['title'], ext),
            'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
        })
    _attach_pse_links(db_type, entries, is_app_opds)
    return entries, total


def get_recently_added_entries(db_type: str, download_prefix: str, urn_prefix: str, *, account=None):
    books = OpdsRepository.get_recently_added_entries(db_type, account=account)
    return _book_acquisition_entries(db_type, download_prefix, urn_prefix, books)


def get_favorite_books_page(db_type, download_prefix, urn_prefix, account, limit, offset):
    from repositories.opds_visibility import favorite_books

    rows = favorite_books(db_type, account, limit + 1, offset)
    return _book_acquisition_entries(db_type, download_prefix, urn_prefix, rows[:limit]), len(rows) > limit


def _book_acquisition_entries(db_type, download_prefix, urn_prefix, books):
    is_app_opds = 'app' in urn_prefix
    entries = []
    for b in books:
        media_path = _catalog_media_path(b['file_path']) or ''
        ext = os.path.splitext(media_path)[1].lower().replace('.', '') or 'text'
        entries.append({
            'id': f"urn:{urn_prefix}:book:{b['id']}",
            'title': b['title'],
            'summary': '',
            'type': 'acquisition',
            'href': f"{download_prefix}/{b['id']}",
            **_app_stream_link(media_path, db_type, b['id'], is_app_opds),
            'book_id': b['id'],
            'file_path': media_path,
            'author': b.get('author'),
            'mime': _guess_mime_type(media_path),
            'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
            'cover_url': None if b['cover_image'] else _build_fallback_cover_href(b['title'], ext),
            'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
        })
    _attach_pse_links(db_type, entries, is_app_opds)
    return entries


def get_favorite_entries(db_type: str, download_prefix: str, urn_prefix: str, user_id: int, *, account=None):
    books = OpdsRepository.get_favorite_entries(db_type, user_id, account=account)
    is_app_opds = 'app' in urn_prefix
    entries = []
    for b in books:
        media_path = _catalog_media_path(b['file_path']) or ''
        ext = os.path.splitext(media_path)[1].lower().replace('.', '') or 'text'
        cnt = int(b.get('book_count', 1) or 1)
        if cnt > 1:
            series_name = b['title']
            if '/download/general' in download_prefix:
                feed_prefix = download_prefix.replace('/download/general', '/series')
            elif '/download/adult' in download_prefix:
                feed_prefix = download_prefix.replace('/download/adult', '/adult/series')
            else:
                feed_prefix = download_prefix.replace('/download', '/series')
            entries.append({
                'id': f"urn:{urn_prefix}:favorite:series:name:{_encode_url_segment(series_name)}",
                'title': f"{series_name} ({cnt}권)",
                'summary': f"총 {cnt}권 포함",
                'type': 'navigation',
                'href': _series_feed_href(feed_prefix, 'all', series_name),
                'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
                'cover_url': None if b['cover_image'] else _build_fallback_cover_href(series_name, 'text'),
                'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
            })
        else:
            entries.append({
                'id': f"urn:{urn_prefix}:book:{b['id']}",
                'title': b['title'],
                'summary': '',
                'type': 'acquisition',
                'href': f"{download_prefix}/{b['id']}",
                **_app_stream_link(media_path, db_type, b['id'], is_app_opds),
                'book_id': b['id'],
                'file_path': media_path,
                'author': b.get('author'),
                'mime': _guess_mime_type(media_path),
                'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
                'cover_url': None if b['cover_image'] else _build_fallback_cover_href(b['title'], ext),
                'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
            })
    _attach_pse_links(db_type, entries, is_app_opds)
    return entries


def get_recently_read_entries(db_type: str, download_prefix: str, urn_prefix: str, user_id: int = None, *, account=None):
    # 표시 건수 설정 조회
    from repositories.reading_progress_repository import ReadingProgressRepository
    row_limit = ReadingProgressRepository.get_settings_value(db_type, 'RECENT_BOOKS_LIMIT')
    limit = 30
    if row_limit and str(row_limit).isdigit():
        limit = int(row_limit)

    if user_id is None:
        books = OpdsRepository.get_recently_read_entries_all(db_type, limit)
    else:
        books = OpdsRepository.get_recently_read_entries_by_user(db_type, user_id, limit, account=account)

    is_app_opds = 'app' in urn_prefix
    entries = []
    for b in books:
        media_path = _catalog_media_path(b['file_path']) or ''
        title = b['title']
        if _is_corrupted_title(title):
            title = _extract_title_from_path(media_path)
        ext = os.path.splitext(media_path)[1].lower().replace('.', '') or 'text'
        entries.append({
            'id': f"urn:{urn_prefix}:book:{b['id']}",
            'title': title,
            'summary': '',
            'type': 'acquisition',
            'href': f"{download_prefix}/{b['id']}",
            **_app_stream_link(media_path, db_type, b['id'], is_app_opds),
            'book_id': b['id'],
            'file_path': media_path,
            'author': b.get('author'),
            'mime': _guess_mime_type(media_path),
            'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
            'cover_url': None if b['cover_image'] else _build_fallback_cover_href(title, ext),
            'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
        })
    _attach_pse_links(db_type, entries, is_app_opds)
    return entries


def search_books_entries(db_type: str, query: str, download_prefix: str, urn_prefix: str,
                         limit: int = 100, offset: int = 0, user_id=None, role=None, *, account=None):
    books, total = OpdsRepository.search_books_like(
        db_type, query, limit, offset, user_id=user_id, role=role, account=account
    )
    is_app_opds = 'app' in urn_prefix
    
    entries = []
    for b in books:
        media_path = _catalog_media_path(b['file_path']) or ''
        format_label, format_term = _get_search_format_info(media_path, b.get('file_format', ''))
        desc = b['summary'] or ""
        if not desc:
            meta = []
            if b['series_name']:
                meta.append(f"시리즈: {b['series_name']}")
            if b['author']:
                meta.append(f"저자: {b['author']}")
            desc = " / ".join(meta) if meta else "상세 설명 없음"
        desc = f"형식: {format_label} · {desc}"
        ext = os.path.splitext(media_path)[1].lower().replace('.', '') or 'text'
            
        entries.append({
            'id': f"urn:{urn_prefix}:book:{b['id']}",
            'title': f"[{format_label}] {b['title']}",
            'summary': desc,
            'format_label': format_label,
            'format_term': format_term,
            'type': 'acquisition',
            'href': f"{download_prefix}/{b['id']}",
            **_app_stream_link(media_path, db_type, b['id'], is_app_opds),
            'book_id': b['id'],
            'file_path': media_path,
            'author': b.get('author'),
            'mime': _guess_mime_type(media_path),
            'cover': scoped_reference(db_type, b.get('id'), 'cover', b['cover_image']),
            'cover_url': None if b['cover_image'] else _build_fallback_cover_href(b['title'], ext),
            'cover_mime': 'image/svg+xml' if not b['cover_image'] else None,
        })
    _attach_pse_links(db_type, entries, is_app_opds)
    return entries, total
