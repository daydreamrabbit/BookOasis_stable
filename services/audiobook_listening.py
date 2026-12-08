"""Listening time implied by two consecutive audiobook progress saves.

The player saves its position about every ten seconds while playing and again on
pause, seek or close. Between two saves the listener heard at most the stretch
the position moved forward, and never more than the wall-clock time that passed.
Moving backwards adds nothing.

The player also reports how much of the title it actually played since its own
previous save (played_seconds: position changes between playback ticks, without
seeks). A jump ahead (seek, chapter change) therefore adds only what was played,
even after a long pause. Pages loaded before that report existed send nothing;
for them a jump ahead adds at most the seconds that elapsed since the last save.
"""

# A title with no saved position counts only a start from the very beginning.
FRESH_START_LIMIT_SECONDS = 60
# Saves arrive a few seconds late (request time, rounding of stored timestamps).
CLOCK_GRACE_SECONDS = 5
# Without a usable previous timestamp one save adds at most about one autosave interval.
UNKNOWN_ELAPSED_LIMIT_SECONDS = 30
# No single save can add more than this, however long the gap.
MAX_SECONDS_PER_SAVE = 600


def _number(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number and number not in (float('inf'), float('-inf')) else default


def listened_seconds(previous, part_id, position, playback_rate=1.0, played=None):
    """Return whole wall-clock seconds heard since the previous save of this title.

    previous: None when the reader has no saved position for this title, else a
    mapping with current_track_id, current_time and elapsed_seconds (seconds since
    that save, measured by the database clock; None when unknown).
    played: seconds of the title the player played since its previous save, or None
    when the page did not report it.
    """
    rate = _number(playback_rate, 1.0)
    rate = min(4.0, max(0.25, rate if rate > 0 else 1.0))
    position = max(0.0, _number(position))
    reported = None if played is None else _number(played, None)
    if reported is not None:
        reported = max(0.0, reported)
    if previous is None:
        if reported is not None:
            return int(round(min(min(position, reported) / rate, FRESH_START_LIMIT_SECONDS)))
        if position > FRESH_START_LIMIT_SECONDS:
            return 0
        return int(round(min(position / rate, FRESH_START_LIMIT_SECONDS)))

    previous_part = previous.get('current_track_id')
    same_part = (previous_part is None and part_id is None) or (
        previous_part is not None and part_id is not None and str(previous_part) == str(part_id))
    advanced = position - max(0.0, _number(previous.get('current_time'))) if same_part else position
    if advanced <= 0:
        return 0
    if reported is not None:
        advanced = min(advanced, reported)
    heard = advanced / rate
    elapsed = previous.get('elapsed_seconds')
    if elapsed is None:
        limit = UNKNOWN_ELAPSED_LIMIT_SECONDS
    else:
        limit = max(0.0, _number(elapsed)) + CLOCK_GRACE_SECONDS
    return int(round(min(heard, limit, MAX_SECONDS_PER_SAVE)))
