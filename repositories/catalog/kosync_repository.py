"""PostgreSQL storage for KOReader credentials and per-account document progress."""

from repositories.catalog.connection import connection


class KosyncRepository:
    @staticmethod
    def get_credential(user_id):
        with connection() as conn:
            row = conn.execute("SELECT key_hash FROM kosync_credentials WHERE user_id = %s",
                               (user_id,)).fetchone()
        return row['key_hash'] if row else None

    @staticmethod
    def set_credential(user_id, key_hash):
        with connection() as conn:
            conn.execute("""
                INSERT INTO kosync_credentials (user_id, key_hash) VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET key_hash = EXCLUDED.key_hash, updated_at = CURRENT_TIMESTAMP
            """, (user_id, key_hash))

    @staticmethod
    def delete_credential(user_id):
        with connection() as conn:
            conn.execute("DELETE FROM kosync_credentials WHERE user_id = %s", (user_id,))

    @staticmethod
    def document_candidates(document):
        with connection() as conn:
            return conn.execute("""
                SELECT item.id AS book_id, CASE WHEN library.is_adult THEN 'adult' ELSE 'general' END AS db_type
                FROM kosync_document_items AS link
                JOIN catalog_items AS item ON item.id = link.item_id
                JOIN libraries AS library ON library.id = item.library_id
                WHERE link.document_hash = %s AND item.deleted_at IS NULL
                ORDER BY item.id
            """, (document,)).fetchall()

    @staticmethod
    def save_document(document, db_type, book_id):
        with connection() as conn:
            conn.execute("INSERT INTO kosync_documents (document_hash) VALUES (%s) ON CONFLICT DO NOTHING",
                         (document,))
            conn.execute("""
                INSERT INTO kosync_document_items (document_hash, item_id)
                SELECT %s, detail.item_id FROM book_details AS detail
                JOIN catalog_items AS item ON item.id = detail.item_id
                JOIN libraries AS library ON library.id = item.library_id
                WHERE item.id = %s AND item.deleted_at IS NULL AND library.is_adult = %s
                ON CONFLICT DO NOTHING
            """, (document, book_id, db_type == 'adult'))

    @staticmethod
    def get_progress(user_id, document):
        with connection() as conn:
            return conn.execute("""
                SELECT document_hash AS document, progress, percentage, device, device_id, device_epoch AS timestamp
                FROM kosync_progress WHERE user_id = %s AND document_hash = %s
            """, (user_id, document)).fetchone()

    @staticmethod
    def save_progress(user_id, document, progress, percentage, device, device_id, timestamp):
        with connection() as conn:
            conn.execute("INSERT INTO kosync_documents (document_hash) VALUES (%s) ON CONFLICT DO NOTHING",
                         (document,))
            conn.execute("""
                INSERT INTO kosync_progress
                    (user_id, document_hash, progress, percentage, device, device_id, device_epoch)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, document_hash) DO UPDATE SET
                    progress = EXCLUDED.progress, percentage = EXCLUDED.percentage, device = EXCLUDED.device,
                    device_id = EXCLUDED.device_id, device_epoch = EXCLUDED.device_epoch
                WHERE kosync_progress.device_epoch <= EXCLUDED.device_epoch
            """, (user_id, document, progress, percentage, device, device_id, timestamp))
