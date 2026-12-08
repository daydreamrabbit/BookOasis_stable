# -*- coding: utf-8 -*-
"""SQLite image viewer drawing layer CRUD."""
import database
from repositories.book_transfer_map import write_book


class ImageDrawingRepository:
    @staticmethod
    def get_book_drawings(db_type, book_id, user_id):
        conn = database.get_connection(db_type)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT page_key, strokes_json, updated_at
                FROM image_drawings
                WHERE book_id = ? AND user_id = ?
                ORDER BY page_key ASC
                """,
                (book_id, user_id),
            )
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def save_page_drawing(db_type, book_id, user_id, page_key, strokes_json):
        """A book that a category move took to the other database is written on its new
        row; a removed book raises BookGone (repositories/book_transfer_map.write_book)."""
        def write(cursor, _kind, book):
            cursor.execute(
                """
                INSERT INTO image_drawings
                    (book_id, user_id, page_key, strokes_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(book_id, user_id, page_key) DO UPDATE SET
                    strokes_json = excluded.strokes_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (book, user_id, page_key, strokes_json),
            )

        write_book(db_type, book_id, write, maria=False)

    @staticmethod
    def delete_page_drawing(db_type, book_id, user_id, page_key):
        def write(cursor, _kind, book):
            cursor.execute(
                "DELETE FROM image_drawings WHERE book_id = ? AND user_id = ? AND page_key = ?",
                (book, user_id, page_key),
            )
            return cursor.rowcount > 0

        return write_book(db_type, book_id, write, maria=False)
