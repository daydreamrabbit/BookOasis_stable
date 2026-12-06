"""Permission-scoped series search. Filter after computing the maximum series rating."""
import json
import os
import re
import time
import threading
from concurrent.futures import Future
import database
from services.content_rating_service import ContentRatingService
from services.series_coverage import coverage_sql, missing_sql
from repositories import rated_series_page as rated
from utils.bounded_cache import BoundedCache

FIELDS = ('publisher', 'publication_status', 'genre', 'tags', 'rating')
_SELECTION_FIELDS = ('categories',) + FIELDS
_EXCLUSION_FIELDS = tuple(f'exclude_{key}' for key in _SELECTION_FIELDS)
_MEMBER_OPTION_FIELDS = ('publisher', 'genre', 'tags')
_TOKEN_OPTION_FIELDS = ('genre', 'tags')
_ADULT_RATING_FACETS = ('19-web-novel', '19-light-novel', '19-manga')
# Both the selected results and the offered options classify the whole series.
_RATING_FACET_SQL = """CASE WHEN g.series_level<>19 THEN CAST(g.series_level AS CHAR)
                            WHEN g.series_is_adult_web_novel=1 THEN '19-web-novel'
                            WHEN g.series_is_adult_light_novel=1 THEN '19-light-novel'
                            ELSE '19-manga' END"""
_MAX_FACET_VALUES = 200
_OPTIONS_CACHE = BoundedCache(ttl=60, max_items=128)
_OPTIONS_PROFILE_CACHE = BoundedCache(ttl=24 * 60 * 60, max_bytes=32 * 1024 * 1024, max_items=64)
_OPTIONS_CACHE_LOCK = threading.Lock()
_OPTIONS_PENDING = {}


class SearchInputError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def normalize(raw):
    if not isinstance(raw, dict):
        raise SearchInputError('filters_invalid', '검색 조건은 객체여야 합니다.')
    result = {}
    result['read_filter'] = raw.get('read_filter') if raw.get('read_filter') in ('only_read', 'exclude_read') else ''
    for key in ('series', 'author', 'cover_artist'):
        result[key] = str(raw.get(key) or '').strip()[:200]
    for key in _SELECTION_FIELDS + _EXCLUSION_FIELDS:
        values = raw.get(key) or []
        if not isinstance(values, list) or len(values) > _MAX_FACET_VALUES:
            raise SearchInputError('facets_invalid', '선택 조건이 너무 많거나 형식이 잘못되었습니다.')
        result[key] = list(dict.fromkeys(str(v).strip()[:200] for v in values if str(v).strip()))
    for prefix in ('', 'exclude_'):
        if any(not v.isdecimal() or not 1 <= int(v) <= 2**63 - 1 for v in result[prefix + 'categories']):
            raise SearchInputError('category_invalid', '카테고리 ID가 올바르지 않습니다.')
        rating_key = prefix + 'rating'
        ratings = result[rating_key]
        if any(v not in ('0', '15', '18', '19', '20', *_ADULT_RATING_FACETS) for v in ratings):
            raise SearchInputError('rating_invalid', '연령등급이 올바르지 않습니다.')
        if '19' in ratings:
            # Legacy filters selected every level-19 series.
            result[rating_key] = list(dict.fromkeys([v for v in ratings if v != '19'] + list(_ADULT_RATING_FACETS)))
        if any(v not in ('0', '1', '2', 'missing', 'unknown', 'short') for v in result[prefix + 'publication_status']):
            raise SearchInputError('publication_invalid', '연재상태가 올바르지 않습니다.')
    for key in ('genre_mode', 'tags_mode'):
        result[key] = 'or' if raw.get(key) == 'or' else 'and'
    return result


def tokens(value):
    return [v.strip(' \t\r\n\"\'[]') for v in re.split(r'[,;|\n]+', str(value or '')) if v.strip(' \t\r\n\"\'[]')]


def _rabbit_config(conn):
    cur = conn.cursor()
    cur.execute('SELECT value FROM settings WHERE `key`=?', ('PLUGIN_CONFIG_rabbit_plugins',))
    row = cur.fetchone()
    try:
        config = json.loads(row['value']) if row else {}
    except (ValueError, TypeError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    return config


def excluded_terms(db_type):
    """Read shared settings, then overlay the selected shelf without holding both connections."""
    with database.connection('general') as conn:
        config = _rabbit_config(conn)
    if db_type != 'general':
        with database.connection(db_type) as conn:
            config.update(_rabbit_config(conn))
    return {key: {v.casefold() for v in tokens(config.get(setting))}
            for key, setting in [('genre', 'exclude_genres'), ('tags', 'exclude_tags')]}


def _coverage_fields(alias):
    fields = coverage_sql(alias, database.is_mariadb_mode())
    standalone_checks = [
        f"INSTR(COALESCE({alias}.{field},''),'{marker}')>0"
        for field in ('file_path', 'title', 'metadata_title')
        for marker in ('(단편)', '（단편）')
    ]
    standalone = 'MAX(CASE WHEN ' + ' OR '.join(standalone_checks) + ' THEN 1 ELSE 0 END)'
    completed = (f"MAX(CASE WHEN INSTR(LOWER(COALESCE({alias}.file_path,'')), '(완결)')>0 "
                 f"OR INSTR(LOWER(COALESCE({alias}.file_path,'')), '（완결）')>0 THEN 1 ELSE 0 END)")
    return f'{fields}, {standalone} AS standalone_files, {completed} AS completed_filename'


def _publication_status_sql(alias, column):
    status = f"COALESCE({column},'')"
    return f'''CASE WHEN {alias}.files=1 AND {alias}.standalone_files=1 THEN 'short'
                 WHEN {missing_sql(alias)} THEN 'missing'
                 WHEN {alias}.ambiguous=0 AND {alias}.expected>0 AND {status} NOT IN ('0','1')
                      AND (CASE WHEN {alias}.volumes>0 THEN {alias}.volumes
                                WHEN {alias}.chapters>0 THEN {alias}.chapters
                                ELSE {alias}.files END)<{alias}.expected THEN 'missing'
                 WHEN {alias}.ambiguous=0 AND {alias}.expected>0 AND {alias}.volumes={alias}.expected
                      AND {alias}.last_volume={alias}.expected THEN '2'
                 WHEN {alias}.completed_filename=1 THEN '2'
                 WHEN {status} IN ('0','1','2') THEN {column}
                 WHEN {alias}.last_volume>0 OR {alias}.chapters>0 THEN '0'
                 ELSE 'unknown' END'''


def status_query(sql):
    # Computed holdings precede display classification; stored publication status is untouched.
    return sql + f''' , search_coverage AS (
        SELECT g.representative_id, {_coverage_fields('m')}
        FROM grouped g JOIN scoped s ON s.library_id=g.library_id
            AND s.group_name=g.group_name AND s.group_dir=g.group_dir
        JOIN books m ON m.id=s.id GROUP BY g.representative_id
    ), search_status AS (
        SELECT g.representative_id, {_publication_status_sql('c', 'b.publication_status')} AS status
        FROM grouped g JOIN search_coverage c ON c.representative_id=g.representative_id
        LEFT JOIN books b ON b.id=g.publication_status_id
    ) '''


def filtered_query(conn, library_id, user_id, rating, filters, keywords):
    sql, params = rated._query(
        conn, library_id, user_id, rating, keywords,
        library_ids=filters['categories'], excluded_library_ids=filters['exclude_categories'],
        read_filter=filters.get('read_filter', ''),
    )
    terms = []
    scope = 's.library_id=g.library_id AND s.group_name=g.group_name AND s.group_dir=g.group_dir'

    def exists(condition):
        return f'EXISTS (SELECT 1 FROM scoped s JOIN books m ON m.id=s.id WHERE {scope} AND ({condition}))'

    for key, column in [('series', "COALESCE(NULLIF(m.series_name,''),m.title,'' )"), ('author', 'm.author'), ('cover_artist', 'm.cover_artist')]:
        if filters[key]:
            terms.append(exists(f"INSTR(LOWER(COALESCE({column},'')),LOWER(?))>0"))
            params.append(filters[key])

    if filters['publication_status'] or filters['exclude_publication_status']:
        sql = status_query(sql)
    for prefix, operator in (('', 'IN'), ('exclude_', 'NOT IN')):
        ratings = filters[prefix + 'rating']
        if ratings:
            placeholders = ','.join('?' for _ in ratings)
            terms.append(f'({_RATING_FACET_SQL}) {operator} ({placeholders})')
            params.extend(ratings)

        statuses = filters[prefix + 'publication_status']
        if statuses:
            placeholders = ','.join('?' for _ in statuses)
            terms.append(
                'g.representative_id IN (SELECT representative_id FROM search_status '
                f'WHERE status {operator} ({placeholders}))'
            )
            params.extend(statuses)

        publishers = filters[prefix + 'publisher']
        if publishers:
            placeholders = ','.join('?' for _ in publishers)
            match = exists(f"COALESCE(m.publisher,'') IN ({placeholders})")
            terms.append(f'NOT {match}' if prefix else match)
            params.extend(publishers)

    maria = database.is_mariadb_mode()
    if not maria and any(filters[prefix + key] for prefix in ('', 'exclude_') for key in _TOKEN_OPTION_FIELDS):
        conn.create_function('bo_has_token', 2, _has_token)
    for key in _TOKEN_OPTION_FIELDS:
        for prefix in ('', 'exclude_'):
            values = filters[prefix + key]
            if not values:
                continue
            # Exclusion matches any removed token in any member of the scoped edition.
            if maria:
                condition = f"COALESCE(m.{key},'') REGEXP ?"
                params.extend(_mariadb_token_pattern(value) for value in values)
            else:
                condition = f'bo_has_token(m.{key},?)=1'
                params.extend(values)
            joiner = ' OR ' if prefix or filters[key + '_mode'] == 'or' else ' AND '
            match = '(' + joiner.join(exists(condition) for _ in values) + ')'
            terms.append(f'NOT {match}' if prefix else match)

    return sql + ', filtered AS (SELECT g.* FROM grouped g WHERE ' + (' AND '.join(terms) or '1=1') + ') ', params


def _has_token(text, token):
    needle = str(token).casefold()
    return int(any(value.casefold() == needle for value in tokens(text)))


def _mariadb_token_pattern(value):
    return r"""(^|[,;|\n\["'])[[:space:]]*""" + re.escape(value) + r"""[[:space:]]*([,;|\n\]"']|$)"""

def search(db_type, user_id, rating, filters, *, library_id='all', page=1, limit=30, sort='asc', totals=False, index=False):
    if db_type not in ('general', 'adult') or not user_id:
        raise ValueError('로그인한 일반/성인도서 검색만 지원합니다.')
    filters = normalize(filters)
    genre_and_tags = {key: filters[key] + filters['exclude_' + key] for key in _TOKEN_OPTION_FIELDS}
    if any(genre_and_tags.values()):
        excluded = excluded_terms(db_type)
        if any(value.casefold() in excluded[key] for key, values in genre_and_tags.items() for value in values):
            raise SearchInputError('facets_excluded', '표시 제외된 장르·태그입니다. 검색 조건을 초기화해 주세요.')
    return rated.fetch(db_type, library_id, user_id, min(20, int(rating)), limit=limit+1,
                       offset=(page-1)*limit, sort=sort, totals=totals, index=index, filters=filters)


def entries(db_type, rows, include_metadata=False):
    from services.series_service import _build_series_entries, _strip_series_entry_internal_fields
    if include_metadata and rows:
        from repositories.series_metadata_utils import book_metadata_select_expr
        conn = database.get_connection(db_type)
        try:
            cur = conn.cursor()
            cur.execute('SELECT b.id,' + book_metadata_select_expr('b', True) + ' AS has_metadata FROM books b WHERE b.id IN (' + ','.join('?' for _ in rows) + ')', tuple(r['id'] for r in rows))
            flags = {r['id']:r['has_metadata'] for r in cur.fetchall()}
            for row in rows:
                row['has_metadata'] = flags.get(row['id'])
        finally:
            conn.close()
    result = _build_series_entries(db_type, rows)
    progress = {r['id']: r for r in rows}
    for item in result:
        row = progress[item['representative_book_id']]
        item['is_completed'] = int(row['all_completed'] or 0)
        item['has_progress'] = int(row['has_progress'] or 0)
        item['has_unfinished_siblings'] = int(not item['is_completed'])
    _strip_series_entry_internal_fields(result)
    return result


def _open_library_condition(conn, db_type, library_column):
    # A library being removed disappears from the permission scope as soon as
    # deletion is queued, before the worker finishes updating book rows.
    if not rated._has_pending_delete_column(conn, db_type):
        return '1=1'
    return (f'NOT EXISTS (SELECT 1 FROM libraries lifecycle WHERE lifecycle.id={library_column} '
            'AND COALESCE(lifecycle.pending_delete,0)<>0)')


def _permitted_libraries(db_type, user_id):
    with database.connection(db_type) as conn:
        current = _open_library_condition(conn, db_type, 'p.library_id')
        cursor = conn.cursor()
        cursor.execute(
            f'SELECT p.library_id FROM user_category_permissions p WHERE p.user_id=? AND p.has_access=1 '
            f'AND {current} ORDER BY p.library_id',
            (user_id,),
        )
        return tuple(int(row['library_id']) for row in cursor.fetchall())


def _options_profile_key(db_type, rating, permitted, epoch, keywords, excluded_key):
    return (db_type, min(20, max(0, int(rating))), tuple(sorted(set(map(int, permitted)))),
            epoch, tuple(keywords), excluded_key)


def _combine_library_options(by_library, scope, fields):
    merged = {field: set() for field in fields}
    for library_id in scope:
        options = by_library.get(str(library_id))
        if options is None:
            return None
        for field in fields:
            merged[field].update(options[field])
    return {field: sorted(values, key=str.casefold) for field, values in merged.items()}


def _option_fields(raw):
    if raw is None:
        return FIELDS
    if not isinstance(raw, str) or len(raw) > 128:
        raise SearchInputError('option_fields_invalid', '조회할 검색 선택값의 항목을 확인해 주세요.')
    values = {value.strip() for value in raw.split(',')}
    if not values or not values.issubset(FIELDS):
        raise SearchInputError('option_fields_invalid', '조회할 검색 선택값의 항목을 확인해 주세요.')
    return tuple(field for field in FIELDS if field in values)


def options(db_type, user_id, rating, categories, *, fields=None, exclude_categories=()):
    # Check current library permissions even when the options are cached.
    from services.series_service import read_durable_books_cache_epoch

    fields = _option_fields(fields)
    scope_filters = normalize({'categories': categories, 'exclude_categories': exclude_categories})
    categories = scope_filters['categories']
    exclude_categories = scope_filters['exclude_categories']
    rating = min(20, int(rating))
    try:
        permitted = _permitted_libraries(db_type, user_id)
        epoch = read_durable_books_cache_epoch(db_type)
    except Exception:
        # Keep the live query as the authority when the cache key cannot be verified.
        return _compute_options(db_type, user_id, rating, categories, fields=fields, exclude_categories=exclude_categories)

    requested = set(map(int, categories))
    removed = set(map(int, exclude_categories))
    scope = tuple(library_id for library_id in permitted
                  if (not requested or library_id in requested) and library_id not in removed)
    if not scope:
        return {field: [] for field in fields}
    excluded = _option_exclusions(db_type, FIELDS)
    keywords = tuple(sorted(set(ContentRatingService.get_adult_keywords())))
    excluded_key = tuple(tuple(sorted(values)) for values in excluded.values())
    key = (db_type, str(user_id), rating, scope, epoch, keywords, fields, excluded_key)
    with _OPTIONS_CACHE_LOCK:
        cached = _OPTIONS_CACHE.get(key)
        if cached is not None:
            return {field: list(values) for field, values in cached.items()}
        profile_key = _options_profile_key(db_type, rating, permitted, epoch, keywords, excluded_key)
        pending = _OPTIONS_PENDING.get(profile_key)
        leader = pending is None
        if leader:
            pending = _OPTIONS_PENDING[profile_key] = Future()

    if leader:
        try:
            by_library = _OPTIONS_PROFILE_CACHE.get(profile_key)
            if by_library is None:
                by_library = _compute_options(
                    db_type, user_id, rating, (), fields=FIELDS, excluded=excluded,
                    keywords=keywords, by_library=True,
                )
                empty = {field: () for field in FIELDS}
                by_library = {str(library_id): by_library.get(str(library_id), empty)
                              for library_id in permitted}
                _OPTIONS_PROFILE_CACHE[profile_key] = by_library
            result = _combine_library_options(by_library, scope, fields)
            if result is None:
                result = _compute_options(db_type, user_id, rating, scope, fields=fields,
                                          excluded=excluded, keywords=keywords)
            snapshot = {field: tuple(values) for field, values in result.items()}
            with _OPTIONS_CACHE_LOCK:
                _OPTIONS_CACHE[key] = snapshot
            pending.set_result(by_library)
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with _OPTIONS_CACHE_LOCK:
                _OPTIONS_PENDING.pop(profile_key)
    else:
        by_library = pending.result()
        result = _combine_library_options(by_library, scope, fields)
        if result is not None:
            snapshot = {field: tuple(values) for field, values in result.items()}
            with _OPTIONS_CACHE_LOCK:
                _OPTIONS_CACHE[key] = snapshot
        else:
            result = _compute_options(db_type, user_id, rating, scope, fields=fields,
                                      excluded=excluded, keywords=keywords)
            snapshot = {field: tuple(values) for field, values in result.items()}
    return {field: list(values) for field, values in snapshot.items()}


def _option_exclusions(db_type, fields):
    token_fields = [field for field in _TOKEN_OPTION_FIELDS if field in fields]
    if not token_fields:
        return {}
    exclusions = excluded_terms(db_type)
    return {field: exclusions[field] for field in token_fields}


def _options_query(conn, db_type, user_id, rating, categories, fields, keywords,
                   exclude_categories, by_library=False):
    level, directory, params = rated._rating_expressions(conn, keywords)
    member_fields = [field for field in fields if field in _MEMBER_OPTION_FIELDS]
    raw_fields = ['b.library_id', "COALESCE(NULLIF(b.series_name,''),'기타 단행본') AS group_name",
                  f'{directory} AS group_dir', f'{level} AS effective_level']
    raw_fields.extend(f'b.{field}' for field in member_fields)

    status_requested = 'publication_status' in fields
    rating_requested = 'rating' in fields
    rating_with_members = rating_requested and bool(member_fields) and not status_requested
    group_fields = ['MAX(effective_level) AS series_level']
    if status_requested:
        raw_fields.extend(f'b.{field}' for field in (
            'id', 'publication_status', 'document_volume_index', 'document_number',
            'document_volume_count', 'file_path', 'metadata_title', 'title', 'series_name',
        ))
        group_fields.extend((
            "MIN(CASE WHEN publication_status IS NOT NULL AND publication_status<>'' THEN id END) AS publication_status_id",
            _coverage_fields('r'),
        ))
    if rating_requested:
        light_novel, web_novel = rated._adult_novel_expressions(conn)
        raw_fields.extend((f'{light_novel} AS adult_light_novel', f'{web_novel} AS adult_web_novel'))
        if not rating_with_members:
            group_fields.extend(('MAX(adult_light_novel) AS series_is_adult_light_novel',
                                 'MAX(adult_web_novel) AS series_is_adult_web_novel'))

    where = ['(b.is_deleted=0 OR b.is_deleted IS NULL)', _open_library_condition(conn, db_type, 'b.library_id')]
    if categories:
        # Keep the query inside the permission scope that determined the cache key.
        where.append('b.library_id IN (' + ','.join('?' for _ in categories) + ')')
        params.extend(map(int, categories))
    if exclude_categories:
        where.append('b.library_id NOT IN (' + ','.join('?' for _ in exclude_categories) + ')')
        params.extend(map(int, exclude_categories))
    where.append('EXISTS (SELECT 1 FROM user_category_permissions p WHERE p.library_id=b.library_id AND p.user_id=? AND p.has_access=1)')
    params.append(user_id)
    ctes = [f"raw_books AS (SELECT {','.join(raw_fields)} FROM books b WHERE {' AND '.join(where)})"]
    selections = []
    group_values = {}
    if status_requested:
        group_values['publication_status'] = _publication_status_sql('g', 'b.publication_status')
    if rating_requested and not rating_with_members:
        group_values['rating'] = _RATING_FACET_SQL
    if group_values:
        if by_library:
            group_fields.insert(0, 'library_id')
        ctes.append(f'''
            grouped AS (
                SELECT {','.join(group_fields)}
                FROM raw_books r GROUP BY library_id,group_name,group_dir HAVING MAX(effective_level)<=?
            )
        ''')
        selected = ['g.library_id AS library_id'] if by_library else []
        values = ','.join([*selected, *(f'{group_values.get(field, "NULL")} AS {field}' for field in fields)])
        status_join = ' LEFT JOIN books b ON b.id=g.publication_status_id' if status_requested else ''
        selections.append(f'SELECT DISTINCT {values} FROM grouped g{status_join}')
        params.append(rating)
    if member_fields:
        partition = 'OVER(PARTITION BY library_id,group_name,group_dir)'
        window_fields = [*member_fields, f'MAX(effective_level) {partition} AS series_level']
        if by_library:
            # The profile cache groups option values by library. Keep its key in
            # the CTE projection so the outer DISTINCT can return that key.
            window_fields.insert(0, 'library_id')
        member_values = {field: field for field in member_fields}
        if rating_with_members:
            # Keep requested member facets and their series rating in one window.
            window_fields.extend((f'MAX(adult_light_novel) {partition} AS series_is_adult_light_novel',
                                  f'MAX(adult_web_novel) {partition} AS series_is_adult_web_novel'))
            member_values['rating'] = _RATING_FACET_SQL
        ctes.append(f"eligible_values AS (SELECT {','.join(window_fields)} FROM raw_books)")
        selected = ['g.library_id AS library_id'] if by_library else []
        values = ','.join([*selected, *(f'{member_values.get(field, "NULL")} AS {field}' for field in fields)])
        selections.append(f'SELECT DISTINCT {values} FROM eligible_values g WHERE series_level<=?')
        params.append(rating)
    return 'WITH ' + ','.join(ctes) + ' ' + ' UNION ALL '.join(selections), params


def _compute_options(db_type, user_id, rating, categories, *, fields=FIELDS, excluded=None,
                     keywords=None, exclude_categories=(), by_library=False):
    if excluded is None:
        excluded = _option_exclusions(db_type, fields)
    if keywords is None:
        keywords = ContentRatingService.get_adult_keywords()
    with database.connection(db_type) as conn:
        sql, params = _options_query(conn, db_type, user_id, rating, categories, fields,
                                     keywords, exclude_categories, by_library=by_library)
        result = {} if by_library else {field: set() for field in fields}
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            for row in rows:
                target = (result.setdefault(str(int(row['library_id'])), {field: set() for field in fields})
                          if by_library else result)
                for field in fields:
                    value = row[field]
                    if value is not None and str(value).strip():
                        if field in _TOKEN_OPTION_FIELDS:
                            target[field].update(v for v in tokens(value) if v.casefold() not in excluded[field])
                        else:
                            target[field].add(str(value))
    if by_library:
        return {library_id: {field: tuple(sorted(values, key=str.casefold))
                             for field, values in options.items()}
                for library_id, options in result.items()}
    return {field: sorted(values, key=str.casefold) for field, values in result.items()}


def _warm_options_database(db_type):
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT id,COALESCE(content_rating_max,18) AS content_rating_max FROM users ORDER BY id')
        except Exception:
            cursor.execute('SELECT id,18 AS content_rating_max FROM users ORDER BY id')
        users = cursor.fetchall()
        current = _open_library_condition(conn, db_type, 'p.library_id')
        cursor.execute(
            'SELECT p.user_id,p.library_id FROM user_category_permissions p '
            f'WHERE p.has_access=1 AND {current} ORDER BY p.user_id,p.library_id'
        )
        permission_rows = cursor.fetchall()

    permissions = {}
    for row in permission_rows:
        permissions.setdefault(str(row['user_id']), []).append(int(row['library_id']))
    profiles = {}
    for row in users:
        user_id = str(row['id'])
        try:
            rating = min(20, max(0, int(row['content_rating_max'])))
        except (TypeError, ValueError):
            rating = 18
        permitted = tuple(sorted(set(permissions.get(user_id, ()))))
        if permitted:
            profiles.setdefault((rating, permitted), user_id)

    from services.series_service import read_durable_books_cache_epoch
    epoch = read_durable_books_cache_epoch(db_type)
    keywords = tuple(sorted(set(ContentRatingService.get_adult_keywords())))
    excluded = _option_exclusions(db_type, FIELDS)
    excluded_key = tuple(tuple(sorted(values)) for values in excluded.values())
    computed = 0
    for (rating, permitted), user_id in profiles.items():
        cache_key = _options_profile_key(db_type, rating, permitted, epoch, keywords, excluded_key)
        if _OPTIONS_PROFILE_CACHE.get(cache_key) is not None:
            continue
        by_library = _compute_options(
            db_type, user_id, rating, (), fields=FIELDS, excluded=excluded,
            keywords=keywords, by_library=True,
        )
        empty = {field: () for field in FIELDS}
        _OPTIONS_PROFILE_CACHE[cache_key] = {
            str(library_id): by_library.get(str(library_id), empty)
            for library_id in permitted
        }
        computed += 1
    print(f'[AdvancedSearchWarm] {db_type}: {len(profiles)}개 권한·등급 조합 중 {computed}개 미리 계산')


def warm_options_cache_at_startup():
    """Build permission-scoped per-library facets before the web server accepts requests."""
    is_reloader_parent = (
        os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
        and os.environ.get('WERKZEUG_RUN_MAIN') != 'true'
    )
    if is_reloader_parent:
        return
    for db_type in ('general', 'adult'):
        started = time.monotonic()
        try:
            _warm_options_database(db_type)
        except Exception as error:
            print(f'[AdvancedSearchWarm] {db_type}: 시작 준비 실패 ({type(error).__name__})')
        else:
            print(f'[AdvancedSearchWarm] {db_type}: {time.monotonic() - started:.1f}초')
