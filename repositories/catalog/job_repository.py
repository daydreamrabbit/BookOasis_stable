"""Native PostgreSQL jobs. Queue authorization is handled by the calling service."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from repositories.catalog.connection import connection


# The current scanner runs one job at a time across media types. Serialize
# claims in PostgreSQL so separate web/worker processes share that limit.
_CLAIM_LOCK = int.from_bytes(b"KiwikiJQ", "big")
_LEASE_SECONDS = 60
_FINAL_STATES = ("succeeded", "failed", "cancelled")

_LOCAL_SCAN_JOINS = """
    JOIN public.libraries AS library ON library.id = queued_job.library_id
        AND library.media_type = ANY(%s::media_format[]) AND library.status = 'active' AND NOT library.is_remote
    JOIN public.library_sources AS source ON source.id = queued_job.source_id
        AND source.library_id = library.id AND source.enabled AND source.source_type = 'local'
"""


def _lease(seconds):
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("lease_seconds must be a positive integer")
    return timedelta(seconds=seconds)


def _job_args(value):
    from psycopg.types.json import Jsonb

    if not isinstance(value, dict):
        raise ValueError("Job args must be a JSON object")
    return Jsonb(value)


def _requeue_expired(conn):
    return conn.execute(
        """
        UPDATE public.jobs
        SET status = CASE WHEN cancel_requested THEN 'cancelled' ELSE 'pending' END,
            finished_at = CASE WHEN cancel_requested THEN clock_timestamp() ELSE NULL END,
            worker_token = NULL,
            lease_until = NULL
        WHERE status = 'running' AND (lease_until IS NULL OR lease_until <= clock_timestamp())
        RETURNING id
        """
    ).fetchall()


def _claim_next(lease_seconds, *, local_media=None):
    duration = _lease(lease_seconds)
    joins = _LOCAL_SCAN_JOINS if local_media else ""
    eligibility = "AND queued_job.kind = 'library_scan'" if local_media else ""
    scope_locks = "FOR SHARE OF library, source SKIP LOCKED" if local_media else ""
    params = (list(local_media), uuid4().hex, duration) if local_media else (uuid4().hex, duration)
    with connection() as conn:
        # Re-evaluate existing claims after any concurrent transaction
        # releases the advisory lock, regardless of its default isolation.
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)", (_CLAIM_LOCK,))
        _requeue_expired(conn)
        return conn.execute(
            f"""
            WITH candidate AS (
                SELECT queued_job.id
                FROM public.jobs AS queued_job
                {joins}
                WHERE queued_job.status = 'pending' AND NOT queued_job.cancel_requested
                  AND (queued_job.scheduled_for IS NULL OR queued_job.scheduled_for <= clock_timestamp())
                  AND NOT EXISTS (SELECT 1 FROM public.jobs WHERE status = 'running')
                  {eligibility}
                ORDER BY queued_job.priority DESC, queued_job.queued_at, queued_job.id
                LIMIT 1
                FOR UPDATE OF queued_job SKIP LOCKED
                {scope_locks}
            )
            UPDATE public.jobs AS job
            SET status = 'running', worker_token = %s, lease_until = clock_timestamp() + %s,
                started_at = clock_timestamp(), attempt = job.attempt + 1
            FROM candidate
            WHERE job.id = candidate.id
            RETURNING job.*
            """,
            params,
        ).fetchone()


def _update_owned(job_id, worker_token, assignment, values):
    if not worker_token:
        return None
    with connection() as conn:
        # Take the row lock before checking the lease time in the UPDATE. A
        # blocked acknowledgement must not renew or finish an expired claim.
        owned = conn.execute(
            """
            SELECT id FROM public.jobs
            WHERE id = %s AND status = 'running' AND worker_token = %s
            FOR UPDATE
            """,
            (job_id, worker_token),
        ).fetchone()
        if owned is None:
            return None
        return conn.execute(
            f"""
            UPDATE public.jobs
            SET {assignment}
            WHERE id = %s AND lease_until > clock_timestamp()
            RETURNING *
            """,
            (*values, job_id),
        ).fetchone()


class JobRepository:
    @staticmethod
    def enqueue(
        kind, dedupe_key, *, args=None, priority=0, library_id=None, source_id=None,
        destination_library_id=None, requested_by_user_id=None, schedule_id=None, scheduled_for=None,
    ):
        """Insert a job, or return None for an in-flight duplicate or a repeated occurrence."""
        if not isinstance(kind, str) or not kind.strip() or not isinstance(dedupe_key, str) or not dedupe_key.strip():
            raise ValueError("Job kind and dedupe key are required")
        if schedule_id is not None and scheduled_for is None:
            raise ValueError("A scheduled job requires an occurrence timestamp")
        if scheduled_for is not None and scheduled_for.utcoffset() is None:
            raise ValueError("The job occurrence timestamp must be timezone-aware")

        payload = _job_args({} if args is None else args)
        with connection() as conn:
            if schedule_id is not None:
                scope = conn.execute(
                    """
                    SELECT source.id AS source_id, source.library_id
                    FROM public.scan_schedules AS schedule
                    JOIN public.library_sources AS source ON source.id = schedule.source_id
                    WHERE schedule.id = %s AND schedule.enabled AND source.enabled
                    FOR SHARE OF schedule, source
                    """,
                    (schedule_id,),
                ).fetchone()
                if scope is None:
                    return None
                if library_id not in (None, scope["library_id"]) or source_id not in (None, scope["source_id"]):
                    raise ValueError("The job scope does not match its schedule")
                library_id, source_id = scope["library_id"], scope["source_id"]

            return conn.execute(
                """
                INSERT INTO public.jobs (
                    kind, dedupe_key, args, priority, library_id, source_id,
                    destination_library_id, requested_by_user_id, schedule_id, scheduled_for
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                (
                    kind, dedupe_key, payload, priority, library_id, source_id,
                    destination_library_id, requested_by_user_id, schedule_id, scheduled_for,
                ),
            ).fetchone()

    @staticmethod
    def claim_next(*, lease_seconds=_LEASE_SECONDS):
        """Claim the next eligible job and issue a fresh lease token for this attempt."""
        return _claim_next(lease_seconds)

    @staticmethod
    def claim_next_local_book_scan(*, lease_seconds=_LEASE_SECONDS):
        """Claim only a scan for an enabled local source of an active book library."""
        return _claim_next(lease_seconds, local_media=("book",))

    @staticmethod
    def claim_next_local_scan(*, lease_seconds=_LEASE_SECONDS):
        return _claim_next(lease_seconds, local_media=("book", "audiobook", "video"))

    @staticmethod
    def heartbeat(job_id, worker_token, *, lease_seconds=_LEASE_SECONDS, stage=None):
        """Renew the current lease and return the row, including its cancellation flag."""
        return _update_owned(
            job_id, worker_token,
            "lease_until = clock_timestamp() + %s, stage = COALESCE(%s, stage)",
            (_lease(lease_seconds), stage),
        )

    @staticmethod
    def finish(job_id, worker_token, *, status, stage=None, error_message=None):
        """Finish a live attempt. A prior cancellation wins over success or failure."""
        if status not in _FINAL_STATES:
            raise ValueError("A finished job must be succeeded, failed or cancelled")
        return _update_owned(
            job_id, worker_token,
            """
            status = CASE WHEN cancel_requested THEN 'cancelled' ELSE %s END,
            stage = COALESCE(%s, stage),
            error_message = CASE WHEN NOT cancel_requested AND %s = 'failed' THEN %s ELSE NULL END,
            finished_at = clock_timestamp(), worker_token = NULL, lease_until = NULL
            """,
            (status, stage, status, error_message),
        )

    @staticmethod
    def requeue(job_id, worker_token, *, args=None, stage=None):
        """Save a checkpoint and release the job unless cancellation has been accepted."""
        payload = None if args is None else _job_args(args)
        return _update_owned(
            job_id, worker_token,
            """
            status = CASE WHEN cancel_requested THEN 'cancelled' ELSE 'pending' END,
            args = CASE WHEN cancel_requested THEN args ELSE COALESCE(%s, args) END,
            stage = COALESCE(%s, stage),
            finished_at = CASE WHEN cancel_requested THEN clock_timestamp() ELSE NULL END,
            worker_token = NULL, lease_until = NULL
            """,
            (payload, stage),
        )

    @staticmethod
    def request_cancel(job_id):
        """Cancel a waiting job or ask its running owner to stop cooperatively."""
        with connection() as conn:
            return conn.execute(
                """
                UPDATE public.jobs
                SET cancel_requested = TRUE,
                    status = CASE WHEN status = 'running' THEN status ELSE 'cancelled' END,
                    finished_at = CASE WHEN status = 'running' THEN finished_at ELSE clock_timestamp() END
                WHERE id = %s AND status IN ('pending', 'running', 'interrupted')
                  AND kind NOT IN ('library_delete', 'library_transfer')
                RETURNING *
                """,
                (job_id,),
            ).fetchone()

    @staticmethod
    def recover_expired():
        """Return the recovered job IDs, requeuing expired leases unless cancelled."""
        with connection() as conn:
            rows = _requeue_expired(conn)
            return tuple(sorted(row["id"] for row in rows))
