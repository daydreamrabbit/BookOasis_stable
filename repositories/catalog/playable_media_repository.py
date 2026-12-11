"""Authorized local audiobook and course reads in the clean PostgreSQL catalog."""
from pathlib import Path

from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection
from services.catalog.book_files import resolve_local_book_path


_MEDIA = {"audiobook", "video"}
_VISIBLE = _ACCESSIBLE_LIBRARIES + """
, visible_media AS (
    SELECT item.id, item.library_id, item.media_type, item.created_at, item.updated_at,
           item.title, item.title_alias, item.description, item.metadata_locked,
           source.source_type, source.root_path AS source_root, library.is_remote,
           available.kind_code, available.hide_title, available.hide_cover,
           audio.author, audio.publisher, audio.code, audio.ratings, audio.author_intro, audio.file_type,
           COALESCE(audio.web_id, video.web_id) AS web_id,
           COALESCE(audio.folder_name, video.folder_name) AS folder_name,
           COALESCE(audio.premiered, video.premiered) AS premiered, video.genres,
           current_part.id AS current_part_id,
           CASE WHEN current_part.id IS NOT NULL OR progress.current_part_id IS NULL
                THEN progress.current_seconds END AS current_seconds,
           progress.playback_rate,
           progress.progress_percent, progress.is_completed, progress.last_activity_at,
           EXISTS (SELECT 1 FROM user_favorites AS favorite
                   WHERE favorite.item_id = item.id AND favorite.user_id = %(user_id)s) AS is_favorite
    FROM accessible_libraries AS available
    JOIN libraries AS library ON library.id = available.id
    JOIN catalog_items AS item ON item.library_id = available.id
    JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
    LEFT JOIN audiobook_details AS audio ON audio.item_id = item.id
    LEFT JOIN video_details AS video ON video.item_id = item.id
    LEFT JOIN user_item_progress AS progress ON progress.item_id = item.id AND progress.user_id = %(user_id)s
    LEFT JOIN media_parts AS current_part ON current_part.id = progress.current_part_id
          AND current_part.item_id = item.id AND current_part.unavailable_at IS NULL
    WHERE item.deleted_at IS NULL AND source.enabled
      AND COALESCE(item.rating_level, 0) <= available.content_rating_max
      AND (audio.item_id IS NOT NULL OR video.item_id IS NOT NULL)
      AND (%(item_id)s::bigint IS NULL OR item.id = %(item_id)s)
      AND (%(section_id)s::bigint IS NULL OR available.section_id = %(section_id)s)
)
"""
_PART_SUMMARY = """
    SELECT count(*) AS part_count, COALESCE(sum(duration_seconds), 0) AS total_duration
    FROM media_parts WHERE item_id = media.id AND unavailable_at IS NULL
"""
_MATCH = """
    WHERE %(search)s = '' OR strpos(
        lower(concat_ws(' ', CASE WHEN media.hide_title THEN NULL ELSE media.title END,
                        CASE WHEN media.hide_title THEN NULL ELSE media.title_alias END, media.author, media.publisher)),
        lower(%(search)s)
    ) > 0
"""
_SORT = {
    "asc": "lower(COALESCE(NULLIF(media.title_alias, ''), media.title)), media.id",
    "desc": "lower(COALESCE(NULLIF(media.title_alias, ''), media.title)) DESC, media.id",
    "newest": "media.created_at DESC, media.id",
    "oldest": "media.created_at, media.id",
}


def _params(user_id, media_type, library_id=None, item_id=None, *, section_id=None):
    if media_type not in _MEDIA:
        raise ValueError("unsupported playback media type")
    return {
        "user_id": user_id, "media_type": media_type, "is_adult": False,
        "library_id": library_id, "item_id": item_id, "section_id": section_id,
    }


def allows_library(user_id, media_type, library_id):
    with connection() as conn:
        return conn.execute(
            _ACCESSIBLE_LIBRARIES + "SELECT id FROM accessible_libraries",
            _params(user_id, media_type, library_id),
        ).fetchone() is not None


def list_titles(user_id, media_type, library_id, *, search="", sort="asc", page=1, limit=30, section_id=None):
    if not 1 <= page <= 2**31 - 1 or (limit is not None and not 1 <= limit <= 120):
        raise ValueError("invalid media page or limit")
    if sort not in _SORT or len(search) > 1024 or "\x00" in search:
        raise ValueError("invalid media sort or search")
    params = _params(user_id, media_type, library_id, section_id=section_id)
    params.update(search=search, window=None if limit is None else limit + 1, offset=(page - 1) * (limit or 0))
    with connection() as conn:
        rows = conn.execute(
            _VISIBLE + f"""
            , media_page AS MATERIALIZED (
                SELECT media.* FROM visible_media AS media
                {_MATCH} ORDER BY {_SORT[sort]} LIMIT %(window)s OFFSET %(offset)s
            )
            SELECT media.*, stats.part_count, stats.total_duration
            FROM media_page AS media CROSS JOIN LATERAL ({_PART_SUMMARY}) AS stats
            ORDER BY {_SORT[sort]}
            """,
            params,
        ).fetchall()
    return rows[:limit], limit is not None and len(rows) > limit


def iter_titles(user_id, media_type, library_id, *, section_id=None, favorite_only=False):
    """Stream accessible playable titles without buffering the entire library."""
    params = _params(user_id, media_type, library_id, section_id=section_id)
    params["favorite_only"] = favorite_only
    with connection() as conn, conn.cursor(name="kiwiki_full_playable_list") as rows:
        rows.itersize = 128
        rows.execute(
            _VISIBLE + f"""
            SELECT media.*, stats.part_count, stats.total_duration
            FROM visible_media AS media CROSS JOIN LATERAL ({_PART_SUMMARY}) AS stats
            WHERE NOT %(favorite_only)s OR media.is_favorite
            ORDER BY {_SORT["asc"]}
            """,
            params,
        )
        yield from rows


def title_totals(user_id, media_type, library_id, *, search="", section_id=None):
    if len(search) > 1024 or "\x00" in search:
        raise ValueError("invalid media search")
    with connection() as conn:
        row = conn.execute(
            _VISIBLE + "SELECT count(*) AS total FROM visible_media AS media " + _MATCH,
            {**_params(user_id, media_type, library_id, section_id=section_id), "search": search},
        ).fetchone()
    return {"total_series_count": row["total"], "total_book_count": row["total"]}


def get_title(user_id, media_type, *, item_id=None, library_id=None, name="", section_id=None):
    if item_id is None and not name:
        return None
    if len(name) > 1024 or "\x00" in name:
        raise ValueError("invalid media title")
    with connection() as conn:
        return conn.execute(
            _VISIBLE + f"""
            SELECT media.*, stats.part_count, stats.total_duration
            FROM visible_media AS media CROSS JOIN LATERAL ({_PART_SUMMARY}) AS stats
            WHERE %(item_id)s::bigint IS NOT NULL
               OR (NOT media.hide_title AND (media.title = %(name)s OR media.folder_name = %(name)s))
            ORDER BY media.library_id, media.id LIMIT 1
            """,
            {**_params(user_id, media_type, library_id, item_id, section_id=section_id), "name": name},
        ).fetchone()


def get_parts(user_id, media_type, item_id):
    with connection() as conn:
        return conn.execute(
            _VISIBLE + """
            SELECT part.id, part.position, part.part_code, part.title, part.filename, part.format,
                   part.artist, part.file_size, part.duration_seconds, part.width, part.height,
                   part.subtitle_path IS NOT NULL AS has_subtitle,
                   progress.current_seconds, progress.progress_percent, progress.is_completed
            FROM visible_media AS media JOIN media_parts AS part ON part.item_id = media.id
            LEFT JOIN user_part_progress AS progress
              ON progress.part_id = part.id AND progress.user_id = %(user_id)s
            WHERE part.unavailable_at IS NULL
            ORDER BY part.position, part.id
            """,
            _params(user_id, media_type, item_id),
        ).fetchall()


def get_local_part(user_id, media_type, item_id, part_id):
    params = {**_params(user_id, media_type, item_id), "part_id": part_id}
    with connection() as conn:
        row = conn.execute(
            _VISIBLE + """
            SELECT part.relative_path, part.subtitle_path, part.duration_seconds AS duration,
                   part.needs_transcode, media.source_root
            FROM visible_media AS media JOIN media_parts AS part ON part.item_id = media.id
            WHERE part.id = %(part_id)s AND part.unavailable_at IS NULL
              AND media.source_type = 'local' AND NOT media.is_remote
            """,
            params,
        ).fetchone()
    if row is None:
        return None
    subtitle = row["subtitle_path"]
    return {
        "file_path": resolve_local_book_path(row),
        "subtitle_path": resolve_local_book_path({**row, "relative_path": subtitle})
        if subtitle and Path(subtitle).suffix.lower() in (".smi", ".srt", ".vtt") else None,
        "duration": row["duration"],
        "needs_transcode": row["needs_transcode"],
    }



def save_progress(user_id, media_type, item_id, update, measure=None):
    """Save a playback checkpoint, its part position and listening duration together."""
    from api.media_progress import ProgressInputError, progress_percent, title_progress_percent

    params = _params(user_id, media_type, item_id=item_id)
    with connection() as conn:
        visible = conn.execute(_VISIBLE + """
            SELECT media.id FROM visible_media AS media
            JOIN libraries AS library ON library.id = media.library_id AND library.status = 'active'
            JOIN catalog_items AS item ON item.id = media.id AND item.deleted_at IS NULL
            JOIN library_sources AS source ON source.id = item.source_id AND source.enabled
            FOR SHARE OF library, item, source
        """, params).fetchone()
        if visible is None:
            return None
        parts = conn.execute("""
            SELECT id, duration_seconds AS duration FROM media_parts
            WHERE item_id = %s AND unavailable_at IS NULL ORDER BY position, id
        """, (item_id,)).fetchall()
        preceding = 0
        part = None
        for row in parts:
            if row["id"] == update.part_id:
                part = {**row, "preceding_duration": preceding}
            preceding += row["duration"] or 0
        if part is None and update.part_id is not None:
            raise ProgressInputError("foreign_part")

        complete = bool(update.is_completed)
        total_pct = 100.0 if complete else title_progress_percent(update.current_time, preceding, part)
        part_finished = complete and (media_type == "audiobook" or part is not None)
        part_pct = 100.0 if part_finished else progress_percent(update.current_time, part["duration"] if part else None)
        part_complete = part_pct >= 95.0
        scope = (user_id, item_id)
        inserted = conn.execute("""
            INSERT INTO user_item_progress (user_id, item_id, media_type)
            VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING user_id
        """, (*scope, media_type)).fetchone()
        previous = conn.execute("""
            SELECT current_part_id AS current_track_id, current_seconds AS current_time,
                   extract(epoch FROM clock_timestamp() - updated_at) AS elapsed_seconds
            FROM user_item_progress WHERE user_id = %s AND item_id = %s
            FOR UPDATE
        """, scope).fetchone()
        conn.execute("""
            UPDATE user_item_progress
            SET current_part_id = %s, current_seconds = %s, playback_rate = %s, progress_percent = %s,
                is_completed = %s, last_activity_at = clock_timestamp(), updated_at = clock_timestamp()
            WHERE user_id = %s AND item_id = %s
        """, (update.part_id, update.current_time, update.playback_rate, total_pct, complete, *scope))
        part_updates = []
        if complete and media_type == "audiobook":
            part_updates = [(user_id, row["id"], row["duration"] or 0, 100.0, True) for row in parts]
        elif update.part_id is not None:
            part_updates.append((user_id, update.part_id, update.current_time, part_pct, part_complete))
        if part_updates:
            with conn.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO user_part_progress (user_id, part_id, current_seconds, progress_percent, is_completed)
                    VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id, part_id) DO UPDATE
                    SET current_seconds = EXCLUDED.current_seconds, progress_percent = EXCLUDED.progress_percent,
                        is_completed = EXCLUDED.is_completed, updated_at = clock_timestamp()
                """, part_updates)
        heard = measure(previous if not inserted else None) if measure else None
        if heard:
            day, seconds = heard
            conn.execute("""
                INSERT INTO daily_item_activity (user_id, item_id, media_type, activity_date, listened_seconds)
                VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id, item_id, activity_date) DO UPDATE
                SET listened_seconds = daily_item_activity.listened_seconds + EXCLUDED.listened_seconds
            """, (*scope, media_type, day, seconds))
        return part_pct, int(part_complete)
