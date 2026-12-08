"""Permission-scoped series search. Filter after computing the maximum series rating."""
import json
import os
import re
import threading
import time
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
# Option values per (database, rating ceiling, permitted libraries, books-cache epoch, adult keywords, field,
# exclusions), split by library. Users with the same permissions and rating share one entry, and a request
# merges the libraries of its own scope. The epoch changes on every books write that reaches the cache
# signal, so the TTL is only a safety net for writes that bypass it.
_OPTIONS_PROFILE_TTL = 20 * 60
_OPTIONS_CACHE = BoundedCache(ttl=_OPTIONS_PROFILE_TTL, max_bytes=32 * 1024 * 1024, max_items=1024)
_OPTIONS_CACHE_LOCK = threading.Lock()
_OPTIONS_PENDING = {}
# Given to the requests waiting on a computation whose own permissions changed during the read:
# that result was right only for the account that computed it, so each waiter reads for itself.
_RECOMPUTE = object()
# Background warm-up: at start, and again once the books-cache epoch has been quiet for the debounce time.
_WARM_START_DELAY = 5.0
_WARM_POLL_SECONDS = 5.0
_WARM_DEBOUNCE_SECONDS = 15.0
_WARM_MAX_PROFILES = 32
_WARM_STATE = {'thread': None}
_WARM_LOCK = threading.Lock()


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
    base_param_count = len(params)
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

    token_filters = [
        (key, prefix, filters[prefix + key])
        for key in _TOKEN_OPTION_FIELDS for prefix in ('', 'exclude_')
        if filters[prefix + key]
    ]
    grouped_source = 'grouped g'
    if token_filters:
        maria = database.is_mariadb_mode()
        if not maria:
            conn.create_function('bo_has_token', 2, _has_token, deterministic=True)
        token_params = []
        token_terms = []
        for key, prefix, values in token_filters:
            # Aggregate each exact token once per edition. For AND, different
            # volumes can satisfy different tokens, as in the previous query.
            condition = f"COALESCE({key},'') REGEXP ?" if maria else f'bo_has_token({key},?)=1'
            joiner = ' OR ' if prefix or filters[key + '_mode'] == 'or' else ' AND '
            match = joiner.join(f'MAX(CASE WHEN {condition} THEN 1 ELSE 0 END)=1' for _ in values)
            token_terms.append(f'NOT ({match})' if prefix else f'({match})')
            token_params.extend(_mariadb_token_pattern(value) if maria else value for value in values)
        sql += (
            ', token_matches AS (SELECT library_id,group_name,group_dir FROM scoped '
            'GROUP BY library_id,group_name,group_dir HAVING ' + ' AND '.join(token_terms) + ')'
        )
        params[base_param_count:base_param_count] = token_params
        grouped_source += f' JOIN token_matches s ON {scope}'

    return sql + f', filtered AS (SELECT g.* FROM {grouped_source} WHERE ' + (' AND '.join(terms) or '1=1') + ') ', params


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


def _option_fields(raw):
    if raw is None:
        return FIELDS
    if not isinstance(raw, str) or len(raw) > 128:
        raise SearchInputError('option_fields_invalid', '조회할 검색 선택값의 항목을 확인해 주세요.')
    values = {value.strip() for value in raw.split(',')}
    if not values or not values.issubset(FIELDS):
        raise SearchInputError('option_fields_invalid', '조회할 검색 선택값의 항목을 확인해 주세요.')
    return tuple(field for field in FIELDS if field in values)


def _rating_ceiling(rating):
    return min(20, int(rating))


def _profile_key(db_type, rating, permitted, epoch, keywords, field, excluded):
    return (db_type, rating, permitted, epoch, keywords, field, tuple(sorted(excluded.get(field, ()))))


def _merge_library_options(by_library, scope):
    merged = set()
    for library_id in scope:
        merged.update(by_library.get(library_id, ()))
    return sorted(merged, key=str.casefold)


def options(db_type, user_id, rating, categories, *, fields=None, exclude_categories=()):
    # Check current library permissions even when the options are cached.
    from services.series_service import read_durable_books_cache_epoch

    fields = _option_fields(fields)
    scope_filters = normalize({'categories': categories, 'exclude_categories': exclude_categories})
    categories = scope_filters['categories']
    exclude_categories = scope_filters['exclude_categories']
    rating = _rating_ceiling(rating)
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

    excluded = _option_exclusions(db_type, fields)
    keywords = tuple(sorted(set(ContentRatingService.get_adult_keywords())))
    by_field = _profile_options(db_type, user_id, rating, permitted, epoch, keywords, fields, excluded)
    return {field: _merge_library_options(by_field[field], scope) for field in fields}


def _profile_options(db_type, user_id, rating, permitted, epoch, keywords, fields, excluded):
    """Per-library option values for every permitted library of this profile, one entry per field.

    A missing field is computed once for all permitted libraries, so a later category change only merges.
    Concurrent requests (and the background warm-up) share one computation per field.
    """
    keys = {field: _profile_key(db_type, rating, permitted, epoch, keywords, field, excluded) for field in fields}
    found, waiting, leading = {}, {}, {}
    with _OPTIONS_CACHE_LOCK:
        for field, key in keys.items():
            cached = _OPTIONS_CACHE.get(key)
            if cached is not None:
                found[field] = cached
                continue
            pending = _OPTIONS_PENDING.get(key)
            if pending is None:
                leading[field] = _OPTIONS_PENDING[key] = Future()
            else:
                waiting[field] = pending

    if leading:
        computed = None
        try:
            computed = _compute_profile(db_type, user_id, rating, permitted, tuple(leading), excluded, keywords)
            # A permission change during the read may have left a library empty. Such a result answers this
            # request (its scope came from the same read) but is not kept for the profile, and the requests
            # waiting on it (possibly other accounts with the same profile) read for themselves.
            try:
                keep = _permitted_libraries(db_type, user_id) == permitted
            except Exception:
                keep = False
            if keep:
                with _OPTIONS_CACHE_LOCK:
                    for field in leading:
                        _OPTIONS_CACHE[keys[field]] = computed[field]
        except BaseException as error:
            for future in leading.values():
                future.set_exception(error)
            raise
        finally:
            with _OPTIONS_CACHE_LOCK:
                for field in leading:
                    _OPTIONS_PENDING.pop(keys[field], None)
        for field, future in leading.items():
            future.set_result(computed[field] if keep else _RECOMPUTE)
        found.update(computed)
    redo = []
    for field, future in waiting.items():
        value = future.result()
        if value is _RECOMPUTE:
            redo.append(field)
        else:
            found[field] = value
    if redo:
        found.update(_compute_profile(db_type, user_id, rating, permitted, tuple(redo), excluded, keywords))
    return found


def _compute_profile(db_type, user_id, rating, permitted, fields, excluded, keywords):
    # The library list bounds the query to the permitted set that keys the cache. Very long lists keep the
    # live permission join only, as before (bounded parameter count).
    libraries = permitted if len(permitted) <= _MAX_FACET_VALUES else ()
    by_library = _compute_options(db_type, user_id, rating, libraries, fields=fields, excluded=excluded,
                                  keywords=keywords, by_library=True)
    return {field: {library_id: by_library.get(library_id, {}).get(field, ()) for library_id in permitted}
            for field in fields}


def _option_exclusions(db_type, fields):
    token_fields = [field for field in _TOKEN_OPTION_FIELDS if field in fields]
    if not token_fields:
        return {}
    exclusions = excluded_terms(db_type)
    return {field: exclusions[field] for field in token_fields}


def _options_query(conn, db_type, user_id, rating, categories, fields, keywords, exclude_categories,
                   by_library=False):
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
    # by_library keeps the library of every value so one result serves every scope of the profile.
    selected = ['g.library_id AS library_id'] if by_library else []
    if group_values:
        if by_library:
            group_fields.insert(0, 'library_id')
        ctes.append(f'''
            grouped AS (
                SELECT {','.join(group_fields)}
                FROM raw_books r GROUP BY library_id,group_name,group_dir HAVING MAX(effective_level)<=?
            )
        ''')
        values = ','.join([*selected, *(f'{group_values.get(field, "NULL")} AS {field}' for field in fields)])
        status_join = ' LEFT JOIN books b ON b.id=g.publication_status_id' if status_requested else ''
        selections.append(f'SELECT DISTINCT {values} FROM grouped g{status_join}')
        params.append(rating)
    if member_fields:
        partition = 'OVER(PARTITION BY library_id,group_name,group_dir)'
        window_fields = [*member_fields, f'MAX(effective_level) {partition} AS series_level']
        if by_library:
            # The outer DISTINCT returns the library, so the window CTE has to project it.
            window_fields.insert(0, 'library_id')
        member_values = {field: field for field in member_fields}
        if rating_with_members:
            # Keep requested member facets and their series rating in one window.
            window_fields.extend((f'MAX(adult_light_novel) {partition} AS series_is_adult_light_novel',
                                  f'MAX(adult_web_novel) {partition} AS series_is_adult_web_novel'))
            member_values['rating'] = _RATING_FACET_SQL
        ctes.append(f"eligible_values AS (SELECT {','.join(window_fields)} FROM raw_books)")
        values = ','.join([*selected, *(f'{member_values.get(field, "NULL")} AS {field}' for field in fields)])
        selections.append(f'SELECT DISTINCT {values} FROM eligible_values g WHERE series_level<=?')
        params.append(rating)
    return 'WITH ' + ','.join(ctes) + ' ' + ' UNION ALL '.join(selections), params


def _compute_options(db_type, user_id, rating, categories, *, fields=FIELDS, excluded=None, keywords=None,
                     exclude_categories=(), by_library=False):
    if excluded is None:
        excluded = _option_exclusions(db_type, fields)
    if keywords is None:
        keywords = ContentRatingService.get_adult_keywords()
    with database.connection(db_type) as conn:
        sql, params = _options_query(conn, db_type, user_id, rating, categories, fields, keywords, exclude_categories,
                                     by_library=by_library)
        result = {} if by_library else {field: set() for field in fields}
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            for row in rows:
                target = (result.setdefault(int(row['library_id']), {field: set() for field in fields})
                          if by_library else result)
                for field in fields:
                    value = row[field]
                    if value is not None and str(value).strip():
                        if field in _TOKEN_OPTION_FIELDS:
                            target[field].update(v for v in tokens(value) if v.casefold() not in excluded[field])
                        else:
                            target[field].add(str(value))
    if by_library:
        return {library_id: {field: tuple(sorted(values, key=str.casefold)) for field, values in by_field.items()}
                for library_id, by_field in result.items()}
    return {field: sorted(values, key=str.casefold) for field, values in result.items()}


def _option_profiles(db_type):
    """(rating ceiling, permitted libraries) -> one account with them, most recently seen accounts first.

    Accounts, ratings and adult access come from the general database, as at login; library permissions
    from the database being warmed. The adult database is warmed only for accounts with adult access.
    """
    with database.connection('general') as conn:
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT id, content_rating_max, has_adult_access FROM users ORDER BY last_seen_at DESC, id')
        except Exception:
            # Databases from before the activity column was added.
            cursor.execute('SELECT id, content_rating_max, has_adult_access FROM users ORDER BY id')
        users = cursor.fetchall()
    with database.connection(db_type) as conn:
        current = _open_library_condition(conn, db_type, 'p.library_id')
        cursor = conn.cursor()
        cursor.execute(
            'SELECT p.user_id, p.library_id FROM user_category_permissions p '
            f'WHERE p.has_access=1 AND {current} ORDER BY p.user_id, p.library_id')
        rows = cursor.fetchall()
    permissions = {}
    for row in rows:
        permissions.setdefault(int(row['user_id']), []).append(int(row['library_id']))
    profiles = {}
    for user in users:
        if db_type == 'adult' and int(user['has_adult_access'] or 0) != 1:
            continue
        try:
            rating = _rating_ceiling(user['content_rating_max'] if user['content_rating_max'] is not None else 18)
        except (TypeError, ValueError):
            rating = 18
        permitted = tuple(sorted(set(permissions.get(int(user['id']), ()))))
        if permitted:
            profiles.setdefault((rating, permitted), int(user['id']))
        if len(profiles) >= _WARM_MAX_PROFILES:
            break
    return profiles


def warm_options(db_type):
    """Compute every option field of every account profile that is not cached yet. Returns the count."""
    from services.series_service import read_durable_books_cache_epoch

    epoch = read_durable_books_cache_epoch(db_type)
    keywords = tuple(sorted(set(ContentRatingService.get_adult_keywords())))
    excluded = _option_exclusions(db_type, FIELDS)
    profiles = _option_profiles(db_type)
    for (rating, permitted), user_id in profiles.items():
        _profile_options(db_type, user_id, rating, permitted, epoch, keywords, FIELDS, excluded)
    return len(profiles)


def _warm_tick(databases, warmed, seen, now, read_epoch, warm):
    """One poll of the warm-up thread. warmed: db -> epoch last warmed; seen: db -> (new epoch, first seen).

    The first poll warms right away (start-up). Later, a changed epoch is warmed only after it has stayed the
    same for _WARM_DEBOUNCE_SECONDS: a scan bumps it many times. Returns the databases warmed now.
    """
    done = []
    for db_type in databases:
        try:
            epoch = read_epoch(db_type)
        except Exception:
            continue
        if warmed.get(db_type) == epoch:
            seen.pop(db_type, None)
            continue
        if db_type in warmed:
            first_seen = seen.get(db_type)
            if first_seen is None or first_seen[0] != epoch:
                seen[db_type] = (epoch, now)
                continue
            if now - first_seen[1] < _WARM_DEBOUNCE_SECONDS:
                continue
        started = time.monotonic()
        try:
            count = warm(db_type)
            print(f'[AdvancedSearchWarm] {db_type}: {count} profile(s) ready in {time.monotonic() - started:.1f}s')
        except Exception as error:
            print(f'[AdvancedSearchWarm] {db_type}: warm-up skipped ({type(error).__name__})')
        warmed[db_type] = epoch
        seen.pop(db_type, None)
        done.append(db_type)
    return done


def _warm_loop(databases):
    from services.series_service import read_durable_books_cache_epoch

    time.sleep(_WARM_START_DELAY)
    warmed, seen = {}, {}
    while True:
        _warm_tick(databases, warmed, seen, time.monotonic(), read_durable_books_cache_epoch, warm_options)
        time.sleep(_WARM_POLL_SECONDS)


def start_options_warmer(databases=('general', 'adult')):
    """Warm advanced search options in a daemon thread. Never blocks the caller (app start-up)."""
    if (os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
            and os.environ.get('WERKZEUG_RUN_MAIN') != 'true'):
        return None  # reloader parent: the child process serves requests
    with _WARM_LOCK:
        thread = _WARM_STATE['thread']
        if thread is None or not thread.is_alive():
            thread = threading.Thread(target=_warm_loop, args=(tuple(databases),),
                                      name='advanced-search-warm', daemon=True)
            thread.start()
            _WARM_STATE['thread'] = thread
        return thread
