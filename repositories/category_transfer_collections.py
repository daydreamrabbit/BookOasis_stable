"""카테고리 이관 시 사용자 컬렉션의 도서·시리즈 멤버십을 복사한다.

트랜잭션 계약:
* 호출자는 source snapshot과 destination transaction을 열고 이관 작업을 직렬화한다.
  collections에는 (user_id, name) UNIQUE가 없어 동시 신규 생성은 지원하지 않는다.
* books를 먼저 복사한 뒤 {source_book_id: destination_book_id}를 전달한다.
* copy 함수는 commit/rollback, 소스 DELETE, 연결 종료를 절대로 하지 않는다.
* 반환 후 destination commit 성공을 확인하고 source_item_ids만 소스에서 삭제한다.
  source_series_items는 별도 정리 후보이며 source_item_ids에 포함되지 않는다.
  대상 commit 뒤 소스 books 삭제 후 cleanup_transferred_series_memberships로
  전체 소스 DB에 같은 series_name 책이 없는 후보만 정리한다. 소스 정리 실패 시
  같은 id_map으로 재시도할 수 있다. SQL 오류 시 destination 전체 rollback 필요.
* user_id는 일반/성인이 공유하는 동일 사용자 ID 공간이라는 전제이다. 사용자를
  생성하거나 재매핑하지 않는다. 별도 사용자 DB 간 이관에 사용하면 안 된다.
* columns_of(cursor, table)는 컬럼명 iterable을 반환한다. 생략하면 LIMIT 0으로
  조회하므로 SQLite PRAGMA나 MariaDB 전용 메타데이터 API가 필요 없다.

알 수 없는 collections 컬럼은 권한 정책으로 취급한다. 정책 스키마 차이, 기존
동명 중복 컬렉션, 정책 값 차이는 쓰기 전 CollectionTransferConflict로 보고한다.
대상 item 검증/신규 이름 collation 충돌은 쓰기 이후에도 발견할 수 있으므로
모든 예외에서 호출자가 대상 트랜잭션을 rollback해야 한다.
"""

import re


_COLLECTION_METADATA = frozenset((
    'description', 'color', 'cover_image', 'created_at', 'updated_at',
))
_COLLECTION_BASE = frozenset(('id', 'user_id', 'name'))
_ITEM_BASE = frozenset(('id', 'collection_id', 'book_id'))
_ITEM_METADATA = frozenset(('sort_order', 'created_at'))
_OTHER_TARGETS = frozenset(('series_name', 'audiobook_id', 'video_id'))


class CollectionTransferConflict(ValueError):
    """호출자는 rollback 후 이관을 중단하고 conflicts를 보고해야 한다."""

    def __init__(self, conflicts):
        self.conflicts = conflicts
        super().__init__('컬렉션 자동승계 충돌: ' + ', '.join(
            conflict['reason'] for conflict in conflicts))


def _rows(cursor):
    names = [column[0] for column in cursor.description]
    return [dict(row) if hasattr(row, 'keys') else dict(zip(names, row))
            for row in cursor.fetchall()]


def _columns(cursor, table, columns_of):
    if columns_of is not None:
        columns = set(columns_of(cursor, table))
    else:
        cursor.execute(f'SELECT * FROM `{table}` LIMIT 0')
        columns = {column[0] for column in cursor.description}
    if any(not isinstance(column, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', column)
           for column in columns):
        raise ValueError('지원하지 않는 컬렉션 컬럼명입니다.')
    return columns


def _insert(cursor, table, values, placeholder):
    columns = sorted(values)
    names = ', '.join(f'`{column}`' for column in columns)
    marks = ', '.join([placeholder] * len(columns))
    cursor.execute(f'INSERT INTO `{table}` ({names}) VALUES ({marks})',
                   tuple(values[column] for column in columns))
    return cursor.lastrowid


def copy_collection_memberships(src_cursor, dst_cursor, id_map, placeholder,
                                columns_of=None, locking=True):
    """복사 결과 dict: collection_id_map, source_item_ids, created_collections,
    copied_items, existing_items, warnings, source_series_items, created.
    source_item_ids는 확실한 book item만 포함한다. source_series_items는 복사에
    성공한 시리즈 item의 {id, collection_id, series_name} 목록이다. chunk 이후
    정리하거나 finalize까지 보관해야 한다 (소스 books 삭제 후 재발견 불가능).
    created는 이번 호출이 대상에 넣은 행이다: {'collections': [id를 포함한 값],
    'series_items': [값]}. 되돌린 사전 점검이 다음 페이지에 다시 넣는다.

    placeholder는 '?' 또는 '%s'. 양쪽 DB는 같은 dialect를 사용해야 한다.
    locking=False는 대상 행을 FOR UPDATE로 잠그지 않는다(늘 되돌리는 사전 점검용).
    기존 대상의 설명/색상/표지/시간은 유지하고 차이는 warnings로 보고한다.
    확장 item 컬럼은 의미를 모르면 손실 없이 이관할 수 없으므로 거부한다.
    """
    if placeholder not in ('?', '%s'):
        raise ValueError('지원하지 않는 SQL placeholder입니다.')
    if any(type(value) is not int or value <= 0
           for pair in id_map.items() for value in pair):
        raise ValueError('도서 ID 매핑은 양의 정수여야 합니다.')
    result = dict(collection_id_map={}, source_item_ids=[], source_series_items=[], created_collections=0,
                  copied_items=0, existing_items=0, warnings=[], created={'collections': [], 'series_items': []})
    if not id_map:
        return result

    schemas = [(_columns(cursor, 'collections', columns_of),
                _columns(cursor, 'collection_items', columns_of))
               for cursor in (src_cursor, dst_cursor)]
    for collections, items in schemas:
        if not _COLLECTION_BASE <= collections or not _ITEM_BASE <= items:
            raise CollectionTransferConflict([{'reason': 'required_columns_missing'}])
    src_col, src_item = schemas[0]
    dst_col, dst_item = schemas[1]
    policy = (src_col | dst_col) - _COLLECTION_BASE - _COLLECTION_METADATA
    if not policy <= src_col & dst_col:
        raise CollectionTransferConflict([{'reason': 'policy_schema_mismatch',
                                          'columns': sorted(policy - (src_col & dst_col))}])
    unknown_items = (src_item | dst_item) - _ITEM_BASE - _ITEM_METADATA - _OTHER_TARGETS
    if unknown_items:
        raise CollectionTransferConflict([{'reason': 'unknown_item_columns',
                                          'columns': sorted(unknown_items)}])

    # Small chunks respect SQLite bind limits. SELECT only; source is never mutated.
    memberships = []
    series_names = set()
    ids = sorted(id_map)
    if 'series_name' in src_item:
        if not {'id', 'series_name'} <= _columns(src_cursor, 'books', columns_of):
            raise CollectionTransferConflict([{'reason': 'source_books_series_columns_missing'}])
    for start in range(0, len(ids), 300):
        chunk = ids[start:start + 300]
        marks = ', '.join([placeholder] * len(chunk))
        src_cursor.execute(f'SELECT * FROM collection_items WHERE book_id IN ({marks}) '
                           'ORDER BY id', tuple(chunk))
        memberships.extend(_rows(src_cursor))
        if 'series_name' in src_item:
            src_cursor.execute(f'SELECT series_name FROM books WHERE id IN ({marks})', tuple(chunk))
            series_names.update(row['series_name'] for row in _rows(src_cursor)
                                if row['series_name'])
    ordered_series = sorted(series_names)
    for start in range(0, len(ordered_series), 300):
        chunk = ordered_series[start:start + 300]
        marks = ', '.join([placeholder] * len(chunk))
        src_cursor.execute('SELECT * FROM collection_items '
                           f'WHERE book_id IS NULL AND series_name IN ({marks}) ORDER BY id', tuple(chunk))
        # SQL collation may equate differently spelled names; match actual series exactly.
        memberships.extend(row for row in _rows(src_cursor) if row['series_name'] in series_names)
    if any(item['book_id'] is None for item in memberships) and 'series_name' not in dst_item:
        raise CollectionTransferConflict([{'reason': 'target_series_column_missing'}])

    plans, conflicts = {}, []
    lock = ' FOR UPDATE' if placeholder == '%s' and locking else ''
    # Resolve every policy conflict before the first destination write.
    for item in memberships:
        source_id = item['collection_id']
        other_targets = _OTHER_TARGETS if item['book_id'] is not None else _OTHER_TARGETS - {'series_name'}
        if any(item.get(column) is not None for column in other_targets):
            conflicts.append({'reason': 'mixed_item_targets', 'item_id': item['id']})
        if source_id in plans:
            continue
        src_cursor.execute(f'SELECT * FROM collections WHERE id = {placeholder}',
                           (source_id,))
        sources = _rows(src_cursor)
        if not sources or sources[0]['user_id'] is None or sources[0]['name'] is None:
            conflicts.append({'reason': 'invalid_source_collection', 'collection_id': source_id})
            continue
        source = sources[0]
        dst_cursor.execute('SELECT * FROM collections '
                           f'WHERE user_id = {placeholder} AND name = {placeholder}' + lock,
                           (source['user_id'], source['name']))
        candidates = _rows(dst_cursor)
        # MariaDB collation may equate different case/accent names. Do not merge them.
        if len(candidates) > 1 or any(row['name'] != source['name'] for row in candidates):
            conflicts.append({'reason': 'ambiguous_target_name', 'collection_id': source_id})
        elif candidates and any(candidates[0][column] != source[column] for column in policy):
            conflicts.append({'reason': 'policy_mismatch', 'collection_id': source_id,
                              'columns': sorted(column for column in policy
                                                if candidates[0][column] != source[column])})
        plans[source_id] = (source, candidates[0] if candidates else None)

    # Multiple source collections can also share owner/name. Detect their policies now.
    by_identity = {}
    for source_id, (source, target) in plans.items():
        identity = (source['user_id'], source['name'])
        previous = by_identity.setdefault(identity, source)
        if any(previous[column] != source[column] for column in policy):
            conflicts.append({'reason': 'source_policy_mismatch', 'collection_id': source_id})
    if conflicts:
        raise CollectionTransferConflict(conflicts)

    resolved = {}
    for source_id, (source, target) in plans.items():
        identity = (source['user_id'], source['name'])
        target = target or resolved.get(identity)
        if target is None:
            # An earlier INSERT may have introduced a collation-equivalent name.
            dst_cursor.execute('SELECT * FROM collections '
                               f'WHERE user_id = {placeholder} AND name = {placeholder}' + lock,
                               identity)
            if _rows(dst_cursor):
                raise CollectionTransferConflict([{'reason': 'target_name_changed',
                                                  'collection_id': source_id}])
            values = {column: source[column] for column in sorted(src_col & dst_col - {'id'})}
            target = dict(values, id=_insert(dst_cursor, 'collections', values, placeholder))
            result['created_collections'] += 1
            result['created']['collections'].append(dict(target))
        differing = sorted(column for column in _COLLECTION_METADATA & src_col & dst_col
                           if source[column] != target.get(column))
        omitted = sorted(_COLLECTION_METADATA & src_col - dst_col)
        if differing or omitted:
            result['warnings'].append({'collection_id': source_id,
                                       'preserved_target_metadata': differing,
                                       'omitted_source_metadata': omitted})
        resolved[identity] = target
        result['collection_id_map'][source_id] = target['id']

    for item in memberships:
        target_id = result['collection_id_map'][item['collection_id']]
        is_series = item['book_id'] is None
        key = 'series_name' if is_series else 'book_id'
        value = item['series_name'] if is_series else id_map[item['book_id']]
        dst_cursor.execute('SELECT * FROM collection_items '
                           f'WHERE collection_id = {placeholder} AND {key} = {placeholder}' + lock,
                           (target_id, value))
        existing = _rows(dst_cursor)
        incompatible = ({'book_id'} | _OTHER_TARGETS) - {key}
        if any(row[key] != value or any(row.get(column) is not None for column in incompatible)
               for row in existing):
            # Caller must rollback destination on ANY exception, including this late check.
            raise CollectionTransferConflict([{'reason': 'mixed_target_item',
                                              'collection_id': target_id, key: value}])
        if existing:
            result['existing_items'] += 1
        else:
            values = {'collection_id': target_id, key: value}
            values.update({column: item[column] for column in sorted(_ITEM_METADATA & src_item & dst_item)})
            _insert(dst_cursor, 'collection_items', values, placeholder)
            result['copied_items'] += 1
            if is_series:
                result['created']['series_items'].append(dict(values))
            omitted = sorted(_ITEM_METADATA & src_item - dst_item)
            if omitted:
                result['warnings'].append({'item_id': item['id'],
                                           'omitted_source_item_metadata': omitted})
        if is_series:
            result['source_series_items'].append({column: item[column]
                                                 for column in ('id', 'collection_id', 'series_name')})
        else:
            result['source_item_ids'].append(item['id'])
    return result


def cleanup_transferred_series_memberships(src_cursor, source_series_items, placeholder,
                                           *, destination_committed=False, columns_of=None):
    """대상 commit 및 소스 books 삭제 이후, 더 이상 책이 없는 시리즈 item만 삭제.

    copy 반환의 source_series_items를 그대로 전달한다. source transaction 안에서
    호출하고 commit은 호출자가 한다. 모든 카테고리/휴지통의 동명 책도 보존 근거다.
    destination_committed=True는 호출자가 대상 commit 성공을 확인했다는 명시적
    선언이며 이 함수가 타 연결 commit을 검증하지는 못한다. finalize 재시도는 멱등.
    반환: deleted_item_ids / retained_item_ids (이미 없는 후보는 양쪽에 미포함).
    """
    if placeholder not in ('?', '%s'):
        raise ValueError('지원하지 않는 SQL placeholder입니다.')
    if destination_committed is not True:
        raise ValueError('대상 commit 성공 확인 후에만 시리즈 멤버십을 정리할 수 있습니다.')
    candidates = list(source_series_items)
    for item in candidates:
        if (any(type(item.get(column)) is not int or item[column] <= 0
                for column in ('id', 'collection_id'))
                or not isinstance(item.get('series_name'), str) or not item['series_name']):
            raise ValueError('유효하지 않은 시리즈 멤버십 정리 후보입니다.')
    result = {'deleted_item_ids': [], 'retained_item_ids': []}
    if not candidates:
        return result
    item_columns = _columns(src_cursor, 'collection_items', columns_of)
    if not (_ITEM_BASE | {'series_name'}) <= item_columns:
        raise CollectionTransferConflict([{'reason': 'required_columns_missing'}])
    if not {'id', 'series_name'} <= _columns(src_cursor, 'books', columns_of):
        raise CollectionTransferConflict([{'reason': 'source_books_series_columns_missing'}])
    null_targets = ' AND '.join(f'`{column}` IS NULL' for column in
                               sorted(({'book_id'} | _OTHER_TARGETS - {'series_name'}) & item_columns))
    for item in {item['id']: item for item in candidates}.values():
        src_cursor.execute('SELECT * FROM collection_items '
                           f'WHERE id = {placeholder}' + (' FOR UPDATE' if placeholder == '%s' else ''),
                           (item['id'],))
        rows = _rows(src_cursor)
        if not rows:
            continue
        row = rows[0]
        if (any(row[column] != item[column] for column in ('collection_id', 'series_name'))
                or any(row.get(column) is not None
                       for column in {'book_id'} | (_OTHER_TARGETS - {'series_name'}))):
            result['retained_item_ids'].append(item['id'])
            continue
        # NOT EXISTS is evaluated in the DELETE itself: never delete based on a stale
        # earlier COUNT, and preserve homonyms anywhere in this source database.
        src_cursor.execute('DELETE FROM collection_items '
                           f'WHERE id = {placeholder} AND collection_id = {placeholder} '
                           f'AND series_name = {placeholder} AND {null_targets} '
                           'AND NOT EXISTS (SELECT 1 FROM books '
                           f'WHERE books.series_name = {placeholder})',
                           (item['id'], item['collection_id'], item['series_name'], item['series_name']))
        if src_cursor.rowcount:
            result['deleted_item_ids'].append(item['id'])
        else:
            src_cursor.execute('SELECT id FROM collection_items '
                               f'WHERE id = {placeholder} AND collection_id = {placeholder} '
                               f'AND series_name = {placeholder}',
                               (item['id'], item['collection_id'], item['series_name']))
            if _rows(src_cursor):
                result['retained_item_ids'].append(item['id'])
    return result
