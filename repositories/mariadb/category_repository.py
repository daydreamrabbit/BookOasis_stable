# -*- coding: utf-8 -*-
"""
category_repository.py – MariaDB 전용 카테고리(도서관) 관리 및 커버 스캔 데이터 액세스 레이어
"""
import pymysql

import database
from utils.library_errors import LibraryFormError
from utils.media_types import DEFAULT_LIBRARY_KINDS, UNSPECIFIED_LIBRARY_KIND
from repositories.library_access import has_library_access
from repositories.library_group_errors import LibraryGroupNotFound


def _lock_library_kind(cursor, code):
    """Serialize assignment and deletion of this kind until the caller commits."""
    cursor.execute("SELECT is_builtin FROM library_kinds WHERE code = %s FOR UPDATE", (code,))
    return cursor.fetchone()


def _require_library_kind_for_write(cursor, code):
    if code in (None, '', UNSPECIFIED_LIBRARY_KIND) or code in DEFAULT_LIBRARY_KINDS:
        return
    if _lock_library_kind(cursor, code) is None:
        raise LibraryFormError('invalid_content_kind', 'api.library_mutation.invalid_content_kind')


class CategoryRepository:
    @staticmethod
    def get_library_groups(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, name, icon, color, sort_order FROM library_groups ORDER BY sort_order ASC, name ASC")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def add_library_group(db_type, name, icon='fa-folder', color=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO library_groups (name, icon, color, sort_order) VALUES (%s, %s, %s, COALESCE((SELECT next_order FROM (SELECT MAX(sort_order) + 1 AS next_order FROM library_groups) grouped), 0))",
                (name, icon, color)
            )
            group_id = cursor.lastrowid
            conn.commit()
            return group_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def edit_library_group(db_type, group_id, name):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE library_groups SET name = %s WHERE id = %s", (name, group_id))
            if cursor.rowcount == 0:
                # MariaDB also reports zero changed rows when the name is unchanged.
                cursor.execute("SELECT 1 FROM library_groups WHERE id = %s", (group_id,))
                if cursor.fetchone() is None:
                    raise LibraryGroupNotFound('그룹을 찾을 수 없습니다.')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete_library_group(db_type, group_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE libraries SET group_id = NULL WHERE group_id = %s", (group_id,))
            cursor.execute("DELETE FROM plugin_group_assignments WHERE group_id = %s", (group_id,))
            cursor.execute("DELETE FROM library_groups WHERE id = %s", (group_id,))
            if cursor.rowcount == 0:
                raise LibraryGroupNotFound('그룹을 찾을 수 없습니다.')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def move_library_groups(db_type, items):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.executemany(
                "UPDATE library_groups SET sort_order = %s WHERE id = %s",
                [(item['sort_order'], item['id']) for item in items]
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def get_library_kinds(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT code, name, is_builtin, sort_order FROM library_kinds ORDER BY sort_order ASC, name ASC")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def add_library_kind(db_type, code, name):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO library_kinds (code, name, is_builtin, sort_order) VALUES (%s, %s, 0, COALESCE((SELECT next_order FROM (SELECT MAX(sort_order) + 1 AS next_order FROM library_kinds) kinds), 0))",
                (code, name)
            )
            conn.commit()
        except Exception as error:
            conn.rollback()
            if isinstance(error, pymysql.err.IntegrityError) and error.args and error.args[0] == 1062:
                raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate') from error
            raise
        finally:
            conn.close()

    @staticmethod
    def edit_library_kind(db_type, code, name):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE library_kinds SET name = %s WHERE code = %s", (name, code))
            if cursor.rowcount == 0:
                cursor.execute("SELECT 1 FROM library_kinds WHERE code = %s", (code,))
                if not cursor.fetchone():
                    raise LibraryFormError('library_kind_missing', 'api.library_kind.not_found')
            conn.commit()
        except Exception as error:
            conn.rollback()
            if isinstance(error, pymysql.err.IntegrityError) and error.args and error.args[0] == 1062:
                raise LibraryFormError('library_kind_duplicate', 'api.library_kind.duplicate') from error
            raise
        finally:
            conn.close()

    @staticmethod
    def delete_library_kind(db_type, code):
        """기본 속성이나 사용 중인 속성은 삭제하지 않는다(사용 중이면 몇 개 카테고리가 쓰는지 알려 준다)."""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            row = _lock_library_kind(cursor, code)
            if not row:
                raise LibraryFormError('library_kind_missing', 'api.library_kind.not_found')
            if int(row['is_builtin'] or 0) == 1:
                raise LibraryFormError('library_kind_builtin', 'api.library_kind.builtin')
            cursor.execute("SELECT COUNT(*) AS used FROM libraries WHERE content_kind = %s", (code,))
            used = int(cursor.fetchone()['used'] or 0)
            if used > 0:
                raise LibraryFormError('library_kind_in_use', 'api.library_kind.in_use', count=used)
            cursor.execute("DELETE FROM library_kinds WHERE code = %s", (code,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def get_plugin_group_assignments(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT plugin_id, group_id, sort_order FROM plugin_group_assignments")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def assign_plugin_groups(db_type, items):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            plugin_ids = [item['plugin_id'] for item in items]
            if plugin_ids:
                placeholders = ','.join('%s' for _ in plugin_ids)
                cursor.execute(f"DELETE FROM plugin_group_assignments WHERE plugin_id IN ({placeholders})", plugin_ids)
            grouped_items = [(item['plugin_id'], item['group_id'], item['sort_order']) for item in items if item['group_id'] is not None]
            if grouped_items:
                cursor.executemany(
                    "INSERT INTO plugin_group_assignments (plugin_id, group_id, sort_order) VALUES (%s, %s, %s)",
                    grouped_items
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def get_all_libraries(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            # A library being deleted or moved (pending_delete 1, 2, 3) is in the queue, not the lists.
            cursor.execute("SELECT * FROM libraries WHERE COALESCE(pending_delete,0)=0 ORDER BY sort_order ASC, name ASC")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def get_libraries_by_user_permissions(db_type, user_id):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT l.* FROM libraries l
                JOIN user_category_permissions p ON l.id = p.library_id
                WHERE p.user_id = %s AND p.has_access = 1 AND COALESCE(l.pending_delete,0)=0
                ORDER BY l.sort_order ASC, l.name ASC
                """,
                (user_id,)
            )
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def move_libraries(db_type, items):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.executemany(
                "UPDATE libraries SET group_id = %s, sort_order = %s WHERE id = %s",
                [(item['group_id'], item['sort_order'], item['id']) for item in items]
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def add_library(db_type, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind='unspecified', use_folder_cover=0, grant_existing_users=False):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            _require_library_kind_for_write(cursor, content_kind)
            cursor.execute(
                """
                INSERT INTO libraries
                (name, physical_path, scan_status, is_remote, rclone_rc_url, icon, color, hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, use_folder_cover, content_kind)
                VALUES (%s, %s, 'ready', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, use_folder_cover, content_kind)
            )
            lib_id = cursor.lastrowid
            if grant_existing_users:
                cursor.execute(
                    """
                    INSERT IGNORE INTO user_category_permissions (user_id, library_id, has_access)
                    SELECT id, %s, 1 FROM users
                    """,
                    (lib_id,),
                )
            conn.commit()
            return lib_id
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def edit_library(db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id=None, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, content_kind=None, use_folder_cover=0):
        """content_kind=None이면 기존 속성을 유지한다(인자를 생략한 호출이 값을 지우지 않도록)."""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            _require_library_kind_for_write(cursor, content_kind)
            cursor.execute(
                """
                UPDATE libraries
                SET name = %s, physical_path = %s, is_remote = %s, rclone_rc_url = %s, icon = %s, color = %s, hide_cover = %s, group_id = %s, gdrive_copy_remote = %s, gdrive_view_local_mirror_path = %s, cover_aspect_ratio = %s, hide_title = %s, use_folder_cover = %s, content_kind = COALESCE(%s, content_kind)
                WHERE id = %s
                """,
                (name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, use_folder_cover, content_kind, library_id)
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_library_by_id(db_type, library_id):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM libraries WHERE id = %s", (library_id,))
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def check_duplicate_name(db_type, name):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM libraries WHERE name = %s", (name,))
            row = cursor.fetchone()
        return row['id'] if row else None

    @staticmethod
    def insert_library_raw(db_type, name, physical_path, cron_schedule, last_scanned_at, scan_status, is_remote, vfs_refresh_before_scan, rclone_rc_url, icon, color, hide_cover, gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio='4:3', hide_title=0, use_folder_cover=0, content_kind='unspecified'):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            _require_library_kind_for_write(cursor, content_kind)
            cursor.execute(
                """
                INSERT INTO libraries
                (name, physical_path, cron_schedule, last_scanned_at, scan_status, is_remote, vfs_refresh_before_scan, rclone_rc_url, icon, color, hide_cover, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, use_folder_cover, content_kind, schedule_changed_epoch)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, UNIX_TIMESTAMP())
                """,
                (name, physical_path, cron_schedule, last_scanned_at, scan_status, is_remote, vfs_refresh_before_scan, rclone_rc_url, icon, color, hide_cover, gdrive_copy_remote, gdrive_view_local_mirror_path, cover_aspect_ratio, hide_title, use_folder_cover, content_kind)
            )
            lib_id = cursor.lastrowid
            conn.commit()
            return lib_id
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_libraries_name_and_path(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT name, physical_path FROM libraries")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def update_library_scan_status(db_type, library_id, status):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE libraries SET scan_status = %s WHERE id = %s", (status, library_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    check_user_category_access = staticmethod(has_library_access)

    @staticmethod
    def update_library_scan_success(db_type, library_id, end_str, *, end_iso=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE libraries 
                SET scan_status = 'ready', 
                    last_scanned_at = %s,
                    last_scanned_at_iso = %s
                WHERE id = %s
            """, (end_str, end_iso, library_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_schedule(db_type, library_id, cron_schedule, vfs_refresh_before_scan, rclone_rc_url):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE libraries 
                SET schedule_changed_epoch = CASE WHEN NOT (BINARY cron_schedule <=> BINARY %s)
                    THEN UNIX_TIMESTAMP() ELSE schedule_changed_epoch END,
                    cron_schedule = %s,
                    vfs_refresh_before_scan = %s, 
                    rclone_rc_url = %s 
                WHERE id = %s
            """, (cron_schedule, cron_schedule, vfs_refresh_before_scan, rclone_rc_url, library_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_schedule_enabled(db_type, library_id, enabled):
        """라이브러리 스케줄 ON/OFF - 크론 표현식 자체는 건드리지 않고 자동 실행 여부만 토글"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE libraries
                SET schedule_changed_epoch = CASE WHEN NOT (schedule_enabled <=> %s)
                    THEN UNIX_TIMESTAMP() ELSE schedule_changed_epoch END,
                    schedule_enabled = %s
                WHERE id = %s
            """, (int(bool(enabled)), int(bool(enabled)), library_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
