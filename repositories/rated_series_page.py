"""SQL pagination with the highest active volume rating applied to its series."""
import hashlib
import json
import os
import re
import threading
import time

import database
from services.content_rating_service import ContentRatingService, _BOOKS_LV_LEVEL_MAP
from repositories.series_metadata_utils import series_cover_id_sql


_PENDING_DELETE_COLUMN_CACHE = {}
_PENDING_DELETE_COLUMN_CACHE_LOCK = threading.Lock()
_PENDING_DELETE_COLUMN_CACHE_TTL = 60
_LIBRARY_TOTALS_CACHE = {}
_LIBRARY_TOTALS_CACHE_LOCK = threading.Lock()
_LIBRARY_TOTALS_INFLIGHT = {}
_LIBRARY_TOTALS_LOCAL_TTL = 30.0
_LIBRARY_TOTALS_REDIS_TTL = 300
_LIBRARY_TOTALS_CACHE_LIMIT = 128


def supported(db_type, rating, search='', genres=None, tags=None, group='', author=''):
    return (db_type in ('general', 'adult') and rating is not None and rating <= 20
            and not any((search, genres, tags, group, author)))


def _dir(path, fmt):
    path = str(path or '')
    if str(fmt or '').lower() == 'imgdir' and path.replace('\\', '/').endswith('/__folder__.imgdir'):
        return os.path.dirname(os.path.dirname(path))
    return os.path.dirname(path)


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


def _metadata_tokens_expression(alias='b'):
    return (
        f"CONCAT(',',REPLACE(REPLACE(LOWER(CONCAT(COALESCE({alias}.genre,''),',',"
        f"COALESCE({alias}.tags,''))),' ',''),'，',','),',')"
    )


def _adult_marker_expression(metadata_tokens):
    return "(" + ' OR '.join(
        f"INSTR({metadata_tokens},'{marker}')>0"
        for marker in (',성인,', ',adult,', ',adultonly,', ',r18,', ',r18+,')
    ) + ")"


def _adult_light_novel_expression(conn, alias='b'):
    """Return a SQL predicate matching the shared adult-light-novel rule."""
    metadata_tokens = _metadata_tokens_expression(alias)
    if database.is_mariadb_mode():
        light_novel_marker = (
            f"(INSTR({metadata_tokens},'라이트노벨,')>0 "
            f"OR INSTR({metadata_tokens},'라노벨,')>0 "
            f"OR INSTR({metadata_tokens},'lightnovel')>0)"
        )
        return f"({_adult_marker_expression(metadata_tokens)} AND {light_novel_marker})"

    conn.create_function(
        'bo_adult_light_novel', 2,
        lambda genre, tags: int(
            ContentRatingService.is_adult_light_novel(genre, tags)
        ),
    )
    return f"bo_adult_light_novel({alias}.genre,{alias}.tags)=1"


def _adult_web_novel_expression(conn, alias='b'):
    """Return a SQL predicate matching the shared adult-web-novel rule."""
    metadata_tokens = _metadata_tokens_expression(alias)
    if database.is_mariadb_mode():
        web_novel_marker = (
            f"(INSTR({metadata_tokens},'웹소설,')>0 "
            f"OR INSTR({metadata_tokens},'webnovel')>0 "
            f"OR INSTR({metadata_tokens},'webfiction')>0 "
            f"OR INSTR({metadata_tokens},'onlinenovel')>0 "
            f"OR INSTR({metadata_tokens},'web小説,')>0 "
            f"OR INSTR({metadata_tokens},'网络小说,')>0 "
            f"OR INSTR({metadata_tokens},'網絡小說,')>0)"
        )
        return f"({_adult_marker_expression(metadata_tokens)} AND {web_novel_marker})"

    conn.create_function(
        'bo_adult_web_novel', 2,
        lambda genre, tags: int(
            ContentRatingService.is_adult_web_novel(genre, tags)
        ),
    )
    return f"bo_adult_web_novel({alias}.genre,{alias}.tags)=1"


def _rating_expressions(conn, keywords=None):
    maria = database.is_mariadb_mode()
    keywords = ContentRatingService.get_adult_keywords() if keywords is None else keywords
    params = []
    if maria:
        cases = []
        for key, level in _BOOKS_LV_LEVEL_MAP.items():
            cases.append('WHEN ? THEN ' + str(level))
            params.append(key)
        normalized = "LOWER(REGEXP_REPLACE(COALESCE(b.books_lv,''), '^[[:space:]]+|[[:space:]]+$', ''))"
        level = "CASE WHEN b.books_lv IS NULL OR b.books_lv='' THEN 0 ELSE CASE " + normalized + ' ' + ' '.join(cases) + ' ELSE 20 END END'
        # Keep rating calculation and the advanced-search facets on one rule.
        adult_light_novel = _adult_light_novel_expression(conn)
        adult_web_novel = _adult_web_novel_expression(conn)
        level = f"GREATEST(({level}),CASE WHEN ({adult_light_novel} OR {adult_web_novel}) THEN 19 ELSE 0 END)"
        keyword_conditions = []
        for keyword in keywords:
            keyword_conditions.append("INSTR(CAST(LOWER(CONCAT(COALESCE(b.genre,''),' ',COALESCE(b.tags,''))) AS BINARY), CAST(? AS BINARY)) > 0")
            params.append(keyword)
        if keyword_conditions:
            level = f"GREATEST(({level}), CASE WHEN {' OR '.join(keyword_conditions)} THEN 18 ELSE 0 END)"
        path = "COALESCE(b.file_path,'')"
        # Same POSIX dirname convention as series_service, including image folders.
        parent = f"CASE WHEN INSTR({path}, '/')=0 THEN '' ELSE COALESCE(NULLIF(REGEXP_REPLACE({path}, '/[^/]*$', ''),''),'/') END"
        grand = f"CASE WHEN INSTR(({parent}), '/')=0 THEN '' ELSE COALESCE(NULLIF(REGEXP_REPLACE(({parent}), '/[^/]*$', ''),''),'/') END"
        directory = f"CASE WHEN LOWER(b.file_format)='imgdir' AND RIGHT({path},18)='/__folder__.imgdir' THEN {grand} ELSE {parent} END"
    else:
        conn.create_function('bo_rating', 3, lambda lv, genre, tags: ContentRatingService.compute_effective_level(lv, genre, tags, keywords))
        conn.create_function('bo_dir', 2, _dir)
        conn.create_function('bo_sort', 1, _sort)
        adult_light_novel = _adult_light_novel_expression(conn)
        adult_web_novel = _adult_web_novel_expression(conn)
        base_level = 'bo_rating(b.books_lv,b.genre,b.tags)'
        level = f"MAX(({base_level}), CASE WHEN ({adult_light_novel} OR {adult_web_novel}) THEN 19 ELSE 0 END)"
        directory = 'bo_dir(b.file_path,b.file_format)'
    return level, directory, params


def _query(conn, library_id, user_id, rating, series_scope=None, library_ids=None, read_filter='', db_type=None,
           excluded_library_ids=None):
    level, directory, params = _rating_expressions(conn)
    adult_light_novel = _adult_light_novel_expression(conn)
    adult_web_novel = _adult_web_novel_expression(conn)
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
    sql = f"""WITH raw_books AS (
        SELECT b.id,b.library_id,COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS group_name,
               {directory} AS group_dir,b.created_at,b.cover_image,b.author,b.genre,b.tags,
               b.books_lv,b.publication_status,b.series_alias,b.metadata_locked,
               b.document_volume_index,b.document_number,({level}) AS effective_level,
               {adult_light_novel} AS adult_light_novel,
               {adult_web_novel} AS adult_web_novel,
               CASE WHEN COALESCE(p.is_completed,0)=1 OR (COALESCE(b.total_pages,0)>0 AND COALESCE(p.pages_read,0)>=b.total_pages) THEN 1 ELSE 0 END AS completed,
               COALESCE(p.pages_read,0) AS pages_read,
               CASE WHEN EXISTS(SELECT 1 FROM user_favorites f WHERE f.book_id=b.id AND f.user_id={safe_user}) THEN 1 ELSE 0 END AS favorite
        FROM books b LEFT JOIN user_progress p ON p.book_id=b.id AND p.user_id={safe_user}
        WHERE {' AND '.join(where)}
    ), scoped AS (
        SELECT raw_books.*,MAX(effective_level) OVER(PARTITION BY library_id,group_name,group_dir) AS series_level,
            MAX(adult_light_novel) OVER(PARTITION BY library_id,group_name,group_dir) AS series_is_adult_light_novel,
            MAX(adult_web_novel) OVER(PARTITION BY library_id,group_name,group_dir) AS series_is_adult_web_novel,
            MIN(completed) OVER(PARTITION BY library_id,group_name,group_dir) AS series_completed FROM raw_books
    ), eligible AS (
        SELECT * FROM scoped {'WHERE favorite=1' if library_id == 'favorite' else ''}
    ), grouped AS (
        SELECT library_id,group_name,group_dir,MIN(id) AS representative_id,
               COUNT(*) AS series_book_count,MAX(created_at) AS series_latest_added,
               MAX(COALESCE(metadata_locked,0)) AS any_locked,
               MIN(series_completed) AS all_completed, MAX(CASE WHEN completed=1 OR pages_read>0 THEN 1 ELSE 0 END) AS has_progress,
               MAX(favorite) AS is_favorite,MAX(series_level) AS series_level,
               MAX(series_is_adult_light_novel) AS series_is_adult_light_novel,
               MAX(series_is_adult_web_novel) AS series_is_adult_web_novel,
               {series_cover_id_sql('eligible', database.is_mariadb_mode(), fallback=False)} AS cover_id,
               {','.join(f"MIN(CASE WHEN {field} IS NOT NULL AND {field}<>'' THEN id END) AS {field}_id" for field in ('author','genre','tags','books_lv','publication_status','series_alias'))}
        FROM eligible GROUP BY library_id,group_name,group_dir HAVING MAX(series_level)<=?{read_condition}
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


def fetch(db_type, library_id, user_id, rating, *, limit=31, offset=0, sort='asc', totals=False, index=False, filters=None, read_filter=''):
    conn = database.get_connection(db_type)
    plugin_sort = sort in ('rating_desc', 'rating_asc') and not totals
    try:
        if filters is not None:
            from services.advanced_search_service import filtered_query
            sql, params = filtered_query(conn, library_id, user_id, rating, filters)
        else:
            sql, params = _query(conn, library_id, user_id, rating, read_filter=read_filter, db_type=db_type)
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
                g.series_book_count,g.series_latest_added,g.any_locked AS rated_locked,
                g.all_completed,g.has_progress,g.is_favorite,g.series_level,
                cover.cover_image AS rated_cover,cover.cover_updated_at AS rated_cover_updated,
                cover.cover_align AS rated_cover_align,
            """ + ('b.score AS score,' if sort == 'score_desc' else '') + ','.join(f'{field}_book.{field} AS rated_{field}' for field in ('author','genre','tags','books_lv','publication_status','series_alias'))
            if plugin_sort:
                sql += ',pr.rating AS plugin_rating'
            sql += " FROM grouped g JOIN books b ON b.id=g.representative_id " + plugin_join + ' LEFT JOIN books cover ON cover.id=g.cover_id '
            sql += ' '.join(f'LEFT JOIN books {field}_book ON {field}_book.id=g.{field}_id' for field in ('author','genre','tags','books_lv','publication_status','series_alias'))
            sql += ' ORDER BY ' + _order(database.is_mariadb_mode(), sort) + ' LIMIT ? OFFSET ?'
            params.extend([max(0, int(limit)), max(0, int(offset))])
        if filters is not None:
            sql = sql[:prefix_length] + sql[prefix_length:].replace('FROM grouped', 'FROM filtered')
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        if totals:
            return dict(cur.fetchone())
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



def _library_totals_books_epoch(db_type):
    try:
        from utils.redis_helper import redis_get
        value = redis_get(f'cache:books_epoch:{db_type}')
        if value is not None:
            return str(value)
    except Exception:
        pass
    try:
        from services.settings_service import SettingsService
        return str(SettingsService.get(f'BOOKS_CACHE_EPOCH_{db_type}', '') or '')
    except Exception:
        return ''


def _library_totals_cache_epoch(db_type):
    try:
        from utils.redis_helper import redis_get
        global_epoch = redis_get('cache:library_totals_epoch:all') or ''
        type_epoch = redis_get(f'cache:library_totals_epoch:{db_type}') or ''
        return f'{global_epoch}:{type_epoch}'
    except Exception:
        return ''


def _library_totals_cache_scope(db_type, rating, safe_ids):
    try:
        keywords = sorted(str(value).casefold() for value in ContentRatingService.get_adult_keywords())
    except Exception:
        keywords = []
    scope = {
        'db_type': str(db_type),
        'rating': int(rating),
        'library_ids': safe_ids,
        'books_epoch': _library_totals_books_epoch(db_type),
        'cache_epoch': _library_totals_cache_epoch(db_type),
        'adult_keywords': keywords,
    }
    digest = hashlib.sha256(json.dumps(
        scope, ensure_ascii=False, sort_keys=True, separators=(',', ':')
    ).encode('utf-8')).hexdigest()
    return f'cache:library_totals:v1:{db_type}:{digest}'


def _copy_library_totals(value):
    if not isinstance(value, dict):
        return None
    try:
        return {
            int(key): {
                'series_count': int(item.get('series_count') or 0),
                'book_count': int(item.get('book_count') or 0),
            }
            for key, item in value.items() if isinstance(item, dict)
        }
    except (TypeError, ValueError, AttributeError):
        return None


def _remember_library_totals(cache_key, value):
    copied = _copy_library_totals(value)
    if copied is None:
        return
    now = time.monotonic()
    with _LIBRARY_TOTALS_CACHE_LOCK:
        _LIBRARY_TOTALS_CACHE[cache_key] = (now + _LIBRARY_TOTALS_LOCAL_TTL, copied)
        if len(_LIBRARY_TOTALS_CACHE) > _LIBRARY_TOTALS_CACHE_LIMIT:
            for key, (expiry, _) in list(_LIBRARY_TOTALS_CACHE.items()):
                if expiry <= now:
                    _LIBRARY_TOTALS_CACHE.pop(key, None)
            while len(_LIBRARY_TOTALS_CACHE) > _LIBRARY_TOTALS_CACHE_LIMIT:
                _LIBRARY_TOTALS_CACHE.pop(next(iter(_LIBRARY_TOTALS_CACHE)))


def _read_library_totals(cache_key):
    now = time.monotonic()
    with _LIBRARY_TOTALS_CACHE_LOCK:
        cached = _LIBRARY_TOTALS_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return _copy_library_totals(cached[1])
        if cached:
            _LIBRARY_TOTALS_CACHE.pop(cache_key, None)
    try:
        from utils.redis_helper import redis_get
        raw = redis_get(cache_key)
        if raw:
            value = _copy_library_totals(json.loads(raw))
            if value is not None:
                _remember_library_totals(cache_key, value)
                return value
    except Exception:
        pass
    return None


def _store_library_totals(cache_key, value):
    copied = _copy_library_totals(value)
    if copied is None:
        return
    _remember_library_totals(cache_key, copied)
    try:
        from utils.redis_helper import redis_set
        redis_set(cache_key, json.dumps(copied, ensure_ascii=False), ex=_LIBRARY_TOTALS_REDIS_TTL)
    except Exception:
        pass


def invalidate_library_totals_cache(db_type=None):
    """Drop rating-scoped sidebar counts after library or book changes."""
    with _LIBRARY_TOTALS_CACHE_LOCK:
        for key in list(_LIBRARY_TOTALS_CACHE):
            if db_type is None or key.startswith(f'cache:library_totals:v1:{db_type}:'):
                _LIBRARY_TOTALS_CACHE.pop(key, None)
    try:
        from utils.redis_helper import redis_delete_pattern, redis_set
        epoch_key = f'cache:library_totals_epoch:{db_type}' if db_type else 'cache:library_totals_epoch:all'
        redis_set(epoch_key, str(time.time_ns()), ex=86400)
    except Exception:
        pass
    try:
        from utils.redis_helper import redis_delete_pattern
        pattern = f'cache:library_totals:v1:{db_type}:*' if db_type else 'cache:library_totals:v1:*'
        redis_delete_pattern(pattern)
    except Exception:
        pass


def _compute_library_totals_bulk(db_type, user_id, rating, safe_ids):
    conn = database.get_connection(db_type)
    try:
        level, directory, params = _rating_expressions(conn)
        where = [
            '(b.is_deleted=0 OR b.is_deleted IS NULL)',
            'b.library_id IN (' + ','.join('?' for _ in safe_ids) + ')',
        ]
        params.extend(safe_ids)
        if user_id:
            where.append('EXISTS (SELECT 1 FROM user_category_permissions p '
                         'WHERE p.library_id=b.library_id AND p.user_id=? AND p.has_access=1)')
            params.append(user_id)
        if _has_pending_delete_column(conn, db_type):
            where.append('NOT EXISTS(SELECT 1 FROM libraries lifecycle '
                         'WHERE lifecycle.id=b.library_id AND COALESCE(lifecycle.pending_delete,0)<>0)')
        params.append(int(rating))
        sql = f'''WITH eligible_books AS (
            SELECT b.library_id,
                   COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS group_name,
                   {directory} AS group_dir,
                   {level} AS effective_level
            FROM books b WHERE {' AND '.join(where)}
        ), eligible_series AS (
            SELECT library_id,group_name,group_dir,COUNT(*) AS book_count,
                   MAX(effective_level) AS series_level
            FROM eligible_books
            GROUP BY library_id,group_name,group_dir
            HAVING MAX(effective_level)<=?
        )
        SELECT library_id,COUNT(*) AS series_count,
               COALESCE(SUM(book_count),0) AS book_count
        FROM eligible_series GROUP BY library_id'''
        cursor = conn.cursor()
        cursor.execute(sql, tuple(params))
        return {
            int(row['library_id']): {
                'series_count': int(row['series_count'] or 0),
                'book_count': int(row['book_count'] or 0),
            }
            for row in cursor.fetchall() if row['library_id'] is not None
        }
    finally:
        conn.close()


def fetch_library_totals_bulk(db_type, user_id, rating, library_ids):
    """Return rating-scoped category totals without list-only joins or window functions."""
    safe_ids = sorted({int(value) for value in (library_ids or []) if str(value).isdigit()})
    if not safe_ids:
        return {}
    normalized_rating = max(0, min(20, int(rating)))
    # Counts depend on the visible category IDs, not on the identity of the
    # user who can see them. Sharing equivalent permission scopes avoids a
    # separate cold aggregation for each account.
    cache_key = _library_totals_cache_scope(db_type, normalized_rating, safe_ids)
    cached = _read_library_totals(cache_key)
    if cached is not None:
        return cached

    while True:
        with _LIBRARY_TOTALS_CACHE_LOCK:
            flight = _LIBRARY_TOTALS_INFLIGHT.get(cache_key)
            if flight is None:
                flight = threading.Event()
                _LIBRARY_TOTALS_INFLIGHT[cache_key] = flight
                owner = True
            else:
                owner = False
        if owner:
            break
        flight.wait(timeout=120.0)
        cached = _read_library_totals(cache_key)
        if cached is not None:
            return cached

    try:
        cached = _read_library_totals(cache_key)
        if cached is not None:
            return cached
        result = _compute_library_totals_bulk(db_type, user_id, normalized_rating, safe_ids)
        _store_library_totals(cache_key, result)
        return result
    finally:
        with _LIBRARY_TOTALS_CACHE_LOCK:
            if _LIBRARY_TOTALS_INFLIGHT.get(cache_key) is flight:
                _LIBRARY_TOTALS_INFLIGHT.pop(cache_key, None)
            flight.set()

def level_for_book(db_type, book_id):
    """Resolve the same series boundary used by lists, also for direct links."""
    conn = database.get_connection(db_type)
    try:
        cur = conn.cursor()
        cur.execute('SELECT library_id,series_name,file_path,file_format FROM books WHERE id=?', (book_id,))
        row = cur.fetchone()
        if not row:
            return None
        level, directory, params = _rating_expressions(conn)
        params.extend((row['library_id'], row['series_name'] or '기타 단행본',
                       _dir(row['file_path'], row['file_format'])))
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
