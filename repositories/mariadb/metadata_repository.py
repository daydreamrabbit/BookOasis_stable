# -*- coding: utf-8 -*-
"""
metadata_repository.py – MariaDB 전용 도서 상세 메타데이터 및 외부 매핑 데이터 액세스 레이어
"""
import database
from repositories.metadata_recommendations import copy_recommended_metadata, find_metadata_recommendations

class MetadataRepository:
    @staticmethod
    def get_book_metadata(db_type, book_id):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT author, publisher, score, summary, tags, genre, cover_image, is_favorite, title, title_alias, series_name, series_alias
                FROM books WHERE id = %s
                """,
                (book_id,)
            )
            row = cursor.fetchone()
            conn.close()
            return dict(row) if row else None

    @staticmethod
    def update_book_metadata(db_type, book_id, author, publisher, score, summary, tags, genre, title_alias=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                UPDATE books SET
                    author = %s, publisher = %s, score = %s, summary = %s, tags = %s, genre = %s, title_alias = %s,
                    metadata_locked = 1
                WHERE id = %s
                """,
                (author, publisher, score, summary, tags, genre, title_alias, book_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_all_settings(db_type):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `key`, `value` FROM settings")
            rows = cursor.fetchall()
            conn.close()
            return {row['key']: row['value'] for row in rows}

    @staticmethod
    def get_setting_value(db_type, key):
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT `value` FROM settings WHERE `key` = %s", (key,))
            row = cursor.fetchone()
            conn.close()
            return row['value'] if row else None

    get_meta_recommend = staticmethod(find_metadata_recommendations)

    copy_metadata = staticmethod(copy_recommended_metadata)
