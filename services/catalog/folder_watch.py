"""Monitor mounted sources and enqueue durable, scoped PostgreSQL scans."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from threading import Lock

from psycopg.types.json import Jsonb

from repositories.catalog.book_ingest_repository import BookIngestScopeUnavailable
from repositories.catalog.connection import connection
from services.folder_watch_service import validate_config
from services.folder_watch_sources import local_listing, mounted_remote
from services.folder_watch_store import DEFAULTS
from utils.i18n import _t


_MODES = ("auto", "local", "poll")
_SOURCE_SCOPE = """
    JOIN libraries AS library ON library.id = watch.library_id
        AND library.status = 'active' AND library.media_type = 'book' AND NOT library.is_remote
    JOIN library_sources AS source ON source.id = watch.source_id AND source.library_id = watch.library_id
        AND source.enabled AND source.source_type = 'local' AND source.revision = watch.source_revision
    JOIN library_folder_watches AS config ON config.library_id = watch.library_id
        AND config.config @> '{"enabled": true}'::jsonb
"""
_STATE_PRIORITY = {
    "watch_error": 0, "waiting_to_retry": 1, "settling": 2, "scan_scheduled": 3,
    "scan_pending_or_running": 4, "baseline_saved": 5, "deletions_ignored": 6,
    "waiting_for_first_check": 7, "watching": 8,
}


class WatchUnavailable(ValueError):
    """The selected source or mode cannot be monitored on this engine."""


class WatchScopeChanged(BookIngestScopeUnavailable):
    """The source was replaced or the watch was changed after the job was queued."""


def _watch_view(config, sources):
    active = sources or []
    states = [row["state"] for row in active if row["state"]]
    status = "disabled"
    if config["enabled"]:
        if not active or any(not row["current"] for row in active):
            status = "needs_configuration"
        else:
            status = min(
                (state["status"] for state in states),
                key=_STATE_PRIORITY.__getitem__, default="waiting_for_first_check",
            )
    return {
        "config": config, "status": _t(f"scheduler.watch_state_{status}"), "status_code": status,
        "last_check": max((state.get("last_check", 0) for state in states), default=0) or None,
        "error": _t("scheduler.watch_postgresql_protected") if status == "watch_error" else "",
        "pending": sum(bool(state.get("active_job")) for state in states),
        "available_modes": list(_MODES),
    }


def watch_statuses(library_ids):
    if not library_ids:
        return {}
    with connection() as conn:
        configs = conn.execute("""
            SELECT library_id, config FROM library_folder_watches WHERE library_id = ANY(%s)
        """, (library_ids,)).fetchall()
        sources = conn.execute("""
            SELECT source.library_id, COALESCE(watch.state, '{}'::jsonb) AS state,
                   source.revision IS NOT DISTINCT FROM watch.source_revision AS current
            FROM library_sources AS source
            LEFT JOIN library_folder_watch_sources AS watch ON watch.source_id = source.id
            WHERE source.enabled AND source.source_type = 'local' AND source.library_id = ANY(%s)
            UNION ALL
            SELECT watch.library_id, '{}'::jsonb, FALSE
            FROM library_folder_watch_sources AS watch JOIN library_sources AS source ON source.id = watch.source_id
            WHERE watch.library_id = ANY(%s) AND NOT source.enabled
        """, (library_ids, library_ids)).fetchall()
    by_config = {row["library_id"]: row["config"] for row in configs}
    by_source = {}
    for row in sources:
        by_source.setdefault(row["library_id"], []).append(row)
    return {
        library_id: _watch_view(by_config.get(library_id, dict(DEFAULTS)), by_source.get(library_id))
        for library_id in library_ids
    }


def save_watch(db_type, library_id, data):
    with connection() as conn:
        library = conn.execute("""
            SELECT status, is_remote FROM libraries
            WHERE id = %s AND media_type = 'book' AND is_adult = %s
            FOR NO KEY UPDATE
        """, (library_id, db_type == "adult")).fetchone()
        if library is None or library["status"] != "active":
            raise WatchScopeChanged()
        sources = conn.execute("""
            SELECT id, source_type, root_path, revision FROM library_sources
            WHERE library_id = %s AND enabled ORDER BY position, id
        """, (library_id,)).fetchall()
        physical_path = "\n".join(source["root_path"] for source in sources)
        if data.get("mode", "auto") not in _MODES or library["is_remote"] or not sources or any(
            source["source_type"] != "local" for source in sources
        ):
            raise WatchUnavailable()
        config = validate_config(data, {"physical_path": physical_path})
        changed = conn.execute("""
            INSERT INTO library_folder_watches AS current (library_id, config) VALUES (%s, %s)
            ON CONFLICT (library_id) DO UPDATE SET config = EXCLUDED.config
            WHERE current.config IS DISTINCT FROM EXCLUDED.config
        """, (library_id, Jsonb(config))).rowcount
        if changed:
            # A retained active job must never apply the old watch's settings.
            conn.execute("""
                UPDATE jobs AS job SET cancel_requested = TRUE,
                    status = CASE WHEN job.status = 'running' THEN job.status ELSE 'cancelled' END,
                    finished_at = CASE WHEN job.status = 'running' THEN job.finished_at ELSE clock_timestamp() END
                FROM library_folder_watch_sources AS watch
                WHERE watch.library_id = %s AND job.id = (watch.state->>'active_job')::bigint
                  AND job.kind = 'library_scan' AND job.args @> '{"folder_watch": true}'::jsonb
                  AND job.status IN ('pending', 'running', 'interrupted')
            """, (library_id,))
            conn.execute("""
                DELETE FROM library_folder_watch_sources WHERE library_id = %s
            """, (library_id,))
        if config["enabled"]:
            with conn.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO library_folder_watch_sources AS watch (source_id, library_id, source_revision)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (source_id) DO UPDATE SET source_revision = EXCLUDED.source_revision,
                        state = '{}'::jsonb, baseline = NULL, active_listing = NULL,
                        next_check_at = clock_timestamp(), claim_token = NULL
                    WHERE watch.source_revision <> EXCLUDED.source_revision
                """, [(row["id"], library_id, row["revision"]) for row in sources])
    return watch_statuses([library_id])[library_id]


def _claim(now):
    with connection() as conn:
        return conn.execute("""
            UPDATE library_folder_watch_sources AS claimed
            SET next_check_at = %(now)s + interval '5 minutes', claim_token = gen_random_uuid()
            FROM (
                SELECT watch.source_id, source.root_path, config.config
                FROM library_folder_watch_sources AS watch
                """ + _SOURCE_SCOPE + """
                WHERE watch.next_check_at <= %(now)s
                ORDER BY watch.next_check_at, watch.source_id LIMIT 1
                FOR UPDATE OF watch SKIP LOCKED
            ) AS selected
            WHERE selected.source_id = claimed.source_id
            RETURNING claimed.source_id, claimed.library_id, claimed.claim_token, claimed.state,
                      claimed.baseline, claimed.active_listing, selected.root_path, selected.config
        """, {"now": now}).fetchone()


def _listing(root, allowed_roots):
    path = Path(root)
    if not path.is_absolute():
        raise WatchScopeChanged()
    path = path.resolve(strict=True)
    if not path.is_dir() or not any(path.is_relative_to(parent) for parent in allowed_roots):
        raise WatchScopeChanged()
    before = path.stat()
    files = local_listing(str(path))
    after = path.stat()
    identity = [before.st_dev, before.st_ino]
    if identity != [after.st_dev, after.st_ino]:
        raise WatchScopeChanged()
    return files, identity


def _digest(files):
    return sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _evaluate(state, config, files, identity, now):
    digest = _digest(files)
    previous = state.get("baseline")
    if previous is None:
        state.update(baseline=files, identity=identity)
        return "baseline_saved", config["interval"]
    if identity != state["identity"]:
        return "watch_error", config["interval"]
    if files == previous:
        state.pop("digest", None)
        state.pop("changed_at", None)
        return "watching", config["interval"]
    removed = previous.keys() - files.keys()
    if (previous and not files) or (len(removed) >= 10 and 2 * len(removed) >= len(previous)):
        state.pop("digest", None)
        state.pop("changed_at", None)
        return "watch_error", config["interval"]
    if state.get("digest") != digest:
        state.update(digest=digest, changed_at=now)
        return "settling", min(config["interval"], config["settle"])
    delay = max(config["settle"], 60 if removed else 0)
    if now - state["changed_at"] < delay:
        return "settling", min(config["interval"], delay - (now - state["changed_at"]))
    additions_or_changes = any(previous.get(path) != signature for path, signature in files.items())
    if not additions_or_changes and not config["reflect_deletions"]:
        state["baseline"] = files
        return "deletions_ignored", config["interval"]
    return "scan_scheduled", min(config["interval"], config["settle"])


def _finish(row, state, now, delay, listing=None):
    with connection() as conn:
        conn.execute("SELECT id FROM libraries WHERE id = %s FOR SHARE", (row["library_id"],))
        current = conn.execute("""
            SELECT watch.source_id FROM library_folder_watch_sources AS watch
            """ + _SOURCE_SCOPE + """
            WHERE watch.source_id = %s AND watch.claim_token = %s
            FOR UPDATE OF watch
        """, (row["source_id"], row["claim_token"])).fetchone()
        if current is None:
            return
        if listing is not None:
            job = conn.execute("""
                INSERT INTO jobs (kind, dedupe_key, priority, args, library_id, source_id)
                VALUES ('library_scan', 'scan:source:' || %s::text, -10,
                        '{"trigger_type":"watch","folder_watch":true}'::jsonb, %s, %s)
                ON CONFLICT DO NOTHING RETURNING id
            """, (row["source_id"], row["library_id"], row["source_id"])).fetchone()
            if job is None:
                state["status"] = "waiting_to_retry"
            else:
                state.update(active_job=job["id"], active_listing=listing)
        baseline = state.pop("baseline", None)
        active = state.pop("active_listing", None)
        baseline_changed = baseline is not row["baseline"]
        active_changed = active is not row["active_listing"]
        conn.execute("""
            UPDATE library_folder_watch_sources SET state = %(state)s, next_check_at = %(next)s,
                claim_token = NULL,
                baseline = CASE WHEN %(baseline_changed)s THEN %(baseline)s ELSE baseline END,
                active_listing = CASE WHEN %(active_changed)s THEN %(active)s ELSE active_listing END
            WHERE source_id = %(source)s
        """, {
            "state": Jsonb(state), "next": now + timedelta(seconds=delay), "source": row["source_id"],
            "baseline_changed": baseline_changed,
            "baseline": Jsonb(baseline) if baseline_changed and baseline is not None else None,
            "active_changed": active_changed, "active": Jsonb(active) if active_changed and active is not None else None,
        })


def tick_one(allowed_roots, *, now=None):
    """Check one due source without holding a database connection across filesystem I/O."""
    now = now or datetime.now(timezone.utc)
    row = _claim(now)
    if row is None:
        return False
    state, config = row["state"], row["config"]
    state["baseline"] = row["baseline"]
    state["active_listing"] = row["active_listing"]
    job_id = state.get("active_job")
    if job_id is not None:
        with connection() as conn:
            job = conn.execute("SELECT status, stage FROM jobs WHERE id = %s", (job_id,)).fetchone()
        if job and job["status"] in ("pending", "running", "interrupted"):
            state["status"] = "scan_pending_or_running"
            _finish(row, state, now, 10)
            return True
        listing = state.pop("active_listing")
        state.pop("active_job")
        if job and job["status"] == "succeeded" and job["stage"] == "succeeded":
            state.update(baseline=listing, status="watching")
        else:
            state.update(status="waiting_to_retry", changed_at=now.timestamp())
        _finish(row, state, now, min(config["interval"], config["settle"]))
        return True
    state["last_check"] = now.timestamp()
    try:
        files, identity = _listing(row["root_path"], allowed_roots)
        status, delay = _evaluate(state, config, files, identity, now.timestamp())
    except (OSError, ValueError, WatchScopeChanged):
        state.pop("digest", None)
        state.pop("changed_at", None)
        status, delay = "watch_error", config["interval"]
        files = None
    state["status"] = status
    _finish(row, state, now, delay, files if status == "scan_scheduled" else None)
    return True


def planned_removals(job, source_root, allowed_roots):
    """Recheck the full observed snapshot before consuming a watcher-derived scan."""
    with connection() as conn:
        row = _active_watch_job(conn, job["id"], job["source_id"], include_listing=True)
    try:
        files, identity = _listing(source_root, allowed_roots)
    except (OSError, ValueError) as error:
        raise WatchScopeChanged() from error
    state = row["state"]
    if row["active_listing"] != files or state["identity"] != identity:
        raise WatchScopeChanged()
    if not row["config"]["reflect_deletions"]:
        return set(), set()
    removed = row["baseline"].keys() - files.keys()
    return removed, {PurePosixPath(path).parent for path in removed}


def require_active_watch_job(conn, job_id, source_id):
    _active_watch_job(conn, job_id, source_id)


def _active_watch_job(conn, job_id, source_id, *, include_listing=False):
    fields = "watch.state, watch.baseline, watch.active_listing, config.config" if include_listing else "1"
    row = conn.execute(f"""
        SELECT {fields} FROM library_folder_watch_sources AS watch
        """ + _SOURCE_SCOPE + """
        WHERE watch.source_id = %s AND watch.state->>'active_job' = %s
    """, (source_id, str(job_id))).fetchone()
    if row is None:
        raise WatchScopeChanged()
    return row


def _event_sources():
    with connection() as conn:
        return conn.execute("""
            SELECT watch.source_id, source.root_path, config.config->>'mode' AS mode
            FROM library_folder_watch_sources AS watch
            """ + _SOURCE_SCOPE + """
            WHERE config.config->>'mode' IN ('auto', 'local')
        """).fetchall()


def _expedite(ids):
    if not ids:
        return
    with connection() as conn:
        conn.execute("""
            UPDATE library_folder_watch_sources
            SET next_check_at = LEAST(next_check_at, clock_timestamp() + interval '10 seconds')
            WHERE source_id = ANY(%s) AND claim_token IS NULL
        """, (list(ids),))


def _make_event_observer():
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    lock, pending, subscriptions = Lock(), set(), {}
    observer = Observer()
    observer.start()

    class Changed(FileSystemEventHandler):
        def __init__(self, source_id):
            self.source_id = source_id

        def on_any_event(self, event):
            if event.event_type in ("created", "deleted", "modified", "moved"):
                with lock:
                    pending.add(self.source_id)

    def sync(allowed_roots):
        current = {}
        for source in _event_sources():
            path = Path(source["root_path"])
            if not path.is_absolute():
                continue
            path = path.resolve()
            if any(path.is_relative_to(root) for root in allowed_roots) and path.is_dir():
                if source["mode"] == "local" or not mounted_remote(str(path)):
                    current[source["source_id"]] = path
        for key in subscriptions.keys() - current.keys():
            observer.unschedule(subscriptions.pop(key)[1])
        for key, path in current.items():
            if key in subscriptions and subscriptions[key][0] == path:
                continue
            if key in subscriptions:
                observer.unschedule(subscriptions.pop(key)[1])
            try:
                watch = observer.schedule(Changed(key), str(path), recursive=True)
            except OSError:
                continue  # The periodic check remains active if filesystem events are unavailable.
            subscriptions[key] = path, watch

    def drain():
        with lock:
            updates = pending.copy()
            pending.clear()
        _expedite(updates)

    return observer, sync, drain


def worker_loop(roots, shutdown):
    from time import monotonic

    allowed = tuple(Path(root).resolve() for root in roots)
    try:
        observer, sync_events, drain_events = _make_event_observer()
    except (ImportError, OSError):
        observer = None
    next_sync = 0.0
    try:
        while not shutdown.is_set():
            try:
                clock = monotonic()
                if observer and clock >= next_sync:
                    next_sync = clock + 30
                    sync_events(allowed)
                if observer:
                    drain_events()
                working = tick_one(allowed)
            except Exception as error:
                print(f"[PostgreSQL Watch] Poll failed ({type(error).__name__})")
                working = False
            if not working:
                shutdown.wait(5)
    finally:
        if observer:
            observer.stop()
            observer.join(timeout=5)
