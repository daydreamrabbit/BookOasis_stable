# -*- coding: utf-8 -*-
"""
settings_repository.py – MariaDB 전용 시스템 환경설정(settings) 데이터 액세스 레이어

adult/audiobook/video DB의 settings 테이블은 general과 항상 동일하거나(adult) 아무도
편집한 적 없는 시드 기본값(audiobook/video)만 갖고 있어 실질적으로 general DB 하나만
읽고 쓰면 충분하다. 그래서 연결은 항상 general DB로 고정한다.
"""
import database
from repositories.series_ratings import GENERAL_PREFIX, key_upper

class SettingsRepository:
    @staticmethod
    def get_value(key):
        """특정 설정 키에 대응하는 값 조회"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `value` FROM settings WHERE `key` = %s", (key,))
            row = cursor.fetchone()
        return row['value'] if row else None

    @staticmethod
    def get_scan_schedule_settings():
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT `key`, `value`, UNIX_TIMESTAMP(updated_at) AS changed_epoch
                FROM settings WHERE `key` IN ('TIMEZONE', 'LAZY_SCAN_CRON')
            """)
            return {row['key']: (row['value'], row['changed_epoch']) for row in cursor.fetchall()}

    @staticmethod
    def set_value(key, value):
        """설정 키-값 등록 및 갱신 (UPSERT / REPLACE)"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            if key in ('TIMEZONE', 'LAZY_SCAN_CRON'):
                cursor.execute("""
                    INSERT INTO settings (`key`, `value`, updated_at) VALUES (%s, %s, CURRENT_TIMESTAMP)
                    ON DUPLICATE KEY UPDATE
                      updated_at = IF(NOT (BINARY `value` <=> BINARY VALUES(`value`)), CURRENT_TIMESTAMP, updated_at),
                      `value` = VALUES(`value`)
                """, (key, value))
            else:
                cursor.execute("""
                    REPLACE INTO settings (`key`, `value`, updated_at)
                    VALUES (%s, %s, CURRENT_TIMESTAMP)
                """, (key, value))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_all_settings():
        """general 데이터베이스의 모든 설정 딕셔너리 반환.

        독자 별점(`series_rating:` 행, repositories/series_ratings.py)은 설정이 아니므로 뺀다.
        화면을 열 때마다 읽는 공개 설정이 별점 수만큼 느려지지 않게 한다.
        """
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `key`, `value` FROM settings WHERE `key` < %s OR `key` >= %s",
                           (GENERAL_PREFIX, key_upper(GENERAL_PREFIX)))
            rows = cursor.fetchall()
        return {row['key']: row['value'] for row in rows}

    @staticmethod
    def get_settings_by_prefix(prefix):
        """지정된 접두어로 시작하는 설정 키-값 딕셔너리 반환"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `key`, `value` FROM settings WHERE `key` LIKE %s", (f"{prefix}%",))
            rows = cursor.fetchall()
        return {row['key']: row['value'] for row in rows}

    @staticmethod
    def get_user_value(user_id, key):
        """특정 사용자의 개인화(override) 설정 값 조회"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `value` FROM user_settings WHERE user_id = %s AND `key` = %s", (user_id, key))
            row = cursor.fetchone()
        return row['value'] if row else None

    @staticmethod
    def set_user_value(user_id, key, value, *, only_if_absent=False):
        """사용자별 개인화(override) 설정 키-값 등록 및 갱신 (UPSERT)"""
        conn = database.get_connection('general')
        cursor = conn.cursor()
        try:
            conflict = ("ON DUPLICATE KEY UPDATE user_id = VALUES(user_id)" if only_if_absent
                        else "ON DUPLICATE KEY UPDATE value = VALUES(value), updated_at = CURRENT_TIMESTAMP")
            cursor.execute(f"""
                INSERT INTO user_settings (user_id, `key`, value, updated_at)
                VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                {conflict}
            """, (user_id, key, value))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def delete_user_value(user_id, key):
        """Remove this user's override so the current server default takes effect."""
        with database.connection('general') as conn:
            try:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM user_settings WHERE user_id = %s AND `key` = %s", (user_id, key))
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def get_all_user_settings(user_id):
        """특정 사용자의 모든 개인화(override) 설정 딕셔너리 반환"""
        with database.connection('general') as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `key`, `value` FROM user_settings WHERE user_id = %s", (user_id,))
            rows = cursor.fetchall()
        return {row['key']: row['value'] for row in rows}
