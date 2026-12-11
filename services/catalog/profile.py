"""Profile activity and reading rankings for the native PostgreSQL book catalog."""

from collections import defaultdict
from datetime import date
import re

from repositories.catalog import browsing_repository as browsing
from repositories.catalog.connection import connection
from repositories.catalog.settings_repository import SettingsRepository
from services.advanced_search_service import tokens
from services.media_settings_service import _CONFIG, _config
from services.profile_reading_overview import _names, _rank


# Seed from this account's progress and reading activity, then include all
# accessible siblings to apply the same edition-level rating as the catalog.
def _profile_scope(additional_sources=""):
    return f"""
    AND item.id IN (
        WITH touched AS (
            SELECT item_id FROM user_item_progress
            WHERE user_id = %(user_id)s AND media_type = 'book'
              AND (pages_read > 0 OR epub_percent > 0 OR is_completed)
            UNION
            SELECT item_id FROM daily_item_activity
            WHERE user_id = %(user_id)s AND media_type = 'book' AND pages_read > 0
            {additional_sources}
        ), visited AS MATERIALIZED (
            SELECT DISTINCT anchor.library_id, anchor.series_id,
                   CASE WHEN anchor.series_id IS NULL THEN anchor.id END AS standalone_id
            FROM touched
            JOIN catalog_items AS anchor ON anchor.id = touched.item_id
            JOIN accessible_libraries AS allowed ON allowed.id = anchor.library_id
            JOIN library_sources AS source ON source.id = anchor.source_id
                                          AND source.library_id = anchor.library_id
            WHERE anchor.deleted_at IS NULL AND source.enabled AND source.source_type = 'local'
        )
        SELECT standalone_id FROM visited WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id
        FROM visited
        JOIN catalog_items AS sibling ON sibling.series_id = visited.series_id
                                    AND sibling.library_id = visited.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""


def _load_reading_data(user_id, include_adult, year):
    params = browsing._parameters(user_id, "general", None)
    params.update(
        is_adult=None if include_adult else False,
        year_start=date(year, 1, 1),
        next_year=date(year + 1, 1, 1),
    )
    with connection() as conn:
        return conn.execute(
            browsing._catalog_ctes(_profile_scope()) + f"""
            , visible_editions AS ({browsing._VISIBLE_EDITIONS})
            , visible_items AS MATERIALIZED (
                SELECT book_rows.*, edition.representative_book_id,
                       CASE WHEN library.is_adult THEN 'adult' ELSE 'general' END AS db_type
                FROM book_rows
                JOIN visible_editions AS edition ON {browsing._EDITION_JOIN}
                JOIN accessible_libraries AS library ON library.id = book_rows.library_id
            )
            , read_items AS (
                SELECT item.id, item.library_id, item.db_type, item.title, item.title_alias, item.series_name,
                       item.series_alias, item.cover_image, item.cover_updated_at, item.hide_cover,
                       item.hide_title, item.file_format, item.pages_read, item.total_pages, item.is_completed,
                       item.epub_percent, item.last_activity_at, item.author, item.cover_artist, item.publisher,
                       item.genre, item.representative_book_id, representative.cover_image AS representative_cover,
                       representative.cover_updated_at AS representative_cover_updated_at,
                       representative.file_format AS representative_format, representative_detail.release_date
                FROM visible_items AS item
                JOIN visible_items AS representative ON representative.id = item.representative_book_id
                JOIN book_details AS representative_detail ON representative_detail.item_id = representative.id
                WHERE item.pages_read > 0 OR item.epub_percent > 0 OR item.is_completed
            )
            , activity_days AS (
                SELECT activity.activity_date AS date, SUM(activity.pages_read) AS pages_read,
                       SUM(activity.reading_seconds) AS duration_seconds, COUNT(*) AS book_count
                FROM daily_item_activity AS activity
                JOIN visible_items AS item ON item.id = activity.item_id
                WHERE activity.user_id = %(user_id)s AND activity.media_type = 'book' AND activity.pages_read > 0
                GROUP BY activity.activity_date
            )
            SELECT COALESCE((
                SELECT jsonb_agg(item ORDER BY item.last_activity_at DESC NULLS LAST, item.id DESC)
                FROM read_items AS item
            ), '[]'::jsonb) AS read_items, COALESCE((
                SELECT jsonb_agg(day ORDER BY day.date) FROM activity_days AS day
                WHERE day.date >= %(year_start)s AND day.date < %(next_year)s
            ), '[]'::jsonb) AS daily, COALESCE((
                SELECT SUM(day.pages_read) FROM activity_days AS day
            ), 0)::bigint AS pages_read, COALESCE((
                SELECT SUM(day.duration_seconds) FROM activity_days AS day
            ), 0)::bigint AS duration_seconds
            """,
            params,
        ).fetchone()


def _activity_item(row):
    hidden = row["hide_title"]
    return {
        "id": row["id"],
        "title": "" if hidden else row["title"],
        "series_name": "" if hidden else row["series_name"],
        "cover_image": browsing._cover(row, row["db_type"]),
        "file_format": row["file_format"],
        "pages_read": row["pages_read"],
        "total_pages": row["total_pages"],
        "is_completed": int(row["is_completed"]),
        "last_epub_percent": row["epub_percent"],
        "last_read_at": row["last_activity_at"] or "",
        "db_type": row["db_type"],
    }


def _add_ranked(counter, name, kind):
    item = counter.setdefault(name.casefold(), {"name": name, "count": 0, "db_type": kind})
    item["count"] += 1
    return item


def build_profile_reading_overview(rows):
    works, staff, publishers, genres = {}, {}, {}, {}
    config = _config(SettingsRepository.get_values((_CONFIG,))) if any(not row["hide_title"] for row in rows) else {}
    excluded = {name.casefold() for name in tokens(config.get("exclude_genres"))}
    for row in rows:
        if row["hide_title"]:
            continue
        kind = row["db_type"]
        work_id = row["representative_book_id"]
        if work_id not in works:
            cover_row = {
                "id": work_id,
                "hide_cover": row["hide_cover"],
                "cover_image": row["representative_cover"],
                "cover_updated_at": row["representative_cover_updated_at"],
            }
            publication = re.search(r"\b(?:19|20)\d{2}\b", row["release_date"] or "")
            works[work_id] = {
                "id": work_id,
                "name": row["series_alias"] or row["series_name"],
                "series_name": row["series_name"],
                "library_id": row["library_id"],
                "db_type": kind,
                "count": 0,
                "cover_image": browsing._cover(cover_row, kind),
                "file_format": row["representative_format"],
                "publication_year": publication.group(0) if publication else "",
            }
        works[work_id]["count"] += 1

        people = {}
        for role, field in (("글", "author"), ("그림", "cover_artist")):
            for name in _names(row[field]):
                person = people.setdefault(name.casefold(), {"name": name, "roles": set()})
                person["roles"].add(role)
        for person in people.values():
            item = _add_ranked(staff, person["name"], kind)
            item.setdefault("roles", set()).update(person["roles"])
        for name in _names(row["publisher"]):
            _add_ranked(publishers, name, kind)
        for name in _names(row["genre"]):
            if name.casefold() not in excluded:
                _add_ranked(genres, name, kind)

    staff_rows = _rank(staff, 12)
    for item in staff_rows:
        item["roles"] = [role for role in ("글", "그림") if role in item["roles"]]
    genre_rows = _rank(genres, 6)
    total = sum(item["count"] for item in genres.values())
    remainder = total - sum(item["count"] for item in genre_rows)
    if remainder:
        genre_rows.append({"name": "기타", "count": remainder, "is_other": True})
    for item in genre_rows:
        item["percent"] = round(item["count"] * 100 / total, 1)
    return {
        "books": _rank(works, 12),
        "staff": staff_rows,
        "publishers": _rank(publishers, 12),
        "genres": genre_rows,
        "basis": "읽기 시작한 고유 도서 수 · 전체 기간",
    }


def get_profile_reading_statistics(user_id, *, include_adult=False, year=None):
    today = date.today()
    year = year or today.year
    data = _load_reading_data(user_id, include_adult, year)
    read_items = data["read_items"]
    statistics = {
        "year": year,
        "today": today.isoformat(),
        "completed_books": sum(row["is_completed"] or (row["epub_percent"] or 0) >= 99 for row in read_items),
        "started_books": len(read_items),
        "pages_read": data["pages_read"],
        "duration_seconds": data["duration_seconds"],
        "author_count": len({
            author.casefold() for row in read_items if not row["hide_title"] for author in _names(row["author"])
        }),
        "active_days": len(data["daily"]),
        "daily": data["daily"],
        "recent_activity": [_activity_item(row) for row in read_items[:16]],
    }
    return statistics, read_items


_SAVED_ITEMS = """
        UNION
        SELECT item_id FROM user_favorites WHERE user_id = %(user_id)s
        UNION
        SELECT item_id FROM epub_bookmarks WHERE user_id = %(user_id)s
        UNION
        SELECT member.id FROM collections AS collection
        JOIN collection_items AS entry ON entry.collection_id = collection.id
        JOIN catalog_items AS member ON member.id = entry.item_id OR member.series_id = entry.series_id
        WHERE collection.owner_user_id = %(user_id)s
        UNION
        SELECT member.id FROM reader_series_ratings AS rating
        JOIN accessible_libraries AS library ON library.id = rating.library_id
        JOIN catalog_items AS member ON member.library_id = library.id
        LEFT JOIN series ON series.id = member.series_id AND series.library_id = member.library_id
        WHERE %(include_ratings)s AND rating.user_id = %(user_id)s
          AND NOT library.hide_title AND member.deleted_at IS NULL
          AND rating.series_digest = encode(sha256(convert_to(
              '[' || member.library_id::text || ', ' || to_json(COALESCE(series.title, member.title))::text || ']',
              'UTF8')), 'hex')
"""


def get_profile_library(user_id, *, include_adult=False, include_ratings=True, include_history=False):
    """Return private, access-checked saved/read editions for the existing profile tabs."""
    params = browsing._parameters(user_id, 'general', None)
    params.update(is_adult=None if include_adult else False, include_ratings=bool(include_ratings))
    with connection() as conn:
        rows = conn.execute(
            browsing._catalog_ctes(_profile_scope(_SAVED_ITEMS)) + f"""
            , editions AS ({browsing._VISIBLE_EDITIONS})
            SELECT book_rows.*, edition.representative_book_id,
                   CASE WHEN library.is_adult THEN 'adult' ELSE 'general' END AS db_type,
                   detail.release_date, rating.half_steps,
                   EXISTS (SELECT 1 FROM epub_bookmarks AS mark
                           WHERE mark.item_id = book_rows.id AND mark.user_id = %(user_id)s) AS bookmarked,
                   EXISTS (SELECT 1 FROM collections AS collection
                           JOIN collection_items AS entry ON entry.collection_id = collection.id
                           WHERE collection.owner_user_id = %(user_id)s AND
                                 (entry.item_id = book_rows.id OR entry.series_id = book_rows.series_id)) AS collected
            FROM editions AS edition
            JOIN book_rows ON {browsing._EDITION_JOIN}
            JOIN accessible_libraries AS library ON library.id = edition.library_id
            JOIN book_details AS detail ON detail.item_id = book_rows.id
            LEFT JOIN reader_series_ratings AS rating
                ON %(include_ratings)s AND rating.user_id = %(user_id)s AND rating.library_id = edition.library_id
                AND rating.series_digest = encode(sha256(convert_to('[' || edition.library_id::text ||
                    ', ' || to_json(book_rows.series_name)::text || ']', 'UTF8')), 'hex')
            WHERE NOT book_rows.hide_title
            ORDER BY edition.representative_book_id, book_rows.id
            """,
            params,
        ).fetchall()
        history = defaultdict(dict)
        if include_history and rows:
            for entry in conn.execute("""
                SELECT item_id, extract(year FROM activity_date)::int AS year,
                       sum(pages_read) AS pages, sum(reading_seconds)::bigint AS seconds
                FROM daily_item_activity WHERE user_id = %s AND media_type = 'book' AND item_id = ANY(%s)
                GROUP BY item_id, extract(year FROM activity_date)
            """, (user_id, [row['id'] for row in rows])):
                history[entry['item_id']][str(entry['year'])] = (entry['pages'], entry['seconds'])

    config = _config(SettingsRepository.get_values((_CONFIG,))) if rows else {}
    groups = defaultdict(list)
    for row in rows:
        groups[row['representative_book_id']].append(row)
    works, activity = [], []
    for volumes in groups.values():
        first = volumes[0]
        kind = first['db_type']
        started = [row for row in volumes if row['is_completed'] or row['pages_read'] > 0 or (row['epub_percent'] or 0) > 0]
        completed = sum(row['is_completed'] for row in volumes)
        dates = [browsing._date(row['last_activity_at']) for row in started if row['last_activity_at']]
        rating = next((row['half_steps'] / 2 for row in volumes if row['half_steps'] is not None), None)
        cover = next((row for row in volumes if row['cover_image']), first)
        release = next((re.search(r'\b(?:19|20)\d{2}\b', str(row['release_date'])) for row in volumes
                        if row['release_date']), None)
        work = dict(id=cover['id'], db_type=kind, library_id=first['library_id'], series_name=first['series_name'],
                    name=first['series_alias'] or first['series_name'],
                    file_format=cover['file_format'] or '', cover_image=browsing._cover(cover, kind),
                    total=len(volumes), completed=completed, started=len(started),
                    status='completed' if completed == len(volumes) else 'reading' if started else 'planning',
                    rating=rating, favorite=any(row['is_favorite'] for row in volumes),
                    collected=any(row['collected'] for row in volumes), bookmarked=any(row['bookmarked'] for row in volumes),
                    genres=_profile_terms(volumes, 'genre', config, 'exclude_genres'),
                    tags=_profile_terms(volumes, 'tags', config, 'exclude_tags'),
                    last_read_at=max(dates, default=''), release_year=release.group(0) if release else '')
        work.update({field: next((row[field] for row in volumes if row[field]), '')
                     for field in ('author', 'cover_artist', 'publisher')})
        if include_history:
            years = defaultdict(lambda: {'pages': 0, 'seconds': 0})
            for row in volumes:
                for year, (pages, seconds) in history[row['id']].items():
                    years[year]['pages'] += pages
                    years[year]['seconds'] += seconds
            for timestamp in dates:
                years.setdefault(timestamp[:4], {'pages': 0, 'seconds': 0})
            work.update(reading_years=dict(years),
                        duration_seconds=sum(entry['seconds'] for entry in years.values()),
                        pages_read=sum(entry['pages'] for entry in years.values()))
        works.append(work)
        for row in started:
            if row['last_activity_at']:
                activity.append(dict(id=row['id'], db_type=kind, library_id=first['library_id'],
                                     series_name=first['series_name'], name=row['metadata_title'] or row['title'],
                                     cover_image=browsing._cover(row, kind), file_format=row['file_format'] or '',
                                     last_read_at=browsing._date(row['last_activity_at']), pages_read=row['pages_read'],
                                     total_pages=row['total_pages'], percent=row['epub_percent'] or 0,
                                     completed=row['is_completed']))
    activity.sort(key=lambda row: (row['last_read_at'], row['db_type'], row['id']), reverse=True)
    return works, activity, False


def _profile_terms(volumes, key, config, excluded_key):
    excluded = {term.casefold() for term in tokens(config.get(excluded_key))}
    return sorted({term for row in volumes for term in tokens(row[key]) if term.casefold() not in excluded})
