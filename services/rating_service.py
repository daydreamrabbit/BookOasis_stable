"""Built-in series ratings (별점) for the general and adult libraries.

Every reader keeps one rating per series: 0.5 .. 5 in steps of 0.5. A series is
the pair [library_id, series_name] of the rated book, so all volumes and both
detail screens share one rating. Ratings are stored in the `settings` table of
the library's own database under

    <prefix><sha256(json.dumps([int(library_id), str(series_name)], ensure_ascii=False))>:<user_id>

general uses ``series_rating:``. adult keeps ``rabbit_plugins:adult_rating:``,
the keys the Rabbit adult-rating widget wrote, so earlier ratings stay visible
and an older release still reads ratings saved by this one. The identity is
Rabbit's exactly, including ``str(None) == 'None'`` for a book without a series
name; list sorting and profile lists hash the same way.

Audiobook and video libraries have no built-in ratings; a plugin that declares
``rating_widget`` for them keeps working through the plugin route.
"""
import hashlib
import json

from flask import has_request_context, session

from repositories import series_ratings as store
from repositories.category_lifecycle import library_writable
from repositories.library_access import has_library_access
from services.content_rating_service import LEVEL_18, ContentRatingService
from services.settings_service import SettingsService
from utils.db_engine import is_postgresql_mode

RATED_TYPES = ('general', 'adult')
KEY_PREFIXES = store.KEY_PREFIXES
# Sort exports name how the hashes were made. 'adult_series' is the name the
# Rabbit export used for the same [library_id, series_name] hash.
SORT_IDENTITY = 'library_series'
SERIES_IDENTITIES = (SORT_IDENTITY, 'adult_series')
ENABLED_SETTING = 'RATINGS_ENABLED'
VALID_RATINGS = frozenset(step / 2 for step in range(1, 11))


class RatingRefused(Exception):
    """A rating request this reader may not make. `code` and `message_key` go to the client."""

    def __init__(self, code, message_key, status=400):
        super().__init__(code)
        self.code = code
        self.message_key = message_key
        self.status = status


def enabled():
    return str(SettingsService.get(ENABLED_SETTING, '1')).strip() != '0'


def series_hash(library_id, series_name):
    # str(): a NULL series_name hashes as 'None', as the Rabbit adult keys did.
    identity = json.dumps([int(library_id), str(series_name)], ensure_ascii=False)
    return hashlib.sha256(identity.encode()).hexdigest()


def _rating_value(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value in VALID_RATINGS else None


def _reader():
    if not has_request_context() or not session.get('user_id'):
        raise RatingRefused('login_required', 'api.login_required', 401)
    try:
        user_id = int(session['user_id'])
    except (TypeError, ValueError):
        raise RatingRefused('login_required', 'api.login_required', 401)
    if user_id < 1:
        raise RatingRefused('login_required', 'api.login_required', 401)
    return user_id


def _scope(db_type, context):
    """Check the reader may rate the named book; return (series prefix, user_id)."""
    if db_type not in RATED_TYPES:
        raise RatingRefused('rating_provider_unavailable', 'api.err_rating_provider_unavailable', 404)
    if not enabled():
        raise RatingRefused('ratings_disabled', 'api.err_ratings_disabled', 404)
    user_id = _reader()
    if session.get('is_default_password') == 1:
        raise RatingRefused('default_password_change_required', 'api.default_pw_change_required', 403)
    if db_type == 'adult' and session.get('has_adult_access') != 1:
        raise RatingRefused('rating_adult_forbidden', 'api.err_no_adult_access', 403)
    context = context or {}
    try:
        book_id = int(context.get('book_id'))
    except (TypeError, ValueError):
        book_id = 0
    if is_postgresql_mode():
        from repositories.catalog.browsing_repository import BrowsingRepository

        detail = BrowsingRepository.get_series_detail(user_id, db_type, representative_book_id=book_id) if 0 < book_id < 2**63 else None
        book = next((row for row in detail['books'] if row['id'] == book_id), None) if detail else None
        if not book or book['hide_title']:
            raise RatingRefused('rating_book_not_found', 'api.err_rating_book_not_found')
        _check_library_context(context, book['library_id'])
        return (book['library_id'], series_hash(book['library_id'], book['series_name'])), user_id
    book = store.find_book(db_type, book_id) if book_id > 0 else None
    # A book the reader may not open is refused exactly like a missing one, so the
    # answer never tells whether an id exists, was deleted, or which library holds it.
    not_found = RatingRefused('rating_book_not_found', 'api.err_rating_book_not_found')
    if not book:
        raise not_found
    if session.get('role') == 'admin':
        # Administrators need no grant, but a library being deleted or moved is closed
        # to them too: a move copies the ratings it finds, so a change in between conflicts.
        if not library_writable(db_type, book['library_id']):
            raise not_found
    elif not has_library_access(db_type, user_id, book['library_id']):
        raise not_found
    try:
        max_level = int(session.get('content_rating_max', LEVEL_18))
    except (TypeError, ValueError):
        max_level = LEVEL_18
    # The same book and series level the detail screen and lists use.
    if not ContentRatingService.can_view_book(db_type, book['id'], max_level):
        raise not_found
    _check_library_context(context, book['library_id'])
    prefix = KEY_PREFIXES[db_type] + series_hash(book['library_id'], book['series_name']) + ':'
    return prefix, user_id


def _check_library_context(context, expected):
    library_id = context.get('library_id')
    if library_id not in (None, ''):
        try:
            matches = int(library_id) == expected
        except (TypeError, ValueError):
            matches = False
        if not matches:
            raise RatingRefused('rating_library_mismatch', 'api.err_rating_library_mismatch')


def _summary(db_type, prefix, user_id):
    if is_postgresql_mode():
        from repositories.catalog.series_feedback_repository import SeriesFeedbackRepository

        return {'success': True, **SeriesFeedbackRepository.rating_summary(*prefix, user_id)}
    own_key = prefix + str(user_id)
    ratings = []
    mine = None
    for key, raw in store.series_ratings(db_type, prefix):
        value = _rating_value(raw)
        reader = key[len(prefix):]
        if value is None or not reader.isdigit():
            continue
        ratings.append(value)
        if key == own_key:
            mine = value
    return {'success': True, 'average': round(sum(ratings) / len(ratings), 1) if ratings else 0,
            'count': len(ratings), 'my_rating': mine}


def get_rating(db_type, context):
    """Average, count and the reader's own rating for the series of context['book_id']."""
    prefix, user_id = _scope(db_type, context)
    return _summary(db_type, prefix, user_id)


def submit_rating(db_type, context, rating):
    """Save (0.5 .. 5) or remove (0) the reader's rating and return the new summary."""
    value = None if isinstance(rating, bool) else 0.0 if rating == 0 else _rating_value(rating)
    if value is None:
        raise RatingRefused('invalid_rating_value', 'api.err_invalid_rating_value')
    prefix, user_id = _scope(db_type, context)
    if is_postgresql_mode():
        from repositories.catalog.series_feedback_repository import SeriesFeedbackRepository

        SeriesFeedbackRepository.save_rating(*prefix, user_id, int(value * 2))
        return _summary(db_type, prefix, user_id)
    key = prefix + str(user_id)
    if value == 0:
        store.delete_rating(db_type, key)
    else:
        store.save_rating(db_type, key, str(value))
    return _summary(db_type, prefix, user_id)


def _validate_comment(submission):
    raw = submission.get('text')
    text = raw.strip() if isinstance(raw, str) else ''
    raw_rating = submission.get('rating')
    rating = None if isinstance(raw_rating, bool) else _rating_value(raw_rating)
    if not text or len(text) > 2000 or rating is None:
        raise RatingRefused('invalid_series_comment', 'detail.comment_invalid')
    return text, rating


def series_comments(db_type, context, submission=None, *, delete=False):
    from database import connection

    rating_prefix, user_id = _scope(db_type, context)
    if is_postgresql_mode():
        from repositories.catalog.series_feedback_repository import SeriesFeedbackRepository

        if delete:
            SeriesFeedbackRepository.remove_comment(*rating_prefix, user_id)
        elif submission is not None:
            text, rating = _validate_comment(submission)
            if not SeriesFeedbackRepository.add_comment(*rating_prefix, user_id, text, int(rating * 2)):
                raise RatingRefused('series_comment_exists', 'detail.comment_exists', 409)
        comments = SeriesFeedbackRepository.comments(*rating_prefix)
        return {'success': True, 'comments': comments, 'own_user_id': user_id,
                'written': any(comment['user_id'] == user_id for comment in comments)}
    prefix = 'series_comment:' + rating_prefix.removeprefix(KEY_PREFIXES[db_type])
    if delete:
        store.delete_rating(db_type, prefix + str(user_id))
    elif submission is not None:
        text, rating = _validate_comment(submission)
        key = prefix + str(user_id)
        value = json.dumps({'text': text, 'rating': rating}, ensure_ascii=False)
        with connection(db_type) as conn:
            try:
                cursor = conn.cursor()
                cursor.execute('INSERT OR IGNORE INTO settings (`key`, `value`) VALUES (?, ?)', (key, value))
                if cursor.rowcount != 1:
                    raise RatingRefused('series_comment_exists', 'detail.comment_exists', 409)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    entries = []
    for key, value in store.series_ratings(db_type, prefix):
        reader = key[len(prefix):]
        if not reader.isdecimal() or len(reader) > 19:
            continue
        try:
            item = json.loads(value)
            if not isinstance(item['text'], str) or _rating_value(item['rating']) is None:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        entries.append({'text': item['text'], 'rating': item['rating'], 'user_id': int(reader)})
    names = {}
    reader_ids = [item['user_id'] for item in entries]
    if reader_ids:
        with connection('general') as conn:
            cursor = conn.cursor()
            for offset in range(0, len(reader_ids), 200):
                batch = reader_ids[offset:offset+200]
                cursor.execute('SELECT id, username FROM users WHERE id IN (' + ','.join('?' for _ in batch) + ')', tuple(batch))
                names.update({int(row['id']): row['username'] for row in cursor.fetchall()})
    return {'success': True, 'comments': [{**item, 'author': names.get(item['user_id'])} for item in entries],
            'own_user_id': user_id, 'written': user_id in reader_ids}


def sort_ratings(db_type, user_id=None):
    """One reader's own ratings for list sorting: {series hash: rating}.

    `user_id` is the account the list is built for (an App OPDS request may sign
    in with Basic auth and carry another account's browser cookie); without it the
    signed-in session's reader is used. Lists join these by the same
    [library_id, series_name] hash, so books the reader can no longer open never
    match. Disabled ratings sort as unrated.
    """
    result = {'success': True, 'identity': SORT_IDENTITY, 'ratings': {}}
    if db_type not in RATED_TYPES or not enabled():
        return result
    if user_id is None:
        if not has_request_context():
            return result
        user_id = session.get('user_id')
    try:
        user_id = int(user_id or 0)
    except (TypeError, ValueError):
        return result
    if user_id < 1:
        return result
    prefix = KEY_PREFIXES[db_type]
    for key, raw in store.reader_ratings(db_type, prefix, user_id):
        parts = key[len(prefix):].split(':')
        value = _rating_value(raw)
        if value is None or len(parts) != 2 or parts[1] != str(user_id):
            continue
        digest = parts[0]
        if len(digest) == 64 and all(char in '0123456789abcdef' for char in digest):
            result['ratings'][digest] = value
    return result
