# -*- coding: utf-8 -*-
import json
import re
import os
import shutil
import tempfile
from pathlib import Path
import ast
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from builtin_providers import BUNDLED_READING_PROVIDERS, RABBIT_PROVIDER_ID, superseded_feature
from utils import file_lock
from utils.http_errors import failure_details
from utils.i18n import _t
from utils.media_types import validate_media_db_type
from services.media_settings_service import InvalidMediaSettings, MediaSettingsService, StoredSettingsError, enabled_from_settings
from utils.provider_paths import provider_path, validate_provider_id


# Exact manifests distributed before packaged sample updates were available.
_LEGACY_SAMPLE_ORIGINS = {
    "book_rating": "https://raw.githubusercontent.com/leeyj/BookOasis_stable/main/sample_plugins/metadata/book_rating",
    "reading_mate": "https://raw.githubusercontent.com/leeyj/BookOasis_stable/main/sample_plugins/metadata/reading_mate",
    "reading_review": "https://raw.githubusercontent.com/leeyj/BookOasis/main/plugins/metadata/reading_review",
    "spotify_mood": "https://raw.githubusercontent.com/leeyj/BookOasis_stable/main/sample_plugins/metadata/spotify_mood",
    "stats_dashboard": "https://raw.githubusercontent.com/leeyj/BookOasis_stable/main/plugins/metadata/stats_dashboard",
}


class SampleUpdateValidationError(ValueError):
    """A checked manifest or version prevents updating this sample."""


class PluginService:
    @classmethod
    def is_rabbit_enabled(cls, settings):
        return enabled_from_settings(settings, lambda: cls._get_plugin_dir(RABBIT_PROVIDER_ID))

    @staticmethod
    def _parse_version_tokens(version):
        raw = str(version or '').strip()
        if raw.startswith('v') or raw.startswith('V'):
            raw = raw[1:]

        # Accept plain SemVer core (major.minor.patch) with optional pre-release/build suffix.
        match = re.match(r'^(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$', raw)
        if not match:
            return None

        try:
            return tuple(int(match.group(i)) for i in (1, 2, 3))
        except ValueError:
            return None

    @classmethod
    def compare_versions(cls, left, right):
        """Return -1 if left < right, 0 if equal, 1 if left > right (SemVer core only)."""
        l = cls._parse_version_tokens(left)
        r = cls._parse_version_tokens(right)
        if l is None or r is None:
            raise SampleUpdateValidationError('Invalid version format. Expected SemVer core: MAJOR.MINOR.PATCH')

        if l < r:
            return -1
        if l > r:
            return 1
        return 0

    @classmethod
    def can_update_to_github_version(cls, current_version, github_version):
        """Allow update only when current_version < github_version."""
        cmp_result = cls.compare_versions(current_version, github_version)
        if cmp_result >= 0:
            return False, 'Update blocked: current version is not lower than github version'
        return True, None

    @staticmethod
    def _parse_plugin_version_text(version_text, key_hint='plugin version'):
        """Accepts policy key first, then legacy fallback key names."""
        if not isinstance(version_text, str):
            return None

        safe_key = re.escape(str(key_hint or 'plugin version'))
        patterns = [rf'"{safe_key}"\s*:\s*"([^"]+)"']
        if key_hint != 'plugin version':
            patterns.append(r'"plugin version"\s*:\s*"([^"]+)"')
        patterns.append(r'"plugin_version"\s*:\s*"([^"]+)"')
        for pattern in patterns:
            match = re.search(pattern, version_text)
            if match:
                return match.group(1).strip()
        plain_version = version_text.strip()
        if PluginService._parse_version_tokens(plain_version):
            return plain_version
        return None

    @classmethod
    def _fetch_text(cls, url, timeout=8):
        req = Request(url, headers={'User-Agent': 'Kiwiki/1.0'})
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode('utf-8', errors='replace')

    @classmethod
    def _get_plugin_dir(cls, plugin_id):
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return str(provider_path(os.path.join(base_dir, 'plugins', 'metadata'), validate_provider_id(plugin_id)))

    @classmethod
    def _get_sample_plugin_dir(cls, plugin_id):
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return str(provider_path(os.path.join(base_dir, 'sample_plugins', 'metadata'), validate_provider_id(plugin_id)))

    @classmethod
    def _introspect_sample_plugin(cls, plugin_id, plugin_dir):
        """Read a sample's catalog label without importing its optional dependencies or code."""
        display = {'id': plugin_id, 'name': plugin_id}
        from services.metadata_factory import MetadataFactory
        for filename in (f'{plugin_id}.py', 'provider.py'):
            source = provider_path(plugin_dir, filename)
            if not source.is_file():
                continue
            try:
                tree = ast.parse(source.read_bytes(), filename=str(source))
            except (OSError, SyntaxError, ValueError):
                return display
            classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
            expected = MetadataFactory._build_expected_class_names(plugin_id)
            target = next((classes[name] for name in expected if name in classes), None)
            if target is None:
                target = next((node for node in classes.values() if any(
                    isinstance(base, ast.Name) and base.id == 'BaseMetadataProvider'
                    for base in node.bases)), None)
            if target is not None:
                for stmt in target.body:
                    if isinstance(stmt, ast.Assign):
                        targets = stmt.targets
                    elif isinstance(stmt, ast.AnnAssign):
                        targets = [stmt.target]
                    else:
                        continue
                    if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                        for key in targets:
                            if isinstance(key, ast.Name) and key.id in display and stmt.value.value:
                                display[key.id] = stmt.value.value
            break
        return display

    @classmethod
    def list_sample_plugins(cls):
        """sample_plugins/metadata/ 하위 폴더를 스캔해 설치 가능한 샘플 플러그인 목록을 반환합니다."""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        samples_root = os.path.join(base_dir, 'sample_plugins', 'metadata')
        if not os.path.isdir(samples_root):
            return []

        results = []
        for name in sorted(os.listdir(samples_root)):
            if name.startswith('__') or name.casefold() in {RABBIT_PROVIDER_ID, *BUNDLED_READING_PROVIDERS} or superseded_feature(name):
                continue
            try:
                plugin_dir = cls._get_sample_plugin_dir(name)
                if not os.path.isdir(plugin_dir):
                    continue
                info = cls._introspect_sample_plugin(name, plugin_dir)
                installed = os.path.isdir(cls._get_plugin_dir(name))
            except ValueError:
                continue
            results.append({
                'id': name,
                'name': info.get('name') or name,
                'installed': installed,
            })
        return results

    @classmethod
    def install_from_sample(cls, plugin_id):
        """Publish a local sample only after its complete tree has been copied."""
        try:
            validate_provider_id(plugin_id)
        except ValueError:
            return False, {'error': _t('api.plugin_request.invalid_id'), 'error_code': 'plugin_id_invalid'}
        if plugin_id.casefold() == RABBIT_PROVIDER_ID:
            return False, {'error': _t('api.plugin_request.builtin_install'), 'error_code': 'builtin_plugin', 'builtin': True}
        if superseded_feature(plugin_id):
            return False, {'error': _t('api.plugin_request.builtin_feature'), 'error_code': 'builtin_feature',
                           'builtin': True, 'feature': superseded_feature(plugin_id)}

        source_dir = cls._get_sample_plugin_dir(plugin_id)
        if not os.path.isdir(source_dir):
            return False, {'error': _t('api.plugin_request.sample_missing'), 'error_code': 'sample_not_found'}

        dest_dir = Path(cls._get_plugin_dir(plugin_id))
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        lock_path = provider_path(dest_dir.parent, f'.bookoasis-sample-{plugin_id}.lock')

        def validate_tree(directory, ancestors):
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        target = provider_path(source_dir, os.path.relpath(entry.path, source_dir))
                    except ValueError as error:
                        raise SampleUpdateValidationError('Invalid path in sample plugin') from error
                    if entry.is_dir():
                        if target in ancestors:
                            raise SampleUpdateValidationError('Sample plugin contains a directory cycle')
                        validate_tree(target, ancestors | {target})

        with lock_path.open('a+b') as lock:
            file_lock.flock(lock, file_lock.LOCK_EX)
            if dest_dir.exists():
                return False, {'error': _t('api.plugin_request.sample_exists'), 'error_code': 'sample_already_installed'}
            validate_tree(source_dir, {Path(source_dir).resolve()})
            with tempfile.TemporaryDirectory(dir=dest_dir.parent, prefix='.bookoasis-sample-') as staging:
                package = Path(staging) / 'bundle'
                shutil.copytree(source_dir, package)
                os.replace(package, dest_dir)

        return True, {
            'message': _t('api.plugin_request.sample_installed', plugin_id=plugin_id),
            'plugin_id': plugin_id,
            'reload': cls._reload_sample(plugin_id, 'api.plugin_request.install_reload_failed'),
        }

    @classmethod
    def _read_local_plugin_version(cls, plugin_id, version_file='VERSION', version_key='plugin version'):
        version_path = provider_path(cls._get_plugin_dir(plugin_id), version_file)
        if not os.path.isfile(version_path):
            raise SampleUpdateValidationError(f'Local VERSION file not found for plugin: {plugin_id}')

        with open(version_path, 'r', encoding='utf-8') as f:
            version_text = f.read()

        local_ver = cls._parse_plugin_version_text(version_text, key_hint=version_key)
        if not local_ver:
            raise SampleUpdateValidationError(f'Local plugin VERSION must include "{version_key}"')
        return local_ver

    @classmethod
    def _fetch_remote_plugin_version(cls, raw_base_url, version_file='VERSION', version_key='plugin version'):
        version_url = f"{str(raw_base_url).rstrip('/')}/{version_file}"
        version_text = cls._fetch_text(version_url)
        remote_ver = cls._parse_plugin_version_text(version_text, key_hint=version_key)
        if not remote_ver:
            raise SampleUpdateValidationError(f'GitHub plugin VERSION is invalid: missing "{version_key}"')
        return remote_ver

    @classmethod
    def _validate_update_manifest(cls, plugin_id, manifest):
        if not isinstance(manifest, dict):
            raise SampleUpdateValidationError('Plugin update manifest is missing')
        if not manifest.get('enabled'):
            raise SampleUpdateValidationError('Plugin update is disabled by manifest')
        provider = manifest.get('provider')
        raw_base_url = str(manifest.get('raw_base_url', '')).strip().rstrip('/')
        if provider == 'github-raw' and raw_base_url and raw_base_url == _LEGACY_SAMPLE_ORIGINS.get(plugin_id):
            provider = 'kiwiki-release'
        # Installed plugins keep the manifest they were installed with, so both names of the
        # release provider are accepted and treated as the current one.
        if provider in ('kiwiki-release', 'bookoasis-release'):  # kiwiki-rename: keep
            provider = 'kiwiki-release'
        if provider not in ('github-raw', 'kiwiki-release'):
            raise SampleUpdateValidationError('Unsupported plugin update provider')
        files = manifest.get('files') or []
        version_file = str(manifest.get('version_file', 'VERSION')).strip() or 'VERSION'
        version_key = str(manifest.get('version_key', 'plugin version')).strip() or 'plugin version'

        if provider == 'github-raw' and not raw_base_url:
            raise SampleUpdateValidationError('update_manifest.raw_base_url is required')
        if not isinstance(files, list) or not files:
            raise SampleUpdateValidationError('update_manifest.files must be a non-empty list')

        plugin_dir = cls._get_plugin_dir(plugin_id)
        safe_files = []
        try:
            provider_path(plugin_dir, version_file)
            for name in files:
                path = str(name or '').strip()
                provider_path(plugin_dir, path)
                if path not in safe_files:
                    safe_files.append(path)
        except ValueError as error:
            raise SampleUpdateValidationError('Invalid sample update manifest path') from error

        if provider == 'kiwiki-release':
            bundle_dir = cls._get_sample_plugin_dir(plugin_id)
            # Older manifests omitted the screens used by the packaged Python module.
            for name in ('index.html', 'style.css', 'script.js'):
                if name not in safe_files and provider_path(bundle_dir, name).is_file():
                    safe_files.append(name)
        safe_files = [name for name in safe_files if name != version_file] + [version_file]

        return {
            'plugin_id': plugin_id,
            'provider': provider,
            'raw_base_url': raw_base_url,
            'files': safe_files,
            'version_file': version_file,
            'version_key': version_key,
        }

    @classmethod
    def sample_update_plugin(cls, plugin_id):
        """Manifest-driven sample updater: plugin declares update behavior internally."""
        try:
            validate_provider_id(plugin_id)
        except ValueError:
            return False, {'error': _t('api.plugin_request.invalid_id'), 'error_code': 'plugin_id_invalid'}
        if plugin_id.casefold() == RABBIT_PROVIDER_ID:
            return False, {'error': _t('api.plugin_request.builtin_update'), 'error_code': 'builtin_plugin', 'builtin': True}
        if superseded_feature(plugin_id):
            return False, {'error': _t('api.plugin_request.builtin_feature'), 'error_code': 'builtin_feature',
                           'builtin': True, 'feature': superseded_feature(plugin_id)}

        from services.metadata_factory import MetadataFactory

        try:
            _, target_class = MetadataFactory._import_provider_module_and_class(plugin_id)
        except ModuleNotFoundError as error:
            package = f'plugins.metadata.{plugin_id}'
            if error.name == package:
                return False, {'error': _t('api.err_sample_not_available'), 'error_code': 'sample_not_found'}
            raise

        manifest = getattr(target_class, 'update_manifest', None)
        spec = cls._validate_update_manifest(plugin_id, manifest)

        plugin_dir = cls._get_plugin_dir(plugin_id)
        with provider_path(plugin_dir, '.bookoasis-update.lock').open('a+b') as lock:
            file_lock.flock(lock, file_lock.LOCK_EX)
            return cls._apply_sample_update(plugin_id, plugin_dir, spec)

    @classmethod
    def _apply_sample_update(cls, plugin_id, plugin_dir, spec):
        local_ver = cls._read_local_plugin_version(
            plugin_id,
            version_file=spec['version_file'],
            version_key=spec['version_key'],
        )
        bundle_dir = None
        if spec['provider'] == 'kiwiki-release':
            bundle_dir = cls._get_sample_plugin_dir(plugin_id)
        if bundle_dir:
            source_version = provider_path(bundle_dir, spec['version_file'])
            if not source_version.is_file():
                return False, {'error': _t('api.plugin_request.sample_version_missing'), 'error_code': 'sample_version_missing'}
            available_version = cls._parse_plugin_version_text(source_version.read_text(encoding='utf-8'), spec['version_key'])
        else:
            available_version = cls._fetch_remote_plugin_version(
                spec['raw_base_url'], version_file=spec['version_file'], version_key=spec['version_key'],
            )
        if not available_version:
            return False, {'error': _t('api.plugin_request.invalid_version'), 'error_code': 'plugin_version_invalid'}
        can_update, _ = cls.can_update_to_github_version(local_ver, available_version)
        if not can_update:
            return False, {
                'error': _t('api.plugin_request.version_not_newer'),
                'error_code': 'sample_version_not_newer',
                'update_source': spec['provider'],
                'local_version': local_ver,
                'github_version': available_version,
                'available_version': available_version,
            }

        downloaded = {}
        for name in spec['files']:
            if bundle_dir:
                resource = provider_path(bundle_dir, name)
                if not resource.is_file():
                    return False, {'error': _t('api.plugin_request.sample_file_missing'), 'error_code': 'sample_file_missing'}
                downloaded[name] = resource.read_bytes()
                continue
            file_url = f"{spec['raw_base_url'].rstrip('/')}/{name}"
            try:
                downloaded[name] = cls._fetch_text(file_url).encode('utf-8')
            except HTTPError as e:
                if e.code == 404:
                    return False, {'error': _t('api.plugin_request.sample_file_missing'), 'error_code': 'sample_file_missing'}
                raise

        cls._replace_update_files(plugin_dir, downloaded)

        return True, {
            'message': _t('api.plugin_request.sample_updated', plugin_id=plugin_id),
            'update_source': spec['provider'],
            'plugin_id': plugin_id,
            'local_version': local_ver,
            'github_version': available_version,
            'available_version': available_version,
            'reload': cls._reload_sample(plugin_id, 'api.err_sample_reload'),
        }

    @staticmethod
    def _reload_sample(plugin_id, failure_key):
        from services.metadata_factory import MetadataFactory

        try:
            reload_info = MetadataFactory.hot_reload_plugin(plugin_id)
            reload_info['reload_ok'] = True
            return reload_info
        except Exception as error:
            warning = failure_details(error, 'sample_reload_failed', failure_key)
            return {
                'plugin_id': plugin_id,
                'removed_modules': [],
                'removed_count': 0,
                'provider_cache_cleared': False,
                'reload_ok': False,
                'reload_error': warning['error'],
                'error_id': warning['error_id'],
                'error_code': warning['error_code'],
            }

    @staticmethod
    def _replace_update_files(plugin_dir, downloaded):
        # Stage the entire package before changing it. VERSION is committed last so
        # an interrupted process can safely retry against the old version.
        with tempfile.TemporaryDirectory(dir=plugin_dir, prefix='.kiwiki-update-') as staging:
            files = []
            for index, (name, content) in enumerate(downloaded.items()):
                target = provider_path(plugin_dir, name)
                new = Path(staging) / f'{index}.new'
                new.write_bytes(content)
                previous = None
                if target.exists():
                    previous = Path(staging) / f'{index}.old'
                    shutil.copy2(target, previous)
                    shutil.copymode(target, new)
                files.append((target, new, previous))

            applied = []
            try:
                for target, new, previous in files:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(new, target)
                    applied.append((target, previous))
            except OSError:
                for target, previous in reversed(applied):
                    if previous is None:
                        target.unlink()
                    else:
                        os.replace(previous, target)
                raise

    @staticmethod
    def toggle_plugin_enabled(db_type, plugin_id, enabled_val):
        try:
            validate_provider_id(plugin_id)
        except ValueError:
            return False, '올바르지 않은 플러그인 ID입니다.'
        try:
            validate_media_db_type(db_type)
        except ValueError as exc:
            return False, str(exc)

        if enabled_val not in ('0', '1'):
            return False, '활성 상태는 0 또는 1이어야 합니다.'
        from repositories.plugin_repository import PluginRepository
        if plugin_id.casefold() == RABBIT_PROVIDER_ID:
            MediaSettingsService.patch('general', {'enabled': enabled_val == '1'})
            return True, None
        key = f"PLUGIN_ENABLED_{plugin_id}"
        PluginRepository.save_plugin_setting(db_type, key, enabled_val)

        return True, None

    @staticmethod
    def save_plugin_config(db_type, plugin_id, config_data):
        try:
            validate_provider_id(plugin_id)
        except ValueError:
            return False, '올바르지 않은 플러그인 ID입니다.'
        try:
            validate_media_db_type(db_type)
        except ValueError as exc:
            return False, str(exc)

        if not isinstance(config_data, str):
            try:
                config_str = json.dumps(config_data)
            except (TypeError, ValueError):
                return False, 'Invalid config data'
        else:
            config_str = config_data

        try:
            parsed = json.loads(config_str)
        except (TypeError, ValueError):
            return False, 'Invalid JSON config'

        from repositories.plugin_repository import PluginRepository
        if plugin_id.casefold() == RABBIT_PROVIDER_ID:
            try:
                MediaSettingsService.patch(db_type, {'settings': parsed}, legacy=True)
            except (InvalidMediaSettings, StoredSettingsError) as error:
                return False, str(error)
            return True, None
        key = f"PLUGIN_CONFIG_{plugin_id}"
        PluginRepository.save_plugin_setting(db_type, key, config_str)

        return True, None
