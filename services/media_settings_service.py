"""Native metadata settings backed by the same per-media JSON as previous releases."""

import json
import re
from pathlib import Path
import sqlite3
import time

import database
from builtin_providers import RABBIT_PROVIDER_ID
from utils.db_engine import is_postgresql_mode
from utils.media_types import MEDIA_DB_TYPES, validate_media_db_type
from utils.provider_paths import provider_path

METADATA_FIELDS = (
    'title',
    'localized_series',
    'author',
    'cover_artist',
    'translator',
    'publisher',
    'summary',
    'genre',
    'tags',
    'release_date',
    'isbn',
    'link',
    'cover',
    'publication_status',
    'books_lv',
    'publication_start_date',
    'publication_end_date',
)


def _config_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in ('1', 'true', 'yes', 'on')


def _config_list(value, allowed):
    if isinstance(value, (list, tuple)):
        raw = value
    else:
        raw = str(value or '').replace(';', ',').split(',')
    result = []
    for item in raw:
        key = str(item or '').strip().casefold()
        if key in allowed and key not in result:
            result.append(key)
    return result


def _metadata_field_selection(config, requested=None, automatic=False):
    values = _config_list(requested or config.get('metadata_fields'), METADATA_FIELDS)
    if not values:
        values = list(METADATA_FIELDS)
    # Translator support predates the field selector checkbox, so existing
    # saved configurations do not contain it. Include it for those configs
    # until the settings UI has saved the selector schema marker. A user can
    # still opt out after saving the updated settings form.
    try:
        field_schema_version = int(config.get('metadata_fields_version') or 0)
    except (TypeError, ValueError):
        field_schema_version = 0
    if automatic and field_schema_version < 1 and 'translator' not in values:
        values.append('translator')
    if _config_bool(config.get('metadata_collect_cover'), True) and 'cover' not in values:
        values.append('cover')
    return values


LEGACY_CONFIG_SCHEMA = [
    {
        'key': 'support_summary_html',
        'label': 'ComicInfo 소개 이미지 표시',
        'type': 'checkbox',
        'default': True,
    },
    {'key': 'relation_graph_enabled', 'label': '관계도 표시', 'type': 'checkbox', 'default': True},
    {
        'key': 'relation_graph_mobile_enabled',
        'label': '모바일에서 관계도 표시',
        'type': 'checkbox',
        'default': True,
    },
    {
        'key': 'recommendation_graph_enabled',
        'label': '추천 관계도 표시',
        'type': 'checkbox',
        'default': True,
    },
    {
        'key': 'relation_graph_motion_enabled',
        'label': '관계도 움직임 효과',
        'type': 'checkbox',
        'default': True,
    },
    {'key': 'metadata_auto_library_scope', 'label': '자동 수집 대상 서재', 'type': 'text', 'default': ''},
    {'key': 'series_db_path', 'label': 'Series.db 경로', 'type': 'text', 'default': ''},
    {
        'key': 'series_auto_update_enabled',
        'label': 'Series DB 매일 자동 갱신',
        'type': 'checkbox',
        'default': True,
    },
    {'key': 'exclude_tags', 'label': '제외할 태그', 'type': 'text', 'default': ''},
    {'key': 'exclude_genres', 'label': '제외할 장르', 'type': 'text', 'default': ''},
    {
        'key': 'metadata_deferred_minutes',
        'label': '자동 재시도 / 동일 작품 대기 시간 (분)',
        'type': 'number',
        'default': 0,
    },
    {
        'key': 'metadata_auto_enabled',
        'label': '메타데이터 자동 수집',
        'type': 'checkbox',
        'default': False,
    },
    {
        'key': 'novelpia_author_search_url',
        'label': '노벨피아 작가 보조 검색 URL (선택)',
        'type': 'text',
        'default': '',
    },
    {
        'key': 'metadata_sources',
        'label': '메타데이터 제공처 우선순위',
        'type': 'text',
        'default': 'series_db,ridi,naver,naver_webtoon,kyobo,yes24,kakaopage,kakao_webtoon,munpia,novelpia',
    },
    {'key': 'yes24_api_key', 'label': '예스24 Open API 키', 'type': 'password', 'default': ''},
    {
        'key': 'metadata_fields',
        'label': '자동으로 가져올 필드',
        'type': 'text',
        'default': 'title,localized_series,author,cover_artist,translator,publisher,genre,tags,release_date,isbn,link,cover',
    },
    {'key': 'metadata_genre_map', 'label': '장르 변환', 'type': 'text', 'default': ''},
    {'key': 'metadata_publisher_map', 'label': '출판사 변환', 'type': 'text', 'default': ''},
    {
        'key': 'metadata_search_remove_keywords',
        'label': '검색에서 제거할 키워드',
        'type': 'text',
        'default': '',
    },
    {
        'key': 'metadata_search_keep_keywords',
        'label': '검색에서 특별제외할 키워드',
        'type': 'text',
        'default': '',
    },
    {
        'key': 'metadata_collect_cover',
        'label': '웹툰 표지 가져오기',
        'type': 'checkbox',
        'default': True,
    },
    {
        'key': 'metadata_cover_kinds',
        'label': '표지를 가져올 자료 유형',
        'type': 'text',
        'default': 'manga,novel,webnovel,manhwa,unspecified',
    },
    {
        'key': 'metadata_manual_overwrite',
        'label': '수동 메타데이터 적용 시 기존 값 덮어쓰기',
        'type': 'checkbox',
        'default': False,
    },
    {
        'key': 'metadata_overwrite',
        'label': '기존 메타데이터 덮어쓰기',
        'type': 'checkbox',
        'default': False,
    },
    {
        'key': 'metadata_overwrite_kinds',
        'label': '기존 메타데이터 덮어쓰기 자료 유형',
        'type': 'text',
        'default': '',
    },
    {
        'key': 'metadata_cover_overwrite',
        'label': '기존 표지 덮어쓰기',
        'type': 'checkbox',
        'default': False,
    },
    {
        'key': 'metadata_cover_overwrite_kinds',
        'label': '기존 표지 덮어쓰기 자료 유형',
        'type': 'text',
        'default': '',
    },
    {
        'key': 'metadata_kind_defaults_version',
        'label': '자료 유형 기본값 버전',
        'type': 'text',
        'default': '0',
    },
]


_FIELD_TYPES = {f['key']: f['type'] for f in LEGACY_CONFIG_SCHEMA}
_FIELD_TYPES.update(
    metadata_fields_version='text',
    home_library_sections='sections',
    home_adult_library_sections='sections',
)
_DEFAULTS = {f['key']: f['default'] for f in LEGACY_CONFIG_SCHEMA}
_DEFAULTS.update(metadata_fields_version='0', home_library_sections=[], home_adult_library_sections=[])
_CONFIG = 'PLUGIN_CONFIG_' + RABBIT_PROVIDER_ID
_ENABLED = 'PLUGIN_ENABLED_' + RABBIT_PROVIDER_ID
_YES24_CLEARED = 'INTEGRATED_METADATA_YES24_CLEARED'
_RENDERERS = {kind: 'DETAIL_VIEW_PROVIDER_' + kind.upper() for kind in MEDIA_DB_TYPES}
_GLOBAL_KEYS = (_CONFIG, _ENABLED, *_RENDERERS.values())
_CSV_FIELDS = {
    'metadata_fields',
    'metadata_sources',
    'metadata_cover_kinds',
    'metadata_overwrite_kinds',
    'metadata_cover_overwrite_kinds',
}


class InvalidMediaSettings(ValueError):
    """A stable rejection reason with the original message for legacy clients."""

    def __init__(self, reason, legacy_message, *, field=None):
        super().__init__(legacy_message)
        self.reason = reason
        self.field = field


def _validate_settings_kind(kind):
    try:
        validate_media_db_type(kind)
    except ValueError as error:
        raise InvalidMediaSettings('type_invalid', str(error)) from error


class StoredSettingsError(Exception):
    """The previous settings cannot be edited safely."""


def enabled_from_settings(rows, legacy_directory=None):
    if _ENABLED in rows:
        return rows[_ENABLED] == '1'
    if _CONFIG in rows or any(rows.get(key) == RABBIT_PROVIDER_ID for key in _RENDERERS.values()):
        return True
    # A mounted legacy installation was implicitly active before the integration.
    root = Path(__file__).resolve().parents[1] / 'plugins' / 'metadata'
    try:
        package = (
            Path(legacy_directory())
            if legacy_directory is not None
            else provider_path(root, RABBIT_PROVIDER_ID)
        )
        return provider_path(package.parent, package.name + '.py').is_file() or any(
            provider_path(package, name).is_file()
            for name in (RABBIT_PROVIDER_ID + '.py', 'provider.py', '__init__.py')
        )
    except ValueError:
        return False


def _select(cur, kind, lock=False):
    keys = _GLOBAL_KEYS if kind == 'general' else (_CONFIG, _YES24_CLEARED)
    query = (
        'SELECT `key`, `value` FROM settings WHERE `key` IN ('
        + ','.join('?' for _ in keys)
        + ') ORDER BY `key`'
    )
    if lock and database.is_mariadb_mode():
        query += ' FOR UPDATE'
    cur.execute(query, keys)
    return {row['key']: row['value'] for row in cur.fetchall()}


def _read(kind):
    if is_postgresql_mode():
        from repositories.catalog.settings_repository import SettingsRepository

        return SettingsRepository.get_values(_GLOBAL_KEYS) if kind == 'general' else {}
    with database.connection(kind) as conn:
        return _select(conn.cursor(), kind)


def _config(rows):
    if _CONFIG not in rows:
        return {}
    try:
        data = json.loads(rows[_CONFIG])
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    raise StoredSettingsError('기존 설정 JSON을 읽을 수 없어 보존했습니다.')


def _value(key, value, *, from_store=False):
    kind = _FIELD_TYPES[key]
    if kind == 'checkbox':
        if isinstance(value, bool):
            return value
        if from_store:
            return _config_bool(value, _DEFAULTS[key])
    elif kind == 'number':
        if (
            from_store
            and isinstance(value, str)
            and value.isascii()
            and value.isdecimal()
            and len(value) <= 5
        ):
            value = int(value)
        if type(value) is int and 0 <= value <= 10080:
            return value
    elif kind == 'sections':
        if from_store and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        if isinstance(value, list):
            sections = []
            seen = set()
            for item in value:
                if not isinstance(item, dict):
                    break
                lid = str(item.get('library_id', ''))
                limit = item.get('limit', 5)
                if from_store and isinstance(limit, str) and limit.isdecimal() and len(limit) < 3:
                    limit = int(limit)
                if not (
                    lid.isascii()
                    and lid.isdecimal()
                    and len(lid) <= 19
                    and 0 < int(lid) <= 2**63 - 1
                    and type(limit) is int
                    and 1 <= limit <= 20
                    and int(lid) not in seen
                ):
                    break
                seen.add(int(lid))
                sections.append({'library_id': str(int(lid)), 'limit': limit})
            else:
                return sections
    elif isinstance(value, str):
        return value
    elif (
        from_store
        and key in _CSV_FIELDS
        and isinstance(value, list)
        and all(isinstance(v, str) for v in value)
    ):
        return ','.join(value)
    elif (
        from_store
        and key in ('metadata_kind_defaults_version', 'metadata_fields_version')
        and type(value) is int
    ):
        return str(value)
    if from_store:
        return _DEFAULTS[key]
    raise InvalidMediaSettings('field_invalid', f'설정 형식을 확인하세요 ({key}).', field=key)


MEDIA_KIND_PATTERN = re.compile(r'^[a-z][a-z0-9_-]{0,23}$')


def selected_media_kinds(config, key):
    """None means all current and future library kinds; an explicitly empty list means none."""
    if key not in config:
        return None
    raw = config[key]
    values = raw if isinstance(raw, (list, tuple)) else str(raw or '').replace(';', ',').split(',')
    codes = list(
        dict.fromkeys(
            code
            for value in values
            if MEDIA_KIND_PATTERN.fullmatch(code := str(value or '').strip().lower())
        )
    )
    try:
        version = int(config.get('metadata_kind_defaults_version') or 0)
    except (TypeError, ValueError):
        version = 0
    if version < 1 and 'novel' in codes and 'webnovel' not in codes:
        codes.append('webnovel')
    return codes


def _renderer(value):
    if not value or value == 'core':
        return 'classic'
    return 'integrated' if value == RABBIT_PROVIDER_ID else 'extension:' + value


def _effective_config(kind, shared, scoped):
    shared_config = _config(shared)
    if kind == 'general':
        return shared_config
    config = {**shared_config, **_config(scoped)}
    if (
        not str(config.get('yes24_api_key') or '').strip()
        and scoped.get(_YES24_CLEARED) != '1'
        and shared_config.get('yes24_api_key')
    ):
        # Older forms saved a blank local password to mean "use the shared credential".
        config['yes24_api_key'] = shared_config['yes24_api_key']
    return config


def _public(kind, shared, scoped):
    local = _config(scoped)
    merged = _effective_config(kind, shared, scoped)
    values = {
        key: _value(key, merged.get(key, _DEFAULTS[key]), from_store=True)
        for key, field_type in _FIELD_TYPES.items()
        if field_type != 'password'
    }
    values['metadata_fields'] = ','.join(_metadata_field_selection(merged, automatic=True))
    shared_config = _config(shared)
    origins = {
        key: kind if key in local else 'general' if key in shared_config else 'default'
        for key in _FIELD_TYPES
    }
    if (
        kind != 'general'
        and 'yes24_api_key' in local
        and not str(local['yes24_api_key'] or '').strip()
        and scoped.get(_YES24_CLEARED) != '1'
        and str(merged.get('yes24_api_key') or '').strip()
    ):
        origins['yes24_api_key'] = 'general'
    # Older databases used the metadata overwrite controls for cover replacement, too.
    if 'metadata_cover_overwrite' not in merged:
        values['metadata_cover_overwrite'] = values['metadata_overwrite']
        origins['metadata_cover_overwrite'] = origins['metadata_overwrite']
    selections = {}
    for key in ('metadata_cover_kinds', 'metadata_overwrite_kinds', 'metadata_cover_overwrite_kinds'):
        source = key
        if key == 'metadata_cover_overwrite_kinds' and key not in merged:
            source = 'metadata_overwrite_kinds'
            origins[key] = origins[source]
        codes = selected_media_kinds(merged, source)
        if key == 'metadata_cover_overwrite_kinds' and 'metadata_cover_overwrite' not in merged:
            # Without its own master switch the old runtime passes the per-kind metadata overwrite
            # result to cover replacement, so an explicit cover list is additionally intersected.
            metadata_codes = selected_media_kinds(merged, 'metadata_overwrite_kinds')
            if metadata_codes is not None and codes is not None:
                codes = [code for code in codes if code in metadata_codes]
        selections[key] = {'all': codes is None, 'codes': codes or []}
        values[key] = ','.join(codes or [])
    return {
        'success': True,
        'type': kind,
        'enabled': enabled_from_settings(shared),
        'detail_renderers': {media: _renderer(shared.get(key)) for media, key in _RENDERERS.items()},
        'settings': values,
        'origins': origins,
        'kind_selections': selections,
        'overrides': sorted(set(local).intersection(_FIELD_TYPES)),
        'secrets': {
            key: {'configured': bool(str(merged.get(key) or '').strip())}
            for key, field_type in _FIELD_TYPES.items()
            if field_type == 'password'
        },
    }


def _store(cur, key, value):
    if database.is_mariadb_mode():
        cur.execute(
            'INSERT INTO settings (`key`,`value`) VALUES (?,?) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)',
            (key, value),
        )
    else:
        cur.execute(
            'INSERT INTO settings (`key`,`value`) VALUES (?,?) ON CONFLICT(`key`) DO UPDATE SET `value`=excluded.`value`,updated_at=CURRENT_TIMESTAMP',
            (key, value),
        )


def _transient(error):
    if isinstance(error, sqlite3.OperationalError):
        return database.is_sqlite_busy_error(error)
    return bool(error.args) and error.args[0] in (1205, 1213)


_POSTGRESQL_SEARCH_SETTINGS = frozenset({'exclude_genres', 'exclude_tags'})


def _postgresql_metadata_settings(kind, shared):
    response = _public(kind, shared, shared if kind == 'general' else {})
    return {**response, 'enabled': False,
            'writable_settings': sorted(_POSTGRESQL_SEARCH_SETTINGS) if kind == 'general' else []}


def _patch_postgresql_metadata_settings(kind, updates, inherit, enabled, renderers):
    from psycopg.types.json import Jsonb
    from repositories.catalog.connection import connection

    if (kind != 'general' or enabled is not None or renderers
            or set(updates).union(inherit) - _POSTGRESQL_SEARCH_SETTINGS):
        raise InvalidMediaSettings('postgresql_unavailable', 'This metadata operation is unavailable on PostgreSQL.')
    with connection() as conn:
        # Lock even before the first definition exists, to merge concurrent partial updates.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(b"KiwikiMS", "big"),))
        rows = conn.execute("""
            SELECT setting_key, value #>> '{}' AS value FROM settings WHERE setting_key = ANY(%s)
        """, (list(_GLOBAL_KEYS),)).fetchall()
        stored = {row['setting_key']: row['value'] for row in rows}
        previous = _config(stored)
        revised = {**previous, **updates}
        for key in inherit:
            revised.pop(key, None)
        if revised != previous:
            encoded = json.dumps(revised, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if len(encoded.encode('utf-8')) > 65535:
                raise InvalidMediaSettings('stored_size_exceeded', '설정이 저장 가능한 크기를 넘었습니다.')
            conn.execute("""
                INSERT INTO settings (setting_key, value) VALUES (%s, %s)
                ON CONFLICT (setting_key) DO UPDATE SET value = EXCLUDED.value, updated_at = clock_timestamp()
            """, (_CONFIG, Jsonb(encoded)))
            stored[_CONFIG] = encoded
        return _postgresql_metadata_settings(kind, stored)


class MediaSettingsService:
    @staticmethod
    def is_enabled():
        return enabled_from_settings(_read('general'))

    @staticmethod
    def get_effective_config(kind):
        validate_media_db_type(kind)
        shared = _read('general')
        return _effective_config(kind, shared, shared if kind == 'general' else _read(kind))

    @staticmethod
    def get(kind):
        _validate_settings_kind(kind)
        shared = _read('general')
        if is_postgresql_mode():
            return _postgresql_metadata_settings(kind, shared)
        return _public(kind, shared, shared if kind == 'general' else _read(kind))

    @classmethod
    def patch(cls, kind, body, *, legacy=False):
        _validate_settings_kind(kind)
        if not isinstance(body, dict) or set(body) - {
            'settings',
            'inherit',
            'enabled',
            'detail_renderers',
        }:
            raise InvalidMediaSettings('request_unsupported', '지원하지 않는 설정 요청입니다.')
        updates = body.get('settings', {})
        inherit = body.get('inherit', [])
        renderers = body.get('detail_renderers', {})
        if (
            not isinstance(updates, dict)
            or not isinstance(inherit, list)
            or not isinstance(renderers, dict)
        ):
            raise InvalidMediaSettings('request_invalid', '설정 요청의 형식을 확인하세요.')
        if kind != 'general' and ('enabled' in body or 'detail_renderers' in body):
            raise InvalidMediaSettings('scope_invalid', '전체 기능과 상세 보기 선택은 general에서 변경하세요.')
        if 'enabled' in body and not isinstance(body['enabled'], bool):
            raise InvalidMediaSettings('enabled_invalid', 'enabled는 참 또는 거짓이어야 합니다.')
        if any(not isinstance(k, str) or k not in _FIELD_TYPES or k in updates for k in inherit):
            raise InvalidMediaSettings('inherit_invalid', '상속할 필드가 올바르지 않습니다.')
        if not legacy and not set(updates).issubset(_FIELD_TYPES):
            raise InvalidMediaSettings('field_unsupported', '지원하지 않는 설정 필드입니다.')
        if not set(renderers).issubset(_RENDERERS) or any(
            not isinstance(v, str) for v in renderers.values()
        ):
            raise InvalidMediaSettings('renderer_invalid', '상세 보기 선택이 올바르지 않습니다.')
        if legacy:
            # Older full-form clients also submit empty password inputs on unrelated saves.
            updates = {
                k: v
                for k, v in updates.items()
                if not (_FIELD_TYPES.get(k) == 'password' and (v is None or isinstance(v, str) and not v.strip()))
            }
        else:
            updates = {key: _value(key, value) for key, value in updates.items()}
        if is_postgresql_mode():
            return _patch_postgresql_metadata_settings(kind, updates, inherit, body.get('enabled'), renderers)
        return cls._write_with_retry(kind, updates, inherit, body.get('enabled'), renderers)

    @classmethod
    def publish_series_path(cls, expected_configured_path, new_path, *, require_schedule):
        if not isinstance(new_path, str) or not new_path.strip():
            raise InvalidMediaSettings('series_path_required', 'Series DB 경로를 입력하세요.')
        expected = str(expected_configured_path or '').strip()

        def may_publish(rows, config):
            return (
                enabled_from_settings(rows)
                and str(config.get('series_db_path') or '').strip() == expected
                and (
                    not require_schedule or _config_bool(config.get('series_auto_update_enabled'), True)
                )
            )

        return cls._write_with_retry('general', {'series_db_path': new_path}, [], None, {}, may_publish)

    @classmethod
    def _write_with_retry(cls, kind, updates, inherit, enabled, renderers, guard=None):
        # Both old and new clients enter this same transactional merge. An absent
        # MariaDB row can initially gap-lock two writers; retry a rolled-back transaction.
        for attempt in range(3):
            try:
                return cls._write(kind, updates, inherit, enabled, renderers, guard)
            except Exception as error:
                if attempt == 2 or not _transient(error):
                    raise
                time.sleep(0.02 * (attempt + 1))

    @staticmethod
    def _write(kind, updates, inherit, enabled, renderers, guard):
        shared = _read('general') if kind != 'general' else None
        conn = database.get_connection(kind)
        try:
            cur = conn.cursor()
            if not database.is_mariadb_mode():
                cur.execute('BEGIN IMMEDIATE')
            scoped = _select(cur, kind, lock=True)
            if shared is None:
                shared = scoped
            previous = _config(scoped)
            if guard is not None and not guard(scoped, previous):
                conn.rollback()
                return False
            config = {**previous, **updates}
            for key in inherit:
                config.pop(key, None)
            changes = {}
            if config != previous:
                try:
                    encoded = json.dumps(
                        config, ensure_ascii=False, allow_nan=False, separators=(',', ':')
                    )
                    size = len(encoded.encode('utf-8'))
                except (TypeError, ValueError, UnicodeError):
                    raise InvalidMediaSettings('stored_encoding_invalid', '설정 JSON 형식이 올바르지 않습니다.') from None
                if size > 65535:
                    raise InvalidMediaSettings('stored_size_exceeded', '설정이 저장 가능한 크기를 넘었습니다.')
                changes[_CONFIG] = encoded
            if enabled is not None:
                changes[_ENABLED] = '1' if enabled else '0'
            for media, choice in renderers.items():
                key = _RENDERERS[media]
                if choice == 'integrated':
                    changes[key] = RABBIT_PROVIDER_ID
                elif choice == 'classic':
                    changes[key] = 'core'
                elif not choice.startswith('extension:') or choice != _renderer(scoped.get(key)):
                    raise InvalidMediaSettings(
                        'renderer_unavailable', '기존에 선택한 확장 또는 내장 상세 보기를 선택하세요.'
                    )
            if kind == 'general' and changes and enabled is None and _ENABLED not in scoped:
                was_enabled = enabled_from_settings(scoped)
                if enabled_from_settings({**scoped, **changes}) != was_enabled:
                    changes[_ENABLED] = '1' if was_enabled else '0'
            if kind != 'general' and ('yes24_api_key' in updates or 'yes24_api_key' in inherit):
                if 'yes24_api_key' in updates and not str(updates['yes24_api_key'] or '').strip():
                    changes[_YES24_CLEARED] = '1'
                elif _YES24_CLEARED in scoped:
                    cur.execute('DELETE FROM settings WHERE `key`=?', (_YES24_CLEARED,))
                    scoped.pop(_YES24_CLEARED)
            for key, value in changes.items():
                if scoped.get(key) != value:
                    _store(cur, key, value)
                    scoped[key] = value
            response = True if guard is not None else _public(kind, shared, scoped)
            conn.commit()
            return response
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
