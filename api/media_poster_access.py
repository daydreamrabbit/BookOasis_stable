"""Read the artwork for one visible audiobook or video in a browser session."""
from flask import session

import database
from api.auth import check_adult_permission
from repositories.library_access import LibraryAccessUnavailable


def current_media_poster(kind, item_id):
    user_id = session.get('user_id')
    if not user_id or not check_adult_permission(kind):
        return None

    table = {'audiobook': 'audiobooks', 'video': 'videos'}[kind]
    try:
        with database.connection(kind) as conn:
            cursor = conn.cursor()
            # Reading the library row also supports installations created before
            # pending_delete existed. Only title, poster and ID leave this helper.
            cursor.execute(
                f"""SELECT l.*, b.title AS media_title, b.poster AS media_poster
                    FROM {table} b JOIN libraries l ON l.id=b.library_id
                    WHERE b.id=? AND COALESCE(b.is_deleted,0)=0
                      AND EXISTS (SELECT 1 FROM user_category_permissions p
                                  WHERE p.library_id=l.id AND p.user_id=? AND p.has_access=1)""",
                (item_id, user_id),
            )
            row = cursor.fetchone()
    except Exception as error:
        raise LibraryAccessUnavailable() from error
    if not row:
        return None
    data = dict(row)
    if int(data.get('pending_delete') or 0):
        return None
    return {'title': data['media_title'], 'poster': data['media_poster'], 'library_id': data['id']}
