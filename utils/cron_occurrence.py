"""Calculate occurrences of a five-field cron schedule."""

from copy import copy
from datetime import datetime, timedelta, timezone, tzinfo

from apscheduler.triggers.cron import CronTrigger


_ONE_SECOND = timedelta(seconds=1)


def latest_cron_occurrence(
    trigger: CronTrigger, *, now: datetime, not_before: datetime, window_seconds: int = 120
) -> int | None:
    """Return the latest due UTC second in the window, strictly after not_before.

    The trigger comes from CronTrigger.from_crontab() without jitter. Both time
    boundaries must be timezone-aware. The window includes its start and now.
    """
    if now.utcoffset() is None or not_before.utcoffset() is None:
        raise ValueError('Cron occurrence times must be timezone-aware')

    now_utc = now.astimezone(timezone.utc)
    lower_limit = not_before.astimezone(timezone.utc)
    window_start = now_utc - timedelta(seconds=window_seconds)
    candidate = now_utc.replace(microsecond=0)
    while candidate >= window_start and candidate > lower_limit:
        local = candidate.astimezone(trigger.timezone)
        # A five-field cron fires at second zero in its own timezone.
        if local.second == 0:
            scheduled = trigger.get_next_fire_time(None, candidate)
            # During a DST gap the trigger can return a nonexistent wall time.
            # Check against the real local time of this UTC instant and its fold.
            if (scheduled is not None
                    and scheduled.astimezone(timezone.utc) == candidate
                    and scheduled.replace(tzinfo=None) == local.replace(tzinfo=None)
                    and scheduled.fold == local.fold):
                return int(candidate.timestamp())
        candidate -= _ONE_SECOND
    return None


def next_cron_occurrence(trigger: CronTrigger, *, now: datetime) -> datetime | None:
    """Return the first real occurrence at or after now, in the trigger timezone.

    The trigger comes from CronTrigger.from_crontab() without jitter.
    """
    if now.utcoffset() is None:
        raise ValueError('Cron occurrence times must be timezone-aware')

    now_utc = now.astimezone(timezone.utc)
    zone = trigger.timezone
    local_now = now_utc.astimezone(zone)
    # Apply the cron fields to wall-clock values in a timezone without DST.
    # APScheduler 3.11.3 can otherwise skip a valid day across a forward shift.
    wall_trigger = copy(trigger)
    wall_trigger.timezone = timezone.utc
    candidate = _next_from_local_clock(wall_trigger, zone, now_utc)

    # In the first fold of a repeated hour, earlier wall times will still recur.
    second_fold = local_now.replace(fold=1).astimezone(timezone.utc)
    if second_fold > now_utc:
        repeated_start = _start_of_second_fold(zone, now_utc, second_fold)
        repeated = _next_from_local_clock(wall_trigger, zone, repeated_start)
        if repeated is not None and (candidate is None or repeated < candidate):
            candidate = repeated

    return candidate.astimezone(zone) if candidate is not None else None


def _next_from_local_clock(wall_trigger: CronTrigger, zone: tzinfo, earliest: datetime) -> datetime | None:
    wall_cursor = earliest.astimezone(zone).replace(tzinfo=timezone.utc)
    while True:
        wall = wall_trigger.get_next_fire_time(None, wall_cursor)
        if wall is None:
            return None
        for fold in (0, 1):
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if instant >= earliest and instant.astimezone(zone).replace(tzinfo=timezone.utc) == wall:
                return instant
        # Neither fold maps to a valid occurrence in the required UTC range.
        wall_cursor = wall + _ONE_SECOND


def _start_of_second_fold(zone: tzinfo, first: datetime, second: datetime) -> datetime:
    """Find the transition between the two UTC mappings of a repeated wall time."""
    first = first.replace(microsecond=0)
    second = second.replace(microsecond=0)
    while second - first > _ONE_SECOND:
        seconds = (second - first) // _ONE_SECOND
        middle = first + timedelta(seconds=seconds // 2)
        if middle.astimezone(zone).fold:
            second = middle
        else:
            first = middle
    return second
