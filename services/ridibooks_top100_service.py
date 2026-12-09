# -*- coding: utf-8 -*-
"""Ridibooks TOP 100 daily snapshot collector, library matcher, and ranking service.

Collects Ridibooks bestsellers for Comics (WEEKLY/MONTHLY/STEADY), Light Novel
(weekly/monthly/steady), and Web Novel (weekly/monthly only), traversing all
pagination pages. Snapshots are stored once per day (anchored at 00:00 server
timezone) and never re-scraped mid-day once today's snapshot exists.

Per-user TOP 100 views match snapshot works against libraries accessible to the
current user, exclude works not present in the user's libraries, and re-number
remaining works contiguously (#1, #2, #3, ...).
"""
from datetime import datetime
import json
from html import unescape
import logging
import re
import threading
import time
import unicodedata
from urllib.parse import urljoin

import requests

import database
from repositories.series_metadata_utils import _ordered_volume_rows, select_series_cover_row
from services.advanced_search_service import excluded_terms, tokens
from services.content_rating_service import ContentRatingService
from utils.cover_helper import get_cover_image_with_t
from utils.isbn import normalize_isbn
from utils.permission_clause import build_library_permission_clause
from utils.redis_helper import (
    get_redis_client, make_key, redis_acquire_lock, redis_get, redis_release_lock, redis_set,
)

logger = logging.getLogger(__name__)

SNAPSHOT_SETTINGS_KEY = 'ridibooks_top100_snapshot:v1'
REDIS_SNAPSHOT_KEY = 'ridibooks:top100:snapshot:v1'
REDIS_LOCK_KEY = 'ridibooks:top100:collect_lock'
REDIS_PROGRESS_KEY = 'ridibooks:top100:progress'
COLLECTION_LOCK_TTL = 120
PROGRESS_TTL = 3600
SNAPSHOT_PART_PREFIX = 'ridibooks-top100-part:v2:'
SNAPSHOT_PART_SIZE = 8000
COLLECTION_TARGETS = (
    ('comics', 'weekly'), ('comics', 'monthly'), ('comics', 'steady'),
    ('lightnovel', 'weekly'), ('lightnovel', 'monthly'), ('lightnovel', 'steady'),
    ('webnovel', 'weekly'), ('webnovel', 'monthly'),
)
MAX_PAGES = 6
MAX_ITEMS_PER_DATASET = 200
TOP_LIMIT = 100
FORMAT_LIBRARY_KIND = {'comics': 'manga', 'lightnovel': 'lightnovel', 'webnovel': 'webnovel'}
_TEXT_BLOCK = re.compile(r'<(?:br\b[^>]*|/(?:p|div|li)\s*)>', re.I)
_HTML_TAG = re.compile(r'</?[a-z][a-z0-9:-]*\b[^<>]*>|<!--[\s\S]*?-->', re.I)
_UNFINISHED_IMAGE = re.compile(r'<img\b[^<>\n]*$', re.I | re.M)


def _plain_description(value):
    text = unescape(str(value or ''))
    text = _TEXT_BLOCK.sub('\n', text)
    text = _HTML_TAG.sub('', text)
    return _UNFINISHED_IMAGE.sub('', text).strip()

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    ),
    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
}

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_TRAILING_TAG_RE = re.compile(
    r'\s*(?:'
    r'\[(?:단행본|연재|완결|개정판|합본|무삭제판|특별판|e-?book|일반판|컬러판)\]'
    r'|\((?:단행본|연재|완결|개정판|합본|무삭제판|특별판|e-?book|일반판|컬러판)\)'
    r'|(?:제\s*)?\d+(?:\s*[-~]\s*\d+)?\s*(?:권|화|부|편|회)'
    r')\s*$',
    re.I,
)
_LEADING_TAG_RE = re.compile(
    r'^\s*(?:\[(?:단행본|연재|완결|개정판|일반|성인|웹소설|웹툰|만화|라노벨)\]\s*)+',
    re.I,
)
_YEAR_RE = re.compile(r'\b((?:19|20)\d{2})\b')

_collect_lock = threading.Lock()
_local_progress = {'status': 'idle'}
_local_retry_after = 0.0


def _current_tz():
    try:
        from services.scheduler_service import stored_scan_timezone
        return stored_scan_timezone()
    except Exception:
        from datetime import timezone
        return timezone.utc


def _today_str(now=None):
    tz = _current_tz()
    dt = now if now is not None else datetime.now(tz)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt.strftime('%Y-%m-%d')


def normalize_match_title(raw_title, *, compact=False):
    """Normalize series/book title for resilient Ridibooks-to-library matching."""
    text = unicodedata.normalize('NFKC', str(raw_title or '')).strip()
    if not text:
        return ''
    text = _LEADING_TAG_RE.sub('', text).strip()
    for _ in range(3):
        stripped = _TRAILING_TAG_RE.sub('', text).strip()
        if stripped == text:
            break
        text = stripped
    text = re.sub(r'\s+', ' ', text).casefold()
    if compact:
        text = re.sub(r'[\W_]+', '', text)
    return text


def _weighted_rating(ratings_list):
    """Compute 0.0..5.0 average score and total rating count from Ridibooks ratings array."""
    if not isinstance(ratings_list, list):
        return 0.0, 0
    total_count = 0
    weighted_sum = 0.0
    for entry in ratings_list:
        if not isinstance(entry, dict):
            continue
        try:
            score = float(entry.get('rating') or 0)
            count = int(entry.get('count') or 0)
        except (TypeError, ValueError):
            continue
        if score <= 0 or count <= 0:
            continue
        weighted_sum += score * count
        total_count += count
    if total_count <= 0:
        return 0.0, 0
    return round(weighted_sum / total_count, 1), total_count


def _extract_year(value):
    m = _YEAR_RE.search(str(value or ''))
    return m.group(1) if m else ''


def _normalize_comics_book(book, source_rank):
    if not isinstance(book, dict):
        return None
    serial = book.get('serial') if isinstance(book.get('serial'), dict) else {}
    series = book.get('series') if isinstance(book.get('series'), dict) else {}
    raw_title = str(book.get('title') or '').strip()
    series_title = str(serial.get('title') or series.get('title') or raw_title).strip()
    if not series_title:
        series_title = raw_title
    if not series_title:
        return None

    rating, rating_count = _weighted_rating(book.get('ratings'))
    authors = [
        str(a.get('name')).strip()
        for a in (book.get('authors') or [])
        if isinstance(a, dict) and a.get('name')
    ]
    genres = []
    for cat in (book.get('categories') or []):
        if isinstance(cat, dict) and cat.get('name'):
            name = str(cat['name']).strip()
            if name and name not in ('만화 e북', '웹툰') and name not in genres:
                genres.append(name)

    intro = book.get('introduction') if isinstance(book.get('introduction'), dict) else {}
    description = str(intro.get('description') or '').strip()
    total_count = serial.get('total') or series.get('totalEpisodeCount') or 0
    try:
        total_count = int(total_count or 0)
    except (TypeError, ValueError):
        total_count = 0
    unit = str(serial.get('unit') or series.get('unit') or '권').strip() or '권'
    is_completed = bool(serial.get('completion') if 'completion' in serial else series.get('isCompleted'))
    pub_year = _extract_year(book.get('publicationDate') or book.get('registrationDate'))
    isbn = normalize_isbn(str(book.get('isbn') or '').strip())
    book_id = str(book.get('bookId') or serial.get('serialId') or '').strip()

    return {
        'source_rank': int(source_rank),
        'ridi_book_id': book_id,
        'series_id': str(serial.get('serialId') or book_id),
        'raw_title': raw_title or series_title,
        'series_title': series_title,
        'authors': authors,
        'genres': genres,
        'description': description,
        'ridi_rating': rating,
        'rating_count': rating_count,
        'total_count': total_count,
        'unit': unit,
        'is_completed': is_completed,
        'release_year': pub_year,
        'isbn': isbn,
        'format_type': 'comics',
    }


def _normalize_novel_book(book, source_rank, format_type):
    if not isinstance(book, dict):
        return None
    title_obj = book.get('title')
    raw_title = str(title_obj.get('main') if isinstance(title_obj, dict) else (title_obj or '')).strip()
    series = book.get('series') if isinstance(book.get('series'), dict) else {}
    series_title = str(series.get('title') or raw_title).strip()
    if not series_title:
        series_title = raw_title
    if not series_title:
        return None

    rating, rating_count = _weighted_rating(book.get('ratings'))
    authors = [
        str(a.get('name')).strip()
        for a in (book.get('authors') or [])
        if isinstance(a, dict) and a.get('name')
    ]
    genres = []
    for cat in (book.get('categories') or []):
        if isinstance(cat, dict) and cat.get('name'):
            name = str(cat['name']).strip()
            if name and name not in ('라이트노벨', '웹소설') and name not in genres:
                genres.append(name)

    intro = book.get('introduction') if isinstance(book.get('introduction'), dict) else {}
    description = str(intro.get('description') or '').strip()
    try:
        total_count = int(series.get('totalEpisodeCount') or 0)
    except (TypeError, ValueError):
        total_count = 0
    default_unit = '화' if format_type == 'webnovel' else '권'
    unit = str(series.get('unit') or default_unit).strip() or default_unit
    is_completed = bool(series.get('isCompleted'))
    pub_year = _extract_year(book.get('publicationDate'))
    book_id = str(book.get('id') or series.get('id') or '').strip()

    return {
        'source_rank': int(source_rank),
        'ridi_book_id': book_id,
        'series_id': str(series.get('id') or book_id),
        'raw_title': raw_title or series_title,
        'series_title': series_title,
        'authors': authors,
        'genres': genres,
        'description': description,
        'ridi_rating': rating,
        'rating_count': rating_count,
        'total_count': total_count,
        'unit': unit,
        'is_completed': is_completed,
        'release_year': pub_year,
        'isbn': '',
        'format_type': format_type,
    }


def _extract_next_data(html):
    m = _NEXT_DATA_RE.search(html or '')
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except (TypeError, ValueError):
        return None


def _get_json_or_html(session, url, timeout=20):
    delay = 0.25
    for attempt in range(3):
        resp = session.get(url, headers=HEADERS, timeout=timeout)
        if resp.status_code == 429:
            retry_after = resp.headers.get('Retry-After')
            wait = float(retry_after) if retry_after and retry_after.isdigit() else (2.0 * (attempt + 1))
            time.sleep(min(wait, 10.0))
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError(f'Ridibooks request throttled: {url}')


def fetch_comics_bestsellers(session, period, on_page=None):
    """Fetch all paginated Ridibooks comics bestsellers for `WEEKLY`, `MONTHLY`, or `STEADY`."""
    period_upper = str(period or 'weekly').upper()
    if period_upper not in ('WEEKLY', 'MONTHLY', 'STEADY'):
        period_upper = 'WEEKLY'

    items = []
    next_url = (
        f'https://api.ridibooks.com/v2/exp-sections/bestsellers'
        f'?category_includes=1500&user_group=ALL&period={period_upper}&offset=0&limit=100'
    )
    pages_fetched = 0
    seen_ids = set()

    while next_url and pages_fetched < MAX_PAGES and len(items) < MAX_ITEMS_PER_DATASET:
        if on_page:
            on_page(pages_fetched + 1)
        resp = _get_json_or_html(session, next_url)
        payload = resp.json()
        data = payload.get('data') if isinstance(payload, dict) else None
        page_items = (data.get('items') or []) if isinstance(data, dict) else []
        if not page_items:
            break
        for raw_entry in page_items:
            book = raw_entry.get('book') if isinstance(raw_entry, dict) else None
            rank = len(items) + 1
            norm = _normalize_comics_book(book, rank)
            if not norm:
                continue
            dedupe_key = norm['series_id'] or norm['ridi_book_id'] or normalize_match_title(norm['series_title'], compact=True)
            if dedupe_key in seen_ids:
                continue
            seen_ids.add(dedupe_key)
            items.append(norm)
            if len(items) >= MAX_ITEMS_PER_DATASET:
                break
        pages_fetched += 1
        next_page = ((data.get('pagination') or {}).get('nextPage')) if isinstance(data, dict) else None
        next_url = urljoin('https://api.ridibooks.com', next_page) if next_page else None
        if next_url:
            time.sleep(0.2)

    return items


def fetch_novel_bestsellers(session, format_type, order, on_page=None):
    """Fetch all paginated Ridibooks novel bestsellers for lightnovel or webnovel (`serial`)."""
    order_lower = str(order or 'weekly').lower()
    if format_type == 'webnovel':
        if order_lower not in ('weekly', 'monthly'):
            return []
        path_kind = 'serial'
    else:
        format_type = 'lightnovel'
        if order_lower not in ('weekly', 'monthly', 'steady'):
            order_lower = 'weekly'
        path_kind = 'lightnovel'

    items = []
    seen_ids = set()
    for page in range(1, MAX_PAGES + 1):
        if on_page:
            on_page(page)
        url = f'https://ridibooks.com/bestsellers/{path_kind}?page={page}&order={order_lower}'
        resp = _get_json_or_html(session, url)
        next_data = _extract_next_data(resp.text)
        if not next_data:
            break
        queries = (((next_data.get('props') or {}).get('pageProps') or {}).get('dehydratedState') or {}).get('queries') or []
        bs_data = None
        for q in queries:
            state_data = ((q.get('state') or {}).get('data')) if isinstance(q, dict) else None
            if isinstance(state_data, dict) and isinstance(state_data.get('bestsellers'), dict):
                if 'items' in state_data['bestsellers']:
                    bs_data = state_data['bestsellers']
                    break
        if not bs_data:
            break
        page_items = bs_data.get('items') or []
        if not page_items:
            break
        for raw_entry in page_items:
            book = raw_entry.get('book') if isinstance(raw_entry, dict) else None
            rank = len(items) + 1
            norm = _normalize_novel_book(book, rank, format_type)
            if not norm:
                continue
            dedupe_key = norm['series_id'] or norm['ridi_book_id'] or normalize_match_title(norm['series_title'], compact=True)
            if dedupe_key in seen_ids:
                continue
            seen_ids.add(dedupe_key)
            items.append(norm)
            if len(items) >= MAX_ITEMS_PER_DATASET:
                break
        total_count = int(bs_data.get('totalItemCount') or 0)
        if len(items) >= MAX_ITEMS_PER_DATASET or (total_count > 0 and page * len(page_items) >= total_count):
            break
        time.sleep(0.2)
    return items


def _read_db_snapshot():
    try:
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT `key`, `value` FROM settings WHERE `key` = ? OR `key` LIKE ?',
                (SNAPSHOT_SETTINGS_KEY, SNAPSHOT_PART_PREFIX + '%'),
            )
            values = {row['key']: row['value'] for row in cursor.fetchall()}
        parsed = json.loads(values.get(SNAPSHOT_SETTINGS_KEY) or 'null')
        if isinstance(parsed, dict) and 'parts' in parsed:
            parsed = json.loads(''.join(
                values[f'{SNAPSHOT_PART_PREFIX}{index}'] for index in range(parsed['parts'])
            ))
        return parsed if isinstance(parsed, dict) and isinstance(parsed.get('datasets'), dict) else None
    except Exception as error:
        logger.warning('[Top100] Failed to read snapshot from DB: %s', error)
        return None


def _write_db_snapshot(snapshot):
    # MariaDB stores settings.value as TEXT, which is limited to 65,535 bytes.
    serialized = json.dumps(snapshot, ensure_ascii=False)
    parts = [
        (f'{SNAPSHOT_PART_PREFIX}{offset // SNAPSHOT_PART_SIZE}', serialized[offset:offset + SNAPSHOT_PART_SIZE])
        for offset in range(0, len(serialized), SNAPSHOT_PART_SIZE)
    ]
    with database.connection('general') as conn:
        try:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM settings WHERE `key` LIKE ?', (SNAPSHOT_PART_PREFIX + '%',))
            cursor.executemany('INSERT INTO settings (`key`, `value`) VALUES (?, ?)', parts)
            cursor.execute(
                'INSERT OR REPLACE INTO settings (`key`, `value`) VALUES (?, ?)',
                (SNAPSHOT_SETTINGS_KEY, json.dumps({'parts': len(parts)})),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _load_cached_snapshot():
    cached = redis_get(REDIS_SNAPSHOT_KEY)
    if cached:
        try:
            snapshot = json.loads(cached)
            if isinstance(snapshot, dict) and isinstance(snapshot.get('datasets'), dict):
                return snapshot
        except (ValueError, TypeError):
            pass
    return _read_db_snapshot()


def _publish_progress(**progress):
    global _local_progress
    _local_progress = progress
    redis_set(REDIS_PROGRESS_KEY, json.dumps(progress), ex=PROGRESS_TTL)


def collection_progress():
    cached = redis_get(REDIS_PROGRESS_KEY)
    progress = json.loads(cached) if cached else _local_progress
    if progress['status'] == 'running' and not (_collect_lock.locked() or redis_get(REDIS_LOCK_KEY)):
        return {**progress, 'status': 'failed'}
    return progress


def collect_daily_snapshot(*, force=False, now=None, background=False):
    """Collect the shared comics and novel snapshot once per day or on request."""
    today = _today_str(now)
    existing = _load_cached_snapshot()
    if not force and existing and existing.get('snapshot_date') == today:
        return existing
    if not _collect_lock.acquire(blocking=False):
        return existing
    try:
        token = redis_acquire_lock(REDIS_LOCK_KEY, ttl=COLLECTION_LOCK_TTL)
    except BaseException:
        _collect_lock.release()
        raise
    if not token:
        _collect_lock.release()
        return existing

    def renew_lock():
        if token == 'mock_sqlite_direct_token':
            return
        client = get_redis_client()
        if not client or not client.eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('EXPIRE', KEYS[1], ARGV[2]) end return 0",
            1, make_key(REDIS_LOCK_KEY), token, COLLECTION_LOCK_TTL,
        ):
            raise RuntimeError('TOP 100 collection lock expired')

    def run():
        global _local_retry_after
        total = len(COLLECTION_TARGETS)
        completed = 0
        failures = 0
        try:
            datasets = dict((existing or {}).get('datasets') or {})
            with requests.Session() as session:
                for category, period in COLLECTION_TARGETS:
                    key = f'{category}:{period}'

                    def on_page(page):
                        renew_lock()
                        _publish_progress(status='running', completed=completed, total=total,
                                          category=category, period=period, page=page)

                    try:
                        if category == 'comics':
                            fetched = fetch_comics_bestsellers(session, period, on_page)
                        else:
                            fetched = fetch_novel_bestsellers(session, category, period, on_page)
                        if not fetched:
                            raise RuntimeError('Ridibooks returned an empty ranking')
                        datasets[key] = fetched
                    except Exception as error:
                        failures += 1
                        logger.warning('[Top100] Failed collecting %s: %s', key, error)
                    completed += 1

            if failures == total:
                raise RuntimeError('No Ridibooks rankings could be collected')
            renew_lock()
            _publish_progress(status='running', completed=completed, total=total, saving=True)
            snapshot = {
                'snapshot_date': today,
                'collected_at': datetime.now(_current_tz()).isoformat(timespec='seconds'),
                'datasets': datasets,
            }
            _write_db_snapshot(snapshot)
            redis_set(REDIS_SNAPSHOT_KEY, json.dumps(snapshot, ensure_ascii=False), ex=86400)
            _publish_progress(status='partial' if failures else 'completed', completed=completed,
                              total=total, failures=failures)
            logger.info('[Top100] Daily snapshot updated for %s (%d datasets)', today, len(datasets))
            return snapshot
        except Exception:
            _local_retry_after = time.monotonic() + 120
            _publish_progress(status='failed', completed=completed, total=total)
            logger.exception('[Top100] Snapshot collection failed')
            if not background:
                raise
        finally:
            redis_release_lock(REDIS_LOCK_KEY, token)
            _collect_lock.release()

    _publish_progress(status='running', completed=0, total=len(COLLECTION_TARGETS))
    if background:
        try:
            threading.Thread(target=run, name='ridibooks-top100', daemon=True).start()
        except Exception:
            _publish_progress(status='failed', completed=0, total=len(COLLECTION_TARGETS))
            redis_release_lock(REDIS_LOCK_KEY, token)
            _collect_lock.release()
            raise
        return existing
    return run()


def ensure_today_snapshot():
    existing = _load_cached_snapshot()
    if existing and existing.get('snapshot_date') == _today_str():
        return existing, False
    if time.monotonic() >= _local_retry_after and collection_progress()['status'] != 'running':
        collect_daily_snapshot(background=True)
    return existing, collection_progress()['status'] == 'running'


def _build_accessible_series_index(user_id, *, formats, db_type='general', content_rating_max=18):
    """Build ISBN + normalized-title lookup tables for series the user is permitted to see."""
    keywords = ContentRatingService.get_adult_keywords()
    exact_map = {}
    compact_map = {}
    isbn_map = {}

    kind_to_format = {FORMAT_LIBRARY_KIND[format_type]: format_type for format_type in formats}
    kind_placeholders = ', '.join('?' for _ in kind_to_format)
    db_types = ['adult'] if db_type == 'adult' else ['general']
    for target_db in db_types:
        excluded = excluded_terms(target_db)
        with database.connection(target_db) as conn:
            cursor = conn.cursor()
            # Rank links use the same library grants as the regular list and detail, including for administrators.
            perm_clause, perm_params = build_library_permission_clause(user_id, alias='b')
            cursor.execute(
                f'''SELECT b.id, b.library_id, b.title, b.metadata_title, b.series_name,
                    b.series_alias, b.localized_series, b.title_alias,
                    b.author, b.cover_artist, b.publisher, b.genre, b.tags,
                    b.file_format, b.document_volume_index, b.document_number,
                    b.cover_image, b.cover_updated_at, b.release_date, b.isbn,
                    b.score, b.summary, b.publication_status, b.books_lv, l.content_kind
                    FROM books b
                    JOIN libraries l ON l.id = b.library_id
                    WHERE COALESCE(b.is_deleted, 0) = 0
                      AND COALESCE(l.pending_delete, 0) = 0
                      AND l.content_kind IN ({kind_placeholders})
                    {perm_clause}''',
                (*kind_to_format, *perm_params),
            )
            grouped = {}
            for row in cursor.fetchall():
                item = dict(row)
                scope_key = (target_db, item['library_id'], item.get('series_name') or item.get('title') or str(item['id']))
                grouped.setdefault(scope_key, []).append(item)

        for scope_key, rows in grouped.items():
            max_age = max(
                ContentRatingService.compute_effective_level(
                    r.get('books_lv'),
                    r.get('genre'),
                    r.get('tags'),
                    adult_keywords=keywords,
                )
                for r in rows
            )
            if max_age > int(content_rating_max):
                continue

            cover = select_series_cover_row(rows) or _ordered_volume_rows(rows)[0][2]
            series_name = cover.get('series_name') or cover.get('title') or ''
            display_title = cover.get('series_alias') or cover.get('series_name') or cover.get('title') or ''
            genres = sorted({
                name for r in rows for name in tokens(r.get('genre'))
                if name.casefold() not in excluded['genre']
            })
            tags = sorted({
                name for r in rows for name in tokens(r.get('tags'))
                if name.casefold() not in excluded['tags']
            })
            local_year = next(
                (
                    m.group(0)
                    for _, _, r in _ordered_volume_rows(rows)
                    if (m := re.search(r'\b(?:19|20)\d{2}\b', str(r.get('release_date') or '')))
                ),
                '',
            )
            local_score = max((float(r.get('score') or 0) for r in rows), default=0.0)
            local_status = next((str(r.get('publication_status') or '').strip() for r in rows if r.get('publication_status')), '')
            local_summary = next((str(r.get('summary') or '').strip() for r in rows if r.get('summary') and str(r.get('summary')).strip() != '-'), '')

            entry = {
                'series_uid': f"{target_db}:{scope_key[1]}:{scope_key[2]}",
                'id': cover['id'],
                'db_type': target_db,
                'library_id': scope_key[1],
                'series_name': series_name,
                'display_title': display_title,
                'author': next((str(r.get('author') or '').strip() for r in rows if r.get('author')), ''),
                'file_format': cover.get('file_format') or '',
                'cover_image': get_cover_image_with_t(cover.get('cover_image'), cover.get('cover_updated_at')),
                'total_volumes': len(rows),
                'genres': genres,
                'tags': tags,
                'release_year': local_year,
                'local_score': round(local_score / 20, 1) if local_score > 5 else round(local_score, 1),
                'publication_status': local_status,
                'summary': local_summary,
            }

            format_type = kind_to_format[cover['content_kind']]
            title_candidates = set()
            for r in rows:
                for col in ('series_name', 'series_alias', 'localized_series', 'title_alias', 'metadata_title', 'title'):
                    val = r.get(col)
                    if val:
                        title_candidates.add(str(val))
                isbn = normalize_isbn(str(r.get('isbn') or '').strip())
                if isbn:
                    isbn_map.setdefault((format_type, isbn), entry)

            for raw in title_candidates:
                ex = normalize_match_title(raw, compact=False)
                if ex:
                    exact_map.setdefault((format_type, ex), entry)
                cp = normalize_match_title(raw, compact=True)
                if len(cp) >= 2:
                    compact_map.setdefault((format_type, cp), entry)

    return exact_map, compact_map, isbn_map


def _match_series(ridi_item, format_type, exact_map, compact_map, isbn_map):
    isbn = ridi_item.get('isbn')
    if isbn and (format_type, isbn) in isbn_map:
        return isbn_map[(format_type, isbn)]
    for candidate in (ridi_item.get('series_title'), ridi_item.get('raw_title')):
        if not candidate:
            continue
        ex = normalize_match_title(candidate, compact=False)
        if ex and (format_type, ex) in exact_map:
            return exact_map[(format_type, ex)]
        cp = normalize_match_title(candidate, compact=True)
        if len(cp) >= 2 and (format_type, cp) in compact_map:
            return compact_map[(format_type, cp)]
    return None


def _normalize_status_key(is_completed, local_status):
    raw = str(local_status or '').strip().lower()
    if any(tok in raw for tok in ('완결', 'completed', 'complete', 'finished', '단편')):
        return 'completed'
    if is_completed:
        return 'completed'
    if any(tok in raw for tok in ('연재', 'ongoing', 'releasing', 'serializing')):
        return 'ongoing'
    return 'ongoing'


def query_top100(
    user_id,
    *,
    db_type='general',
    content_rating_max=18,
    category='comics',
    period='weekly',
    novel_format='all',
    snapshot=None,
):
    """Filter Ridibooks daily snapshot against accessible libraries and re-rank contiguously (#1..#100)."""
    category = 'novel' if str(category).lower() == 'novel' else 'comics'
    period = str(period or 'weekly').lower()
    if period not in ('weekly', 'monthly', 'steady'):
        period = 'weekly'
    novel_format = str(novel_format or 'all').lower()
    if novel_format not in ('all', 'lightnovel', 'webnovel'):
        novel_format = 'all'

    refreshing = False
    if snapshot is None:
        snapshot, refreshing = ensure_today_snapshot()
    datasets = (snapshot or {}).get('datasets') or {}

    if category == 'comics':
        raw_items = list(datasets.get(f'comics:{period}') or [])
    else:
        if novel_format == 'lightnovel':
            raw_items = list(datasets.get(f'lightnovel:{period}') or [])
        elif novel_format == 'webnovel':
            effective_period = 'weekly' if period == 'steady' else period
            raw_items = list(datasets.get(f'webnovel:{effective_period}') or [])
        else:
            ln_items = list(datasets.get(f'lightnovel:{period}') or [])
            wn_items = list(datasets.get(f'webnovel:{period}') or []) if period != 'steady' else []
            # Interleave by Ridibooks source rank cleanly while preserving relative order within each format
            combined = sorted(
                [(int(it.get('source_rank') or 9999), 0, idx, it) for idx, it in enumerate(ln_items)]
                + [(int(it.get('source_rank') or 9999), 1, idx, it) for idx, it in enumerate(wn_items)],
                key=lambda row: (row[0], row[1], row[2]),
            )
            raw_items = [row[3] for row in combined]

    formats = ('comics',) if category == 'comics' else (
        ('lightnovel', 'webnovel') if novel_format == 'all' else (novel_format,)
    )
    exact_map, compact_map, isbn_map = _build_accessible_series_index(
        user_id,
        formats=formats,
        db_type=db_type,
        content_rating_max=content_rating_max,
    )

    matched_items = []
    seen_series_uids = set()
    genres_set = set()
    tags_set = set()
    years_set = set()

    for ridi in raw_items:
        format_type = ridi.get('format_type') or (formats[0] if len(formats) == 1 else None)
        if format_type not in formats:
            continue
        local = _match_series(ridi, format_type, exact_map, compact_map, isbn_map)
        if not local:
            continue
        uid = local['series_uid']
        if uid in seen_series_uids:
            continue
        seen_series_uids.add(uid)

        merged_genres = list(local['genres']) or list(ridi.get('genres') or [])
        merged_tags = list(local['tags'])
        year = local['release_year'] or ridi.get('release_year') or ''
        status_key = _normalize_status_key(ridi.get('is_completed'), local.get('publication_status'))
        total_count = int(ridi.get('total_count') or local.get('total_volumes') or 0)
        unit = ridi.get('unit') or ('화' if ridi.get('format_type') == 'webnovel' else '권')
        rating = float(ridi.get('ridi_rating') or local.get('local_score') or 0.0)
        description = _plain_description(local.get('summary')) or _plain_description(ridi.get('description'))

        for g in merged_genres:
            genres_set.add(g)
        for t in merged_tags:
            tags_set.add(t)
        if year:
            years_set.add(year)

        rank = len(matched_items) + 1
        matched_items.append({
            'rank': rank,
            'source_rank': ridi.get('source_rank'),
            'id': local['id'],
            'db_type': local['db_type'],
            'library_id': local['library_id'],
            'series_name': local['series_name'],
            'display_title': local['display_title'],
            'author': local['author'] or ', '.join(ridi.get('authors') or []),
            'cover_image': local['cover_image'],
            'file_format': local['file_format'],
            'format_type': format_type,
            'rating': rating,
            'rating_count': int(ridi.get('rating_count') or 0),
            'release_year': year,
            'total_count': total_count,
            'unit': unit,
            'status': status_key,
            'genres': merged_genres,
            'tags': merged_tags,
            'description': description,
        })
        if len(matched_items) >= TOP_LIMIT:
            break

    return {
        'success': True,
        'category': category,
        'period': period,
        'format': novel_format,
        'snapshot_date': (snapshot or {}).get('snapshot_date') or '',
        'collected_at': (snapshot or {}).get('collected_at') or '',
        'refreshing': refreshing,
        'items': matched_items,
        'facets': {
            'genres': sorted(genres_set),
            'tags': sorted(tags_set),
            'years': sorted(years_set, reverse=True),
        },
    }
