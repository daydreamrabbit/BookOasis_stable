"""Dashboard reading and listening values from the visible PostgreSQL catalog."""
from collections import Counter
from datetime import date, datetime, timedelta

from repositories.catalog import browsing_repository as browsing
from repositories.catalog import playable_media_repository as playable
from repositories.catalog.connection import connection
from repositories.catalog.reading_history_repository import recent_history
from repositories.catalog.settings_repository import SettingsRepository
from services.home_welcome_service import InvalidActivityYear
from services.catalog.profile import _profile_scope
from services.stats_service import reading_streak_days, stats_periods


_BOOK_TABS = {"general", "adult"}
_COLORS = ["#a855f7", "#38bdf8", "#34d399", "#f97316"]


def _scope(user_id, db_type, *, full_catalog=False):
    if db_type in _BOOK_TABS:
        sql = browsing._catalog_ctes("" if full_catalog else _profile_scope()) + f"""
        , dashboard_editions AS ({browsing._VISIBLE_EDITIONS})
        , dashboard_items AS (
            SELECT book_rows.* FROM book_rows
            JOIN dashboard_editions AS edition ON {browsing._EDITION_JOIN}
        )
        """
        return sql, browsing._parameters(user_id, db_type, None)
    return playable._VISIBLE + ", dashboard_items AS (SELECT * FROM visible_media)", playable._params(user_id, db_type)


def _daily(user_id, db_type, *, start=None, end=None):
    query, params = _scope(user_id, db_type)
    with connection() as conn:
        return conn.execute(
            query + """
            SELECT activity_date AS date, COALESCE(sum(activity.pages_read),0) AS pages_read,
                   COALESCE(sum(reading_seconds + listened_seconds),0) AS duration_seconds,
                   count(*) AS book_count
            FROM daily_item_activity AS activity JOIN dashboard_items AS item ON item.id = activity.item_id
            WHERE activity.user_id = %(user_id)s
              AND (%(start)s::date IS NULL OR activity_date >= %(start)s)
              AND (%(end)s::date IS NULL OR activity_date < %(end)s)
            GROUP BY activity_date ORDER BY activity_date
            """,
            {**params, "start": start, "end": end},
        ).fetchall()


def get_activity(db_type, user_id, year=None):
    today = date.today()
    try:
        year = int(year or today.year)
    except (ValueError, TypeError) as error:
        raise InvalidActivityYear() from error
    if not 2000 <= year <= 2100:
        raise InvalidActivityYear()
    rows = _daily(user_id, db_type, start=date(year, 1, 1), end=date(year + 1, 1, 1))
    return {"year": year, "today": today.isoformat(), "daily": [
        {**row, "date": row["date"].isoformat(), "duration_seconds": int(row["duration_seconds"])} for row in rows
    ]}


def get_today(db_type, user_id):
    today = date.today()
    rows = _daily(user_id, db_type, start=today, end=today + timedelta(days=1))
    row = rows[0] if rows else {}
    return {
        "duration_seconds": int(row.get("duration_seconds", 0)), "pages": row.get("pages_read", 0),
        "books": row.get("book_count", 0),
    }


def _local_midnight(day):
    return datetime.combine(day, datetime.min.time()).astimezone()


def _done(conn, user_id, db_type, *, year_start, month_start, week_start):
    sql, params = _scope(user_id, db_type)
    condition = "(is_completed OR epub_percent >= 99)" if db_type in _BOOK_TABS else "is_completed"
    bounds = {label: _local_midnight(day) for label, day in (
        ("year", year_start), ("month", month_start), ("week", week_start),
    )}
    return conn.execute(sql + f"""
        SELECT count(*) FILTER (WHERE last_activity_at >= %(year)s) AS year,
               count(*) FILTER (WHERE last_activity_at >= %(month)s) AS month,
               count(*) FILTER (WHERE last_activity_at >= %(week)s) AS week
        FROM dashboard_items WHERE {condition}
        """, {**params, **bounds},
    ).fetchone()


def _media_history(user_id, db_type):
    from api.catalog.playable_media import series_card

    query, params = _scope(user_id, db_type)
    with connection() as conn:
        rows = conn.execute(query + """
            SELECT item.*, stats.part_count, stats.total_duration
            FROM dashboard_items AS item
            CROSS JOIN LATERAL (
                SELECT count(*) AS part_count, COALESCE(sum(duration_seconds), 0) AS total_duration
                FROM media_parts WHERE item_id = item.id AND unavailable_at IS NULL
            ) AS stats
            WHERE item.last_activity_at IS NOT NULL
            ORDER BY item.last_activity_at DESC, item.id DESC LIMIT 30
            """, params,
        ).fetchall()
    return [{**series_card(row), "genre": row["genres"],
             "total_progress_pct": row["progress_percent"] or 0} for row in rows]


def _in_progress(history, *, playback):
    cards = []
    for item in history:
        position = item.get("pages_read") or 0
        if playback:
            percent = item.get("total_progress_pct") or 0
        elif item.get("last_epub_percent"):
            percent = item["last_epub_percent"]
        elif item.get("total_pages"):
            percent = position * 100 / item["total_pages"]
        else:
            percent = 10 if position else 0
        if percent > 0 and not item.get("is_completed"):
            cards.append({**item, "progress_pct": min(98, max(1, round(percent))),
                          "cover_url": item.get("cover_image"), "format": item.get("file_format")})
        if len(cards) == 2:
            break
    return cards


def get_insights(db_type, user_id):
    periods = stats_periods()
    today = periods["today"]
    goal = SettingsRepository.get_user_value(user_id, "ANNUAL_READING_GOAL")
    if goal is None:
        goal = SettingsRepository.get_value("ANNUAL_READING_GOAL")
    annual_target = max(1, int(goal)) if goal and goal.isdecimal() else 30
    with connection() as conn:
        done = _done(conn, user_id, db_type, year_start=today.replace(month=1, day=1),
                     month_start=periods["month_start"], week_start=periods["week_start"])
    read_dates = {row["date"] for row in _daily(user_id, db_type)}
    history = recent_history(user_id, db_type) if db_type in _BOOK_TABS else _media_history(user_id, db_type)
    genres = Counter(row.get("genre") or (row.get("file_format") or "기타/단행본").upper() for row in history)
    distribution = [
        {"name": name, "count": count, "pct": round(count * 100 / len(history)), "color": _COLORS[index]}
        for index, (name, count) in enumerate(genres.most_common(4))
    ]
    return {
        "streak": {"days": reading_streak_days(read_dates, today, minimum_one=True),
                   "last_7_days": [today - timedelta(days=delta) in read_dates for delta in range(6, -1, -1)]},
        "currently_reading": _in_progress(history, playback=db_type not in _BOOK_TABS),
        "annual_goal": {"year": today.year, "target": annual_target, "completed": done["year"],
                        "pct": min(100, int(done["year"] * 100 / annual_target))},
        "monthly_challenge": {"month_name": today.strftime("%B"), "target": 5, "completed": done["month"],
                              "pct": min(100, done["month"] * 20)},
        "genre_breakdown": distribution,
    }


def _collection_for_stats(conn, user_id, db_type, periods):
    sql, params = _scope(user_id, db_type, full_catalog=True)
    if db_type == "audiobook":
        count_sql = """
            count(*) AS series, COALESCE(sum(
                (SELECT count(*) FROM media_parts AS part WHERE part.item_id = item.id AND part.unavailable_at IS NULL)
            ),0) AS books, count(*) AS audio, 0 AS comic, 0 AS ebook, 0 AS pdf, 0 AS other
        """
    else:
        count_sql = """
            count(DISTINCT (library_id, series_id, standalone_id)) AS series, count(*) AS books,
            count(*) FILTER (WHERE lower(file_format) IN ('cbz','zip','cbr','rar','imgdir')) AS comic,
            count(*) FILTER (WHERE lower(file_format) IN ('epub','txt')) AS ebook,
            count(*) FILTER (WHERE lower(file_format) = 'pdf') AS pdf,
            0 AS audio,
            count(*) FILTER (WHERE lower(file_format) NOT IN ('cbz','zip','cbr','rar','imgdir','epub','txt','pdf')) AS other
        """
    row = conn.execute(
        sql + f"""
        SELECT {count_sql}, count(*) FILTER (WHERE created_at >= %(week)s) AS added_week,
               count(*) FILTER (WHERE created_at >= %(month)s) AS added_month
        FROM dashboard_items AS item
        """,
        {**params, "week": _local_midnight(periods["week_start"]), "month": _local_midnight(periods["month_start"])},
    ).fetchone()
    formats = {key: row.pop(key) for key in ("comic", "ebook", "pdf", "audio", "other")}
    return {**row, "books": int(row["books"]), "formats": formats}


def get_stats(db_type, user_id, *, adult_access, audiobook_access):
    periods = stats_periods()
    today, month, week = periods["today"], periods["month_start"], periods["week_start"]
    media = db_type == "audiobook"
    sql, params = _scope(user_id, db_type)
    with connection() as conn:
        collection = _collection_for_stats(conn, user_id, db_type, periods)
        done = _done(conn, user_id, db_type, year_start=today.replace(month=1, day=1),
                     month_start=month, week_start=week)
        rows = conn.execute(sql + """
            SELECT COALESCE(sum(activity.pages_read) FILTER (WHERE activity_date >= %(week)s),0) AS pages_week,
                   COALESCE(sum(activity.pages_read) FILTER (WHERE activity_date >= %(month)s),0) AS pages_month,
                   COALESCE(sum(reading_seconds + listened_seconds) FILTER (WHERE activity_date >= %(week)s),0) AS seconds_week,
                   COALESCE(sum(reading_seconds + listened_seconds) FILTER (WHERE activity_date >= %(month)s),0) AS seconds_month,
                   count(DISTINCT item.id) FILTER (WHERE activity_date >= %(week)s) AS books_week,
                   count(DISTINCT activity_date) FILTER (WHERE activity_date >= %(week)s) AS days_week,
                   ARRAY(SELECT DISTINCT active.activity_date FROM daily_item_activity AS active
                         JOIN dashboard_items AS seen ON seen.id = active.item_id
                         WHERE active.user_id = %(user_id)s) AS read_dates
            FROM daily_item_activity AS activity JOIN dashboard_items AS item ON item.id = activity.item_id
            WHERE activity.user_id = %(user_id)s AND activity_date BETWEEN %(start)s AND %(today)s
            """, {**params, "week": week, "month": month, "start": min(week, month), "today": today},
        ).fetchone()
    dates = rows.pop("read_dates")
    if media:
        rows.pop("pages_week")
        rows.pop("pages_month")
    types = ["general"]
    if adult_access:
        types.append("adult")
    if audiobook_access:
        from repositories.catalog.catalog_repository import CatalogRepository

        if CatalogRepository.list_libraries(user_id, db_type="audiobook"):
            types.append("audiobook")
    return {
        "type": db_type, "types": types, "period": {key: day.isoformat() for key, day in periods.items()},
        "collection": collection, "activity": {
            "kind": "listening" if media else "reading", **{key: int(value) for key, value in rows.items()},
            "completed_week": done["week"], "completed_month": done["month"],
            "streak_days": reading_streak_days(dates, today),
        },
    }
