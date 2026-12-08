# -*- coding: utf-8 -*-
"""
bookmark_repository.py – MariaDB 전용 EPUB/TXT 뷰어 북마크(현재 위치 표식) CRUD 데이터 액세스 레이어.
"""
import database
from repositories.book_transfer_map import write_book

class BookmarkRepository:
    @staticmethod
    def create_bookmark(db_type, book_id, user_id, format, chapter_idx, percent=0, label=None):
        # 카테고리 이동으로 옮겨진 도서는 새 행에 쓰고, 삭제된 도서면 BookGone을 낸다.
        # 휴지통의 도서면 None.
        def write(cursor, _kind, book):
            cursor.execute("SELECT id FROM books WHERE id = %s AND COALESCE(is_deleted, 0) = 0", (book,))
            if not cursor.fetchone():
                return None

            cursor.execute(
                """
                SELECT id FROM epub_bookmarks
                WHERE book_id = %s AND user_id = %s AND format = %s
                  AND chapter_idx = %s AND percent = %s AND BINARY label <=> BINARY %s
                ORDER BY id LIMIT 1
                """,
                (book, user_id, format, chapter_idx, percent, label),
            )
            existing = cursor.fetchone()
            if existing:
                return existing['id']

            cursor.execute(
                """
                INSERT INTO epub_bookmarks (book_id, user_id, format, chapter_idx, percent, label)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (book, user_id, format, chapter_idx, percent, label)
            )
            return cursor.lastrowid

        # Serialize bookmark writes for an existing volume without changing its table:
        # the book row is locked FOR UPDATE, so the duplicate check sees the last write.
        return write_book(db_type, book_id, write, exclusive=True, maria=True)

    @staticmethod
    def get_book_bookmarks(db_type, book_id, user_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT * FROM epub_bookmarks
                WHERE book_id = %s AND user_id = %s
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
            cursor.execute("DELETE FROM epub_bookmarks WHERE id = %s AND user_id = %s", (bookmark_id, user_id))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
