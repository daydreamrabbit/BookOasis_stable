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


class AnchorsGone(LookupError):
    """Some snapshot anchors no longer exist at all (the book rows were purged), so the
    order can no longer name their series; the caller reads a fresh order instead."""


def _anchor_scope(conn, anchor_ids):
    """Libraries, series names, book ids and deleted-anchor series keys for a page of anchors.

    A snapshot keeps each series' representative book id. Grouping only the books whose
    library and series name match those anchors gives the same per-series aggregates as the
    full listing, because a series never spans libraries or names. The anchor rows are read
    without the deletion filter: when an anchor volume was deleted (or replaced by a rescan)
    while its series still has other volumes, the series is found by its group key
    (library, series name, folder) instead of dropping out of the page."""
    ids = [int(value) for value in anchor_ids]
    cursor = conn.cursor()
    cursor.execute(f"SELECT b.id,b.library_id,COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS group_name,"
                   f"{_directory_expression(conn)} AS group_dir,COALESCE(b.is_deleted,0) AS is_deleted "
                   'FROM books b WHERE b.id IN (' + ','.join('?' for _ in ids) + ')', tuple(ids))
    libraries, names, deleted, found = set(), set(), [], set()
    for row in cursor.fetchall():
        found.add(int(row['id']))
        libraries.add(int(row['library_id']))
        names.add(str(row['group_name']))
        if int(row['is_deleted'] or 0):
            deleted.append((int(row['id']), int(row['library_id']), row['group_name'], row['group_dir']))
    return sorted(libraries), sorted(names), ids, deleted, [value for value in ids if value not in found]


def _query(conn, library_id, user_id, rating, keywords, series_scope=None, library_ids=None,
           read_filter='', db_type=None, comic_search=None, *, excluded_library_ids=(), anchor_scope=None):
    level, directory, params = _rating_expressions(conn, keywords)
    adult_light_novel, adult_web_novel = _adult_novel_expressions(conn)
    where = ['(b.is_deleted=0 OR b.is_deleted IS NULL)']
    anchor_column = ''
    anchor_key_params = []
    if anchor_scope is not None:
        anchor_libraries, anchor_names, anchor_ids, deleted_anchors = anchor_scope[:4]
        # Integers only (validated by int()), so the lists can be inlined.
        where.append('b.library_id IN (' + ','.join(str(int(v)) for v in anchor_libraries or [0]) + ')')
        # Same membership as COALESCE(NULLIF(series_name,''),'기타 단행본') IN names, but index friendly.
        name_match = 'b.series_name IN (' + ','.join('?' for _ in anchor_names) + ')' if anchor_names else '1=0'
        if '기타 단행본' in anchor_names:
            name_match = f"({name_match} OR b.series_name IS NULL OR b.series_name='')"
        where.append(name_match)
        params.extend(anchor_names)
        anchor_column = ('MIN(CASE WHEN id IN (' + ','.join(str(int(v)) for v in anchor_ids or [0])
                         + ') THEN id END)')
        if deleted_anchors:
            # A deleted anchor names its series by group key; the grouping columns compare with the
            # same collation the GROUP BY used, so this matches exactly the group it was in.
            cases = []
            for anchor, anchor_library, group_name, group_dir in deleted_anchors:
                cases.append(f'WHEN library_id=? AND group_name=? AND group_dir=? THEN {int(anchor)}')
                anchor_key_params.extend([int(anchor_library), group_name, group_dir])
            anchor_column = f"COALESCE({anchor_column},CASE {' '.join(cases)} END)"
        anchor_column = f',{anchor_column} AS anchor_id'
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
    if library_id == 'favorite':
        # Keep all siblings for age and completion checks, but skip shelves
        # where this account has no favorite volumes.
        where.append(
            'b.library_id IN (SELECT fb.library_id FROM user_favorites uf '
            'JOIN books fb ON fb.id=uf.book_id WHERE uf.user_id=?)'
        )
        params.append(int(user_id or 0))
    if series_scope is not None:
        where.extend(["COALESCE(NULLIF(b.series_name,''),'기타 단행본')=?", f'({directory})=?'])
        params.extend(series_scope)
    # anchor_column sits in the grouped SELECT list, after the WHERE above and before HAVING.
    params.extend(anchor_key_params)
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
               {','.join(f"MIN(CASE WHEN {field} IS NOT NULL AND {field}<>'' THEN id END) AS {field}_id" for field in ('author','genre','tags','books_lv','publication_status','series_alias'))}{anchor_column}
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


def fetch(db_type, library_id, user_id, rating, *, limit=31, offset=0, sort='asc', totals=False, index=False, filters=None, read_filter='', comic_search=None,
          order_only=False, anchor_ids=None, anchors_must_exist=False):
    """List rows for one page, totals, the jump index, or (snapshot cache) the series order.

    order_only: [(representative_id, series_book_count)] for every visible series, in list order.
    anchor_ids: page rows only for the series whose representative ids are given, returned in
                that order (series that are no longer visible are left out).
    anchors_must_exist: raise AnchorsGone when an anchor book row no longer exists at all."""
    keywords = ContentRatingService.get_adult_keywords()
    if sort in ('rating_desc', 'rating_asc'):
        from services import plugin_rating_sort
        sort = plugin_rating_sort.effective_sort(db_type, sort)
    conn = database.get_connection(db_type)
    plugin_sort = sort in ('rating_desc', 'rating_asc') and not totals
    try:
        anchor_scope = None
        if anchor_ids is not None:
            if not anchor_ids:
                return []
            anchor_scope = _anchor_scope(conn, anchor_ids)
            if anchors_must_exist and anchor_scope[4]:
                raise AnchorsGone(anchor_scope[4])
            if not anchor_scope[0]:
                return []
        if filters is not None:
            from services.advanced_search_service import filtered_query
            sql, params = filtered_query(conn, library_id, user_id, rating, filters, keywords)
        else:
            sql, params = _query(conn, library_id, user_id, rating, keywords, read_filter=read_filter, db_type=db_type, comic_search=comic_search,
                                 anchor_scope=anchor_scope)
        plugin_join = ''
        if plugin_sort:
            from services import plugin_rating_sort
            # The list's own account, not the browser session (App OPDS may sign in with Basic auth).
            expression = plugin_rating_sort.prepare(conn, db_type, user_id)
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
        elif order_only:
            sql += "SELECT g.representative_id AS id,g.series_book_count FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' ORDER BY ' + _order(database.is_mariadb_mode(), sort)
        elif index:
            sql += "SELECT g.representative_id AS id,g.library_id,g.group_name AS series_name,g.group_dir,g.series_level,g.series_book_count,b.title,b.title_alias,b.file_format FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' ORDER BY ' + _order(database.is_mariadb_mode(), sort)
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
            if anchor_scope is not None:
                sql += ',g.anchor_id AS snapshot_anchor_id'
            sql += " FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' LEFT JOIN books cover ON cover.id=g.cover_id '
            sql += ' '.join(f'LEFT JOIN books {field}_book ON {field}_book.id=g.{field}_id' for field in ('author','genre','tags','books_lv','publication_status','series_alias'))
            if anchor_scope is not None:
                # Only the requested series; the caller's snapshot already fixed their order.
                sql += ' WHERE g.anchor_id IS NOT NULL'
                limit = None
            else:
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
        if order_only:
            return [(int(r['id']), int(r['series_book_count'] or 0)) for r in rows]
        if anchor_scope is not None:
            position = {anchor: pos for pos, anchor in enumerate(anchor_scope[2])}
            rows.sort(key=lambda row: position.get(int(row['snapshot_anchor_id']), len(position)))
            for row in rows:
                row.pop('snapshot_anchor_id', None)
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


def _visible_series_sql(conn, db_type, user_id, rating, keywords, columns='', column_params=()):
    """One row per series the reader may open: granted, open shelves and a series level within the rating.

    columns are extra aggregates over the series' volumes (alias b); their parameters come first.
    """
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
            SELECT b.library_id, COUNT(*) AS volumes{columns}
            FROM books b
            WHERE (b.is_deleted=0 OR b.is_deleted IS NULL)
              AND b.library_id IN (SELECT p.library_id FROM user_category_permissions p
                                   WHERE p.user_id=? AND p.has_access=1)
              {active_library}
            GROUP BY b.library_id, COALESCE(NULLIF(b.series_name,''),'기타 단행본'), {directory}
            {having}
    """, (*column_params, user_id, *params)


def _reader_library_totals_sql(conn, db_type, user_id, rating, keywords):
    series, params = _visible_series_sql(conn, db_type, user_id, rating, keywords)
    return f"""
        SELECT library_id, COUNT(*) AS series_count, SUM(volumes) AS book_count
        FROM ({series}) visible_series
        GROUP BY library_id
    """, params


def library_counts_for_reader(db_type, user_id, rating):
    """Count each visible series once per shelf, without metadata, progress or favorite joins."""
    keywords = ContentRatingService.get_adult_keywords() if rating < 20 else []
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute(*_reader_library_totals_sql(conn, db_type, user_id, rating, keywords))
        return {int(row['library_id']): {'series_count': int(row['series_count']),
                                         'book_count': int(row['book_count'])} for row in cursor.fetchall()}


# Format groups of the statistics view. Image folders are read like comic archives.
COLLECTION_FORMAT_GROUPS = (
    ('comic', ('zip', 'cbz', 'rar', 'cbr', '7z', 'tar', 'imgdir')),
    ('ebook', ('epub', 'txt')),
    ('pdf', ('pdf',)),
    ('audio', ('mp3', 'm4a', 'm4b', 'aac', 'flac', 'ogg', 'opus', 'wav')),
)


def reader_collection_summary(db_type, user_id, rating, added_since):
    """Series, volumes, format groups and recent additions over what the reader's library list shows.

    added_since: (week_start, month_start) as text in the database clock, compared with books.created_at.
    The visible series are exactly those library_counts_for_reader counts, so the totals equal
    the sum of the reader's shelf badges.
    """
    keywords = ContentRatingService.get_adult_keywords() if rating < 20 else []
    fmt = "LOWER(COALESCE(b.file_format,''))"
    columns = ''
    for name, formats in COLLECTION_FORMAT_GROUPS:
        listed = ','.join(f"'{value}'" for value in formats)
        columns += f", SUM(CASE WHEN {fmt} IN ({listed}) THEN 1 ELSE 0 END) AS fmt_{name}"
    columns += (", SUM(CASE WHEN b.created_at>=? THEN 1 ELSE 0 END) AS added_week"
                ", SUM(CASE WHEN b.created_at>=? THEN 1 ELSE 0 END) AS added_month")
    groups = [name for name, _ in COLLECTION_FORMAT_GROUPS]
    totals = ', '.join(f'COALESCE(SUM(fmt_{name}),0) AS fmt_{name}' for name in groups)
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        series, params = _visible_series_sql(conn, db_type, user_id, rating, keywords, columns, tuple(added_since))
        cursor.execute(f"""
            SELECT COUNT(*) AS series, COALESCE(SUM(volumes),0) AS books, {totals},
                   COALESCE(SUM(added_week),0) AS added_week, COALESCE(SUM(added_month),0) AS added_month
            FROM ({series}) visible_series
        """, params)
        row = dict(cursor.fetchone() or {})
    books = int(row.get('books') or 0)
    formats = {name: int(row.get(f'fmt_{name}') or 0) for name in groups}
    formats['other'] = max(0, books - sum(formats.values()))
    return {
        'series': int(row.get('series') or 0),
        'books': books,
        'formats': formats,
        'added_week': int(row.get('added_week') or 0),
        'added_month': int(row.get('added_month') or 0),
    }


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


def _series_name_rows(conn, keywords, library_id, series_name):
    """(sql, params) of the folder and rating level of each active book the shelf lists under this series name.

    The list groups books without a series name under '기타 단행본' (COALESCE(NULLIF(series_name,''),'기타 단행본')).
    Each branch is an equality on series_name and library_id, which the books(series_name, library_id)
    index serves even without statistics; for an OR of them SQLite reads the whole shelf instead.
    """
    level, directory, level_params = _rating_expressions(conn, keywords)
    name = str(series_name or '')
    matches = ([("b.series_name IN (?, '')", (name,)), ('b.series_name IS NULL', ())] if name == '기타 단행본'
               else [('b.series_name=?', (name,))])
    branches, params = [], []
    for match, match_params in matches:
        branches.append(f"""SELECT {directory} AS folder,({level}) AS level FROM books b
            WHERE (b.is_deleted=0 OR b.is_deleted IS NULL) AND b.library_id=? AND {match}""")
        params.extend((*level_params, library_id, *match_params))
    return ' UNION ALL '.join(branches), params


def series_name_within_rating(db_type, library_id, series_name, rating, keywords=None):
    """Whether the shelf's list shows this series name at the rating: one of its folder groups is within it.

    Reads only that name's rows in that shelf (books(series_name, library_id) index), so a page that
    is polled often, such as Scan Activity, can name a series only to readers who can see it.
    keywords: the adult keywords, read once by a caller that checks several names.
    """
    if keywords is None:
        keywords = ContentRatingService.get_adult_keywords()
    with database.connection(db_type) as conn:
        rows, params = _series_name_rows(conn, keywords, library_id, series_name)
        cursor = conn.cursor()
        cursor.execute(f'SELECT 1 FROM ({rows}) r GROUP BY r.folder HAVING MAX(r.level)<=? LIMIT 1', (*params, rating))
        return cursor.fetchone() is not None


def book_within_rating(db_type, library_id, book_id, user_id, rating, keywords=None):
    """Whether the reader's list has this book in this shelf: granted shelf and series level within the rating.

    The rule of visible_book_selection, read as the book's row by id and then only its series' rows in
    that shelf (books(series_name, library_id) index), not every book of the shelf.
    keywords: the adult keywords, read once by a caller that checks several books.
    """
    if keywords is None:
        keywords = ContentRatingService.get_adult_keywords()
    with database.connection(db_type) as conn:
        active_library = ''
        if _has_pending_delete_column(conn, db_type):
            active_library = ('AND NOT EXISTS (SELECT 1 FROM libraries l WHERE l.id=b.library_id '
                              'AND COALESCE(l.pending_delete,0)<>0)')
        cursor = conn.cursor()
        cursor.execute(f"""SELECT b.library_id,b.series_name,b.file_path,b.file_format FROM books b
            WHERE b.id=? AND b.library_id=? AND COALESCE(b.is_deleted,0)=0
              AND EXISTS (SELECT 1 FROM user_category_permissions p
                          WHERE p.library_id=b.library_id AND p.user_id=? AND p.has_access=1)
              {active_library}""", (book_id, library_id, user_id))
        row = cursor.fetchone()
        if not row:
            return False
        _, name, folder = _series_group(row)
        rows, params = _series_name_rows(conn, keywords, library_id, name)
        cursor.execute(f'SELECT MAX(r.level) AS level FROM ({rows}) r WHERE r.folder=?', (*params, folder))
        result = cursor.fetchone()
    return result is not None and result['level'] is not None and int(result['level']) <= int(rating)


def levels_for_libraries(db_type, library_ids):
    result = {}
    for library_id in set(library_ids):
        for row in fetch(db_type, library_id, None, 20, index=True):
            result[(row['library_id'], row['series_name'], row['group_dir'])] = int(row['series_level'])
    return result
