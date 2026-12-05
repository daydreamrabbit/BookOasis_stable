# -*- coding: utf-8 -*-
"""
user_repository.py – 사용자 계정(users) 및 카테고리 권한(user_category_permissions) 전담 데이터 액세스 레이어
"""
import database

class UserRepository:
    @staticmethod
    def find_by_username(db_type, username, *, include_password_hash=False):
        """사용자 이름 기반 계정 정보 조회"""
        credential = ', password_hash' if include_password_hash else ''
        with database.account_read_connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT id, username, role, is_default_password, has_adult_access, has_audiobook_access, has_video_access, has_download_access, content_rating_max, created_at, session_version{credential} FROM users WHERE username = ?",
                (username,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_user_favorite_book_ids(db_type, user_id):
        """사용자의 즐겨찾기 도서 ID 세트 조회 (파이썬 인메모리 매핑용 초고속 조회)"""
        if not user_id:
            return set()
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT book_id FROM user_favorites WHERE user_id = ?", (user_id,))
            rows = cursor.fetchall()
            return {r['book_id'] for r in rows}
        except Exception:
            return set()
        finally:
            conn.close()

    @staticmethod
    def find_by_id(db_type, user_id, *, include_password_hash=False):
        """사용자 ID 기반 계정 정보 조회"""
        credential = ', password_hash' if include_password_hash else ''
        with database.account_read_connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT id, username, role, is_default_password, has_adult_access, has_audiobook_access, has_video_access, has_download_access, content_rating_max, created_at, session_version{credential} FROM users WHERE id = ?",
                (user_id,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def get_all_users(db_type):
        """전체 사용자 목록 조회"""
        activity_column = 'last_seen_at' if db_type == 'general' else 'NULL AS last_seen_at'
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT id, username, role, is_default_password, has_adult_access, has_audiobook_access, has_video_access, has_download_access, content_rating_max, created_at, {activity_column} FROM users ORDER BY id ASC"
            )
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def touch_last_seen(user_id, timestamp, cutoff):
        """UTC activity time; conditional write also throttles across app workers."""
        with database.connection('general', wait_timeout=0.25) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET last_seen_at = ? WHERE id = ? "
                "AND (last_seen_at IS NULL OR last_seen_at < ?)",
                (timestamp, int(user_id), cutoff),
            )
            conn.commit()

    @staticmethod
    def count_by_role(db_type, role):
        """특정 권한(role) 사용자 수 조회"""
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = ?", (role,))
            row = cursor.fetchone()
        return int(row['cnt']) if row else 0

    @staticmethod
    def update_user_role(db_type, user_id, role):
        """Update a single user's role and report whether the account exists."""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET role = ? WHERE id = ?", (role, int(user_id)))
            changed = cursor.rowcount
            conn.commit()
            return changed > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def add_user(db_type, username, password_hash, role, has_adult_access, has_audiobook_access=1, has_video_access=1, has_download_access=1, is_default_password=1):
        """신규 사용자 등록 및 카테고리 권한 기본 매핑 시딩"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO users (username, password_hash, role, is_default_password, has_adult_access, has_audiobook_access, has_video_access, has_download_access) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (username, password_hash, role, int(bool(is_default_password)), has_adult_access, has_audiobook_access, has_video_access, has_download_access)
            )
            user_id = cursor.lastrowid
            
            # 신규 사용자 생성 시 모든 라이브러리 카테고리 권한 기본적으로 1(허용) 처리
            cursor.execute("SELECT id FROM libraries WHERE COALESCE(pending_delete,0)=0")
            lib_ids = [row['id'] for row in cursor.fetchall()]
            for lid in lib_ids:
                cursor.execute(
                    "INSERT OR IGNORE INTO user_category_permissions (user_id, library_id, has_access) VALUES (?, ?, 1)", 
                    (user_id, lid)
                )
            conn.commit()
            return user_id
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def delete_user(db_type, user_id, *, expected_username=None):
        """사용자 정보 및 권한 연쇄 삭제"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            match = "id = ?"
            params = (user_id,)
            if expected_username is not None:
                match += " AND username = ?"
                params += (expected_username,)
            cursor.execute(f"DELETE FROM user_category_permissions WHERE user_id IN (SELECT id FROM users WHERE {match})", params)
            cursor.execute(f"DELETE FROM users WHERE {match}", params)
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_password(db_type, user_id, new_password_hash):
        return UserRepository.admin_reset_password(db_type, user_id, new_password_hash, set_default=0)

    @staticmethod
    def admin_reset_password(db_type, user_id, new_password_hash, set_default=1, *,
                             expected_version=None, replacement_version=None):
        """Update a credential and its session version in the same row transaction."""
        version_sql = 'session_version + 1' if replacement_version is None else '?'
        params = [new_password_hash, set_default]
        if replacement_version is not None:
            params.append(replacement_version)
        params.append(user_id)
        where = 'id = ?'
        if expected_version is not None:
            where += ' AND session_version = ?'
            params.append(expected_version)
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(f'UPDATE users SET password_hash = ?, is_default_password = ?, '
                           f'session_version = {version_sql} WHERE {where}', params)
            changed = cursor.rowcount
            conn.commit()
            return changed == 1

    @staticmethod
    def get_all_category_permissions(db_type):
        """전체 카테고리 사용자 접근 권한 조회"""
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT user_id, library_id, has_access FROM user_category_permissions")
            rows = cursor.fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def update_category_permission(db_type, user_id, library_id, has_access):
        """특정 사용자의 카테고리 접근 권한 업데이트 (UPSERT)"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO user_category_permissions (user_id, library_id, has_access)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, library_id) DO UPDATE SET has_access = excluded.has_access
            """, (user_id, library_id, has_access))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_adult_access(db_type, user_id, has_adult_access):
        """사용자별 성인도서 접근 권한 갱신"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET has_adult_access = ? WHERE id = ?", (has_adult_access, user_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_audiobook_access(db_type, user_id, has_audiobook_access):
        """사용자별 오디오북 접근 권한 갱신"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET has_audiobook_access = ? WHERE id = ?", (has_audiobook_access, user_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_video_access(db_type, user_id, has_video_access):
        """사용자별 영상 강좌 접근 권한 갱신"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET has_video_access = ? WHERE id = ?", (has_video_access, user_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()


    @staticmethod
    def update_download_access(db_type, user_id, has_download_access):
        """사용자별 파일 다운로드 접근 권한 갱신"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET has_download_access = ? WHERE id = ?", (has_download_access, user_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def update_content_rating_max(db_type, user_id, content_rating_max):
        """사용자별 콘텐츠 등급 최대 허용치(0/15/18/19/20) 갱신"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("UPDATE users SET content_rating_max = ? WHERE id = ?", (content_rating_max, user_id))
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
