"""공용 UTC 타임스탬프 유틸리티.

기존에는 파일마다 UTC ISO 문자열을 만드는 방식이 달랐다
(예: datetime.utcnow().isoformat() + 'Z' vs datetime.now(timezone.utc).isoformat()).
전자는 'Z' 접미사, 후자는 '+00:00' 오프셋을 붙여 결과 문자열 형태가 달랐으므로
외부에 노출되는 UTC 타임스탬프(webhook 페이로드, 화이트리스트 기록 등)는 이 헬퍼로 통일한다.
"""
from datetime import datetime, timezone


def utc_now_iso():
    """UTC 기준 'YYYY-MM-DDTHH:MM:SS.ffffffZ' 형태의 ISO8601 문자열을 반환한다."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f') + 'Z'


def scan_completion_times():
    """Return the same completion instant as a legacy local value and as ISO 8601."""
    completed = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
    return completed.strftime('%Y-%m-%d %H:%M:%S'), completed.isoformat()


def _scan_datetime(value):
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) < 16:
        return None
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def library_scan_time_iso(legacy_value, recorded_value):
    """Keep the recorded offset only if it still matches the library's last scan."""
    legacy = _scan_datetime(legacy_value)
    if legacy is None:
        return None
    if legacy.utcoffset() is not None:
        return legacy.isoformat()
    recorded = _scan_datetime(recorded_value)
    if recorded and recorded.utcoffset() is not None and recorded.replace(tzinfo=None) == legacy:
        return recorded.isoformat()
    return None


def queue_scan_time_iso(value):
    """Queue writers store local wall time. Ambiguous or skipped wall times have no offset."""
    stamp = _scan_datetime(value)
    if stamp is None:
        return None
    if stamp.utcoffset() is not None:
        return stamp.isoformat()
    try:
        first = stamp.replace(fold=0).astimezone()
        second = stamp.replace(fold=1).astimezone()
    except (OSError, OverflowError, ValueError):
        return None
    if first.utcoffset() != second.utcoffset() or first.replace(tzinfo=None) != stamp:
        return None
    return first.isoformat()


def scan_elapsed(start_time):
    """스캔 시작시각(start_time, naive local datetime) 기준으로 지금까지의 경과시간(초)과
    지금 시각의 'YYYY-MM-DD HH:MM:SS' 문자열을 함께 반환한다.
    (scheduler_service.py/cover_scan_service.py에 각각 따로 있던 duration/end_str 계산 중복을 통합)"""
    end_time = datetime.now()
    duration = (end_time - start_time).total_seconds()
    return duration, end_time.strftime('%Y-%m-%d %H:%M:%S')
