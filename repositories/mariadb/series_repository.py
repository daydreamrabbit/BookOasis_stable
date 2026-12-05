# -*- coding: utf-8 -*-
"""
series_repository.py – MariaDB 전용 시리즈(Series) 데이터 그룹핑 및 추출 데이터 액세스 레이어
"""
import time
import re
import database
from repositories.series_search_query import parse_series_search_query
from repositories.series_metadata_utils import book_metadata_select_expr, series_cover_id_sql
from repositories.series_table_query import build_table_queries

class SeriesRepository:
    @staticmethod
    def rebuild_summary(db_type, only_if_unready=False):
        """현재 books 데이터를 기준으로 시리즈 요약을 트랜잭션 안에서 재생성한다."""
        if db_type in ('audiobook', 'video'):
            return False

        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        lock_name = f'media_server:series_summary:{db_type}'
        lock_acquired = False
        try:
            cursor.execute("SELECT NOW() AS now")
            requested_at = cursor.fetchone()['now']
            cursor.execute("SELECT GET_LOCK(%s, 30) AS acquired", (lock_name,))
            lock_row = cursor.fetchone()
            lock_acquired = bool(lock_row and int(lock_row['acquired'] or 0))
            if not lock_acquired:
                raise RuntimeError(f'series summary rebuild lock timeout: {db_type}')
            # Drop the old transaction snapshot after waiting for the shared rebuild lock.
            conn.commit()
            cursor.execute("SELECT NOW() AS now")
            snapshot_at = cursor.fetchone()['now']
            cursor.execute("SELECT is_ready, refreshed_at FROM series_summary_state WHERE id = 1")
            summary_state = cursor.fetchone()
            ready = bool(summary_state and int(summary_state['is_ready'] or 0))
            if only_if_unready and ready:
                return False
            if ready and summary_state['refreshed_at'] and summary_state['refreshed_at'] > requested_at:
                return False

            cursor.execute("SHOW FULL COLUMNS FROM books WHERE Field = 'series_name'")
            source_column = cursor.fetchone()
            source_collation = source_column.get('Collation') if source_column else None
            cursor.execute("SHOW FULL COLUMNS FROM series_summary WHERE Field = 'sort_series_name'")
            summary_column = cursor.fetchone()
            summary_collation = summary_column.get('Collation') if summary_column else None
            if (
                source_collation
                and source_collation != summary_collation
                and re.fullmatch(r'[A-Za-z0-9_]+', source_collation)
            ):
                cursor.execute("""
                    INSERT INTO series_summary_state (id, is_ready, refreshed_at)
                    VALUES (1, 0, NULL)
                    ON DUPLICATE KEY UPDATE is_ready = 0
                """)
                cursor.execute("DELETE FROM series_summary")
                conn.commit()
                cursor.execute(f"""
                    ALTER TABLE series_summary
                    MODIFY series_key VARCHAR(500) COLLATE {source_collation} NOT NULL,
                    MODIFY sort_series_name VARCHAR(500) COLLATE {source_collation} NOT NULL DEFAULT ''
                """)

            cursor.execute("DELETE FROM series_summary")
            cursor.execute(f"""
                INSERT INTO series_summary (
                    library_id, series_key, representative_book_id,
                    series_book_count, sort_series_name, latest_added
                )
                SELECT rep.library_id, rep.series_key, rep.rep_id,
                       rep.series_book_count, COALESCE(b.series_name, ''), rep.latest_added
                FROM (
                    SELECT b2.library_id,
                           COALESCE(NULLIF(b2.series_name, ''), b2.title) AS series_key,
                           {series_cover_id_sql('b2', mariadb=True)} AS rep_id,
                           COUNT(*) AS series_book_count,
                           COALESCE(MAX(b2.created_at), '') AS latest_added
                    FROM books b2
                    WHERE (b2.is_deleted = 0 OR b2.is_deleted IS NULL)
                      AND b2.library_id NOT IN (SELECT id FROM libraries WHERE COALESCE(pending_delete,0)<>0)
                    GROUP BY b2.library_id, COALESCE(NULLIF(b2.series_name, ''), b2.title)
                ) rep
                INNER JOIN books b ON b.id = rep.rep_id
            """)
            cursor.execute("""
                INSERT INTO series_summary_state (id, is_ready, refreshed_at)
                VALUES (1, 1, %s)
                ON DUPLICATE KEY UPDATE is_ready = 1, refreshed_at = VALUES(refreshed_at)
            """, (snapshot_at,))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            if lock_acquired:
                try:
                    cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass
            conn.close()

    @staticmethod
    def fetch_series_snapshot(db_type, library_id, path_prefix):
        """경로 아래 도서의 집계/대표 표지 선택 값을 스캔 전후로 비교한다.
        폴더 경계와 LIKE 와일드카드를 구분하여 형제 폴더를 읽지 않는다."""
        conn = database.get_connection(db_type)
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, COALESCE(NULLIF(series_name, ''), title) AS series_key, series_name,
                       cover_image, document_volume_index, document_number,
                       (is_deleted = 0 OR is_deleted IS NULL) AS is_active, created_at
                FROM books WHERE library_id = %s AND (file_path = %s OR file_path LIKE %s ESCAPE '!')
            """, (library_id, path_prefix, path_prefix.rstrip('/').replace('!', '!!').replace('%', '!%').replace('_', '!_') + '/%'))
            return {
                row['id']: (row['series_key'], row['series_name'], str(row['cover_image'] or ''),
                            bool(row['is_active']), str(row['created_at'] or ''),
                            str(row['document_volume_index'] or ''), str(row['document_number'] or ''))
                for row in cursor.fetchall()
            }
        finally:
            conn.close()

    @staticmethod
    def refresh_summary_keys(db_type, keys):
        """(library_id, series_key) 목록의 요약 줄만 전체 재생성과 같은 집계식으로 다시 계산한다.
        전체 재생성이 돌고 있거나 요약이 아직 준비 안 됐으면 None - 호출측이 전체 재생성으로 넘어간다."""
        if db_type in ('audiobook', 'video'):
            return 0
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        lock_name = f'media_server:series_summary:{db_type}'
        lock_acquired = False
        try:
            cursor.execute("SELECT GET_LOCK(%s, 5) AS acquired", (lock_name,))
            lock_row = cursor.fetchone()
            lock_acquired = bool(lock_row and int(lock_row['acquired'] or 0))
            if not lock_acquired:
                return None
            conn.commit()
            cursor.execute("SELECT is_ready FROM series_summary_state WHERE id = 1")
            state = cursor.fetchone()
            if not (state and int(state['is_ready'] or 0)):
                return None
            library_ids = sorted({lib for lib, _key in keys})
            if library_ids:
                placeholders = ', '.join(['%s'] * len(library_ids))
                cursor.execute(f"SELECT COUNT(*) AS c FROM libraries WHERE pending_delete = 1 AND id IN ({placeholders})", library_ids)
                if int(cursor.fetchone()['c'] or 0):
                    return None
            for library_id, series_key in keys:
                # (series_name = k) 또는 (series_name 비어 있음 AND title = k) - idx_books_lib_del_series/_title을 탄다
                cursor.execute(f"""
                    SELECT rep.series_key, rep.rep_id, rep.series_book_count,
                           COALESCE(b.series_name, '') AS sort_series_name, rep.latest_added
                    FROM (
                        SELECT COALESCE(NULLIF(b2.series_name, ''), b2.title) AS series_key,
                               {series_cover_id_sql('b2', mariadb=True)} AS rep_id,
                               COUNT(*) AS series_book_count,
                               COALESCE(MAX(b2.created_at), '') AS latest_added
                        FROM books b2
                        WHERE b2.library_id = %s
                          AND (b2.is_deleted = 0 OR b2.is_deleted IS NULL)
                          AND (b2.series_name = %s OR ((b2.series_name IS NULL OR b2.series_name = '') AND b2.title = %s))
                        GROUP BY COALESCE(NULLIF(b2.series_name, ''), b2.title)
                    ) rep
                    INNER JOIN books b ON b.id = rep.rep_id
                """, (library_id, series_key, series_key))
                row = cursor.fetchone()
                if row:
                    cursor.execute("""
                        INSERT INTO series_summary (
                            library_id, series_key, representative_book_id,
                            series_book_count, sort_series_name, latest_added
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            representative_book_id = VALUES(representative_book_id),
                            series_book_count = VALUES(series_book_count),
                            sort_series_name = VALUES(sort_series_name),
                            latest_added = VALUES(latest_added)
                    """, (library_id, row['series_key'], row['rep_id'], row['series_book_count'],
                          row['sort_series_name'], row['latest_added']))
                else:
                    cursor.execute("DELETE FROM series_summary WHERE library_id = %s AND series_key = %s",
                                   (library_id, series_key))
            conn.commit()
            return len(keys)
        except Exception:
            conn.rollback()
            raise
        finally:
            if lock_acquired:
                try:
                    cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass
            conn.close()

    @staticmethod
    def _fetch_summary_rows(db_type, library_id, user_id, role, limit, offset, favorite_user_id, sort='asc', lightweight=False, book_ids=None, include_has_metadata=False):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT is_ready FROM series_summary_state WHERE id = 1")
            state = cursor.fetchone()
            if not state or not int(state['is_ready'] or 0):
                return None

            where = []
            params = [] if lightweight else [favorite_user_id]
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    where.append("s.library_id = %s")
                    params.append(int(library_id))
                except (ValueError, TypeError):
                    pass
            normalized_book_ids = [int(book_id) for book_id in (book_ids or []) if str(book_id).isdigit()]
            if normalized_book_ids:
                placeholders = ','.join(['%s'] * len(normalized_book_ids))
                where.append(f"b.id IN ({placeholders})")
                params.extend(normalized_book_ids)
            if user_id:
                # 커뮤니티에서 EXPLAIN으로 짚어준 문제: library_id마다 상관관계를 갖는
                # EXISTS 서브쿼리를 두면 옵티마이저가 series_summary의
                # (library_id, sort_series_name, representative_book_id) 인덱스를 ORDER BY용
                # 정렬 스캔으로 못 쓰고 user_category_permissions를 드라이빙 테이블로 삼아
                # 조합 전체를 훑은 뒤 Using temporary/filesort를 태운다 - 권한 있는
                # library_id 목록은 보통 몇 개 안 되니 미리 뽑아서 정적인 IN 목록으로 넘기면
                # library_id가 다시 인덱스 선두 컬럼에 대한 단순 조건이 되어 LIMIT과 함께
                # 인덱스 정렬 순서를 그대로 쓸 수 있다.
                cursor.execute(
                    "SELECT library_id FROM user_category_permissions WHERE user_id = %s AND has_access = 1",
                    (user_id,)
                )
                allowed_library_ids = [int(row['library_id']) for row in cursor.fetchall()]
                if not allowed_library_ids:
                    return []
                placeholders = ','.join(['%s'] * len(allowed_library_ids))
                where.append(f"s.library_id IN ({placeholders})")
                params.extend(allowed_library_ids)

            if lightweight:
                select_sql = """
                    SELECT b.id, b.series_name, b.title, b.title_alias,
                           b.file_path, b.file_format, b.library_id,
                           s.series_book_count
                    FROM series_summary s
                    INNER JOIN books b ON b.id = s.representative_book_id
                """
            else:
                select_sql = f"""
                    SELECT b.id, b.series_name, b.series_alias, b.title, b.title_alias,
                           b.author, b.file_path, b.file_format, b.cover_image, b.cover_updated_at,
                           COALESCE(b.cover_align, 'center') AS cover_align,
                           EXISTS (
                               SELECT 1 FROM user_favorites uf
                               WHERE uf.book_id = b.id AND uf.user_id = %s
                           ) AS is_favorite,
                           b.created_at, b.genre, b.tags, b.books_lv, b.publication_status, b.library_id,
                           b.document_volume_index, b.document_volume_count, b.document_number,
                           COALESCE(b.metadata_locked, 0) AS metadata_locked,
                           {book_metadata_select_expr('b', include_has_metadata)} AS has_metadata,
                           s.series_book_count, s.latest_added AS series_latest_added
                    FROM series_summary s
                    INNER JOIN books b ON b.id = s.representative_book_id
                """
            sql = select_sql
            if where:
                sql += " WHERE " + " AND ".join(where)
            # sort='desc'일 때 SQL 자체를 내림차순으로 뒤집는다 - 예전에는 항상 오름차순으로
            # LIMIT/OFFSET을 적용한 뒤 호출부에서 그 결과만 파이썬으로 재정렬해서, 페이지 1을
            # 넘어가면 SQL이 애초에 오름차순 기준 행 구간을 가져와버려 결과가 뒤죽박죽이었다.
            # date_asc/date_desc(최신/과거 추가순)도 마찬가지로 SQL에서 바로 정렬+LIMIT을
            # 걸어야 한다 - 예전엔 이 정렬만 SQL ORDER BY를 못 태우고 호출부(series_service)가
            # 라이브러리 전체를 무제한으로 읽어와 파이썬에서 정렬했는데, 이게 무거운 요청 하나가
            # gunicorn 1-worker/4-thread의 GIL을 오래 잡아서 같은 워커의 다른 요청들까지
            # pending 상태로 줄줄이 밀리는 원인이었다.
            sort_norm = str(sort or 'asc').lower()
            if sort_norm in ('date_asc', 'date_desc'):
                date_dir = 'DESC' if sort_norm == 'date_desc' else 'ASC'
                sql += f" ORDER BY s.latest_added {date_dir}, s.representative_book_id ASC"
            else:
                title_dir = 'DESC' if sort_norm == 'desc' else 'ASC'
                sql += f" ORDER BY s.library_id ASC, s.sort_series_name {title_dir}, s.representative_book_id ASC"
            if limit is not None:
                sql += " LIMIT %s"
                params.append(int(limit))
                if offset is not None:
                    sql += " OFFSET %s"
                    params.append(int(offset))
            cursor.execute(sql, tuple(params))
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _fetch_summary_totals(db_type, library_id, user_id, role):
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT is_ready FROM series_summary_state WHERE id = 1")
            state = cursor.fetchone()
            if not state or not int(state['is_ready'] or 0):
                return None

            where = []
            params = []
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    where.append("s.library_id = %s")
                    params.append(int(library_id))
                except (ValueError, TypeError):
                    pass
            if user_id:
                # _fetch_summary_rows와 동일한 이유로 상관관계 EXISTS 대신 정적 IN 목록 사용.
                cursor.execute(
                    "SELECT library_id FROM user_category_permissions WHERE user_id = %s AND has_access = 1",
                    (user_id,)
                )
                allowed_library_ids = [int(row['library_id']) for row in cursor.fetchall()]
                if not allowed_library_ids:
                    return {'total_series_count': 0, 'total_book_count': 0}
                placeholders = ','.join(['%s'] * len(allowed_library_ids))
                where.append(f"s.library_id IN ({placeholders})")
                params.extend(allowed_library_ids)

            sql = """
                SELECT COUNT(*) AS total_series_count,
                       COALESCE(SUM(s.series_book_count), 0) AS total_book_count
                FROM series_summary s
            """
            if where:
                sql += " WHERE " + " AND ".join(where)
            cursor.execute(sql, tuple(params))
            row = cursor.fetchone()
            return {
                'total_series_count': int(row['total_series_count'] or 0) if row else 0,
                'total_book_count': int(row['total_book_count'] or 0) if row else 0,
            }
        finally:
            conn.close()

    @staticmethod
    def fetch_series_table(db_type, library_id=None, sort=None, direction=None, missing=None, search='',
                           genres=None, tags=None, filter_mode='and', limit=100, offset=0, with_total=True):
        """Admin table rows from the existing series summary; None while it is rebuilding."""
        if db_type in ('audiobook', 'video'):
            return None
        rows_sql, rows_params, count_sql, count_params = build_table_queries(
            'mariadb', library_id=library_id, sort=sort, direction=direction, missing=missing, search=search,
            genres=genres, tags=tags, filter_mode=filter_mode, limit=limit, offset=offset,
        )
        with database.connection(db_type) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT is_ready FROM series_summary_state WHERE id = 1')
            state = cursor.fetchone()
            if not state or not int(state['is_ready'] or 0):
                return None
            total = None
            if with_total:
                cursor.execute(count_sql, tuple(count_params))
                total = int(cursor.fetchone()['total'] or 0)
            cursor.execute(rows_sql, tuple(rows_params))
            return {'rows': [dict(row) for row in cursor.fetchall()], 'total': total}

    @staticmethod
    def fetch_books_for_grouping(db_type, library_id, search_query='', favorite_only=False, genre_filters=None, tag_filters=None, user_id=None, role=None, limit=None, offset=None, sort='asc', lightweight=False, include_has_metadata=False, include_all_rows=False):
        """시리즈 그룹핑 렌더링에 필요한 기본 도서 레코드 목록 조회 (MariaDB Native)"""
        safe_user_id = int(user_id) if user_id is not None and int(user_id) > 0 else 1
        genre_filters = [str(v).strip() for v in (genre_filters or []) if str(v).strip()]
        tag_filters = [str(v).strip() for v in (tag_filters or []) if str(v).strip()]
        search_mode, search_term = parse_series_search_query(search_query)
        sort_norm = str(sort or 'asc').lower()
        is_date_sort = sort_norm in ('date_asc', 'date_desc')
        title_dir = 'DESC' if sort_norm == 'desc' else 'ASC'
        date_dir = 'DESC' if sort_norm == 'date_desc' else 'ASC'

        if db_type not in ('audiobook', 'video') and not include_all_rows and not search_query and not favorite_only and not genre_filters and not tag_filters:
            try:
                summary_rows = SeriesRepository._fetch_summary_rows(
                    db_type, library_id, user_id, role, limit, offset, safe_user_id, sort=sort,
                    lightweight=lightweight,
                    include_has_metadata=include_has_metadata
                )
                if summary_rows is not None:
                    return summary_rows
            except Exception:
                pass

        if db_type == 'audiobook':
            where = ["COALESCE(a.is_deleted, 0) = 0"]
            params = [] if lightweight else [safe_user_id]
            if favorite_only:
                where.append("a.is_favorite = 1")
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    lib_id_val = int(library_id)
                    where.append("a.library_id = %s")
                    params.append(lib_id_val)
                except (ValueError, TypeError):
                    pass
            if search_query:
                if not search_term:
                    where.append("1 = 0")
                elif search_mode == 'author':
                    where.append("LOWER(COALESCE(a.author, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
                elif search_mode == 'cover_artist':
                    where.append("1 = 0")
                else:
                    where.append("LOWER(COALESCE(a.title, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
            if user_id:
                where.append(
                    "EXISTS ("
                    "SELECT 1 FROM user_category_permissions p "
                    "WHERE p.library_id = a.library_id AND p.user_id = %s AND p.has_access = 1"
                    ")"
                )
                params.append(user_id)

            if lightweight:
                select_sql = "SELECT a.id, a.title AS series_name, a.title, '' AS title_alias, a.folder_path AS file_path, 'audiobook' AS file_format, a.library_id, 1 AS series_book_count"
            else:
                select_sql = """SELECT a.id, a.title AS series_name, '' AS series_alias, a.title, '' AS title_alias,
                       a.author, a.folder_path AS file_path, 'audiobook' AS file_format,
                       CONCAT('/api/media/audiobooks/', a.id, '/cover') AS cover_image,
                       a.updated_at AS cover_updated_at,
                       COALESCE(a.is_favorite, 0) AS is_favorite,
                       a.created_at, '' AS genre, '' AS tags, a.library_id, 0 AS metadata_locked,
                       COALESCE(a.total_tracks, 0) AS total_tracks,
                       COALESCE((
                           SELECT MAX(ap.is_completed) FROM audiobook_progress ap
                           WHERE ap.audiobook_id = a.id AND ap.user_id = %s
                       ), 0) AS is_completed,
                       1 AS series_book_count"""
            sql = f"""{select_sql}
                FROM audiobooks a
                WHERE {' AND '.join(where)}
                ORDER BY {"a.created_at " + date_dir if is_date_sort else "a.library_id ASC, a.title " + title_dir}, a.id ASC
            """
            if limit is not None:
                sql += " LIMIT %s"
                params.append(int(limit))
                if offset is not None:
                    sql += " OFFSET %s"
                    params.append(int(offset))
        elif db_type == 'video':
            where = ["COALESCE(v.is_deleted, 0) = 0"]
            params = [] if lightweight else [safe_user_id]
            if favorite_only:
                where.append("v.is_favorite = 1")
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    lib_id_val = int(library_id)
                    where.append("v.library_id = %s")
                    params.append(lib_id_val)
                except (ValueError, TypeError):
                    pass
            if search_query:
                if not search_term:
                    where.append("1 = 0")
                elif search_mode in ('author', 'cover_artist'):
                    where.append("1 = 0")
                else:
                    where.append("LOWER(COALESCE(v.title, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
            if user_id:
                where.append(
                    "EXISTS ("
                    "SELECT 1 FROM user_category_permissions p "
                    "WHERE p.library_id = v.library_id AND p.user_id = %s AND p.has_access = 1"
                    ")"
                )
                params.append(user_id)

            if lightweight:
                select_sql = "SELECT v.id, v.title AS series_name, v.title, '' AS title_alias, v.folder_path AS file_path, 'video' AS file_format, v.library_id, 1 AS series_book_count"
            else:
                select_sql = """SELECT v.id, v.title AS series_name, '' AS series_alias, v.title, '' AS title_alias,
                       '' AS author, v.folder_path AS file_path, 'video' AS file_format,
                       CONCAT('/api/media/videos/', v.id, '/cover') AS cover_image,
                       v.updated_at AS cover_updated_at,
                       COALESCE(v.is_favorite, 0) AS is_favorite,
                       v.created_at, v.genres AS genre, '' AS tags, v.library_id, 0 AS metadata_locked,
                       COALESCE(v.total_episodes, 0) AS total_tracks,
                       COALESCE((
                           SELECT MAX(vp.is_completed) FROM video_progress vp
                           WHERE vp.video_id = v.id AND vp.user_id = %s
                       ), 0) AS is_completed,
                       1 AS series_book_count"""
            sql = f"""{select_sql}
                FROM videos v
                WHERE {' AND '.join(where)}
                ORDER BY {"v.created_at " + date_dir if is_date_sort else "v.library_id ASC, v.title " + title_dir}, v.id ASC
            """
            if limit is not None:
                sql += " LIMIT %s"
                params.append(int(limit))
                if offset is not None:
                    sql += " OFFSET %s"
                    params.append(int(offset))
        else:
            sub_where = ["(b2.is_deleted = 0 OR b2.is_deleted IS NULL)"]
            sub_params = []
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    lib_id_val = int(library_id)
                    sub_where.append("b2.library_id = %s")
                    sub_params.append(lib_id_val)
                except (ValueError, TypeError):
                    pass

            if user_id:
                sub_where.append(
                    "EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.library_id = b2.library_id AND p.user_id = %s AND p.has_access = 1)"
                )
                sub_params.append(user_id)

            if search_query:
                if not search_term:
                    sub_where.append("1 = 0")
                elif search_mode == 'author':
                    sub_where.append("LOWER(COALESCE(b2.author, '')) LIKE %s")
                    sub_params.append(f"%{search_term.lower()}%")
                elif search_mode == 'cover_artist':
                    sub_where.append("LOWER(COALESCE(b2.cover_artist, '')) LIKE %s")
                    sub_params.append(f"%{search_term.lower()}%")
                else:
                    like = f"%{search_term.lower()}%"
                    sub_where.append(
                        "(LOWER(COALESCE(b2.title, '')) LIKE %s "
                        "OR LOWER(COALESCE(b2.title_alias, '')) LIKE %s "
                        "OR LOWER(COALESCE(b2.series_name, '')) LIKE %s "
                        "OR LOWER(COALESCE(b2.series_alias, '')) LIKE %s)"
                    )
                    sub_params.extend([like, like, like, like])

            for genre in genre_filters:
                compact = genre.replace(' ', '')
                sub_where.append("CONCAT(',', REPLACE(COALESCE(b2.genre, ''), ' ', ''), ',') LIKE %s")
                sub_params.append(f"%,{compact},%")

            for tag in tag_filters:
                compact = tag.replace(' ', '')
                sub_where.append("CONCAT(',', REPLACE(COALESCE(b2.tags, ''), ' ', ''), ',') LIKE %s")
                sub_params.append(f"%,{compact},%")

            sub_join = ""
            if user_id:
                sub_join = " JOIN user_category_permissions p ON p.library_id = b2.library_id AND p.user_id = %s AND p.has_access = 1 "
                sub_params = [user_id] + sub_params

            outer_where = ["(b.is_deleted = 0 OR b.is_deleted IS NULL)"]
            params = list(sub_params)
            if favorite_only:
                outer_where.append("EXISTS (SELECT 1 FROM user_favorites uf WHERE uf.book_id = b.id AND uf.user_id = %s)")
                params.append(safe_user_id)

            if include_all_rows:
                # 등급 제한이 걸린 목록은 대표 1권만 조회하면 접근 가능한 권이
                # 같은 시리즈에 있어도 대표 권의 등급에 따라 시리즈 전체가
                # 잘못 숨겨질 수 있다. 필터 적용 전 실제 권을 모두 반환한다.
                all_where = [condition.replace('b2.', 'b.') for condition in sub_where]
                all_join = sub_join.replace('b2.', 'b.')
                params = list(sub_params)
                if favorite_only:
                    all_where.append("EXISTS (SELECT 1 FROM user_favorites uf WHERE uf.book_id = b.id AND uf.user_id = %s)")
                    params.append(safe_user_id)
                select_sql = f"""
                    SELECT b.id, b.series_name, b.series_alias, b.title, b.title_alias, b.author, b.file_path, b.file_format,
                           b.cover_image, b.cover_updated_at, COALESCE(b.cover_align, 'center') AS cover_align,
                           0 AS is_favorite,
                           b.created_at,
                           b.genre, b.tags, b.books_lv, b.publication_status, b.library_id,
                           b.document_volume_index, b.document_volume_count, b.document_number,
                           COALESCE(b.metadata_locked, 0) AS metadata_locked,
                           {book_metadata_select_expr('b', include_has_metadata)} AS has_metadata,
                           1 AS series_book_count, b.created_at AS series_latest_added
                    FROM books b
                    {all_join}
                    WHERE {' AND '.join(all_where)}
                    ORDER BY {"b.created_at " + date_dir if is_date_sort else "b.library_id ASC, b.series_name " + title_dir}, b.id ASC
                """
                sql = select_sql
            elif lightweight:
                select_sql = """
                    SELECT b.id, b.series_name, b.title, b.title_alias,
                           b.file_path, b.file_format, b.library_id,
                           rep.series_book_count AS series_book_count
                """
            else:
                select_sql = f"""
                    SELECT b.id, b.series_name, b.series_alias, b.title, b.title_alias, b.author, b.file_path, b.file_format,
                           b.cover_image, b.cover_updated_at, COALESCE(b.cover_align, 'center') AS cover_align,
                           0 AS is_favorite,
                           b.created_at,
                           b.genre, b.tags, b.books_lv, b.publication_status, b.library_id,
                           b.document_volume_index, b.document_volume_count, b.document_number,
                           COALESCE(b.metadata_locked, 0) AS metadata_locked,
                           {book_metadata_select_expr('b', include_has_metadata)} AS has_metadata,
                           rep.series_book_count AS series_book_count, rep.series_latest_added AS series_latest_added
                """
            representative_sql = (
                "MIN(b2.id)"
                if lightweight
                else series_cover_id_sql('b2', mariadb=True)
            )
            if not include_all_rows:
                sql = f"""{select_sql}
                FROM books b
                INNER JOIN (
                    SELECT {representative_sql} AS rep_id,
                    COUNT(*) AS series_book_count,
                    MAX(b2.created_at) AS series_latest_added
                    FROM books b2
                    {sub_join}
                    WHERE {' AND '.join(sub_where)}
                    GROUP BY b2.library_id, COALESCE(NULLIF(b2.series_name, ''), b2.title)
                ) rep ON b.id = rep.rep_id
                WHERE {' AND '.join(outer_where)}
                ORDER BY {"rep.series_latest_added " + date_dir if is_date_sort else "b.library_id ASC, b.series_name " + title_dir}, b.id ASC
                """

            if limit is not None:
                sql += " LIMIT %s"
                params.append(int(limit))
                if offset is not None:
                    sql += " OFFSET %s"
                    params.append(int(offset))

        from repositories.mariadb.user_repository import UserRepository
        fav_set = (
            UserRepository.get_user_favorite_book_ids(db_type, safe_user_id)
            if safe_user_id and not lightweight else set()
        )

        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(sql, tuple(params))
            rows = cursor.fetchall()
            result = []
            for row in rows:
                item = dict(row)
                if db_type not in ('audiobook', 'video'):
                    item['is_favorite'] = 1 if item['id'] in fav_set else 0
                result.append(item)
            return result
        finally:
            conn.close()

    @staticmethod
    def fetch_books_by_ids(db_type, book_ids, user_id=None, role=None):
        """초성 점프 등 이미 접근 가능한 대표 도서 ID의 카드 정보만 조회한다."""
        ids = [int(book_id) for book_id in (book_ids or []) if str(book_id).isdigit()]
        if not ids:
            return []
        if db_type not in ('audiobook', 'video'):
            rows = SeriesRepository._fetch_summary_rows(
                db_type,
                'all',
                user_id,
                role,
                None,
                None,
                int(user_id) if user_id else 1,
                sort='asc',
                lightweight=False,
                book_ids=ids,
            )
            if rows is not None:
                return rows

        # 오디오북/영상 또는 summary가 아직 준비되지 않은 환경은 기존 조회 경로를
        # 사용한 뒤, 인덱스에서 이미 확인한 대표 ID만 남긴다.
        rows = SeriesRepository.fetch_books_for_grouping(
            db_type,
            'all',
            user_id=user_id,
            role=role,
            limit=None,
            offset=None,
        )
        row_by_id = {row.get('id'): row for row in rows}
        return [row_by_id[book_id] for book_id in ids if book_id in row_by_id]

    @staticmethod
    def fetch_library_totals_bulk(db_type):
        """사이드바에 표시할 라이브러리별 시리즈 수/도서 권수를 한 번의 쿼리로 일괄 조회한다
        (검색/필터/권한 조건 없이 항목별 카운트만 필요 - 접근 가능 라이브러리 필터링은
        호출측(CategoryService.get_libraries)이 이미 처리한 목록에 병합하는 방식으로 적용됨)."""
        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            if db_type == 'audiobook':
                sql = """
                    SELECT library_id,
                           COUNT(*) AS series_count,
                           COALESCE(SUM(total_tracks), 0) AS book_count
                    FROM audiobooks
                    WHERE COALESCE(is_deleted, 0) = 0
                    GROUP BY library_id
                """
            elif db_type == 'video':
                sql = """
                    SELECT library_id,
                           COUNT(*) AS series_count,
                           COALESCE(SUM(total_episodes), 0) AS book_count
                    FROM videos
                    WHERE COALESCE(is_deleted, 0) = 0
                    GROUP BY library_id
                """
            else:
                sql = None
                try:
                    cursor.execute("SELECT is_ready FROM series_summary_state WHERE id = 1")
                    state = cursor.fetchone()
                    if state and int(state['is_ready'] or 0):
                        sql = """
                            SELECT library_id,
                                   COUNT(*) AS series_count,
                                   COALESCE(SUM(series_book_count), 0) AS book_count
                            FROM series_summary
                            GROUP BY library_id
                        """
                except Exception:
                    sql = None

                if sql is None:
                    sql = """
                        SELECT library_id, COUNT(*) AS series_count, COALESCE(SUM(cnt), 0) AS book_count
                        FROM (
                            SELECT b.library_id AS library_id,
                                   COALESCE(NULLIF(b.series_name, ''), b.title) AS series_key,
                                   COUNT(*) AS cnt
                            FROM books b
                            WHERE (b.is_deleted = 0 OR b.is_deleted IS NULL)
                            GROUP BY b.library_id, series_key
                        ) t
                        GROUP BY library_id
                    """

            cursor.execute(sql)
            rows = cursor.fetchall()
            return {
                int(row['library_id']): {
                    'series_count': int(row['series_count'] or 0),
                    'book_count': int(row['book_count'] or 0),
                }
                for row in rows if row['library_id'] is not None
            }
        finally:
            conn.close()

    @staticmethod
    def fetch_grouping_totals(db_type, library_id, search_query='', favorite_only=False, genre_filters=None, tag_filters=None, user_id=None, role=None):
        safe_user_id = int(user_id) if user_id is not None and int(user_id) > 0 else 1
        genre_filters = [str(value).strip() for value in (genre_filters or []) if str(value).strip()]
        tag_filters = [str(value).strip() for value in (tag_filters or []) if str(value).strip()]
        search_mode, search_term = parse_series_search_query(search_query)

        if db_type not in ('audiobook', 'video') and not search_query and not favorite_only and not genre_filters and not tag_filters:
            try:
                summary_totals = SeriesRepository._fetch_summary_totals(db_type, library_id, user_id, role)
                if summary_totals is not None:
                    return summary_totals
            except Exception:
                pass

        if db_type == 'audiobook':
            where = ["COALESCE(a.is_deleted, 0) = 0"]
            params = []
            if favorite_only:
                where.append("a.is_favorite = 1")
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    where.append("a.library_id = %s")
                    params.append(int(library_id))
                except (ValueError, TypeError):
                    pass
            if search_query:
                if not search_term:
                    where.append("1 = 0")
                elif search_mode == 'author':
                    where.append("LOWER(COALESCE(a.author, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
                elif search_mode == 'cover_artist':
                    where.append("1 = 0")
                else:
                    where.append("LOWER(COALESCE(a.title, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
            if user_id:
                where.append(
                    "EXISTS (SELECT 1 FROM user_category_permissions p "
                    "WHERE p.library_id = a.library_id AND p.user_id = %s AND p.has_access = 1)"
                )
                params.append(user_id)
            sql = f"""
                SELECT COUNT(*) AS total_series_count, COALESCE(SUM(a.total_tracks), 0) AS total_book_count
                FROM audiobooks a
                WHERE {' AND '.join(where)}
            """
        elif db_type == 'video':
            where = ["COALESCE(v.is_deleted, 0) = 0"]
            params = []
            if favorite_only:
                where.append("v.is_favorite = 1")
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    where.append("v.library_id = %s")
                    params.append(int(library_id))
                except (ValueError, TypeError):
                    pass
            if search_query:
                if not search_term:
                    where.append("1 = 0")
                elif search_mode in ('author', 'cover_artist'):
                    where.append("1 = 0")
                else:
                    where.append("LOWER(COALESCE(v.title, '')) LIKE %s")
                    params.append(f"%{search_term.lower()}%")
            if user_id:
                where.append(
                    "EXISTS (SELECT 1 FROM user_category_permissions p "
                    "WHERE p.library_id = v.library_id AND p.user_id = %s AND p.has_access = 1)"
                )
                params.append(user_id)
            sql = f"""
                SELECT COUNT(*) AS total_series_count, COALESCE(SUM(v.total_episodes), 0) AS total_book_count
                FROM videos v
                WHERE {' AND '.join(where)}
            """
        else:
            sub_where = ["(b2.is_deleted = 0 OR b2.is_deleted IS NULL)"]
            sub_params = []
            if library_id and str(library_id) not in ('all', 'favorite', 'history', 'home'):
                try:
                    sub_where.append("b2.library_id = %s")
                    sub_params.append(int(library_id))
                except (ValueError, TypeError):
                    pass
            if user_id:
                sub_where.append(
                    "EXISTS (SELECT 1 FROM user_category_permissions p "
                    "WHERE p.library_id = b2.library_id AND p.user_id = %s AND p.has_access = 1)"
                )
                sub_params.append(user_id)
            if search_query:
                if not search_term:
                    sub_where.append("1 = 0")
                elif search_mode == 'author':
                    sub_where.append("LOWER(COALESCE(b2.author, '')) LIKE %s")
                    sub_params.append(f"%{search_term.lower()}%")
                elif search_mode == 'cover_artist':
                    sub_where.append("LOWER(COALESCE(b2.cover_artist, '')) LIKE %s")
                    sub_params.append(f"%{search_term.lower()}%")
                else:
                    like = f"%{search_term.lower()}%"
                    sub_where.append(
                        "(LOWER(COALESCE(b2.title, '')) LIKE %s OR LOWER(COALESCE(b2.title_alias, '')) LIKE %s "
                        "OR LOWER(COALESCE(b2.series_name, '')) LIKE %s OR LOWER(COALESCE(b2.series_alias, '')) LIKE %s)"
                    )
                    sub_params.extend([like, like, like, like])
            for genre in genre_filters:
                compact = genre.replace(' ', '')
                sub_where.append("CONCAT(',', REPLACE(COALESCE(b2.genre, ''), ' ', ''), ',') LIKE %s")
                sub_params.append(f"%,{compact},%")
            for tag in tag_filters:
                compact = tag.replace(' ', '')
                sub_where.append("CONCAT(',', REPLACE(COALESCE(b2.tags, ''), ' ', ''), ',') LIKE %s")
                sub_params.append(f"%,{compact},%")

            sub_join = ""
            if user_id:
                sub_join = " JOIN user_category_permissions p ON p.library_id = b2.library_id AND p.user_id = %s AND p.has_access = 1 "
                sub_params = [user_id] + sub_params
            outer_where = ["(b.is_deleted = 0 OR b.is_deleted IS NULL)"]
            params = list(sub_params)
            if favorite_only:
                outer_where.append("EXISTS (SELECT 1 FROM user_favorites uf WHERE uf.book_id = b.id AND uf.user_id = %s)")
                params.append(safe_user_id)
            sql = f"""
                SELECT COUNT(*) AS total_series_count,
                       COALESCE(SUM(rep.series_book_count), 0) AS total_book_count
                FROM books b
                INNER JOIN (
                    SELECT {series_cover_id_sql('b2', mariadb=True)} AS rep_id,
                    COUNT(*) AS series_book_count
                    FROM books b2
                    {sub_join}
                    WHERE {' AND '.join(sub_where)}
                    GROUP BY b2.library_id, COALESCE(NULLIF(b2.series_name, ''), b2.title)
                ) rep ON b.id = rep.rep_id
                WHERE {' AND '.join(outer_where)}
            """

        conn = database.get_connection(db_type)
        cursor = conn.cursor()
        try:
            cursor.execute(sql, tuple(params))
            row = cursor.fetchone()
            return {
                'total_series_count': int(row['total_series_count'] or 0) if row else 0,
                'total_book_count': int(row['total_book_count'] or 0) if row else 0,
            }
        finally:
            conn.close()
