"""Store private profile messages and public guestbook entries in PostgreSQL."""

from uuid import uuid4

from repositories.catalog.connection import connection
from services.profile_messages import _validate_id
from services.user_profile_service import UserProfileService


_PUBLIC = 'PROFILE_GUESTBOOK_ENABLED'
_PAGE_SIZE = 20
_ACTIVE_TARGET = """
    SELECT u.id, u.username, COALESCE(flag.value = '"1"'::jsonb, FALSE) AS enabled
    FROM users u
    LEFT JOIN user_settings flag ON flag.user_id = u.id AND flag.setting_key = %s
    WHERE u.id = %s AND u.disabled_at IS NULL
"""


def _target(conn, owner_id, viewer_id):
    row = conn.execute(_ACTIVE_TARGET, (_PUBLIC, owner_id)).fetchone()
    if not row or (owner_id != viewer_id and not row['enabled']):
        raise LookupError('공개된 프로필을 찾을 수 없습니다.')
    return row


def _lock_accounts(conn, *user_ids):
    return conn.execute("""
        SELECT id FROM users WHERE id = ANY(%s) AND disabled_at IS NULL
        ORDER BY id FOR NO KEY UPDATE
    """, (list(user_ids),)).fetchall()


def _message_values(body, message_id):
    if not isinstance(body, str) or not body.strip() or len(body) > 2000:
        raise ValueError('메시지는 1~2000자로 입력해 주세요.')
    return body.strip(), _validate_id(message_id if message_id is not None else uuid4().hex)


def _serialize(row):
    item = dict(row)
    item['created_at'] = item['created_at'].isoformat()
    return item


def _page(total, page, rows):
    return dict(items=rows, total=total, page=page, page_size=_PAGE_SIZE)


def _posts(conn, kind, owner_id, page, *, guestbook=False):
    params = (kind, owner_id)
    total = conn.execute("""
        SELECT count(*) AS total FROM profile_posts WHERE kind = %s AND owner_user_id = %s
    """, params).fetchone()['total']
    offset = (page - 1) * _PAGE_SIZE
    if offset >= total:
        return _page(total, page, [])
    author = ', p.author_user_id AS author_id, u.displayname AS author_name' if guestbook else ''
    join = 'JOIN users u ON u.id = p.author_user_id' if guestbook else ''
    rows = conn.execute(f"""
        SELECT p.client_request_id AS id, p.body, p.created_at{author}
        FROM profile_posts p {join}
        WHERE p.kind = %s AND p.owner_user_id = %s
        ORDER BY p.created_at DESC, p.id DESC LIMIT %s OFFSET %s
    """, (*params, _PAGE_SIZE, offset)).fetchall()
    return _page(total, page, [_serialize(row) for row in rows])


def _find_post(conn, kind, owner_id, message_id):
    return conn.execute("""
        SELECT client_request_id AS id, author_user_id AS author_id, body, created_at
        FROM profile_posts WHERE kind = %s AND owner_user_id = %s AND client_request_id = %s
    """, (kind, owner_id, message_id)).fetchone()


def _insert_post(conn, kind, owner_id, author_id, message_id, body):
    return conn.execute("""
        INSERT INTO profile_posts (kind, owner_user_id, author_user_id, client_request_id, body)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (kind, owner_user_id, client_request_id) DO NOTHING
        RETURNING client_request_id AS id, author_user_id AS author_id, body, created_at
    """, (kind, owner_id, author_id, message_id, body)).fetchone()


def list_messages(user_id, page=1):
    with connection() as conn:
        return _posts(conn, 'profile', user_id, page)


def create_message(user_id, body, message_id=None):
    body, message_id = _message_values(body, message_id)
    with connection() as conn:
        row = _insert_post(conn, 'profile', user_id, user_id, message_id, body)
        if row is None:
            row = _find_post(conn, 'profile', user_id, message_id)
        if row is None or row['body'] != body:
            raise ValueError('이미 사용된 요청입니다. 페이지를 새로고침해 주세요.')
        item = _serialize(row)
        item.pop('author_id')
        return item


def delete_message(user_id, message_id):
    with connection() as conn:
        return conn.execute("""
            DELETE FROM profile_posts
            WHERE kind = 'profile' AND owner_user_id = %s AND client_request_id = %s
        """, (user_id, _validate_id(message_id))).rowcount > 0


def public_setting(user_id):
    with connection() as conn:
        row = conn.execute(_ACTIVE_TARGET, (_PUBLIC, user_id)).fetchone()
        return bool(row and row['enabled'])


def save_public_setting(user_id, enabled):
    if type(enabled) is not bool:
        raise ValueError('공개 설정을 확인해 주세요.')
    with connection() as conn:
        if not _lock_accounts(conn, user_id):
            raise LookupError('사용자를 찾을 수 없습니다.')
        conn.execute("""
            INSERT INTO user_settings (user_id, setting_key, value) VALUES (%s, %s, to_jsonb(%s::text))
            ON CONFLICT (user_id, setting_key)
            DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
        """, (user_id, _PUBLIC, '1' if enabled else '0'))
    return enabled


def member_profile(owner_id, viewer_id):
    with connection() as conn:
        user = _target(conn, owner_id, viewer_id)
    preferences = UserProfileService.get_preferences(owner_id, user['username'])
    avatar_url = preferences['avatar_url']
    if avatar_url:
        query = avatar_url.partition('?')[2]
        avatar_url = f'/api/account/community/profiles/{owner_id}/avatar'
        if query:
            avatar_url += f'?{query}'
    return dict(id=owner_id, display_name=preferences['display_name'], avatar=preferences['avatar'],
                avatar_url=avatar_url, appearance=preferences['appearance'], is_owner=owner_id == viewer_id)


def member_directory(query='', page=1):
    base = """
        FROM users u JOIN user_settings flag ON flag.user_id = u.id
        WHERE flag.setting_key = %s AND flag.value = '"1"'::jsonb AND u.disabled_at IS NULL
          AND strpos(lower(u.displayname), lower(%s)) > 0
    """
    offset = (page - 1) * _PAGE_SIZE
    with connection() as conn:
        params = (_PUBLIC, query)
        total = conn.execute('SELECT count(*) AS total ' + base, params).fetchone()['total']
        rows = []
        if offset < total:
            rows = conn.execute(
                'SELECT u.id, u.displayname AS display_name ' + base +
                ' ORDER BY u.displayname, u.id LIMIT %s OFFSET %s',
                (*params, _PAGE_SIZE, offset),
            ).fetchall()
    return _page(total, page, rows)


def guestbook_entries(owner_id, viewer_id, page=1):
    with connection() as conn:
        enabled = _target(conn, owner_id, viewer_id)['enabled']
        result = _posts(conn, 'guestbook', owner_id, page, guestbook=True)
    for item in result['items']:
        item['can_delete'] = viewer_id in (owner_id, item['author_id'])
    return dict(result, can_post=enabled, is_owner=owner_id == viewer_id)


def create_guest_entry(owner_id, author_id, body, message_id=None):
    body, message_id = _message_values(body, message_id)
    with connection() as conn:
        accounts = {row['id'] for row in _lock_accounts(conn, owner_id, author_id)}
        if accounts != {owner_id, author_id}:
            raise LookupError('사용자를 찾을 수 없습니다.')
        if not _target(conn, owner_id, author_id)['enabled']:
            raise ValueError('프로필 공개 설정을 먼저 켜 주세요.')
        existing = _find_post(conn, 'guestbook', owner_id, message_id)
        if existing:
            if existing['author_id'] != author_id or existing['body'] != body:
                raise ValueError('이미 사용된 게시 요청입니다.')
            return _serialize(existing)
        recent = conn.execute("""
            SELECT count(*) AS total FROM profile_posts
            WHERE kind = 'guestbook' AND author_user_id = %s
              AND created_at >= clock_timestamp() - interval '1 minute'
        """, (author_id,)).fetchone()['total']
        if recent >= 10:
            raise ValueError('메시지는 1분에 10개까지 남길 수 있습니다. 잠시 후 다시 시도해 주세요.')
        return _serialize(_insert_post(conn, 'guestbook', owner_id, author_id, message_id, body))


def delete_guest_entry(owner_id, viewer_id, message_id):
    with connection() as conn:
        return conn.execute("""
            DELETE FROM profile_posts WHERE kind = 'guestbook' AND owner_user_id = %s
              AND client_request_id = %s AND %s IN (owner_user_id, author_user_id)
        """, (owner_id, _validate_id(message_id), viewer_id)).rowcount > 0
