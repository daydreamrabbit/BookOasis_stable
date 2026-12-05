"""Resolve a playback part and the duration before it within its title."""

from database import connection

_PARTS = {
    'audiobook': ('audiobook_tracks', 'audiobook_id', 'track_number'),
    'video': ('video_episodes', 'video_id', 'episode_number'),
}


def get_part_position(db_type, title_id, part_id):
    table, title_column, order_column = _PARTS[db_type]
    with connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute(f'''
            SELECT part.duration,
                   COALESCE((SELECT SUM(earlier.duration)
                             FROM {table} earlier
                             WHERE earlier.{title_column} = part.{title_column}
                               AND earlier.duration > 0
                               AND (earlier.{order_column} < part.{order_column}
                                    OR (earlier.{order_column} = part.{order_column}
                                        AND earlier.id < part.id))), 0) AS preceding_duration
            FROM {table} part
            WHERE part.{title_column} = ? AND part.id = ?
        ''', (title_id, part_id))
        row = cursor.fetchone()
        return dict(row) if row else None
