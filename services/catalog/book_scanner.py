"""Consume native PostgreSQL jobs for local, mounted book sources."""

from argparse import ArgumentParser
from contextlib import contextmanager
from itertools import islice
import os
from pathlib import Path, PurePosixPath
import stat
from tempfile import TemporaryFile
from threading import Event, Thread
from zipfile import BadZipFile, ZipFile

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from repositories.catalog.book_ingest_repository import (
    BookIngestLeaseLost,
    BookIngestRepository,
    BookIngestScopeUnavailable,
    ScannedBook,
)
from repositories.catalog.connection import close_pool, connection
from repositories.catalog.job_repository import JobRepository
from repositories.catalog.settings_repository import SettingsRepository
from services.scan_cancellation import ScanCancelledError
from tools.scanner.ignore_filter import IGNORE_FILE_NAMES, IgnoreFilter
from tools.scanner.metadata import merge_local_metadata, parse_comicinfo_from_cbz, parse_embedded_metadata
from tools.scanner.tasks import IMGDIR_VIRTUAL_FILENAME, SUPPORTED_FORMATS, SUPPORTED_IMAGE_FORMATS, _normalize_series_text
from utils.folder_sidecar import page_image_files
from utils.series_paths import comparison_dir_for_book, title_for_format_folder


_FOLDER_BATCH_SIZE = 200
_HEARTBEAT_SECONDS = 15


def _active_source(job):
    with connection() as conn:
        return conn.execute(
            """
            SELECT source.root_path, source.revision, library.is_adult, library.media_type,
                   (SELECT count(*) FROM catalog_items AS item
                    WHERE item.source_id = source.id AND item.deleted_at IS NULL) AS book_count
            FROM public.library_sources AS source
            JOIN public.libraries AS library ON library.id = source.library_id
            WHERE source.id = %s AND library.id = %s
              AND source.enabled AND source.source_type = 'local'
              AND library.status = 'active' AND NOT library.is_remote
            """,
            (job["source_id"], job["library_id"]),
        ).fetchone()


def _allowed_source(source, allowed_roots):
    if source is None:
        raise BookIngestScopeUnavailable("The scan source is unavailable")
    path = Path(source["root_path"])
    if not path.is_absolute():
        raise BookIngestScopeUnavailable("The source path must be absolute")
    root = path.resolve(strict=True)
    if not root.is_dir() or not any(root.is_relative_to(parent) for parent in allowed_roots):
        raise BookIngestScopeUnavailable("The scan source is outside the book mounts")
    return root


def _is_link(path):
    junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (junction is not None and junction())


def _contained_file(directory, filename, root):
    candidate = directory / filename
    if _is_link(candidate):
        return None
    resolved = candidate.resolve(strict=True)
    if resolved.is_relative_to(root) and stat.S_ISREG(resolved.stat().st_mode):
        return resolved
    return None


def _local_folders(root, ignore, check_lease):
    def on_error(error):
        raise error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=on_error):
        check_lease()
        current = Path(directory)
        for name in IGNORE_FILE_NAMES:
            candidate = current / name
            if not _is_link(candidate) and candidate.is_file():
                ignore.load_ignore_file(candidate, base_dir=current)
        dirs[:] = sorted(name for name in dirs if not ignore.should_ignore_dir(name, parent_path=current)
                         and not _is_link(current / name)
                         and (current / name).resolve(strict=True).is_relative_to(root))
        children = {
            name: _contained_file(current, name, root) for name in files
            if not ignore.should_ignore_file(name, parent_path=current)
        }
        yield current, {name: path for name, path in children.items() if path is not None}


def _make_book(path, relative, series_title, kind, pages, marker_meta, *, name=None):
    filename = name or path.stem
    first_title = title_for_format_folder(series_title, kind, marker_meta, document_title=filename)
    title = first_title or filename
    path_stats = path.stat()
    return ScannedBook(
        relative_path=relative,
        title=title,
        file_format=kind,
        total_pages=pages,
        file_mtime=path_stats.st_mtime,
        file_size=path_stats.st_size if path.is_file() else 0,
        series_title=first_title or _normalize_series_text(series_title) or "기타 단행본",
        series_key=comparison_dir_for_book(relative, kind) or ".",
        author=marker_meta.get("author"),
        publisher=marker_meta.get("publisher"),
        cover_artist=marker_meta.get("cover_artist"),
        publication_status=marker_meta.get("publication_status"),
        genre=marker_meta.get("genre"),
        tags=marker_meta.get("tags"),
        rating_label=marker_meta.get("books_lv"),
    )


def _read_book(path, relative, series_title, folder_metadata):
    kind = path.suffix.lower()[1:]
    embedded = {}
    if kind in ("zip", "cbz", "epub"):
        with ZipFile(path) as archive:
            if kind == "epub":
                archive.getinfo("META-INF/container.xml")
                pages = 100
            else:
                pages = len(page_image_files(archive.namelist(), SUPPORTED_IMAGE_FORMATS))
        if kind == "epub":
            embedded = parse_embedded_metadata(path, kind) or {}
        else:
            embedded = parse_comicinfo_from_cbz(path) or {}
    elif kind == "pdf":
        # Passing a path makes pypdf copy the entire document into memory.
        with path.open("rb") as stream:
            pages = len(PdfReader(stream).pages)
        embedded = parse_embedded_metadata(path, kind) or {}
    else:
        pages = 0

    marker_meta = dict(folder_metadata)
    marker_meta.update({key: value for key, value in embedded.items() if value and not marker_meta.get(key)})
    if embedded.get("books_lv"):
        marker_meta["books_lv"] = embedded["books_lv"]
    return _make_book(
        path, relative, series_title, kind, pages, marker_meta, name=embedded.get("title") or path.stem,
    )


def _folder_books(current, files, relative_folder, check_lease):
    media = sorted(name for name in files if name.lower().endswith(SUPPORTED_FORMATS))
    if not media:
        pages = page_image_files(files, SUPPORTED_IMAGE_FORMATS)
        if pages:
            relative = (relative_folder / IMGDIR_VIRTUAL_FILENAME).as_posix()
            parent_title = current.parent.name if relative_folder != Path(".") else current.name
            yield _make_book(current, relative, parent_title, "imgdir", len(pages), {}, name=current.name)
        return

    folder_metadata = merge_local_metadata(str(current), files=list(files), is_remote=False)
    for name in media:
        check_lease()
        path = files[name]
        yield _read_book(path, (relative_folder / name).as_posix(), current.name, folder_metadata)


@contextmanager
def _renewing_lease(job, shutdown_requested):
    finished = Event()
    lost = Event()
    cancelled = Event()

    def renew():
        while not finished.wait(_HEARTBEAT_SECONDS):
            try:
                active = JobRepository.heartbeat(job["id"], job["worker_token"], stage="scanning")
            except Exception:
                lost.set()
                return
            if active is None:
                lost.set()
                return
            if active["cancel_requested"]:
                cancelled.set()
                return

    def check():
        if lost.is_set():
            raise BookIngestLeaseLost("The running scanner no longer holds its lease")
        if cancelled.is_set():
            raise ScanCancelledError()
        if shutdown_requested.is_set():
            raise InterruptedError()

    thread = Thread(target=renew, name="postgresql-book-scan-lease", daemon=True)
    thread.start()
    try:
        yield check
    finally:
        finished.set()
        thread.join(timeout=_HEARTBEAT_SECONDS)


def _item_is_missing(root, relative_path, file_format):
    path = root / relative_path
    try:
        if file_format == "imgdir":
            directory = path.parent.resolve(strict=True)
            if not directory.is_relative_to(root):
                return False
            with os.scandir(directory) as entries:
                names = (entry.name for entry in entries if entry.is_file(follow_symlinks=False))
                return not page_image_files(names, SUPPORTED_IMAGE_FORMATS)
        resolved = path.resolve(strict=True)
        return resolved.is_relative_to(root) and not stat.S_ISREG(resolved.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True


def _scan_claim(job, allowed_roots, shutdown_requested):
    source = _active_source(job)
    root = _allowed_source(source, allowed_roots)
    if source["media_type"] != "book":
        from services.catalog.playable_scanner import scan_source

        return scan_source(job, source, root, shutdown_requested)
    ingest = BookIngestRepository()
    watched = job["args"].get("folder_watch") is True
    scope = {
        "job_id": job["id"], "worker_token": job["worker_token"], "library_id": job["library_id"],
        "source_id": job["source_id"], "source_revision": source["revision"],
    }
    ignore = IgnoreFilter(SettingsRepository.get_value("SCAN_IGNORE_PATTERNS"))
    previous_count = source["book_count"]
    root_stat = root.stat()

    def root_is_available():
        check_lease()
        current = root.stat()
        return (current.st_dev, current.st_ino) == (root_stat.st_dev, root_stat.st_ino)

    def is_missing(path, kind):
        if watched:
            watched_path = PurePosixPath(path).parent in image_directories if kind == "imgdir" else path in paths
            if not watched_path:
                return False
        return _item_is_missing(root, path, kind)

    with TemporaryFile(mode="w+t", encoding="ascii") as observed, _renewing_lease(job, shutdown_requested) as check_lease:
        if watched:
            from services.catalog.folder_watch import planned_removals

            paths, image_directories = planned_removals(job, root, allowed_roots)
            check_lease()
        for directory, files in _local_folders(root, ignore, check_lease):
            relative = directory.relative_to(root)
            books = _folder_books(directory, files, relative, check_lease)
            batch = list(islice(books, _FOLDER_BATCH_SIZE))
            while batch:
                following = list(islice(books, _FOLDER_BATCH_SIZE)) if len(batch) == _FOLDER_BATCH_SIZE else []
                check_lease()
                completed = None if following else relative.as_posix()
                result = ingest.ingest_batch(**scope, books=batch, completed_folder=completed)
                if previous_count:
                    observed.writelines(f"{item.item_id}\n" for item in result)
                batch = following
        check_lease()
        return ingest.finish_scan(
            **scope, observed=observed, previous_count=previous_count,
            db_type="adult" if source["is_adult"] else "general",
            is_missing=is_missing, root_is_available=root_is_available,
            watch_job=watched, reconcile_missing=not watched or bool(paths),
        )


def run_one_book_scan(allowed_roots, *, shutdown_requested=None):
    """Run one local book scan, leaving other media jobs untouched."""
    return _run_one_scan(allowed_roots, JobRepository.claim_next_local_book_scan, shutdown_requested)


def run_one_local_scan(allowed_roots, *, shutdown_requested=None):
    """Use one ordered claim across the supported local media stores."""
    return _run_one_scan(allowed_roots, JobRepository.claim_next_local_scan, shutdown_requested)


def _run_one_scan(allowed_roots, claim, shutdown_requested):
    """Refuse jobs whose source is outside the configured mounts."""
    if not allowed_roots:
        raise ValueError("At least one permitted source mount is required")
    mounts = tuple(Path(root).resolve(strict=True) for root in allowed_roots)
    if not all(mount.is_dir() for mount in mounts):
        raise ValueError("Each permitted source mount must be a directory")
    shutdown = shutdown_requested if shutdown_requested is not None else Event()
    if shutdown.is_set():
        return None
    job = claim()
    if job is None:
        return None
    try:
        return _scan_claim(job, mounts, shutdown)
    except BookIngestLeaseLost:
        return "lease_lost"
    except ScanCancelledError:
        return _finish(job, "cancelled")
    except InterruptedError:
        resumed = JobRepository.requeue(job["id"], job["worker_token"], stage="interrupted")
        return resumed["status"] if resumed else "lease_lost"
    except (BadZipFile, KeyError, OSError, PyPdfError, BookIngestScopeUnavailable) as error:
        return _finish(job, "failed", type(error).__name__)


def _finish(job, status, error_message=None):
    finished = JobRepository.finish(
        job["id"], job["worker_token"], status=status, stage=status, error_message=error_message,
    )
    return finished["status"] if finished else "lease_lost"


def main():
    from signal import SIGINT, SIGTERM, signal
    from time import monotonic
    from services.catalog.folder_watch import worker_loop
    from services.catalog.scan_schedule import enqueue_due_scans

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", required=True, help="permitted book mount; may be repeated")
    parser.add_argument("--once", action="store_true", help="check for one job and exit")
    args = parser.parse_args()
    shutdown = Event()

    def stop(*_):
        shutdown.set()

    signal(SIGINT, stop)
    signal(SIGTERM, stop)
    next_poll = 0.0
    watcher = None
    if not args.once:
        watcher = Thread(target=worker_loop, args=(args.root, shutdown), name="folder-watch", daemon=True)
        watcher.start()
    try:
        while not shutdown.is_set():
            now = monotonic()
            if now >= next_poll:
                try:
                    enqueue_due_scans()
                except Exception as error:
                    # A failed settings read must not stop manually queued scans.
                    print(f"[PostgreSQL Scan] Schedule poll unavailable ({type(error).__name__})")
                next_poll = now + 15
            outcome = run_one_local_scan(args.root, shutdown_requested=shutdown)
            if args.once:
                return int(outcome == "failed")
            if outcome is None:
                shutdown.wait(2)
    finally:
        shutdown.set()
        if watcher:
            watcher.join(timeout=5)
        close_pool()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
