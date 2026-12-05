"""Dispatch normal and recovered cron occurrences using the same durable queue."""
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

import database
from repositories.category_repository import CategoryRepository
from repositories.scanner_queue_repository import ScannerQueueRepository
from repositories.scheduler_repository import SchedulerRepository
from repositories.settings_repository import SettingsRepository
from services.scanner_queue import scanner_queue
from utils.cron_occurrence import latest_cron_occurrence
from utils.media_types import MEDIA_DB_TYPES


logger = logging.getLogger(__name__)
RECOVERY_WINDOW_SECONDS = 120


@dataclass(frozen=True)
class _ScheduleClock:
    now: datetime
    timezone: tzinfo
    cutoff: int
    lazy_cron: str
    lazy_changed: int | None

    def latest(self, cron, changed_epoch):
        cutoff = datetime.fromtimestamp(max(self.cutoff, changed_epoch or 0), timezone.utc)
        trigger = CronTrigger.from_crontab(cron, timezone=self.timezone)
        return latest_cron_occurrence(
            trigger, now=self.now, not_before=cutoff, window_seconds=RECOVERY_WINDOW_SECONDS,
        )


def initialize_schedule_baseline():
    return ScannerQueueRepository.get_or_create_schedule_baseline(int(datetime.now(timezone.utc).timestamp()))


def _read_clock(now):
    config = SettingsRepository.get_scan_schedule_settings()
    zone_name, zone_changed = config.get('TIMEZONE', ('UTC', None))
    lazy_cron, lazy_changed = config.get('LAZY_SCAN_CRON', ('', None))
    try:
        zone = ZoneInfo(zone_name)
    except (KeyError, TypeError, ValueError):
        zone = timezone.utc
    baseline = ScannerQueueRepository.get_or_create_schedule_baseline(int(now.timestamp()))
    return _ScheduleClock(now, zone, max(baseline, zone_changed or 0), lazy_cron, lazy_changed)


def _is_active(row):
    return row and row['schedule_enabled'] == 1 and row['cron_schedule'] and not row.get('pending_delete')


def _next_library_occurrence(row, clock):
    from services.scheduler_service import normalize_cron_expression

    return clock.latest(normalize_cron_expression(row['cron_schedule']), row.get('schedule_changed_epoch'))


def _queue_library(row, db_type, db_path, occurrence):
    return scanner_queue.enqueue_scheduled(
        'library_scan', occurrence, db_type=db_type, db_path=db_path,
        library_id=row['id'], physical_path=row['physical_path'], force=False,
        trigger_type='cron', is_cron=True,
    )


def enqueue_library_occurrence(db_type, db_path, library_id, expected_cron, *, now=None):
    clock = _read_clock(now or datetime.now(timezone.utc))
    row = CategoryRepository.get_library_by_id(db_type, library_id)
    if not _is_active(row) or row['cron_schedule'] != expected_cron:
        return None
    occurrence = _next_library_occurrence(row, clock)
    if occurrence is not None:
        return _queue_library(row, db_type, db_path, occurrence)
    return None


def _queue_lazy_occurrence(clock):
    if clock.lazy_cron:
        occurrence = clock.latest(clock.lazy_cron, clock.lazy_changed)
        if occurrence is not None:
            return scanner_queue.enqueue_scheduled('lazy_scan', occurrence)
    return None


def enqueue_lazy_occurrence(*, now=None):
    return _queue_lazy_occurrence(_read_clock(now or datetime.now(timezone.utc)))


def recover_scheduled_scans(*, now=None):
    """Recover only the newest recent slot for each configuration visible now."""
    clock = _read_clock(now or datetime.now(timezone.utc))
    try:
        _queue_lazy_occurrence(clock)
    except Exception as error:
        logger.warning('Could not recover lazy cover scan (%s)', type(error).__name__)

    for db_type in MEDIA_DB_TYPES:
        db_path = database.get_db_path(db_type)
        if not db_path.startswith('mariadb:') and not os.path.exists(db_path):
            continue
        try:
            rows = SchedulerRepository.get_scheduled_libraries(db_type)
        except Exception as error:
            logger.warning('Could not load %s scan schedules (%s)', db_type, type(error).__name__)
            continue
        for row in rows:
            try:
                occurrence = _next_library_occurrence(row, clock)
                if occurrence is None:
                    continue
                # Check the latest committed settings again before admitting the task.
                current = CategoryRepository.get_library_by_id(db_type, row['id'])
                if (_is_active(current) and current['cron_schedule'] == row['cron_schedule']
                        and current.get('schedule_changed_epoch') == row.get('schedule_changed_epoch')):
                    _queue_library(current, db_type, db_path, occurrence)
            except Exception as error:
                logger.warning('Could not recover %s library scan %s (%s)', db_type, row['id'], type(error).__name__)
