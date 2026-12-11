"""Persistent per-reader ratings and comments for a library-scoped series.

Callers must authorize access to the named book, library and series before using
these operations. The series digest follows the existing rating service's format.
"""

from repositories.catalog.connection import connection


class SeriesFeedbackRepository:
    @staticmethod
    def rating_summary(library_id, series_digest, user_id):
        with connection() as conn:
            row = conn.execute(
                """
                SELECT count(*) AS count, avg(half_steps) AS average,
                       max(half_steps) FILTER (WHERE user_id = %s) AS reader_rating
                FROM reader_series_ratings WHERE library_id = %s AND series_digest = %s
                """,
                (user_id, library_id, series_digest),
            ).fetchone()
        return {
            "average": round(float(row["average"]) / 2, 1) if row["count"] else 0,
            "count": row["count"],
            "my_rating": row["reader_rating"] / 2 if row["reader_rating"] is not None else None,
        }

    @staticmethod
    def save_rating(library_id, series_digest, user_id, half_steps):
        if type(half_steps) is not int or not 0 <= half_steps <= 10:
            raise ValueError("A rating must be expressed as 1–10 half steps, or 0 to remove")
        with connection() as conn:
            if half_steps == 0:
                conn.execute(
                    """DELETE FROM reader_series_ratings
                       WHERE library_id = %s AND series_digest = %s AND user_id = %s""",
                    (library_id, series_digest, user_id),
                )
                return
            conn.execute(
                """
                INSERT INTO reader_series_ratings (library_id, series_digest, user_id, half_steps)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (library_id, series_digest, user_id) DO UPDATE SET half_steps = EXCLUDED.half_steps
                """,
                (library_id, series_digest, user_id, half_steps),
            )

    @staticmethod
    def reader_ratings(user_id, allowed_library_ids):
        if not allowed_library_ids:
            return {}
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT series_digest, half_steps FROM reader_series_ratings
                WHERE user_id = %s AND library_id = ANY(%s)
                """,
                (user_id, list(allowed_library_ids)),
            ).fetchall()
        return {row["series_digest"]: row["half_steps"] / 2 for row in rows}

    @staticmethod
    def add_comment(library_id, series_digest, user_id, text, half_steps):
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
            raise ValueError("A comment must contain 1–2000 characters")
        if type(half_steps) is not int or not 1 <= half_steps <= 10:
            raise ValueError("A comment rating must be expressed as 1–10 half steps")
        with connection() as conn:
            row = conn.execute(
                """
                INSERT INTO reader_series_comments (library_id, series_digest, user_id, comment_text, half_steps)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (library_id, series_digest, user_id) DO NOTHING
                RETURNING user_id
                """,
                (library_id, series_digest, user_id, text.strip(), half_steps),
            ).fetchone()
        return row is not None

    @staticmethod
    def comments(library_id, series_digest):
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT comment.comment_text AS text, comment.half_steps, comment.user_id,
                       account.username AS author
                FROM reader_series_comments AS comment
                JOIN users AS account ON account.id = comment.user_id AND account.disabled_at IS NULL
                WHERE comment.library_id = %s AND comment.series_digest = %s
                ORDER BY comment.user_id
                """,
                (library_id, series_digest),
            ).fetchall()
        return [
            {key: value for key, value in row.items() if key != "half_steps"} | {"rating": row["half_steps"] / 2}
            for row in rows
        ]

    @staticmethod
    def remove_comment(library_id, series_digest, user_id):
        with connection() as conn:
            conn.execute(
                """DELETE FROM reader_series_comments
                   WHERE library_id = %s AND series_digest = %s AND user_id = %s""",
                (library_id, series_digest, user_id),
            )
