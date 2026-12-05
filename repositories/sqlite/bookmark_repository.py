# -*- coding: utf-8 -*-
"""
bookmark_repository.py – EPUB/TXT 뷰어 북마크(현재 위치 표식) CRUD 데이터 액세스 레이어.
"""
import database

class BookmarkRepository:
    @staticmethod
    def create_bookmark(db_type, book_id, user_id, format, chapter_idx, percent=0, label=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT id FROM books WHERE id = ? AND COALESCE(is_deleted, 0) = 0", (book_id,))
            if not cursor.fetchone():
                conn.rollback()
                return None

            cursor.execute(
                """
                SELECT id FROM epub_bookmarks
                WHERE book_id = ? AND user_id = ? AND format = ?
                  AND chapter_idx = ? AND percent = ? AND label IS ?
                ORDER BY id LIMIT 1
                """,
                (book_id, user_id, format, chapter_idx, percent, label),
            )
            existing = cursor.fetchone()
            if existing:
                conn.commit()
                return existing['id']

            cursor.execute(
                """
                INSERT INTO epub_bookmarks (book_id, user_id, format, chapter_idx, percent, label)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (book_id, user_id, format, chapter_idx, percent, label)
            )
            bookmark_id = cursor.lastrowid
            conn.commit()
            return bookmark_id
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_book_bookmarks(db_type, book_id, user_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT * FROM epub_bookmarks
                WHERE book_id = ? AND user_id = ?
                ORDER BY chapter_idx ASC, created_at ASC
                """,
                (book_id, user_id)
            )
            rows = cursor.fetchall()
            return [dict(r) for r in rows] if rows else []
        finally:
            conn.close()

    @staticmethod
    def delete_bookmark(db_type, bookmark_id, user_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM epub_bookmarks WHERE id = ? AND user_id = ?", (bookmark_id, user_id))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
