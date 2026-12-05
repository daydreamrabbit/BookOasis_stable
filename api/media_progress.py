"""Read the shared audio and video playback checkpoint request and response."""

from dataclasses import dataclass
from functools import wraps
from math import isfinite

from flask import make_response, request

from api.helpers.validation import parse_media_id


class ProgressInputError(ValueError):
    pass


@dataclass(frozen=True)
class MediaProgress:
    part_id: int | None
    current_time: float
    playback_rate: float
    is_completed: int

    @classmethod
    def read(cls, part_key):
        # The browser also submits JSON with sendBeacon and a text content type.
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict) or not data.keys() & {
            part_key, 'current_time', 'playback_rate', 'is_completed',
        }:
            raise ProgressInputError('invalid_body')
        part_id = data.get(part_key)
        if part_id is not None:
            part_id = parse_media_id(part_id)
            if part_id is None:
                raise ProgressInputError('invalid_part')

        current_time = _progress_number(data.get('current_time', 0.0), 'invalid_time')
        playback_rate = _progress_number(data.get('playback_rate', 1.0), 'invalid_rate')
        if playback_rate == 0:
            raise ProgressInputError('invalid_rate')

        completed = data.get('is_completed', False)
        if isinstance(completed, str):
            completed = completed.strip().lower()
        if completed in (True, 1, '1', 'true'):
            is_completed = 1
        elif completed in (False, 0, '0', 'false', None):
            is_completed = 0
        else:
            raise ProgressInputError('invalid_completion')
        return cls(part_id, current_time, playback_rate, is_completed)


def _progress_number(value, error):
    if isinstance(value, bool):
        raise ProgressInputError(error)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ProgressInputError(error) from None
    if not isfinite(number) or number < 0:
        raise ProgressInputError(error)
    return number


def progress_percent(seconds, duration):
    duration = float(duration or 0.0)
    return min(100.0, (seconds / duration) * 100.0) if duration > 0 else 0.0


def title_progress_percent(seconds, duration, part):
    if part is not None:
        part_duration = float(part['duration'] or 0)
        if part_duration > 0:
            seconds = min(seconds, part_duration)
        seconds += float(part['preceding_duration'])
    return progress_percent(seconds, duration)


def private_progress(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        response = make_response(handler(*args, **kwargs))
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
        return response
    return wrapped
