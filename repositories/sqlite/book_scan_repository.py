# -*- coding: utf-8 -*-
"""
book_scan_repository.py – 도서(books) 및 오프셋(book_offsets) 백그라운드 스캔용 데이터 액세스 레이어
"""
import database
from embedded_metadata_version import CURRENT_EMBEDDED_METADATA_VERSION
from repositories.book_metadata_fill import empty_guard_sql, is_empty_value, sanitize_fill_candidates

class BookScanRepository:
    @staticmethod
    def get_book_basic_info_raw(db_type, book_id):
        """도서 단일 행의 시리즈, 경로, 파일 포맷 조회"""
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT b.id, b.library_id, b.title, b.series_name, b.file_path, b.file_format,
                       b.cover_image, COALESCE(l.is_remote, 0) AS library_is_remote
                FROM books b
                LEFT JOIN libraries l ON l.id = b.library_id
                WHERE b.id = ?
                """,
                (book_id,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    @staticmethod
    def update_book_scanned_metadata(db_type, book_id, series_name, cover_image, meta, library_id=None):
        """스캐너 탐색 결과를 도서 메타데이터에 반영. library_id(책을 찾은 서재)를 주면
        책의 서재를 삭제·이동하는 중일 때 쓰지 않고 LibraryNotWritable을 낸다."""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                UPDATE books SET 
                    series_name  = COALESCE(NULLIF(?, ''), series_name),
                    metadata_title = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), metadata_title) ELSE metadata_title END,
                    cover_image  = CASE WHEN COALESCE(metadata_locked, 0) = 0 AND ? IS NOT NULL AND ? != '' THEN ? ELSE cover_image END,
                    cover_updated_at = CASE WHEN COALESCE(metadata_locked, 0) = 0 AND ? != '' AND ? IS NOT NULL THEN CURRENT_TIMESTAMP ELSE cover_updated_at END,
                    author       = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), author) ELSE author END,
                    isbn         = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), isbn) ELSE isbn END,
                    publisher    = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), publisher) ELSE publisher END,
                    link         = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), link) ELSE link END,
                    score        = CASE WHEN COALESCE(metadata_locked, 0) = 0 AND ? != 0 THEN ? ELSE score END,
                    summary      = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), summary) ELSE summary END,
                    release_date = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), release_date) ELSE release_date END,
                    genre        = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), genre) ELSE genre END,
                    tags         = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), tags) ELSE tags END,
                    books_lv     = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), books_lv) ELSE books_lv END,
                    publication_status = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), publication_status) ELSE publication_status END,
                    cover_artist = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), cover_artist) ELSE cover_artist END,
                    translator   = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), translator) ELSE translator END,
                    teams        = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), teams) ELSE teams END,
                    locations    = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), locations) ELSE locations END,
                    characters   = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), characters) ELSE characters END,
                    localized_series = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), localized_series) ELSE localized_series END,
                    document_series_name = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(NULLIF(?, ''), document_series_name) ELSE document_series_name END,
                    document_volume_index = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(?, document_volume_index) ELSE document_volume_index END,
                    document_number = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(?, document_number) ELSE document_number END,
                    document_volume_count = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN COALESCE(?, document_volume_count) ELSE document_volume_count END,
                    embedded_metadata_version = CASE WHEN ? = 1 THEN ? ELSE embedded_metadata_version END
                WHERE id = ?
                """,
                (
                    series_name,
                    meta.get('title', ''),
                    cover_image, cover_image, cover_image,
                    cover_image, cover_image,
                    meta['author'],
                    meta.get('isbn', ''),
                    meta['publisher'],
                    meta['link'],
                    meta['score'], meta['score'],
                    meta['summary'],
                    meta['release_date'],
                    meta.get('genre', ''),
                    meta.get('tags', ''),
                    meta.get('books_lv', ''),
                    str(meta['publication_status']) if meta.get('publication_status') is not None else '',
                    meta.get('cover_artist', ''),
                    meta.get('translator', ''),
                    meta.get('teams', ''),
                    meta.get('locations', ''),
                    meta.get('characters', ''),
                    meta.get('localized_series', ''),
                    meta.get('document_series_name', ''),
                    meta.get('document_volume_index'),
                    meta.get('document_number'),
                    meta.get('document_volume_count'),
                    1 if meta.get('_embedded_metadata_checked') else 0,
                    CURRENT_EMBEDDED_METADATA_VERSION,
                    book_id
                )
            )

            # 도서의 library_id 및 최신 series_name 조회 후 series 테이블 커버 동기화
            cursor.execute("SELECT library_id, series_name FROM books WHERE id = ?", (book_id,))
            row = cursor.fetchone()
            if row and row['series_name'] and cover_image:
                lib_id = row['library_id']
                s_name = row['series_name']
                try:
                    cursor.execute(
                        """
                        UPDATE series SET 
                            cover_image = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN ? ELSE cover_image END,
                            cover_updated_at = CASE WHEN COALESCE(metadata_locked, 0) = 0 THEN CURRENT_TIMESTAMP ELSE cover_updated_at END
                        WHERE name = ? AND library_id = ?
                        """,
                        (cover_image, s_name, lib_id)
                    )
                except Exception as s_err:
                    # series 테이블이 없는 adult DB이거나 구형 스키마인 경우 예외 발생 시 안전하게 스킵
                    pass

            from utils.book_identifiers import save_book_uci
            save_book_uci(cursor, book_id, meta.get('uci'), placeholder='?')
            from services.scan_delivery import record_selected
            record_selected(cursor, book_id)
            if library_id is not None:
                # 삭제·이동이 그사이 서재를 가져갔으면 아무것도 남기지 않는다(커밋 직전 확인).
                from repositories.category_lifecycle import require_book_library_writable
                require_book_library_writable(cursor, book_id, library_id)
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    @staticmethod
    def fill_empty_book_metadata(db_type, book_id, fields, library_id=None):
        """파일 내장 메타데이터로 도서의 "비어 있는" 컬럼만 채운다(덮어쓰지 않음, 잠긴 도서는 무변경).
        채운 컬럼 이름 목록을 반환한다. library_id는 update_book_scanned_metadata와 같다."""
        candidates = sanitize_fill_candidates(fields)
        if not candidates and not (fields or {}).get('uci'):
            return []
        conn = database.get_connection(db_type)
        cursor = conn.cursor()

        def commit():
            if library_id is not None:
                from repositories.category_lifecycle import require_book_library_writable
                require_book_library_writable(cursor, book_id, library_id)
            conn.commit()

        try:
            filled = []
            if (fields or {}).get('uci'):
                from utils.book_identifiers import save_book_uci
                if save_book_uci(cursor, book_id, fields['uci'], placeholder='?', only_if_empty=True):
                    filled.append('uci')
            if not candidates:
                commit()
                return filled
            columns = list(candidates)
            cursor.execute(
                f"SELECT COALESCE(metadata_locked, 0) AS is_locked, {', '.join(columns)} FROM books WHERE id = ?",
                (book_id,)
            )
            row = cursor.fetchone()
            if not row or int(row['is_locked'] or 0) == 1:
                commit()
                return filled
            to_fill = [column for column in columns if is_empty_value(column, row[column])]
            if not to_fill:
                commit()
                return filled
            # SELECT와 UPDATE 사이에 다른 쓰기가 끼어들어도 덮어쓰지 않도록 UPDATE에도 같은 조건을 둔다.
            assignments = ', '.join(
                f"{column} = CASE WHEN {empty_guard_sql(column)} THEN ? ELSE {column} END"
                for column in to_fill
            )
            cursor.execute(
                f"UPDATE books SET {assignments} WHERE id = ? AND COALESCE(metadata_locked, 0) = 0",
                tuple(candidates[column] for column in to_fill) + (book_id,)
            )
            commit()
            return filled + to_fill
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def sync_book_offsets_transaction(db_type, book_id, offsets_data):
        """특정 도서의 압축파일 오프셋 테이블 트랜잭션 동기화"""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM book_offsets WHERE book_id = ?", (book_id,))
            bulk_data = [(book_id, *offset) for offset in offsets_data]
            cursor.executemany(
                """
                INSERT INTO book_offsets
                (book_id, page_idx, filename, local_header_offset, compress_size, file_size, compress_type, data_offset)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                bulk_data
            )
            cursor.execute(
                """
                UPDATE books SET total_pages = ?, has_offsets = 1 WHERE id = ?
                """,
                (len(bulk_data), book_id)
            )
            conn.commit()
            return len(bulk_data)
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
