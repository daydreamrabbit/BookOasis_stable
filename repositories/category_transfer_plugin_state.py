"""Rabbit settings 이관. DB 연결/commit/rollback/파일 삭제는 호출자의 책임이다.

copy_plugin_state(src_cursor, dst_cursor, id_map, library_id, target_id,
                  source_type, target_type, books, placeholder='?')
books는 원본 snapshot의 dict iterable이며 id_map에 포함된 도서가 모두 있어야 한다.
전체 snapshot도 허용한다. 도서의 series_name은 정규화하지 않는다.
양쪽 도서 ID 매핑의 정확성 및 lifecycle/플러그인 쓰기 직렬화는 호출자가 보장한다.
MariaDB는 FOR UPDATE를 사용하지만 신규 key 경합까지 대체하는 잠금은 아니다.

호출 순서: 도서 복사 -> copy -> destination commit 성공 ->
cleanup_plugin_state(source cursor, result['cleanup']) -> 같은 source transaction에서
도서 purge/commit. 모든 예외에서 해당 트랜잭션을 rollback한다. cleanup 계획은
JSON 직렬화 가능하며 재실행 가능하다. 목적지 commit 전에 cleanup하면 안 된다.
chunk 이관 시 대표 book_id가 아직 id_map에 없으면 deferred_keys를 반환하며 그
상태는 복사/삭제하지 않는다. 해당 대표 도서 chunk에서 반드시 다시 처리한다.

보존: 외부커버 v2, UCI, hold(빈 값 포함), 발행일/수동 비움, 사용자 별점,
수집이력의 signature/retry 시각, 외부링크 v2 및 legacy cover/link preferences.
legacy는 목적지 개별 v2로 승격하며 cover 파일 경로/내용은 변경하지 않는다.
관련작품 수동 관계는 cross-library 의미를 여기서 바꿀 수 없어 원본에 보존하고
warnings로 보고한다(재생성 캐시가 아님). 알 수 없는 settings는 복사/삭제하지 않는다.
Redis/프로세스 목록·표지 캐시는 이 helper 범위 밖이며 lifecycle이 무효화/재생성한다.
"""

import hashlib
import json


PREFIX = 'rabbit_plugins:'
COVER = PREFIX + 'external-cover:v2:'
UCI = PREFIX + 'metadata-uci:'
LINK = PREFIX + 'external-link:v2:'
LEGACY_COVER = PREFIX + 'external-cover-preferences:v1'
LEGACY_LINK = PREFIX + 'external-link-preferences:v1'


class PluginStateTransferConflict(ValueError):
    def __init__(self, reason, key):
        self.conflicts = [{'reason': reason, 'key': key}]
        super().__init__(f'플러그인 상태 이관 충돌: {reason} ({key})')


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _hash(value):
    # Rabbit key 생성의 기본 json.dumps 공백까지 동일하게 유지한다.
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _object(raw, key):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        raise PluginStateTransferConflict('invalid_json', key) from None
    if not isinstance(value, dict):
        raise PluginStateTransferConflict('expected_object', key)
    return value


def _equal(left, right):
    if left == right:
        return True
    try:
        # Formatting differences are harmless; scalar types must still agree.
        a, b = json.loads(left), json.loads(right)
        return _dump(a) == _dump(b) if not isinstance(a, dict) else (
            isinstance(b, dict) and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True))
    except (ValueError, TypeError):
        return False


def _dialect(placeholder):
    if placeholder not in ('?', '%s'):
        raise ValueError('지원하지 않는 SQL placeholder입니다.')
    return ' FOR UPDATE' if placeholder == '%s' else ''


def _settings(cursor, placeholder):
    cursor.execute('SELECT `key`, `value` FROM settings WHERE `key` LIKE '
                   + placeholder + _dialect(placeholder), (PREFIX + '%',))
    rows = cursor.fetchall()
    return {row['key'] if hasattr(row, 'keys') else row[0]:
            row['value'] if hasattr(row, 'keys') else row[1] for row in rows
            if str(row['key'] if hasattr(row, 'keys') else row[0]).startswith(PREFIX)}


def copy_plugin_state(src_cursor, dst_cursor, id_map, library_id, target_id,
                      source_type, target_type, books, placeholder='?'):
    """반환: copied_keys, existing_keys, deferred_keys, warnings, cleanup.

    cleanup = {'keys': [{'key', 'value'}],
               'legacy': [{'key', 'entries': {source_identity: original_value}}]}.
    동일한 대상 값은 유지하고 다른 대상 값은 쓰기 전에 예외로 보고한다.
    """
    _dialect(placeholder)
    if (source_type, target_type) not in (('general', 'adult'), ('adult', 'general')):
        raise ValueError('일반/성인 사이의 이관만 지원합니다.')
    if any(type(value) is not int or value <= 0
           for value in (library_id, target_id, *id_map.keys(), *id_map.values())):
        raise ValueError('ID는 양의 정수여야 합니다.')
    if len(set(id_map.values())) != len(id_map):
        raise ValueError('대상 도서 ID가 중복되었습니다.')
    result = dict(copied_keys=[], existing_keys=[], deferred_keys=[], warnings=[],
                  cleanup={'keys': [], 'legacy': []})
    if not id_map:
        return result
    snapshot = {book['id']: dict(book) for book in books}
    for book_id in id_map:
        if book_id not in snapshot or snapshot[book_id].get('library_id') != library_id:
            raise ValueError('원본 도서 snapshot 또는 라이브러리 정보가 일치하지 않습니다.')
    series = {str(snapshot[bid].get('series_name') or '') for bid in id_map}
    ids_by_text = {str(bid): bid for bid in id_map}
    src, dst = _settings(src_cursor, placeholder), _settings(dst_cursor, placeholder)
    planned, clean_keys, clean_legacy = {}, {}, {}

    def plan(key, value):
        if key in planned and not _equal(planned[key], value):
            raise PluginStateTransferConflict('ambiguous_source', key)
        if key in dst and not _equal(dst[key], value):
            raise PluginStateTransferConflict('target_value_differs', key)
        planned[key] = value

    def remap(raw, key, book_id=None):
        if raw == '':  # explicit cleared hold is durable user state too
            return raw
        value = _object(raw, key)
        if 'library_id' in value and str(value['library_id']) != str(library_id):
            raise PluginStateTransferConflict('source_library_mismatch', key)
        if 'library_id' in value:
            value['library_id'] = str(target_id) if isinstance(value['library_id'], str) else target_id
        if value.get('book_id') is not None:
            old_id = str(value['book_id'])
            matched = ids_by_text.get(old_id)
            if matched is None:
                result['deferred_keys'].append(key)
                return None
            if book_id is not None and matched != book_id:
                raise PluginStateTransferConflict('source_book_id_mismatch', key)
            if value.get('series_name') is not None and str(value['series_name']) != str(snapshot[matched].get('series_name') or ''):
                raise PluginStateTransferConflict('source_series_mismatch', key)
            value['book_id'] = str(id_map[matched]) if isinstance(value['book_id'], str) else id_map[matched]
        if 'db_type' in value:
            if value['db_type'] != source_type:
                raise PluginStateTransferConflict('source_db_mismatch', key)
            value['db_type'] = target_type
        if book_id is not None and value.get('file_path') is not None:
            if value['file_path'] != snapshot[book_id].get('file_path'):
                raise PluginStateTransferConflict('source_file_path_mismatch', key)
        return _dump(value)

    def copy_key(old, new, transform=None):
        if old not in src:
            return
        value = transform(src[old], old) if transform else src[old]
        if value is not None:
            plan(new, value)
            clean_keys[old] = src[old]

    legacy_covers = _object(src[LEGACY_COVER], LEGACY_COVER) if LEGACY_COVER in src else {}
    legacy_links = _object(src[LEGACY_LINK], LEGACY_LINK) if LEGACY_LINK in src else {}
    target_covers = None
    target_links = None
    for old_id, new_id in sorted(id_map.items()):
        old, new = COVER + str(old_id), COVER + str(new_id)
        raw = src.get(old, _dump(legacy_covers[str(old_id)]) if str(old_id) in legacy_covers else None)
        if raw is not None:
            value = remap(raw, old, old_id)
            if value is None:
                raise PluginStateTransferConflict('cover_book_id_unmapped', old)
            if new not in dst and LEGACY_COVER in dst:
                if target_covers is None:
                    target_covers = _object(dst[LEGACY_COVER], LEGACY_COVER)
                if str(new_id) in target_covers and not _equal(_dump(target_covers[str(new_id)]), value):
                    raise PluginStateTransferConflict('target_legacy_value_differs', new)
            plan(new, value)
            if old in src:
                clean_keys[old] = src[old]
        if str(old_id) in legacy_covers:
            clean_legacy.setdefault(LEGACY_COVER, {})[str(old_id)] = legacy_covers[str(old_id)]
        copy_key(UCI + str(old_id), UCI + str(new_id))

    for name in sorted(series):
        old_hash, new_hash = _hash([str(library_id), name]), _hash([str(target_id), name])
        for kind in ('metadata_hold:', 'publication_dates:'):
            copy_key(PREFIX + kind + old_hash, PREFIX + kind + new_hash, remap)
        copy_key(PREFIX + 'collection-history:v1:' + _hash([source_type, library_id, name.casefold()]),
                 PREFIX + 'collection-history:v1:' + _hash([target_type, target_id, name.casefold()]), remap)
        old_rating = PREFIX + 'adult_rating:' + _hash([library_id, name]) + ':'
        new_rating = PREFIX + 'adult_rating:' + _hash([target_id, name]) + ':'
        for key in src:
            if key.startswith(old_rating):
                copy_key(key, new_rating + key[len(old_rating):])
        identity, target_identity = f'{library_id}:{name}', f'{target_id}:{name}'
        old_link, new_link = LINK + hashlib.sha256(identity.encode()).hexdigest(), LINK + hashlib.sha256(target_identity.encode()).hexdigest()
        if old_link in src or identity in legacy_links:
            value = (_object(src[old_link], old_link) if old_link in src else
                     {'identity': identity, 'links': legacy_links[identity]})
            if value.get('identity') != identity or not isinstance(value.get('links'), str):
                raise PluginStateTransferConflict('source_link_identity_mismatch', old_link)
            value['identity'] = target_identity
            if new_link not in dst and LEGACY_LINK in dst:
                if target_links is None:
                    target_links = _object(dst[LEGACY_LINK], LEGACY_LINK)
                if target_identity in target_links and target_links[target_identity] != value['links']:
                    raise PluginStateTransferConflict('target_legacy_value_differs', new_link)
            plan(new_link, _dump(value))
            if old_link in src:
                clean_keys[old_link] = src[old_link]
        if identity in legacy_links:
            clean_legacy.setdefault(LEGACY_LINK, {})[identity] = legacy_links[identity]

    for key, raw in src.items():
        if key.startswith(PREFIX + 'related-work:v1:'):
            relation = _object(raw, key)
            if any(isinstance(node, list) and len(node) == 2 and node[0] == library_id
                   and str(node[1]) in series for node in relation.get('nodes', [])):
                result['warnings'].append({'reason': 'manual_relation_not_transferred', 'key': key})

    # Preflight finishes before the first write; never overwrite destination values.
    for key, value in sorted(planned.items()):
        if key in dst:
            result['existing_keys'].append(key)
        else:
            dst_cursor.execute('INSERT INTO settings (`key`, `value`) VALUES ('
                               + placeholder + ', ' + placeholder + ')', (key, value))
            result['copied_keys'].append(key)
    result['cleanup']['keys'] = [{'key': key, 'value': raw} for key, raw in sorted(clean_keys.items())]
    result['cleanup']['legacy'] = [{'key': key, 'entries': entries}
                                  for key, entries in sorted(clean_legacy.items())]
    result['deferred_keys'] = sorted(set(result['deferred_keys']))
    return result


def cleanup_plugin_state(src_cursor, cleanup, placeholder='?'):
    """목적지 commit 이후 source purge와 같은 트랜잭션에서만 호출한다.

    현재 원본 값이 달라지면 중단한다. legacy의 무관한 새 항목은 유지한다.
    반복 호출에서 이미 제거된 key/entry는 성공으로 취급한다. 예외 시 rollback 필수.
    """
    lock = _dialect(placeholder)
    changes = []
    for item in cleanup['keys']:
        key = item['key']
        src_cursor.execute('SELECT `value` FROM settings WHERE `key` = ' + placeholder + lock, (key,))
        row = src_cursor.fetchone()
        if row is None:
            continue
        raw = row['value'] if hasattr(row, 'keys') else row[0]
        if raw != item['value']:
            raise PluginStateTransferConflict('source_changed_before_cleanup', key)
        changes.append((key, raw, None))
    for item in cleanup['legacy']:
        key = item['key']
        src_cursor.execute('SELECT `value` FROM settings WHERE `key` = ' + placeholder + lock, (key,))
        row = src_cursor.fetchone()
        if row is None:
            continue
        raw = row['value'] if hasattr(row, 'keys') else row[0]
        current = _object(raw, key)
        changed = False
        for identity, expected in item['entries'].items():
            if identity not in current:
                continue
            if not _equal(_dump(current[identity]), _dump(expected)):
                raise PluginStateTransferConflict('source_changed_before_cleanup', key)
            del current[identity]
            changed = True
        if changed:
            changes.append((key, raw, _dump(current)))
    for key, raw, replacement in changes:
        # Binary comparison avoids MariaDB text-collation equality on changed JSON.
        comparison = '`value` IS NULL' if raw is None else (
            'BINARY `value` = BINARY %s' if placeholder == '%s' else '`value` = ? COLLATE BINARY')
        params = (key,) if raw is None else (key, raw)
        if replacement is None:
            src_cursor.execute('DELETE FROM settings WHERE `key` = ' + placeholder + ' AND ' + comparison, params)
        else:
            src_cursor.execute('UPDATE settings SET `value` = ' + placeholder
                               + ' WHERE `key` = ' + placeholder + ' AND ' + comparison,
                               (replacement, *params))
        if src_cursor.rowcount != 1:
            raise PluginStateTransferConflict('source_changed_before_cleanup', key)
    return len(changes)
