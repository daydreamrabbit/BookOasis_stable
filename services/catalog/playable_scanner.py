"""Discover locally mounted audiobook albums and video courses."""

import math
import os
from pathlib import Path
from tempfile import TemporaryFile

from repositories.catalog import playable_scan_repository as storage
from repositories.catalog.settings_repository import SettingsRepository
from services.audiobook_scanner import (
    AUDIO_EXTENSIONS, get_audio_duration_and_size, music_title_from_filename, natural_sort_key,
)
from services.video_scanner import (
    VIDEO_EXTENSIONS, _find_sidecar_subtitle, _probe_video_info, is_browser_compatible,
)
from tools.scanner.ignore_filter import IgnoreFilter


def _valid_duration(duration):
    return duration if math.isfinite(duration) and duration >= 0 else 0.0


def _probe(path, file_size, media_type):
    if media_type == "audiobook":
        duration, _ = get_audio_duration_and_size(str(path), file_size=file_size)
        title, artist = music_title_from_filename(path.name)
        return {
            "title": title, "artist": artist, "duration_seconds": _valid_duration(duration),
            "width": None, "height": None, "needs_transcode": None, "container_verified": None,
        }
    duration, width, height, video_codec, audio_codec, container = _probe_video_info(str(path))
    return {
        "title": path.stem, "artist": None, "duration_seconds": _valid_duration(duration),
        "width": width or None, "height": height or None, "container_verified": bool(container),
        "needs_transcode": not is_browser_compatible(str(path), video_codec, audio_codec, container),
    }


def _folder_parts(root, files, previous, media_type, check_lease):
    for position, path in enumerate(sorted(files, key=lambda value: natural_sort_key(value.name))):
        check_lease()
        relative_path = path.relative_to(root).as_posix()
        info = path.stat()
        old = previous.get(relative_path)
        if old is None or (old["file_mtime"], old["file_size"]) != (info.st_mtime, info.st_size):
            old = _probe(path, info.st_size, media_type)
        subtitle_path = None
        if media_type == "video":
            subtitle = _find_sidecar_subtitle(str(path))
            if subtitle:
                candidate = Path(subtitle)
                if not candidate.is_symlink():
                    path_under_root = candidate.resolve(strict=True)
                    if path_under_root.is_relative_to(root) and path_under_root.is_file():
                        subtitle_path = path_under_root.relative_to(root).as_posix()
        yield {
            **old, "relative_path": relative_path, "position": position, "filename": path.name,
            "format": path.suffix[1:].lower(), "file_mtime": info.st_mtime,
            "file_size": info.st_size, "subtitle_path": subtitle_path,
        }


def _missing(root, relative_path, extensions, *, directory):
    try:
        path = root / relative_path
        if path.is_symlink():
            return False
        actual = path.resolve(strict=True)
        if not actual.is_relative_to(root):
            return False
        if not directory:
            return not actual.is_file()
        if not actual.is_dir():
            return True
        with os.scandir(actual) as entries:
            return not any(
                entry.name.lower().endswith(extensions) and entry.is_file(follow_symlinks=False)
                for entry in entries
            )
    except (FileNotFoundError, NotADirectoryError):
        return True


def scan_source(job, source, root, shutdown_requested):
    from services.catalog.book_scanner import _local_folders, _renewing_lease

    media_type = source["media_type"]
    extensions = AUDIO_EXTENSIONS if media_type == "audiobook" else VIDEO_EXTENSIONS
    scope = {
        "job_id": job["id"], "worker_token": job["worker_token"], "library_id": job["library_id"],
        "source_id": job["source_id"], "source_revision": source["revision"], "media_type": media_type,
    }
    ignore = IgnoreFilter(SettingsRepository.get_value("SCAN_IGNORE_PATTERNS"))
    original = root.stat()

    def root_is_available():
        check_lease()
        current = root.stat()
        return (original.st_dev, original.st_ino) == (current.st_dev, current.st_ino)

    with TemporaryFile(mode="w+t", encoding="ascii") as observed, _renewing_lease(job, shutdown_requested) as check_lease:
        for directory, files in _local_folders(root, ignore, check_lease):
            media = [path for name, path in files.items() if name.lower().endswith(extensions)]
            if not media:
                continue
            relative = directory.relative_to(root).as_posix()
            previous = storage.previous_parts(scope, relative) if source["book_count"] and not job["args"].get("force") else {}
            parts = list(_folder_parts(root, media, previous, media_type, check_lease))
            item, part_ids = storage.save_folder(scope, relative_folder=relative, name=directory.name, parts=parts)
            observed.write(f"{item}\t0\n")
            observed.writelines(f"{item}\t{part_id}\n" for part_id in part_ids)
        check_lease()
        return storage.finish_scan(
            scope, observed=observed, previous_count=source["book_count"],
            root_is_available=root_is_available,
            is_missing=lambda path, directory: _missing(root, path, extensions, directory=directory),
        )
