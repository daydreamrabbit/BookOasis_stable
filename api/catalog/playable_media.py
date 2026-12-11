"""Translate the native PostgreSQL media catalog to the existing player responses."""
from flask import Response, jsonify, request, session

from repositories.catalog import playable_media_repository as catalog
from utils.http_errors import request_rejection


def title_name(row):
    return "" if row["hide_title"] else (row["title_alias"] or row["title"])


def cover_url(row):
    route = "audiobooks" if row["media_type"] == "audiobook" else "videos"
    return f"/api/media/{route}/{row['id']}/cover"


def series_card(row):
    name = title_name(row)
    media_type = row["media_type"]
    return {
        "id": row["id"], "representative_book_id": row["id"], "library_id": row["library_id"],
        "series_name": name, "title": name, "display_name": name, "hide_title": int(row["hide_title"]),
        "author": row["author"], "publisher": row["publisher"], "genres": row["genres"],
        "file_format": media_type, "series_book_count": 1, "book_count": 1,
        "cover_image": cover_url(row), "cover_url": cover_url(row), "is_favorite": int(row["is_favorite"]),
        "is_completed": int(bool(row["is_completed"])), "created_at": row["created_at"].isoformat(),
        "total_tracks": row["part_count"] if media_type == "audiobook" else 0,
        "total_episodes": row["part_count"] if media_type == "video" else 0,
        "total_duration": row["total_duration"],
    }


def series_metadata(row):
    audio = row["media_type"] == "audiobook"
    part_key = "current_track_id" if audio else "current_episode_id"
    return {
        **series_card(row), "series_alias": "",
        "web_id": row["web_id"] or "", "code": row["code"] or "", "ratings": row["ratings"] or 0,
        "summary": row["description"] or row["author_intro"] or "",
        "poster": cover_url(row) if not audio else None,
        "folder_name": "" if row["hide_title"] else (row["folder_name"] or ""),
        "premiered": row["premiered"], "file_type": row["file_type"] or "multi",
        "metadata_locked": int(row["metadata_locked"]), "is_music": row["kind_code"] == "music",
        part_key: row["current_part_id"], "current_time": row["current_seconds"] or 0,
        "total_progress_pct": row["progress_percent"] or 0, "playback_rate": row["playback_rate"] or 1,
    }


def series_parts(row, parts):
    audio = row["media_type"] == "audiobook"
    title_key = "audiobook_id" if audio else "video_id"
    part_key = "track" if audio else "episode"
    prefix = "audiobooks" if audio else "videos"
    result = []
    for part in parts:
        ordinal = part["position"] + 1
        duration = part["duration_seconds"] or 0
        filename = part["filename"].replace("\\", "/").rsplit("/", 1)[-1]
        title = "" if row["hide_title"] else (part["title"] or filename)
        completed = int(bool(row["is_completed"] or part["is_completed"]))
        percent = 100.0 if row["is_completed"] else (part["progress_percent"] or 0)
        result.append({
            "id": part["id"], title_key: row["id"], "title": title,
            "filename": "" if row["hide_title"] else filename, "artist": part["artist"],
            f"{part_key}_number": ordinal, f"{part_key}_code": part["part_code"] or str(ordinal),
            "file_format": part["format"] or ("mp3" if audio else "mp4"),
            "duration": duration, "time_str": f"{int(duration // 60):02d}:{int(duration % 60):02d}" if duration else "-",
            "total_pages": max(1, int(duration // 60)), "file_size": part["file_size"] or 0,
            "current_time": part["current_seconds"] or 0, "is_completed": completed,
            f"{part_key}_progress_pct": percent, f"is_{part_key}_completed": completed,
            "is_favorite": int(row["is_favorite"]), "cover_image": cover_url(row),
            "has_subtitle": part["has_subtitle"], "width": part["width"], "height": part["height"],
            "subtitle_path": (f"/api/media/{prefix}/{row['id']}/episodes/{part['id']}/subtitle"
                              if part["has_subtitle"] else None),
        })
    return result


def playback_rejection(media_type):
    key = "header.library_access_denied_video" if media_type == "video" else "api.media_progress.forbidden"
    return request_rejection(403, f"{media_type}_access_forbidden", key)


def private(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add("Cookie")
    return response


def cover_response(media_type, item_id):
    from api.helpers.validation import parse_media_id
    from api.stream import _build_fallback_svg

    valid_id = parse_media_id(item_id)
    row = catalog.get_title(session.get("user_id"), media_type, item_id=valid_id) if valid_id else None
    if row is None:
        return playback_rejection(media_type)
    return private(Response(
        _build_fallback_svg(title_name(row), file_format=media_type, seed=str(item_id)),
        mimetype="image/svg+xml",
    ))


def current_progress(row):
    if row["is_completed"] is None:
        return None
    key = "current_track_id" if row["media_type"] == "audiobook" else "current_episode_id"
    return {
        key: row["current_part_id"], "current_time": row["current_seconds"] or 0,
        "total_progress_pct": row["progress_percent"] or 0, "playback_rate": row["playback_rate"] or 1,
        "is_completed": int(row["is_completed"]),
    }



def playback_progress(media_type, item_id, measure=None):
    from api.helpers.validation import parse_media_id
    from api.media_progress import MediaProgress, ProgressInputError
    from api.query_errors import query_failure

    user_id = session['user_id']
    try:
        if parse_media_id(item_id) is None:
            return playback_rejection(media_type)
        if request.method != 'POST':
            row = catalog.get_title(user_id, media_type, item_id=item_id)
            return jsonify(success=True, progress=current_progress(row)) if row else playback_rejection(media_type)
        prefix = 'track' if media_type == 'audiobook' else 'episode'
        update = MediaProgress.read(f'current_{prefix}_id')
        result = catalog.save_progress(user_id, media_type, item_id, update, measure(update) if measure else None)
        if result is None:
            return playback_rejection(media_type)
        percent, completed = result
        return jsonify({
            'success': True, f'{prefix}_id': update.part_id,
            f'{prefix}_progress_pct': percent, f'{prefix}_is_completed': completed,
        })
    except ProgressInputError as error:
        reason = str(error)
        return request_rejection(400, f'media_progress_{reason}', f'api.media_progress.{reason}')
    except Exception as error:
        return query_failure(error)
