"""PostgreSQL's single settings store with the existing web service's text value contract."""

import json
from string import ascii_lowercase, ascii_uppercase

from psycopg.types.json import Jsonb

from repositories.catalog.connection import connection
from repositories.series_ratings import GENERAL_PREFIX


_ASCII_CASE_FOLD = str.maketrans(ascii_uppercase, ascii_lowercase)


def _text_value(value):
    """Return the scalar or serialized JSON text expected by existing callers."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _settings_dict(rows):
    return {row["setting_key"]: _text_value(row["value"]) for row in rows}


class SettingsRepository:
    @staticmethod
    def get_value(key):
        with connection() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE setting_key = %s", (key,)
            ).fetchone()
        return _text_value(row["value"]) if row is not None else None

    @staticmethod
    def get_values(keys):
        with connection() as conn:
            rows = conn.execute(
                "SELECT setting_key, value FROM settings WHERE setting_key = ANY(%s)", (list(keys),)
            ).fetchall()
        return _settings_dict(rows)

    @staticmethod
    def get_scan_schedule_settings():
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT setting_key, value, FLOOR(EXTRACT(EPOCH FROM updated_at))::bigint AS changed_epoch
                FROM settings
                WHERE setting_key IN ('TIMEZONE', 'LAZY_SCAN_CRON')
                """
            ).fetchall()
        return {
            row["setting_key"]: (_text_value(row["value"]), row["changed_epoch"])
            for row in rows
        }

    @staticmethod
    def set_value(key, value):
        with connection() as conn:
            conn.execute(
                """
                INSERT INTO settings (setting_key, value)
                VALUES (%s, %s)
                ON CONFLICT (setting_key) DO UPDATE
                SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                WHERE settings.setting_key NOT IN ('TIMEZONE', 'LAZY_SCAN_CRON')
                      OR settings.value IS DISTINCT FROM EXCLUDED.value
                """,
                (key, Jsonb(value)),
            )
        return True

    @staticmethod
    def get_all_settings():
        # Reader ratings in the old settings namespace are not global settings.
        with connection() as conn:
            rows = conn.execute(
                "SELECT setting_key, value FROM settings WHERE NOT starts_with(setting_key, %s)",
                (GENERAL_PREFIX,),
            ).fetchall()
        return _settings_dict(rows)

    @staticmethod
    def get_settings_by_prefix(prefix):
        # SQLite's LIKE folds ASCII case. starts_with keeps that behavior
        # while treating '%' and '_' in a supplied prefix as literal text.
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT setting_key, value FROM settings
                WHERE starts_with(translate(setting_key, %s, %s), %s)
                """,
                (ascii_uppercase, ascii_lowercase, str(prefix).translate(_ASCII_CASE_FOLD)),
            ).fetchall()
        return _settings_dict(rows)

    @staticmethod
    def get_user_value(user_id, key):
        with connection() as conn:
            row = conn.execute(
                "SELECT value FROM user_settings WHERE user_id = %s AND setting_key = %s",
                (user_id, key),
            ).fetchone()
        return _text_value(row["value"]) if row is not None else None

    @staticmethod
    def set_user_value(user_id, key, value, *, only_if_absent=False):
        conflict = ("DO NOTHING" if only_if_absent
                    else "DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP")
        with connection() as conn:
            conn.execute(
                f"""
                INSERT INTO user_settings (user_id, setting_key, value)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id, setting_key) {conflict}
                """,
                (user_id, key, Jsonb(value)),
            )
        return True

    @staticmethod
    def delete_user_value(user_id, key):
        with connection() as conn:
            conn.execute(
                "DELETE FROM user_settings WHERE user_id = %s AND setting_key = %s",
                (user_id, key),
            )

    @staticmethod
    def save_profile(user_id, display_name, values):
        with connection() as conn:
            account = conn.execute(
                "UPDATE users SET displayname = %s WHERE id = %s AND disabled_at IS NULL RETURNING id",
                (display_name, user_id),
            ).fetchone()
            if account is None:
                raise LookupError("The account no longer exists")
            with conn.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO user_settings (user_id, setting_key, value)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, setting_key) DO UPDATE
                    SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                    """,
                    [(user_id, key, Jsonb(value)) for key, value in values],
                )

    @staticmethod
    def get_all_user_settings(user_id):
        with connection() as conn:
            rows = conn.execute(
                "SELECT setting_key, value FROM user_settings WHERE user_id = %s", (user_id,)
            ).fetchall()
        return _settings_dict(rows)
