"""SQL pagination with the highest active volume rating applied to its series."""
import os
import re
import threading
import time

import database
from services.content_rating_service import ContentRatingService, _BOOKS_LV_LEVEL_MAP
from repositories.series_metadata_utils import MAX_ORDINAL, MAX_VOLUME_ORDINAL, epub_volume_sql, series_cover_id_sql
from utils.series_paths import comparison_dir_for_book


_PENDING_DELETE_COLUMN_CACHE = {}
_PENDING_DELETE_COLUMN_CACHE_LOCK = threading.Lock()
_PENDING_DELETE_COLUMN_CACHE_TTL = 60


def supported(db_type, rating, search='', genres=None, tags=None, group='', author=''):
    return (db_type in ('general', 'adult') and rating is not None and rating <= 20
            and not any((search, genres, tags, group, author)))


def _dir(path, fmt):
    return comparison_dir_for_book(path, fmt)


def _sort(value):
    raw = str(value or '').strip()
    return re.sub(r'^\s*(?:(?:\[[^\]]+\]|\{[^}]+\})\s*)+', '', raw).strip() or raw


def _has_pending_delete_column(conn, db_type):
    """Use the lifecycle exclusion only when this library schema has the column."""
    cache_key = (bool(database.is_mariadb_mode()), str(db_type)) if db_type else None
    now = time.monotonic()
    if cache_key is not None:
        with _PENDING_DELETE_COLUMN_CACHE_LOCK:
            cached = _PENDING_DELETE_COLUMN_CACHE.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]

    cursor = conn.cursor()
    try:
        if database.is_mariadb_mode():
            cursor.execute("""
                SELECT 1
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'libraries'
                  AND COLUMN_NAME = 'pending_delete'
                LIMIT 1
            """)
            exists = cursor.fetchone() is not None
        else:
            cursor.execute('PRAGMA table_info(libraries)')
            rows = cursor.fetchall()
            names = []
            for row in rows:
                if isinstance(row, dict):
                    names.append(row.get('name'))
                elif hasattr(row, 'keys') and 'name' in row.keys():
                    names.append(row['name'])
                else:
                    names.append(row[1])
            exists = 'pending_delete' in names
    except Exception:
        # A missing optional metadata probe must not make the book list fail.
        exists = False

    if cache_key is not None:
        with _PENDING_DELETE_COLUMN_CACHE_LOCK:
            _PENDING_DELETE_COLUMN_CACHE[cache_key] = (now + _PENDING_DELETE_COLUMN_CACHE_TTL, exists)
    return exists


def _adult_novel_expressions(conn, alias='b'):
    """Return book-level adult light novel and web novel predicates, in that order."""
    if database.is_mariadb_mode():
        # Python str.split() also treats the four C0 separators as whitespace.
        whitespace = '(*UCP)[[:space:]\x1c-\x1f]+'
        metadata_tokens = (
            f"CAST(CONCAT(',',REPLACE(REGEXP_REPLACE(LOWER(CONCAT(COALESCE({alias}.genre,''),',',"
            f"COALESCE({alias}.tags,''))),'{whitespace}',''),'，',','),',') AS BINARY)"
        )

        def contains_any(markers):
            return '(' + ' OR '.join(f"INSTR({metadata_tokens},'{marker}')>0" for marker in markers) + ')'

        adult = contains_any(f',{token},' for token in ContentRatingService.ADULT_TOKENS)
        web = contains_any(f',{token},' for token in ContentRatingService.WEB_NOVEL_TOKENS)
        light = contains_any([suffix + ',' for suffix in ContentRatingService.LIGHT_NOVEL_SUFFIXES]
                             + [ContentRatingService.LIGHT_NOVEL_FRAGMENT])
        return f"({adult} AND {light})", f"({adult} AND {web})"

    conn.create_function('bo_adult_light_novel', 2, ContentRatingService.is_adult_light_novel)
    conn.create_function('bo_adult_web_novel', 2, ContentRatingService.is_adult_web_novel)
    return (f"bo_adult_light_novel({alias}.genre,{alias}.tags)=1",
            f"bo_adult_web_novel({alias}.genre,{alias}.tags)=1")


def _directory_expression(conn, alias='b', maria=None):
    if maria is None:
        maria = database.is_mariadb_mode()
    if maria:
        path = f"COALESCE({alias}.file_path,'')"
        # Same POSIX dirname convention as series_service, including image folders.
        parent = f"CASE WHEN INSTR({path}, '/')=0 THEN '' ELSE COALESCE(NULLIF(REGEXP_REPLACE({path}, '/[^/]*$', ''),''),'/') END"
        grand = f"CASE WHEN INSTR(({parent}), '/')=0 THEN '' ELSE COALESCE(NULLIF(REGEXP_REPLACE(({parent}), '/[^/]*$', ''),''),'/') END"
        directory = f"CASE WHEN LOWER({alias}.file_format)='imgdir' AND RIGHT({path},18)='/__folder__.imgdir' THEN {grand} ELSE {parent} END"
        marker = f"SUBSTRING_INDEX(SUBSTRING_INDEX(({directory}), '/', -2), '/', 1)"
        leaf = f"SUBSTRING_INDEX(({directory}), '/', -1)"
        prefix_raw = (
            f"LEFT(({directory}), CHAR_LENGTH(({directory})) - CHAR_LENGTH(({marker})) "
            f"- CHAR_LENGTH(({leaf})) - 2)"
        )
        prefix = f"TRIM(TRAILING '/' FROM ({prefix_raw}))"
        collapsed = (
            f"CASE WHEN ({prefix})='' THEN "
            f"CASE WHEN LEFT(({directory}),1)='/' THEN CONCAT('/',({leaf})) ELSE ({leaf}) END "
            f"ELSE CONCAT(({prefix}), '/', ({leaf})) END"
        )
        return (
            f"CASE WHEN (LOWER({alias}.file_format)='txt' AND {marker}='텍본') "
            f"OR (LOWER({alias}.file_format)='epub' AND {marker}='이펍') "
            f"THEN {collapsed} ELSE ({directory}) END"
        )
    conn.create_function('bo_dir', 2, _dir)
    return f'bo_dir({alias}.file_path,{alias}.file_format)'


def _rating_expressions(conn, keywords):
    maria = database.is_mariadb_mode()
    params = []
    if maria:
        cases = []
        for key, level in _BOOKS_LV_LEVEL_MAP.items():
            cases.append('WHEN ? THEN ' + str(level))
            params.append(key)
        normalized = "LOWER(REGEXP_REPLACE(COALESCE(b.books_lv,''), '^[[:space:]]+|[[:space:]]+$', ''))"
        level = "CASE WHEN b.books_lv IS NULL OR b.books_lv='' THEN 0 ELSE CASE " + normalized + ' ' + ' '.join(cases) + ' ELSE 20 END END'
        # Keep rating calculation and the advanced-search facet on one rule.
        adult_light_novel, adult_web_novel = _adult_novel_expressions(conn)
        level = f"GREATEST(({level}),CASE WHEN {adult_light_novel} OR {adult_web_novel} THEN 19 ELSE 0 END)"
        keyword_conditions = []
        for keyword in keywords:
            keyword_conditions.append("INSTR(CAST(LOWER(CONCAT(COALESCE(b.genre,''),' ',COALESCE(b.tags,''))) AS BINARY), CAST(? AS BINARY)) > 0")
            params.append(keyword)
        if keyword_conditions:
            level = f"GREATEST(({level}), CASE WHEN {' OR '.join(keyword_conditions)} THEN 18 ELSE 0 END)"
    else:
        conn.create_function('bo_rating', 3, lambda lv, genre, tags: ContentRatingService.compute_effective_level(lv, genre, tags, keywords))
        conn.create_function('bo_sort', 1, _sort)
        level = 'bo_rating(b.books_lv,b.genre,b.tags)'
    return level, _directory_expression(conn), params


def _query(conn, library_id, user_id, rating, keywords, series_scope=None, library_ids=None,
           read_filter='', db_type=None, comic_search=None, *, excluded_library_ids=()):
    level, directory, params = _rating_expressions(conn, keywords)
    adult_light_novel, adult_web_novel = _adult_novel_expressions(conn)
    where = ['(b.is_deleted=0 OR b.is_deleted IS NULL)']
    if _has_pending_delete_column(conn, db_type):
        where.append('NOT EXISTS(SELECT 1 FROM libraries lifecycle WHERE lifecycle.id=b.library_id AND COALESCE(lifecycle.pending_delete,0)<>0)')
    if library_ids:
        where.append('b.library_id IN (' + ','.join('?' for _ in library_ids) + ')')
        params.extend(map(int, library_ids))
    if excluded_library_ids:
        where.append('b.library_id NOT IN (' + ','.join('?' for _ in excluded_library_ids) + ')')
        params.extend(map(int, excluded_library_ids))
    if str(library_id) not in ('all', 'home', 'history', 'favorite', 'None'):
        where.append('b.library_id=?')
        params.append(int(library_id))
    if user_id:
        where.append('EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.library_id=b.library_id AND p.user_id=? AND p.has_access=1)')
        params.append(user_id)
    if series_scope is not None:
        where.extend(["COALESCE(NULLIF(b.series_name,''),'기타 단행본')=?", f'({directory})=?'])
        params.extend(series_scope)
    params.append(rating)
    safe_user = int(user_id or 0)
    read_condition = {'only_read': ' AND MIN(series_completed)=1',
                      'exclude_read': ' AND MIN(series_completed)=0'}.get(read_filter, '')
    extra_columns = ''
    comic_condition = ''
    if comic_search is not None:
        extra_columns = ',b.file_format'
        comic_condition = " AND MAX(CASE WHEN LOWER(file_format) IN ('zip','cbz') THEN 1 ELSE 0 END)=1"
        if comic_search:
            from repositories.series_search_query import parse_series_search_query
            mode, term = parse_series_search_query(comic_search)
            columns = {'author': ('author',), 'cover_artist': ('cover_artist',),
                       'title': ('title', 'title_alias', 'series_name', 'series_alias')}[mode]
            if mode == 'title':
                extra_columns += ',b.title,b.title_alias,b.series_name'
            elif mode == 'cover_artist':
                extra_columns += ',b.cover_artist'
            if term:
                match = ' OR '.join(f"LOWER(COALESCE({field},'')) LIKE LOWER(?)" for field in columns)
                comic_condition += f' AND MAX(CASE WHEN {match} THEN 1 ELSE 0 END)=1'
                params.extend([f'%{term}%'] * len(columns))
            else:
                comic_condition += ' AND 1=0'
    # Favorites filter individual volumes before grouping. Only that view needs
    # full-series ratings and completion copied onto each surviving volume.
    def series_value(field, aggregate):
        if library_id == 'favorite':
            return f'{aggregate}({field}) OVER(PARTITION BY library_id,group_name,group_dir)'
        return field

    epub_aggregate = 'MAX' if library_id == 'favorite' else 'SUM'
    sql = f"""WITH raw_books AS (
        SELECT b.id,b.library_id,COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS group_name,
               {directory} AS group_dir,b.created_at,b.cover_image,b.author,b.genre,b.tags,
               b.books_lv,b.publication_status,b.series_alias,b.metadata_locked,{epub_volume_sql('b')} AS is_epub,
               b.document_volume_index,b.document_number,({level}) AS effective_level,
               {adult_light_novel} AS adult_light_novel, {adult_web_novel} AS adult_web_novel{extra_columns},
               CASE WHEN COALESCE(p.is_completed,0)=1 OR (COALESCE(b.total_pages,0)>0 AND COALESCE(p.pages_read,0)>=b.total_pages) THEN 1 ELSE 0 END AS completed,
               COALESCE(p.pages_read,0) AS pages_read,
               CASE WHEN EXISTS(SELECT 1 FROM user_favorites f WHERE f.book_id=b.id AND f.user_id={safe_user}) THEN 1 ELSE 0 END AS favorite
        FROM books b LEFT JOIN user_progress p ON p.book_id=b.id AND p.user_id={safe_user}
        WHERE {' AND '.join(where)}
    ), scoped AS (
        SELECT raw_books.*,{series_value('effective_level', 'MAX')} AS series_level,
            {series_value('adult_light_novel', 'MAX')} AS series_is_adult_light_novel,
            {series_value('adult_web_novel', 'MAX')} AS series_is_adult_web_novel,
            {series_value('completed', 'MIN')} AS series_completed,
            {series_value('is_epub', 'SUM')} AS series_epub_count FROM raw_books
    ), eligible AS (
        SELECT * FROM scoped {'WHERE favorite=1' if library_id == 'favorite' else ''}
    ), grouped AS (
        SELECT library_id,group_name,group_dir,MIN(id) AS representative_id,
               COUNT(*) AS series_book_count,MAX(created_at) AS series_latest_added,
               {epub_aggregate}(series_epub_count) AS epub_count,
               MAX(COALESCE(metadata_locked,0)) AS any_locked,
               MIN(series_completed) AS all_completed, MAX(CASE WHEN completed=1 OR pages_read>0 THEN 1 ELSE 0 END) AS has_progress,
               MAX(favorite) AS is_favorite,MAX(series_level) AS series_level,
               MAX(series_is_adult_light_novel) AS series_is_adult_light_novel,
               MAX(series_is_adult_web_novel) AS series_is_adult_web_novel,
               MAX(CASE WHEN (document_volume_index>0 AND document_volume_index<={MAX_VOLUME_ORDINAL})
                          OR (document_number>0 AND document_number<={MAX_ORDINAL})
                        THEN 1 ELSE 0 END) AS series_has_numbered_parts,
               {series_cover_id_sql('eligible', database.is_mariadb_mode(), fallback=False)} AS cover_id,
               {','.join(f"MIN(CASE WHEN {field} IS NOT NULL AND {field}<>'' THEN id END) AS {field}_id" for field in ('author','genre','tags','books_lv','publication_status','series_alias'))}
        FROM eligible GROUP BY library_id,group_name,group_dir HAVING MAX(series_level)<=?{read_condition}{comic_condition}
    ) """
    return sql, params


def _order(maria, sort):
    if sort in ('rating_desc', 'rating_asc'):
        direction = 'DESC' if sort == 'rating_desc' else 'ASC'
        return f'COALESCE(pr.rating,0) {direction}, g.representative_id ASC'
    if sort == 'score_desc':
        cast = 'DECIMAL(12,4)' if maria else 'REAL'
        return f'CAST(COALESCE(b.score,0) AS {cast}) DESC, g.representative_id ASC'
    direction = 'DESC' if sort in ('desc', 'date_desc') else 'ASC'
    if sort in ('date_asc', 'date_desc'):
        return f"g.series_latest_added {direction}, g.representative_id ASC"
    def norm(expr):
        if not maria:
            return f'bo_sort({expr}) COLLATE BINARY'
        stripped = f"TRIM(REGEXP_REPLACE(TRIM({expr}), '^(\\\\[[^]]+\\\\]|\\\\{{[^}}]+\\\\}}|[[:space:]])+', ''))"
        return f"CAST(COALESCE(NULLIF({stripped},''),TRIM({expr})) AS BINARY)"
    title = norm("COALESCE(NULLIF(b.title_alias,''),b.title,'')")
    return f"{norm('g.group_name')} {direction}, {title} {direction}, g.representative_id ASC"


def fetch(db_type, library_id, user_id, rating, *, limit=31, offset=0, sort='asc', totals=False, index=False, filters=None, read_filter='', comic_search=None):
    keywords = ContentRatingService.get_adult_keywords()
    conn = database.get_connection(db_type)
    plugin_sort = sort in ('rating_desc', 'rating_asc') and not totals
    try:
        if filters is not None:
            from services.advanced_search_service import filtered_query
            sql, params = filtered_query(conn, library_id, user_id, rating, filters, keywords)
        else:
            sql, params = _query(conn, library_id, user_id, rating, keywords, read_filter=read_filter, db_type=db_type, comic_search=comic_search)
        plugin_join = ''
        if plugin_sort:
            from services import plugin_rating_sort
            expression = plugin_rating_sort.prepare(conn, db_type)
            sql += f''' , plugin_rated AS (
                SELECT g.representative_id, MAX(r.rating) AS rating FROM grouped g
                JOIN scoped s ON s.library_id=g.library_id AND s.group_name=g.group_name AND s.group_dir=g.group_dir
                JOIN books rb ON rb.id=s.id LEFT JOIN bo_plugin_sort r ON r.key_hash={expression}
                GROUP BY g.representative_id
            ) '''
            plugin_join = ' LEFT JOIN plugin_rated pr ON pr.representative_id=g.representative_id '
        prefix_length = len(sql)
        if totals:
            sql += 'SELECT COUNT(*) AS total_series_count, COALESCE(SUM(series_book_count),0) AS total_book_count FROM grouped'
        elif index:
            sql += "SELECT g.representative_id AS id,g.library_id,g.group_name AS series_name,g.group_dir,g.series_level,b.title,b.title_alias,b.file_format FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' ORDER BY ' + _order(database.is_mariadb_mode(), sort)
        else:
            # Rich fields are fetched only for the selected page, not all books.
            sql += """SELECT b.id,b.library_id,b.series_name,b.title,b.title_alias,b.file_path,b.file_format,b.created_at,
                b.document_volume_index,b.document_volume_count,b.document_number,
                g.series_book_count,g.series_latest_added,g.epub_count,g.series_has_numbered_parts,g.any_locked AS rated_locked,
                g.all_completed,g.has_progress,g.is_favorite,g.series_level,
                cover.id AS cover_book_id,cover.cover_image AS rated_cover,cover.cover_updated_at AS rated_cover_updated,
                cover.cover_align AS rated_cover_align,
            """ + ('b.score AS score,' if sort == 'score_desc' else '') + ','.join(f'{field}_book.{field} AS rated_{field}' for field in ('author','genre','tags','books_lv','publication_status','series_alias'))
            if plugin_sort:
                sql += ',pr.rating AS plugin_rating'
            sql += " FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' LEFT JOIN books cover ON cover.id=g.cover_id '
            sql += ' '.join(f'LEFT JOIN books {field}_book ON {field}_book.id=g.{field}_id' for field in ('author','genre','tags','books_lv','publication_status','series_alias'))
            sql += ' ORDER BY ' + _order(database.is_mariadb_mode(), sort)
            if limit is not None:
                sql += ' LIMIT ? OFFSET ?'
                params.extend([max(0, int(limit)), max(0, int(offset))])
        if filters is not None:
            sql = sql[:prefix_length] + sql[prefix_length:].replace('FROM grouped', 'FROM filtered')
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        if totals:
            row = cur.fetchone()
            # MariaDB returns SUM of integer fields as Decimal; both API counts are integers.
            return {'total_series_count': int(row['total_series_count']),
                    'total_book_count': int(row['total_book_count'])}
        rows = [dict(r) for r in cur.fetchall()]
        if index:
            return rows
        for row in rows:
            row['cover_image'] = row.pop('rated_cover')
            row['cover_updated_at'] = row.pop('rated_cover_updated')
            row['cover_align'] = row.pop('rated_cover_align') or 'center'
            row['metadata_locked'] = row.pop('rated_locked')
            for field in ('author','genre','tags','books_lv','publication_status','series_alias'):
                row[field] = row.pop('rated_' + field) or ''
            row['has_metadata'] = None
        return rows
    finally:
        try:
            if plugin_sort:
                from services import plugin_rating_sort
                plugin_rating_sort.cleanup(conn)
        finally:
            conn.close()


def _reader_library_totals_sql(conn, db_type, user_id, rating, keywords):
    if rating < 20:
        level, directory, params = _rating_expressions(conn, keywords)
        having = f'HAVING MAX({level})<=?'
        params.append(rating)
    else:
        directory, having, params = _directory_expression(conn), '', []
    active_library = ''
    if _has_pending_delete_column(conn, db_type):
        active_library = (' AND NOT EXISTS (SELECT 1 FROM libraries l WHERE l.id=b.library_id '
                          'AND COALESCE(l.pending_delete,0)<>0)')
    return f"""
        SELECT library_id, COUNT(*) AS series_count, SUM(volumes) AS book_count
        FROM (
            SELECT b.library_id, COUNT(*) AS volumes
            FROM books b
            WHERE (b.is_deleted=0 OR b.is_deleted IS NULL)
              AND b.library_id IN (SELECT p.library_id FROM user_category_permissions p
                                   WHERE p.user_id=? AND p.has_access=1)
              {active_library}
            GROUP BY b.library_id, COALESCE(NULLIF(b.series_name,''),'기타 단행본'), {directory}
            {having}
        ) visible_series
        GROUP BY library_id
    """, (user_id, *params)


def library_counts_for_reader(db_type, user_id, rating):
    """Count each visible series once per shelf, without metadata, progress or favorite joins."""
    keywords = ContentRatingService.get_adult_keywords() if rating < 20 else []
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute(*_reader_library_totals_sql(conn, db_type, user_id, rating, keywords))
        return {int(row['library_id']): {'series_count': int(row['series_count']),
                                         'book_count': int(row['book_count'])} for row in cursor.fetchall()}


def visible_book_selection(conn, db_type, book_ids, user_id, rating, keywords, expand_series=False):
    """Select authorized book rows using the same series identity and rating as the catalog."""
    level, directory, level_params = _rating_expressions(conn, keywords)
    series_name = "COALESCE(NULLIF(b.series_name,''),'기타 단행본')"
    ids = ','.join('?' for _ in book_ids)
    active_library = ''
    if _has_pending_delete_column(conn, db_type):
        active_library = ('AND NOT EXISTS (SELECT 1 FROM libraries l WHERE l.id=b.library_id '
                          'AND COALESCE(l.pending_delete,0)<>0)')
    only_selected_books = '' if expand_series else f'AND id IN ({ids})'
    params = (*book_ids, user_id, *level_params, rating)
    if not expand_series:
        params += tuple(book_ids)
    cursor = conn.cursor()
    cursor.execute(f"""
        WITH anchor_groups AS (
            SELECT DISTINCT b.library_id, {series_name} AS name, {directory} AS folder
            FROM books b
            WHERE b.id IN ({ids}) AND COALESCE(b.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p
                          WHERE p.library_id=b.library_id AND p.user_id=? AND p.has_access=1)
              {active_library}
        ), eligible_groups AS (
            SELECT b.id,b.library_id,b.title,b.series_name,b.file_path,b.file_format,
                   MAX({level}) OVER (PARTITION BY b.library_id,a.name,a.folder) AS series_level
            FROM books b
            JOIN anchor_groups a ON a.library_id=b.library_id
                                AND a.name=({series_name}) AND a.folder=({directory})
            WHERE COALESCE(b.is_deleted,0)=0
        )
        SELECT id,library_id,title,series_name,file_path,file_format FROM eligible_groups
        WHERE series_level<=? {only_selected_books}
        ORDER BY id
    """, params)
    return cursor.fetchall()


def _series_group(row):
    return (row['library_id'], row['series_name'] or '기타 단행본',
            _dir(row['file_path'], row['file_format']))


def active_levels_for_books(db_type, book_ids):
    """Return the effective levels of active books in a batch from the recent widget."""
    if not book_ids:
        return {}
    keywords = ContentRatingService.get_adult_keywords()
    placeholders = ','.join('?' for _ in book_ids)
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT id,library_id,series_name,file_path,file_format,books_lv,genre,tags
            FROM books
            WHERE id IN ({placeholders}) AND COALESCE(is_deleted,0)=0
        """, tuple(book_ids))
        rows = cursor.fetchall()
        if not rows:
            return {}

        book_groups = {row['id']: _series_group(row) for row in rows}
        group_numbers = {group: index for index, group in enumerate(dict.fromkeys(book_groups.values()))}
        anchors = ' UNION ALL '.join('SELECT ?,?,?,?' for _ in group_numbers)
        anchor_params = tuple(value for group, index in group_numbers.items() for value in (index, *group))
        level, directory, level_params = _rating_expressions(conn, keywords)
        cursor.execute(f"""
            WITH anchors(group_number,library_id,group_name,folder) AS ({anchors})
            SELECT a.group_number,MAX({level}) AS level
            FROM anchors a
            JOIN books b ON b.library_id=a.library_id
                         AND COALESCE(NULLIF(b.series_name,''),'기타 단행본')=a.group_name
                         AND ({directory})=a.folder
            WHERE COALESCE(b.is_deleted,0)=0
            GROUP BY a.group_number
        """, (*anchor_params, *level_params))
        series_levels = {row['group_number']: row['level'] for row in cursor.fetchall()}

    return {
        row['id']: max(
            ContentRatingService.compute_effective_level(row['books_lv'], row['genre'], row['tags'], keywords),
            series_levels.get(group_numbers[book_groups[row['id']]], 0),
        )
        for row in rows
    }


def level_for_book(db_type, book_id):
    """Resolve the same series boundary used by lists, also for direct links."""
    keywords = ContentRatingService.get_adult_keywords()
    conn = database.get_connection(db_type)
    try:
        cur = conn.cursor()
        cur.execute('SELECT library_id,series_name,file_path,file_format FROM books WHERE id=?', (book_id,))
        row = cur.fetchone()
        if not row:
            return None
        level, directory, params = _rating_expressions(conn, keywords)
        params.extend(_series_group(row))
        # Permission lookup needs one aggregate, not the listing's windows,
        # progress/favorite joins, rich metadata selection and sorting.
        cur.execute(f"""SELECT MAX({level}) AS level FROM books b
            WHERE (b.is_deleted=0 OR b.is_deleted IS NULL) AND b.library_id=?
              AND COALESCE(NULLIF(b.series_name,''),'기타 단행본')=?
              AND ({directory})=?""", tuple(params))
        result = cur.fetchone()
        return result['level'] if result else None
    finally:
        conn.close()


def levels_for_libraries(db_type, library_ids):
    result = {}
    for library_id in set(library_ids):
        for row in fetch(db_type, library_id, None, 20, index=True):
            result[(row['library_id'], row['series_name'], row['group_dir'])] = int(row['series_level'])
    return result
