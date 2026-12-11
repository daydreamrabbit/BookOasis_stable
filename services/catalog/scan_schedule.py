"""Persist local media scan schedules and enqueue real cron occurrences."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger

from repositories.catalog.category_repository import _media_tab
from repositories.catalog.connection import connection
from utils.cron_occurrence import latest_cron_occurrence, next_cron_occurrence

_LOCAL = "library.status = 'active' AND NOT library.is_remote"
_JOIN = """
    JOIN library_sources AS source ON source.library_id = library.id
      AND source.enabled AND source.source_type = 'local'
"""
_RECOVERY_SECONDS = 120


def _clock(conn):
    row = conn.execute("""
        SELECT value #>> '{}' AS zone, updated_at FROM settings WHERE setting_key = 'TIMEZONE'
    """).fetchone()
    try:
        return ZoneInfo(row["zone"]) if row else ZoneInfo("UTC"), row["updated_at"] if row else None
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC"), None


def _trigger(expression, zone):
    from services.scheduler_service import normalize_cron_expression
    return CronTrigger.from_crontab(normalize_cron_expression(expression), timezone=zone)


def get_library_schedules(db_type):
    """Return the existing schedule panel fields for each active local media library."""
    with connection() as conn:
        return conn.execute("""
            SELECT library.id, library.name,
                COALESCE(config.cron_expression, '') AS cron_schedule,
                COALESCE(config.enabled, TRUE)::int AS schedule_enabled,
                COALESCE(paths.physical_path, '') AS physical_path,
                COALESCE(activity.scan_status, 'ready') AS scan_status,
                finished.finished_at AS last_scanned_at,
                0 AS is_remote, 0 AS vfs_refresh_before_scan, '' AS rclone_rc_url
            FROM libraries AS library
            LEFT JOIN LATERAL (
                SELECT schedule.cron_expression, schedule.enabled
                FROM library_sources AS source
                LEFT JOIN scan_schedules AS schedule ON schedule.source_id = source.id
                WHERE source.library_id = library.id AND source.enabled AND source.source_type = 'local'
                ORDER BY schedule.id NULLS LAST, source.id LIMIT 1
            ) AS config ON TRUE
            LEFT JOIN LATERAL (
                SELECT string_agg(source.root_path, chr(10) ORDER BY source.id) AS physical_path
                FROM library_sources AS source WHERE source.library_id = library.id AND source.enabled
            ) AS paths ON TRUE
            LEFT JOIN LATERAL (
                SELECT CASE WHEN job.cancel_requested AND job.status = 'running' THEN 'cancelling'
                            WHEN job.status = 'running' THEN 'scanning' ELSE 'queued' END AS scan_status
                FROM jobs AS job
                WHERE job.library_id = library.id AND job.kind = 'library_scan'
                  AND job.status IN ('pending', 'running', 'interrupted')
                ORDER BY job.status = 'running' DESC, job.id LIMIT 1
            ) AS activity ON TRUE
            LEFT JOIN LATERAL (
                SELECT job.finished_at FROM jobs AS job
                WHERE job.library_id = library.id AND job.kind = 'library_scan' AND job.status = 'succeeded'
                ORDER BY job.finished_at DESC NULLS LAST LIMIT 1
            ) AS finished ON TRUE
            WHERE """ + _LOCAL + """ AND library.media_type = %s AND library.is_adult = %s
            ORDER BY library.sort_order, library.id
        """, _media_tab(db_type)).fetchall()


def save_library_schedule(db_type, library_id, *, cron=None, enabled=None):
    """Serialize updates with library lifecycle changes and retire only old waiting cron jobs."""
    with connection() as conn:
        zone, _ = _clock(conn)
        library = conn.execute("""
            SELECT library.id FROM libraries AS library
            WHERE library.id = %s AND library.media_type = %s AND library.is_adult = %s AND """ + _LOCAL + """
            FOR NO KEY UPDATE
        """, (library_id, *_media_tab(db_type))).fetchone()
        if library is None:
            return None
        sources = conn.execute("""
            SELECT source.id, schedule.id AS schedule_id,
                   COALESCE(schedule.cron_expression, '') AS cron_expression,
                   COALESCE(schedule.enabled, TRUE) AS enabled
            FROM library_sources AS source
            LEFT JOIN LATERAL (
                SELECT id, cron_expression, enabled FROM scan_schedules
                WHERE source_id = source.id ORDER BY id LIMIT 1
            ) AS schedule ON TRUE
            WHERE source.library_id = %s AND source.enabled AND source.source_type = 'local'
            ORDER BY source.id
        """, (library_id,)).fetchall()
        if not sources:
            return None
        first = next((item for item in sources if item["schedule_id"] is not None), sources[0])
        expression = first["cron_expression"] if cron is None else cron
        active = first["enabled"] if enabled is None else enabled
        if expression and active:
            _trigger(expression, zone)

        for source in sources:
            schedule_id = source["schedule_id"]
            if schedule_id is None:
                conn.execute("""
                    INSERT INTO scan_schedules (source_id, cron_expression, time_zone, enabled, last_accepted_at)
                    VALUES (%s, %s, %s, %s, clock_timestamp())
                """, (source["id"], expression, zone.key, active))
            elif (expression, active) != (source["cron_expression"], source["enabled"]):
                conn.execute("""
                    UPDATE scan_schedules
                    SET cron_expression = %s, enabled = %s, time_zone = %s, revision = revision + 1,
                        last_accepted_at = clock_timestamp()
                    WHERE id = %s
                """, (expression, active, zone.key, schedule_id))
                conn.execute("""
                    UPDATE jobs SET cancel_requested = TRUE, status = 'cancelled', finished_at = clock_timestamp()
                    WHERE schedule_id = %s AND kind = 'library_scan' AND status = 'pending'
                """, (schedule_id,))
    return {"cron_schedule": expression, "schedule_enabled": int(active)}


def _enabled_schedules(conn, *, lock=False):
    return conn.execute("""
        SELECT schedule.id, schedule.cron_expression, schedule.last_accepted_at,
               library.id AS library_id, library.name, library.is_adult, library.media_type, source.id AS source_id
        FROM libraries AS library
        """ + _JOIN + """
        JOIN scan_schedules AS schedule ON schedule.source_id = source.id
        WHERE """ + _LOCAL + """ AND schedule.enabled AND schedule.cron_expression <> ''
        ORDER BY schedule.id
        """ + (" FOR UPDATE OF schedule SKIP LOCKED FOR SHARE OF library, source SKIP LOCKED" if lock else "")).fetchall()


def upcoming_scan_schedules(now=None):
    now = now or datetime.now(timezone.utc)
    with connection() as conn:
        zone, _ = _clock(conn)
        rows = _enabled_schedules(conn)
    results = {}
    for row in rows:
        try:
            scheduled_at = next_cron_occurrence(_trigger(row["cron_expression"], zone), now=now)
        except ValueError:
            continue
        if scheduled_at is not None and row["library_id"] not in results:
            results[row["library_id"]] = {
                "kind": "library_scan", "library_id": row["library_id"],
                "db_type": ("adult" if row["is_adult"] else "general")
                if row["media_type"] == "book" else row["media_type"],
                "name": row["name"], "cron": row["cron_expression"], "next_run_at": scheduled_at.isoformat(),
            }
    return sorted(results.values(), key=lambda item: item["next_run_at"])


def enqueue_due_scans(*, now=None):
    """Recover the newest occurrence within the normal short scheduler window."""
    now = now or datetime.now(timezone.utc)
    inserted = 0
    with connection() as conn:
        zone, changed_at = _clock(conn)
        for row in _enabled_schedules(conn, lock=True):
            accepted = row["last_accepted_at"]
            if accepted is None:
                conn.execute("UPDATE scan_schedules SET last_accepted_at = %s WHERE id = %s", (now, row["id"]))
                continue
            try:
                due = latest_cron_occurrence(
                    _trigger(row["cron_expression"], zone), now=now,
                    not_before=max(accepted, changed_at) if changed_at else accepted,
                    window_seconds=_RECOVERY_SECONDS,
                )
            except ValueError:
                continue
            if due is None:
                continue
            occurrence = datetime.fromtimestamp(due, timezone.utc)
            inserted += conn.execute("""
                INSERT INTO jobs (kind, dedupe_key, scheduled_for, schedule_id, library_id, source_id, args)
                VALUES ('library_scan', 'scan:source:' || %s::text, %s, %s, %s, %s,
                        '{"trigger_type":"cron","is_cron":true,"force":false}'::jsonb)
                ON CONFLICT DO NOTHING
            """, (row["source_id"], occurrence, row["id"], row["library_id"], row["source_id"])).rowcount
            conn.execute("UPDATE scan_schedules SET last_accepted_at = %s WHERE id = %s", (occurrence, row["id"]))
    return inserted
