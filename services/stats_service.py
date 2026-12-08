"""Numbers of the built-in statistics view (sidebar 'Statistics').

Everything is computed for the signed-in reader and one library type at a time.

- collection: what that reader's library list shows. Shelves need a grant in
  user_category_permissions (has_access=1) and must not be pending deletion; deleted
  volumes are left out; a series counts only when its level is within the reader's
  content rating (repositories.rated_series_page). Admins follow their grants as the
  library list, the home insights and the profile do.
- activity: the reader's own reading (user_reading_log, user_progress) or listening
  (audiobook_listen_log, audiobook_progress) on granted shelves, with the same rules
  as the home insights card and the profile so the numbers agree. Like those, it is
  not limited by the content rating: it is the reader's own history. Streaks count
  the days in the daily logs, so reading or hearing one title on several days counts
  every day. The home card reads its reading streak from the same days
  (reading_days) but keeps a minimum of one day once anything was read; its
  audiobook streak only sees each title's last-listened date.

The week starts on Monday 00:00 and the month on the 1st 00:00, in server local time.
"""
import datetime
import threading
import time

import database

STATS_DB_TYPES = ('general', 'adult', 'audiobook')
STATS_ENABLED_KEY = 'STATS_ENABLED'
COLLECTION_CACHE_SECONDS = 120
_COLLECTION_CACHE_LIMIT = 256
_collection_cache = {}
_collection_cache_lock = threading.Lock()


def stats_enabled():
    """The admin switch in general settings. Missing or unreadable means on."""
    from services.settings_service import SettingsService
    return str(SettingsService.get(STATS_ENABLED_KEY, '1') or '1').strip() != '0'


def stats_periods(now=None):
    now = now or datetime.datetime.now()
    today = now.date()
    return {
        'today': today,
        'week_start': today - datetime.timedelta(days=today.weekday()),
        'month_start': today.replace(day=1),
    }


def reading_streak_days(read_dates, today, *, minimum_one=False):
    """Consecutive days with activity ending today, or yesterday while today has none yet.

    minimum_one: the home insights card shows at least one day once anything was
    ever read. The statistics view shows 0 when there is no current run.
    """
    dates = {str(value)[:10] for value in read_dates if value}
    check = today if today.isoformat() in dates else today - datetime.timedelta(days=1)
    streak = 0
    while check.isoformat() in dates:
        streak += 1
        check -= datetime.timedelta(days=1)
    if streak == 0 and dates and minimum_one:
        streak = 1
    return streak


def reading_days(db_type, user_id):
    """Days in the daily reading log (general or adult) on granted shelves and live volumes.

    The home insights card and the statistics view count reading streaks from these
    days. user_progress keeps only the last date of each book, so a book read on
    several days would count once there.
    """
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT DISTINCT l.read_date AS read_date
            FROM user_reading_log l JOIN books b ON b.id=l.book_id
            WHERE l.user_id=? AND COALESCE(b.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=l.user_id
                          AND p.library_id=b.library_id AND p.has_access=1)
        """, (user_id,))
        return [str(row['read_date'])[:10] for row in cursor.fetchall() if row['read_date']]


def _content_rating(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 18


def _count(row, key):
    try:
        return max(0, int((row or {}).get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _db_clock_bounds(cursor, periods):
    """Week and month starts in the clock of columns filled by CURRENT_TIMESTAMP.

    SQLite stores those in UTC and MariaDB in its session time zone, while the
    periods are local. The offset between the two clocks is rounded to a quarter
    hour so request latency does not move it.
    """
    now = datetime.datetime.now()
    cursor.execute('SELECT CURRENT_TIMESTAMP AS db_now')
    row = cursor.fetchone()
    value = row['db_now'] if row else None
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace('T', ' ')[:19])
        except ValueError:
            value = None
    offset = datetime.timedelta(0)
    if isinstance(value, datetime.datetime):
        offset = datetime.timedelta(seconds=round((value - now).total_seconds() / 900) * 900)
    return tuple((datetime.datetime.combine(periods[key], datetime.time()) + offset).strftime('%Y-%m-%d %H:%M:%S')
                 for key in ('week_start', 'month_start'))


def _granted_library_ids(cursor, user_id):
    cursor.execute('SELECT library_id FROM user_category_permissions WHERE user_id=? AND has_access=1', (user_id,))
    return tuple(sorted(int(row['library_id']) for row in cursor.fetchall()))


def _active_library_clause(conn, db_type, alias):
    from repositories.rated_series_page import _has_pending_delete_column
    if not _has_pending_delete_column(conn, db_type):
        return ''
    return (f' AND NOT EXISTS (SELECT 1 FROM libraries l WHERE l.id={alias}.library_id'
            ' AND COALESCE(l.pending_delete,0)<>0)')


def _audiobook_collection(conn, user_id, bounds):
    """Titles and tracks of the reader's audiobook shelves, as the audiobook shelf badges count them."""
    cursor = conn.cursor()
    cursor.execute(f"""
        SELECT COUNT(*) AS series, COALESCE(SUM(a.total_tracks),0) AS books,
               COALESCE(SUM(CASE WHEN a.created_at>=? THEN 1 ELSE 0 END),0) AS added_week,
               COALESCE(SUM(CASE WHEN a.created_at>=? THEN 1 ELSE 0 END),0) AS added_month
        FROM audiobooks a
        WHERE COALESCE(a.is_deleted,0)=0
          AND a.library_id IN (SELECT p.library_id FROM user_category_permissions p
                               WHERE p.user_id=? AND p.has_access=1)
          {_active_library_clause(conn, 'audiobook', 'a')}
    """, (*bounds, user_id))
    row = dict(cursor.fetchone() or {})
    series = _count(row, 'series')
    return {
        'series': series,
        'books': _count(row, 'books'),
        'formats': {'comic': 0, 'ebook': 0, 'pdf': 0, 'audio': series, 'other': 0},
        'added_week': _count(row, 'added_week'),
        'added_month': _count(row, 'added_month'),
    }


def _collection(db_type, user_id, rating, periods):
    from repositories.rated_series_page import reader_collection_summary
    from services.content_rating_service import ContentRatingService
    from services.series_service import books_cache_generation

    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        bounds = _db_clock_bounds(cursor, periods)
        scope = _granted_library_ids(cursor, user_id)
    keywords = tuple(ContentRatingService.get_adult_keywords()) if db_type != 'audiobook' and rating < 20 else ()
    key = (int(user_id), db_type, rating, scope, keywords, books_cache_generation(db_type), bounds)
    moment = time.monotonic()
    with _collection_cache_lock:
        cached = _collection_cache.get(key)
        if cached and moment - cached[0] < COLLECTION_CACHE_SECONDS:
            return dict(cached[1], formats=dict(cached[1]['formats']))
    if db_type == 'audiobook':
        with database.connection(db_type) as conn:
            result = _audiobook_collection(conn, user_id, bounds)
    else:
        result = reader_collection_summary(db_type, user_id, rating, bounds)
    with _collection_cache_lock:
        if len(_collection_cache) >= _COLLECTION_CACHE_LIMIT:
            for stale in sorted(_collection_cache, key=lambda item: _collection_cache[item][0])[:_COLLECTION_CACHE_LIMIT // 4]:
                _collection_cache.pop(stale, None)
        _collection_cache[key] = (moment, result)
    return dict(result, formats=dict(result['formats']))


def clear_collection_cache():
    with _collection_cache_lock:
        _collection_cache.clear()


def _windows(periods):
    week, month, today = periods['week_start'], periods['month_start'], periods['today']
    return week.isoformat(), month.isoformat(), min(week, month).isoformat(), (today + datetime.timedelta(days=1)).isoformat()


def _reading_activity(db_type, user_id, periods):
    """Pages and time from the daily reading log; completions as the home insights card counts them."""
    week, month, start, end = _windows(periods)
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT COALESCE(SUM(CASE WHEN l.read_date>=? THEN l.pages_read_delta ELSE 0 END),0) AS pages_week,
                   COALESCE(SUM(CASE WHEN l.read_date>=? THEN l.pages_read_delta ELSE 0 END),0) AS pages_month,
                   COALESCE(SUM(CASE WHEN l.read_date>=? THEN l.duration_seconds ELSE 0 END),0) AS seconds_week,
                   COALESCE(SUM(CASE WHEN l.read_date>=? THEN l.duration_seconds ELSE 0 END),0) AS seconds_month,
                   COUNT(DISTINCT CASE WHEN l.read_date>=? THEN l.book_id END) AS books_week,
                   COUNT(DISTINCT CASE WHEN l.read_date>=? THEN l.read_date END) AS days_week
            FROM user_reading_log l JOIN books b ON b.id=l.book_id
            WHERE l.user_id=? AND l.read_date>=? AND l.read_date<? AND COALESCE(b.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=l.user_id
                          AND p.library_id=b.library_id AND p.has_access=1)
        """, (week, month, week, month, week, week, user_id, start, end))
        log = dict(cursor.fetchone() or {})
        cursor.execute("""
            SELECT COUNT(DISTINCT CASE WHEN p.last_read_at>=? THEN p.book_id END) AS completed_week,
                   COUNT(DISTINCT CASE WHEN p.last_read_at>=? THEN p.book_id END) AS completed_month
            FROM user_progress p JOIN books b ON b.id=p.book_id
            JOIN user_category_permissions ucp ON ucp.library_id=b.library_id
                 AND ucp.user_id=p.user_id AND ucp.has_access=1
            WHERE p.user_id=? AND (p.is_completed=1 OR p.last_epub_percent>=99)
              AND COALESCE(b.is_deleted,0)=0 AND p.last_read_at>=?
        """, (week + ' 00:00:00', month + ' 00:00:00', user_id, start + ' 00:00:00'))
        done = dict(cursor.fetchone() or {})
    return {
        'kind': 'reading',
        **{key: _count(log, key) for key in ('pages_week', 'pages_month', 'seconds_week', 'seconds_month',
                                             'books_week', 'days_week')},
        'completed_week': _count(done, 'completed_week'),
        'completed_month': _count(done, 'completed_month'),
        'streak_days': reading_streak_days(reading_days(db_type, user_id), periods['today']),
    }


def _listening_activity(user_id, periods):
    """Listening time from the daily listening log; completions from the saved audiobook progress."""
    week, month, start, end = _windows(periods)
    with database.connection('audiobook') as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT COALESCE(SUM(CASE WHEN g.listen_date>=? THEN g.listened_seconds ELSE 0 END),0) AS seconds_week,
                   COALESCE(SUM(CASE WHEN g.listen_date>=? THEN g.listened_seconds ELSE 0 END),0) AS seconds_month,
                   COUNT(DISTINCT CASE WHEN g.listen_date>=? THEN g.audiobook_id END) AS books_week,
                   COUNT(DISTINCT CASE WHEN g.listen_date>=? THEN g.listen_date END) AS days_week
            FROM audiobook_listen_log g JOIN audiobooks a ON a.id=g.audiobook_id
            WHERE g.user_id=? AND g.listen_date>=? AND g.listen_date<? AND COALESCE(a.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=g.user_id
                          AND p.library_id=a.library_id AND p.has_access=1)
        """, (week, month, week, week, user_id, start, end))
        log = dict(cursor.fetchone() or {})
        week_db, month_db = _db_clock_bounds(cursor, periods)
        cursor.execute("""
            SELECT COUNT(DISTINCT CASE WHEN p.last_listened_at>=? THEN p.audiobook_id END) AS completed_week,
                   COUNT(DISTINCT CASE WHEN p.last_listened_at>=? THEN p.audiobook_id END) AS completed_month
            FROM audiobook_progress p JOIN audiobooks a ON a.id=p.audiobook_id
            JOIN user_category_permissions ucp ON ucp.library_id=a.library_id
                 AND ucp.user_id=p.user_id AND ucp.has_access=1
            WHERE p.user_id=? AND COALESCE(p.is_completed,0)=1 AND COALESCE(a.is_deleted,0)=0
              AND p.last_listened_at>=?
        """, (week_db, month_db, user_id, min(week_db, month_db)))
        done = dict(cursor.fetchone() or {})
        # The home card takes one last-listened date per title in the database clock, so a title
        # played every day counts once. The daily listening log has every local day. Unlike the
        # home card, a listening history that ended before yesterday gives a streak of 0.
        cursor.execute("""
            SELECT DISTINCT g.listen_date AS listen_date
            FROM audiobook_listen_log g JOIN audiobooks a ON a.id=g.audiobook_id
            WHERE g.user_id=? AND g.listened_seconds>0 AND COALESCE(a.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=g.user_id
                          AND p.library_id=a.library_id AND p.has_access=1)
        """, (user_id,))
        listen_dates = [row['listen_date'] for row in cursor.fetchall()]
    return {
        'kind': 'listening',
        **{key: _count(log, key) for key in ('seconds_week', 'seconds_month', 'books_week', 'days_week')},
        'completed_week': _count(done, 'completed_week'),
        'completed_month': _count(done, 'completed_month'),
        'streak_days': reading_streak_days(listen_dates, periods['today']),
    }


def _has_open_grant(db_type, user_id):
    try:
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                SELECT 1 AS found FROM user_category_permissions p
                JOIN libraries l ON l.id=p.library_id
                WHERE p.user_id=? AND p.has_access=1 {_active_library_clause(conn, db_type, 'p')}
                LIMIT 1
            """, (user_id,))
            return cursor.fetchone() is not None
    except Exception as error:
        print(f'[Stats] {db_type} shelves could not be checked ({type(error).__name__})')
        return False


def available_types(user_id, *, adult_access, audiobook_access):
    """Library types the selector offers: general always, adult with access, audiobook with a granted shelf."""
    types = ['general']
    if adult_access:
        types.append('adult')
    if audiobook_access and _has_open_grant('audiobook', user_id):
        types.append('audiobook')
    return types


class StatsService:
    @staticmethod
    def get_summary(db_type, user_id, content_rating_max, *, adult_access=False, audiobook_access=False, now=None):
        if db_type not in STATS_DB_TYPES:
            raise ValueError(db_type)
        now = now or datetime.datetime.now()
        periods = stats_periods(now)
        rating = _content_rating(content_rating_max)
        collection = _collection(db_type, user_id, rating, periods)
        if db_type == 'audiobook':
            activity = _listening_activity(user_id, periods)
        else:
            activity = _reading_activity(db_type, user_id, periods)
        return {
            'type': db_type,
            'types': available_types(user_id, adult_access=adult_access, audiobook_access=audiobook_access),
            'period': {key: value.isoformat() for key, value in periods.items()},
            'collection': collection,
            'activity': activity,
        }
