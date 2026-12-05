# -*- coding: utf-8 -*-
"""
collection_repository.py – MariaDB 전용 컬렉션(collections, collection_items) 데이터 액세스 레이어
"""
import database
from utils.collection_errors import CollectionError


def _lock_collection(cursor, collection_id, user_id):
    cursor.execute(
        'SELECT id FROM collections WHERE id = %s AND user_id = %s FOR UPDATE',
        (collection_id, user_id),
    )
    if not cursor.fetchone():
        raise CollectionError('not_found')


class CollectionRepository:
    @staticmethod
    def create_collection(db_type, user_id, name, description=None, color='#7c3aed', cover_image=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO collections (user_id, name, description, color, cover_image)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (user_id, name, description, color, cover_image)
            )
            coll_id = cursor.lastrowid
            conn.commit()
            return coll_id
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def get_user_collections(db_type, user_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT c.* FROM collections c WHERE c.user_id = %s ORDER BY c.created_at DESC",
                (user_id,)
            )
            rows = cursor.fetchall()
            return [dict(r) for r in rows] if rows else []
        finally:
            conn.close()

    @staticmethod
    def get_collection_by_id(db_type, collection_id, user_id=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM collections WHERE id = %s AND user_id = %s", (collection_id, user_id))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def update_collection(db_type, collection_id, user_id, name, description=None, color='#7c3aed', cover_image=None):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                UPDATE collections
                SET name = %s, description = %s, color = %s, cover_image = %s
                WHERE id = %s AND user_id = %s
                """,
                (name, description, color, cover_image, collection_id, user_id)
            )
            matched = cursor.rowcount > 0
            if not matched:
                # MariaDB reports changed rows. A repeated PUT can match the same collection.
                cursor.execute(
                    "SELECT 1 FROM collections WHERE id = %s AND user_id = %s FOR UPDATE",
                    (collection_id, user_id),
                )
                matched = cursor.fetchone() is not None
            conn.commit()
            return matched
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def delete_collection(db_type, collection_id, user_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            _lock_collection(cursor, collection_id, user_id)
            cursor.execute(
                "DELETE FROM collection_items WHERE collection_id = %s AND EXISTS "
                "(SELECT 1 FROM collections WHERE id = %s AND user_id = %s)",
                (collection_id, collection_id, user_id),
            )
            cursor.execute("DELETE FROM collections WHERE id = %s AND user_id = %s", (collection_id, user_id))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def add_item_to_collection(db_type, collection_id, book_id=None, series_name=None, audiobook_id=None, video_id=None, *, user_id):
        refs = (('book_id', book_id), ('series_name', series_name), ('audiobook_id', audiobook_id), ('video_id', video_id))
        match = next(((key, value) for key, value in refs if value is not None), None)
        if match is None:
            return None
        key, value = match

        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            _lock_collection(cursor, collection_id, user_id)
            cursor.execute(
                f"SELECT id FROM collection_items WHERE collection_id = %s AND {key} = %s FOR UPDATE",
                (collection_id, value),
            )
            if cursor.fetchone():
                conn.commit()
                return None

            cursor.execute(
                """
                INSERT INTO collection_items (collection_id, book_id, series_name, audiobook_id, video_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (collection_id, book_id, series_name, audiobook_id, video_id),
            )
            item_id = cursor.lastrowid
            conn.commit()
            return item_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def remove_item_from_collection(db_type, collection_id, item_id):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM collection_items WHERE collection_id = %s AND id = %s", (collection_id, item_id))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
