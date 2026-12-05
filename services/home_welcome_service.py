"""Small user-owned banner preferences and daily reading-log aggregate."""
import datetime
import json
import re
from urllib.parse import urlsplit
import database


class WelcomeConfigError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class InvalidActivityYear(ValueError):
    """The requested reading activity year is invalid."""


def validate_welcome_config(value):
    try:
        data = json.loads(value)
    except (ValueError, TypeError) as error:
        raise WelcomeConfigError('home_welcome_invalid') from error
    if not isinstance(data, dict):
        raise WelcomeConfigError('home_welcome_invalid')
    for key, limit in (('eyebrow', 80), ('title', 200), ('subtitle', 200)):
        if not isinstance(data.get(key), str) or len(data[key]) > limit:
            raise WelcomeConfigError('home_welcome_text_length')
    images = data.get('images')
    if not isinstance(images, list) or not 1 <= len(images) <= 6:
        raise WelcomeConfigError('home_welcome_image_count')
    for image in images:
        if not isinstance(image, str) or len(image) > 480 or re.search(r'[\s\\]', image):
            raise WelcomeConfigError('home_welcome_image_invalid')
        try:
            url = urlsplit(image)
        except ValueError as error:
            raise WelcomeConfigError('home_welcome_image_invalid') from error
        local = image.startswith('/') and not image.startswith('//')
        if not local and not (url.scheme == 'https' and url.hostname):
            raise WelcomeConfigError('home_welcome_image_scheme')
        if url.username or url.password:
            raise WelcomeConfigError('home_welcome_image_credentials')
    goal = data.get('goal_minutes', 60)
    quote = data.get('quote', '조금씩이라도 계속 읽는 것이 중요합니다.')
    if isinstance(goal, bool) or not isinstance(goal, int) or not 1 <= goal <= 1440:
        raise WelcomeConfigError('home_welcome_goal_range')
    if not isinstance(quote, str) or len(quote) > 160:
        raise WelcomeConfigError('home_welcome_quote_length')
    normalized = {key: data[key] for key in ('eyebrow', 'title', 'subtitle', 'images')}
    if 'goal_minutes' in data or 'quote' in data:
        normalized.update(goal_minutes=goal, quote=quote)
    return json.dumps(normalized, ensure_ascii=False)


def get_today_reading(db_type, user_id, today=None):
    today = today or datetime.date.today()
    start = today.isoformat()
    end = (today + datetime.timedelta(days=1)).isoformat()
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute('''SELECT COALESCE(SUM(l.duration_seconds),0) AS duration_seconds,
            COALESCE(SUM(l.pages_read_delta),0) AS pages, COUNT(DISTINCT l.book_id) AS books
            FROM user_reading_log l JOIN books b ON b.id=l.book_id
            WHERE l.user_id=? AND l.read_date>=? AND l.read_date<? AND COALESCE(b.is_deleted,0)=0
            AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=l.user_id
                AND p.library_id=b.library_id AND p.has_access=1)''', (user_id, start, end))
        row = dict(cursor.fetchone())
    return {key: max(0, int(row[key] or 0)) for key in ('duration_seconds', 'pages', 'books')}


def get_reading_activity(db_type, user_id, year=None):
    today = datetime.date.today()
    try:
        year = int(year or today.year)
    except (TypeError, ValueError) as error:
        raise InvalidActivityYear() from error
    if not 2000 <= year <= 2100:
        raise InvalidActivityYear()
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute('''SELECT DATE(l.read_date) AS activity_date,
            COALESCE(SUM(l.duration_seconds),0) AS duration_seconds,
            COALESCE(SUM(l.pages_read_delta),0) AS pages_read,
            COUNT(DISTINCT l.book_id) AS book_count
            FROM user_reading_log l JOIN books b ON b.id=l.book_id
            WHERE l.user_id=? AND l.read_date>=? AND l.read_date<? AND COALESCE(b.is_deleted,0)=0
            AND EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.user_id=l.user_id
                AND p.library_id=b.library_id AND p.has_access=1)
            GROUP BY DATE(l.read_date) ORDER BY activity_date''', (user_id, f'{year}-01-01', f'{year+1}-01-01'))
        daily = [dict(row) for row in cursor.fetchall()]
    return {'year': year, 'today': today.isoformat(), 'daily': [
        {'date': str(row['activity_date'])[:10], **{key: max(0, int(row[key] or 0))
         for key in ('duration_seconds', 'pages_read', 'book_count')}} for row in daily]}
