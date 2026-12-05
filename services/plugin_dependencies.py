"""Prepare external metadata provider dependencies for the running interpreter."""
from email.parser import Parser
from functools import lru_cache
import hashlib
from importlib.machinery import EXTENSION_SUFFIXES
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Lock

from packaging.specifiers import SpecifierSet
from packaging.tags import parse_tag, sys_tags


_CACHE_DIR = Path(__file__).resolve().parents[1] / 'cache' / 'plugin_dependencies'
_TAGGED_EXTENSION = re.compile(r"\.(?:cpython-|pypy|cp[0-9]|abi3)[^.]*\.(?:so|pyd)$")
_IMPORT_PATH_LOCK = Lock()


@lru_cache(maxsize=1)
def _wheel_tags():
    return tuple(sys_tags())


def _legacy_cache_is_compatible(libs_dir, requirements):
    marker = libs_dir.parent / '.installed_req_hash'
    expected = hashlib.md5(requirements, usedforsecurity=False).hexdigest()
    if not libs_dir.is_dir() or not marker.is_file():
        return False

    try:
        if marker.read_text(encoding='utf-8').strip() != expected or not any(libs_dir.iterdir()):
            return False
        wheels = list(libs_dir.glob('*.dist-info/WHEEL'))
        supported_tags = set(_wheel_tags()) if wheels else set()
        python_version = '.'.join(map(str, sys.version_info[:3]))
        for wheel in wheels:
            tags = Parser().parsestr(wheel.read_text(encoding='utf-8')).get_all('Tag', [])
            if not any(supported_tags.intersection(parse_tag(tag)) for tag in tags):
                return False
            metadata = wheel.with_name('METADATA')
            if metadata.is_file():
                requires_python = Parser().parsestr(metadata.read_text(encoding='utf-8')).get('Requires-Python')
                if requires_python and not SpecifierSet(requires_python).contains(python_version, prereleases=True):
                    return False

        suffixes = tuple(EXTENSION_SUFFIXES)
        ambiguous = ('.so', '.pyd') if wheels else ('.so', '.pyd', '.abi3.so')
        tagged_suffixes = tuple(suffix for suffix in suffixes if suffix not in ambiguous)
        for native in libs_dir.rglob('*'):
            if native.suffix.lower() not in ('.so', '.pyd') or not native.is_file():
                continue
            allowed = tagged_suffixes if _TAGGED_EXTENSION.search(native.name) or not wheels else suffixes
            if not native.name.endswith(allowed):
                return False
    except (OSError, ValueError):
        return False
    return True


def _install_into_cache(requirements_path, requirements, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix='install-') as temporary:
        prepared = Path(temporary) / 'packages'
        prepared.mkdir()
        result = subprocess.run(
            [
                sys.executable, '-m', 'pip', 'install', '--target', str(prepared),
                '-r', str(requirements_path), '--quiet', '--no-warn-script-location',
            ],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode:
            print(f"[Plugin-Deps] Dependency installation failed for {requirements_path.parent.name} (pip exit {result.returncode}).")
            return False
        if requirements_path.read_bytes() != requirements:
            return False
        try:
            # Publish a complete install in one operation. Another worker may
            # have already published the same requirements for this runtime.
            prepared.rename(target)
        except OSError:
            if not target.is_dir():
                raise
    return True


def ensure_plugin_dependencies(plugin_dir):
    plugin_dir = Path(plugin_dir).resolve()
    requirements_path = plugin_dir / 'requirements.txt'
    if not requirements_path.is_file():
        return

    try:
        requirements = requirements_path.read_bytes()
        provider_key = hashlib.sha256(os.fsencode(plugin_dir)).hexdigest()
        runtime = f"{sys.version_info[:3]}|{_wheel_tags()[0]}"
        dependency_key = hashlib.sha256(runtime.encode() + b'\0' + requirements).hexdigest()
        provider_cache = _CACHE_DIR / provider_key
        target = provider_cache / dependency_key
        libs_dir = plugin_dir / 'libs'
        if not target.is_dir():
            if _legacy_cache_is_compatible(libs_dir, requirements):
                target = libs_dir
            elif not _install_into_cache(requirements_path, requirements, target):
                return
    except (OSError, subprocess.SubprocessError) as error:
        print(f"[Plugin-Deps] Dependency preparation failed for {plugin_dir.name} ({type(error).__name__}).")
        return

    prefix = str(provider_cache) + os.sep
    legacy_path = str(libs_dir)
    with _IMPORT_PATH_LOCK:
        sys.path[:] = [path for path in sys.path if not isinstance(path, str)
                       or (path != legacy_path and not path.startswith(prefix))]
        sys.path.insert(0, str(target))
