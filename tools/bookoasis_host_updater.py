#!/usr/bin/env python3
"""Apply an administrator-requested update from the fixed BookOasis GitHub repository."""

import argparse
import datetime
import difflib
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


REPOSITORY = 'daydreamrabbit/BookOasis_stable'
ACTIVE_STATES = {'queued', 'checking', 'waiting', 'downloading', 'building', 'restarting', 'verifying'}
TERMINAL_STATES = {'complete', 'failed'}
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 100_000
GITHUB_COMPARE_FILE_LIMIT = 300
MAX_CHANGED_FILES = 10_000
MAX_CHANGED_BYTES = 512 * 1024 * 1024
MAX_AUTO_MERGE_FILE_BYTES = 8 * 1024 * 1024
MAX_AUTO_MERGE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_AUTO_MERGE_LINES = 20_000
HOST_DATA_PATHS = {'db', 'covers', 'cache', 'plugins', 'rclone', 'logs', 'custom_fonts'}
# This exact release reconciles reviewed server-local code with the GitHub
# collaboration merge. Keep this one-time list version-scoped so later releases
# still stop on fresh, unreviewed conflicts.
REVIEWED_LOCAL_REPLACEMENT_VERSION = '3.2.4.m'
REVIEWED_LOCAL_REPLACEMENT_PATHS = {
    '.gitignore', 'api/app_opds.py', 'api/auth.py', 'api/routes/book_routes.py',
    'api/routes/library_routes.py', 'api/stream.py',
    'repositories/mariadb/category_repository.py', 'repositories/mariadb/collection_repository.py',
    'repositories/mariadb/opds_repository.py', 'repositories/mariadb/reading_progress_repository.py',
    'repositories/mariadb/scheduler_repository.py', 'repositories/sqlite/category_repository.py',
    'repositories/sqlite/collection_repository.py', 'repositories/sqlite/opds_repository.py',
    'repositories/sqlite/reading_progress_repository.py', 'repositories/sqlite/scheduler_repository.py',
    'services/book_detail_service.py', 'services/category_service.py', 'services/content_rating_service.py',
    'services/mcp_admin_tools_service.py', 'services/reading_progress_service.py',
    'services/folder_watch_service.py', 'services/scanner_queue.py',
    'services/series_coverage.py', 'services/video_scanner.py',
    'static/css/dashboard_welcome.css', 'static/js/book_context_menu.js',
    'static/js/category/crud_controller.js', 'static/js/dashboard.js',
    'static/js/detail/metadata_editor.js', 'static/js/metadata_search.js',
    'static/js/settings/queue.js', 'static/js/settings/users.js',
    'static/js/tab_media_library.js', 'static/js/viewer/annotation_context_menu.js',
    'static/js/viewer/annotation_reading_notes.js', 'static/js/viewer/epub_loader.js',
    'static/js/viewer/txt_toc.js', 'static/js/viewer_txt.js',
    'templates/components/settings/keys_tab.html', 'templates/index.html',
    'tools/lazy_scanner.py', 'tools/scanner/core.py', 'tools/scanner/engine.py',
    'tools/scanner/tasks.py',
}


class UpdateError(RuntimeError):
    pass


def is_within(path, parent):
    try:
        pathlib.Path(path).relative_to(pathlib.Path(parent))
        return True
    except ValueError:
        return False


def update_setting(name):
    return os.environ.get(f'KIWIKI_UPDATE_{name}') or os.environ.get(f'BOOKOASIS_UPDATE_{name}', '')


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def atomic_json(path, value):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.bookoasis-update-', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o640)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def move_request_file(source, target):
    """Move a queued request, including across a bind mount with another device id."""
    source = pathlib.Path(source)
    target = pathlib.Path(target)
    try:
        os.replace(source, target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.bookoasis-request-', suffix='.tmp', dir=str(target.parent))
    try:
        with source.open('rb') as input_file, os.fdopen(fd, 'wb') as output_file:
            shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
            output_file.flush()
            os.fsync(output_file.fileno())
        os.chmod(temp_name, 0o640)
        os.replace(temp_name, target)
        source.unlink()
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def read_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise UpdateError('업데이트 요청 형식이 올바르지 않습니다.')
    return value


def command(args, cwd=None, timeout=120, check=True):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        detail = (result.stderr or result.stdout or '').strip()[-1200:]
        raise UpdateError(f'서버 업데이트 명령이 실패했습니다: {pathlib.Path(args[0]).name} (exit {result.returncode}) {detail}')
    return result


def request_json(url):
    req = urllib.request.Request(url, headers={
        'User-Agent': 'BookOasis-Custom-Updater/1.0',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            length = response.headers.get('Content-Length')
            if length and int(length) > 16 * 1024 * 1024:
                raise UpdateError('GitHub 변경 목록이 허용 크기를 초과했습니다.')
            body = response.read(16 * 1024 * 1024 + 1)
        if len(body) > 16 * 1024 * 1024:
            raise UpdateError('GitHub 변경 목록이 허용 크기를 초과했습니다.')
        return json.loads(body.decode('utf-8'))
    except Exception as error:
        raise UpdateError(f'GitHub에서 최신 커밋을 확인하지 못했습니다. ({type(error).__name__})') from error


def latest_main_commit():
    info = request_json(f'https://api.github.com/repos/{REPOSITORY}/git/ref/heads/main')
    sha = str((info.get('object') or {}).get('sha') or '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise UpdateError('GitHub main 커밋 번호가 올바르지 않습니다.')
    return sha


def _normalize_tree_path(path):
    path = str(path or '').replace('\\', '/')
    parts = pathlib.PurePosixPath(path).parts
    if not path or path.startswith('/') or any(part in ('', '.', '..') for part in parts):
        raise UpdateError('GitHub 변경 목록에 안전하지 않은 파일 경로가 있습니다.')
    return path, parts


def _validate_release_path(path):
    path, parts = _normalize_tree_path(path)
    if parts[0] in HOST_DATA_PATHS:
        raise UpdateError(f'호스트 데이터 폴더의 변경은 자동 반영하지 않습니다: {parts[0]}/')
    return path


def _is_deployment_config_path(path):
    path, _ = _normalize_tree_path(path)
    return path == 'Dockerfile' or path.startswith('docker-compose')


def compare_release_trees(base, target):
    def entries_for(commit):
        data = request_json(f'https://api.github.com/repos/{REPOSITORY}/git/trees/{commit}?recursive=1')
        if not isinstance(data, dict) or not isinstance(data.get('tree'), list):
            raise UpdateError('GitHub 파일 트리 응답 형식이 올바르지 않습니다.')
        if data.get('truncated') is True:
            raise UpdateError('GitHub 파일 트리가 API 제한으로 잘려 자동 업데이트를 보류했습니다. 수동 검토가 필요합니다.')

        entries = {}
        for item in data['tree']:
            if not isinstance(item, dict):
                raise UpdateError('GitHub 파일 트리에 잘못된 항목이 있습니다.')
            item_type = item.get('type')
            if item_type == 'tree':
                continue
            path, _ = _normalize_tree_path(item.get('path'))
            sha = str(item.get('sha') or '').lower()
            mode = str(item.get('mode') or '')
            if item_type not in ('blob', 'commit') or not re.fullmatch(r'[0-9a-f]{40}', sha):
                raise UpdateError('GitHub 파일 트리에 지원하지 않는 항목이 있습니다.')
            if path in entries:
                raise UpdateError('GitHub 파일 트리에 중복 경로가 있습니다.')
            entries[path] = (item_type, mode, sha)
        return entries

    base_entries = entries_for(base)
    target_entries = entries_for(target)
    changes = []
    deferred = set()
    for path in sorted(set(base_entries) | set(target_entries)):
        previous = base_entries.get(path)
        current = target_entries.get(path)
        if previous == current:
            continue
        path, _ = _normalize_tree_path(path)
        if _is_deployment_config_path(path):
            deferred.add(path)
            continue
        path = _validate_release_path(path)
        for entry in (previous, current):
            if entry is not None and (entry[0] != 'blob' or entry[1] not in ('100644', '100755')):
                raise UpdateError(f'GitHub에서 지원하지 않는 파일 형식 또는 권한이 변경됐습니다: {path}')
        if previous is None:
            status = 'added'
        elif current is None:
            status = 'removed'
        else:
            status = 'modified'
        changes.append({'path': path, 'status': status})
        if len(changes) > MAX_CHANGED_FILES:
            raise UpdateError(f'변경 파일이 {MAX_CHANGED_FILES:,}개를 넘어 자동 업데이트를 보류했습니다. 수동 검토가 필요합니다.')

    if not changes and not deferred:
        raise UpdateError('버전은 올라갔지만 GitHub 변경 파일이 없어 자동 업데이트를 중단했습니다.')
    return changes, sorted(deferred)


def compare_release_commits(base, target):
    if not re.fullmatch(r'[0-9a-f]{40}', base) or not re.fullmatch(r'[0-9a-f]{40}', target):
        raise UpdateError('설치된 GitHub 커밋 기록이 없거나 올바르지 않습니다. 호스트 업데이트 설정을 확인해 주세요.')
    comparison = request_json(f'https://api.github.com/repos/{REPOSITORY}/compare/{base}...{target}')
    files = comparison.get('files')
    if comparison.get('status') not in ('ahead', 'identical'):
        raise UpdateError('GitHub main이 설치된 버전의 다음 커밋이 아닙니다. 변경 내용을 검토해야 합니다.')
    if not isinstance(files, list):
        raise UpdateError('GitHub 변경 파일 목록을 확인하지 못했습니다.')
    if len(files) >= GITHUB_COMPARE_FILE_LIMIT:
        return compare_release_trees(base, target)
    changes = []
    deferred = set()
    for item in files:
        path, _ = _normalize_tree_path(item.get('filename'))
        status = item.get('status')
        if status not in ('added', 'modified', 'removed', 'renamed'):
            raise UpdateError('GitHub 변경 목록에 처리할 수 없는 파일 상태가 있습니다.')
        previous = str(item.get('previous_filename') or '').replace('\\', '/')
        if status == 'renamed':
            previous, _ = _normalize_tree_path(previous)
            if _is_deployment_config_path(path) or _is_deployment_config_path(previous):
                deferred.update((path, previous))
                continue
            path = _validate_release_path(path)
            _validate_release_path(previous)
            changes.append({'path': previous, 'status': 'removed'})
            changes.append({'path': path, 'status': 'added'})
        else:
            if _is_deployment_config_path(path):
                deferred.add(path)
                continue
            path = _validate_release_path(path)
            # Git metadata is not present in the running application image.
            if path == '.gitignore':
                continue
            changes.append({'path': path, 'status': status})
    if len(changes) > MAX_CHANGED_FILES:
        raise UpdateError(f'변경 파일이 {MAX_CHANGED_FILES:,}개를 넘어 자동 업데이트를 보류했습니다. 수동 검토가 필요합니다.')
    if not changes and not deferred:
        raise UpdateError('버전은 올라갔지만 GitHub 변경 파일이 없어 자동 업데이트를 중단했습니다.')
    return changes, sorted(deferred)


def validate_version_file(path, expected_version):
    text = pathlib.Path(path).read_text(encoding='utf-8-sig')
    match = re.search(r'"dashboard"\s*:\s*"([^"]+)"', text)
    version = match.group(1).strip() if match else ''
    if not re.fullmatch(r'\d+\.\d+\.\d+(?:\.[a-z])?', version, re.I):
        raise UpdateError('GitHub VERSION의 대시보드 버전 형식이 올바르지 않습니다.')
    if version != expected_version:
        raise UpdateError('요청한 버전과 GitHub 소스의 버전이 다릅니다. 업데이트를 다시 확인해 주세요.')
    return version


def _text_file_parts(data):
    if len(data) > MAX_AUTO_MERGE_FILE_BYTES or b'\x00' in data:
        return None
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return None
    has_bom = text.startswith('\ufeff')
    if has_bom:
        text = text[1:]
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    has_final_newline = normalized.endswith('\n')
    if has_final_newline:
        normalized = normalized[:-1]
    lines = normalized.split('\n') if normalized else []
    if len(lines) > MAX_AUTO_MERGE_LINES:
        return None
    if b'\r\n' in data:
        newline = '\r\n'
    elif b'\r' in data:
        newline = '\r'
    else:
        newline = '\n'
    return lines, has_bom, has_final_newline, newline


def _line_edits(base, changed):
    matcher = difflib.SequenceMatcher(None, base, changed)
    return [(start, end, tuple(changed[replacement_start:replacement_end]))
            for tag, start, end, replacement_start, replacement_end in matcher.get_opcodes()
            if tag != 'equal']


def _line_edits_overlap(left, right):
    left_start, left_end, left_replacement = left
    right_start, right_end, right_replacement = right
    if left == right:
        return False
    if left_start == left_end and right_start == right_end:
        return left_start == right_start
    if left_start == left_end:
        return right_start <= left_start < right_end
    if right_start == right_end:
        return left_start <= right_start < left_end
    return max(left_start, right_start) < min(left_end, right_end)


def _dashboard_version(line):
    match = re.fullmatch(r'\s*"dashboard"\s*:\s*"(\d+)\.(\d+)\.(\d+)(?:\.([a-z]))?"\s*,?\s*', line, re.I)
    if not match:
        return None
    major, minor, patch, suffix = match.groups()
    return (int(major), int(minor), int(patch), ord(suffix.lower()) if suffix else 0)


def _contains_lines(container, candidate):
    if not candidate:
        return True
    return any(tuple(container[index:index + len(candidate)]) == candidate
               for index in range(len(container) - len(candidate) + 1))


def merge_text_three_way(base_bytes, local_bytes, remote_bytes):
    """Merge independent UTF-8 line edits, returning None on overlap or binary data."""
    base = _text_file_parts(base_bytes)
    local = _text_file_parts(local_bytes)
    remote = _text_file_parts(remote_bytes)
    if base is None or local is None or remote is None:
        return None
    base_lines, base_bom, base_final, base_newline = base
    local_lines, local_bom, local_final, local_newline = local
    remote_lines, remote_bom, remote_final, remote_newline = remote

    local_edits = _line_edits(base_lines, local_lines)
    remote_edits = _line_edits(base_lines, remote_lines)
    skip_local = set()
    skip_remote = set()
    for left in local_edits:
        for right in remote_edits:
            if left == right:
                continue
            left_start, left_end, left_replacement = left
            right_start, right_end, right_replacement = right
            if left_start == left_end == right_start == right_end:
                if _contains_lines(right_replacement, left_replacement):
                    skip_local.add(left)
                    continue
                if _contains_lines(left_replacement, right_replacement):
                    skip_remote.add(right)
                    continue
            if (left_start == right_start and left_end == right_end
                    and left_end - left_start == 1
                    and len(left_replacement) == len(right_replacement) == 1):
                base_version = _dashboard_version(base_lines[left_start])
                local_version = _dashboard_version(left_replacement[0])
                remote_version = _dashboard_version(right_replacement[0])
                if (base_version is not None and local_version is not None
                        and remote_version is not None and remote_version >= local_version
                        and remote_version >= base_version):
                    skip_local.add(left)
                    continue
            if _line_edits_overlap(left, right):
                return None

    merged_edits = sorted(set([edit for edit in local_edits if edit not in skip_local]
                              + [edit for edit in remote_edits if edit not in skip_remote]),
                          key=lambda item: (item[0], item[1]))
    merged_lines = []
    cursor = 0
    for start, end, replacement in merged_edits:
        if start < cursor:
            return None
        merged_lines.extend(base_lines[cursor:start])
        merged_lines.extend(replacement)
        cursor = end
    merged_lines.extend(base_lines[cursor:])

    def merge_flag(base_value, local_value, remote_value):
        if local_value == base_value:
            return remote_value
        if remote_value == base_value or local_value == remote_value:
            return local_value
        return None

    has_bom = merge_flag(base_bom, local_bom, remote_bom)
    has_final_newline = merge_flag(base_final, local_final, remote_final)
    if has_bom is None or has_final_newline is None:
        return None
    newline = remote_newline if local_newline == base_newline else local_newline
    text = newline.join(merged_lines)
    if has_final_newline:
        text += newline
    if has_bom:
        text = '\ufeff' + text
    return text.encode('utf-8')


def safe_extract_github_tarball(archive_path, destination):
    destination = pathlib.Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode='r:gz') as archive:
        members = archive.getmembers()
        if not members or len(members) > MAX_ARCHIVE_FILES:
            raise UpdateError('GitHub 소스 아카이브의 파일 수가 허용 범위를 벗어났습니다.')
        total_size = sum(max(0, member.size) for member in members if member.isfile())
        if total_size > MAX_EXPANDED_BYTES:
            raise UpdateError('GitHub 소스 아카이브의 압축 해제 크기가 허용 범위를 벗어났습니다.')

        top_level = None
        for member in members:
            raw = member.name.replace('\\', '/')
            parts = pathlib.PurePosixPath(raw).parts
            if not parts or raw.startswith('/') or any(part in ('', '.', '..') for part in parts):
                raise UpdateError('GitHub 소스 아카이브에 안전하지 않은 파일 경로가 있습니다.')
            if top_level is None:
                top_level = parts[0]
            if parts[0] != top_level:
                raise UpdateError('GitHub 소스 아카이브의 루트 구조가 올바르지 않습니다.')
            if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                raise UpdateError('GitHub 소스 아카이브에 지원하지 않는 파일 형식이 있습니다.')

        for member in members:
            parts = pathlib.PurePosixPath(member.name.replace('\\', '/')).parts[1:]
            if not parts:
                continue
            target = (destination.joinpath(*parts)).resolve()
            if not is_within(target, destination):
                raise UpdateError('GitHub 소스 아카이브가 작업 폴더를 벗어납니다.')
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise UpdateError('GitHub 소스 파일을 읽지 못했습니다.')
                with source, open(target, 'wb') as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                os.chmod(target, member.mode & 0o755 or 0o644)


class HostUpdater:
    def __init__(self, root, worker_path=None):
        self.root = pathlib.Path(root).resolve()
        if not (self.root / 'docker-compose.yml').is_file() or not (self.root / 'logs').is_dir():
            raise UpdateError('BookOasis 서버 경로 또는 로그 마운트를 찾을 수 없습니다.')
        self.logs = self.root / 'logs'
        self.update_root = self.root / '.codex-updates' / 'github-self-update'
        self.update_root.mkdir(parents=True, exist_ok=True)
        self.request_path = self.logs / 'bookoasis-update-request.json'
        self.status_path = self.logs / 'bookoasis-update-status.json'
        self.processing_path = self.update_root / 'processing-request.json'
        configured_worker = worker_path or update_setting('WORKER_PATH')
        self.worker_path = pathlib.Path(configured_worker).expanduser().resolve() if configured_worker else None

    def status(self, request_id, state, message, **extra):
        value = {'request_id': request_id, 'state': state, 'message': message, 'updated_at': utc_now()}
        value.update(extra)
        atomic_json(self.status_path, value)

    def recover_interrupted_request(self):
        if self.processing_path.exists() and not self.request_path.exists():
            move_request_file(self.processing_path, self.request_path)

    def active_scans(self):
        code = (
            "import json,database; "
            "conn=database.get_connection('general'); cur=conn.cursor(); "
            "cur.execute(\"SELECT id,task_type,status FROM scanner_tasks WHERE status IN ('running','exit_pending') ORDER BY id LIMIT 50\"); "
            "rows=cur.fetchall(); conn.close(); print(json.dumps(rows,default=str))"
        )
        result = command(['docker', 'exec', 'bookoasis', 'python3', '-c', code], timeout=30)
        try:
            rows = json.loads(result.stdout.splitlines()[-1])
        except Exception as error:
            raise UpdateError('서버 스캔 상태를 확인하지 못해 업데이트를 보류했습니다.') from error
        return rows

    def image_id(self):
        result = command(['docker', 'inspect', '--format', '{{.Image}}', 'bookoasis'], timeout=30)
        return result.stdout.strip()

    def health_status(self):
        result = command(['docker', 'inspect', '--format', '{{.State.Status}} {{.State.Health.Status}}', 'bookoasis'], timeout=30)
        return result.stdout.strip()

    def wait_for_idle(self, request_id, timeout_seconds=1800):
        deadline = time.monotonic() + timeout_seconds
        while True:
            active = self.active_scans()
            if not active:
                return
            self.status(request_id, 'waiting', f'진행 중인 스캔 {len(active)}건이 끝나기를 기다리고 있습니다.', active_scans=len(active))
            if time.monotonic() >= deadline:
                raise UpdateError('진행 중인 스캔이 끝나지 않아 업데이트를 취소했습니다.')
            time.sleep(5)

    def download_source(self, commit, stage):
        url = f'https://api.github.com/repos/{REPOSITORY}/tarball/{commit}'
        req = urllib.request.Request(url, headers={'User-Agent': 'BookOasis-Custom-Updater/1.0'})
        archive_path = stage / f'{commit[:12]}.tar.gz'
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                host = urllib.parse.urlsplit(response.geturl()).hostname or ''
                if host not in {'api.github.com', 'codeload.github.com'}:
                    raise UpdateError('GitHub 아카이브 주소가 허용된 도메인이 아닙니다.')
                length = response.headers.get('Content-Length')
                if length and int(length) > MAX_ARCHIVE_BYTES:
                    raise UpdateError('GitHub 소스 아카이브 크기가 허용 범위를 벗어났습니다.')
                total = 0
                with open(archive_path, 'wb') as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_ARCHIVE_BYTES:
                            raise UpdateError('GitHub 소스 아카이브 크기가 허용 범위를 벗어났습니다.')
                        output.write(chunk)
        except UpdateError:
            raise
        except Exception as error:
            raise UpdateError(f'GitHub 소스 다운로드에 실패했습니다. ({type(error).__name__})') from error
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise UpdateError('GitHub 소스 아카이브가 비어 있습니다.')
        return archive_path

    def ensure_server_files_match_base(self, base_source, target_source, changes, stage, version=None):
        paths = sorted({item['path'] for item in changes})
        code = '''import hashlib,json,pathlib,sys
root=pathlib.Path('/app').resolve()
paths=json.loads(sys.argv[1])
result={}
unsafe=[]
for value in paths:
 parts=pathlib.PurePosixPath(value).parts
 lexical=root.joinpath(*parts)
 cursor=root
 for part in parts:
  cursor=cursor/part
  if cursor.is_symlink():
   unsafe.append(value)
   break
 else:
  target=lexical.resolve()
  try:
   target.relative_to(root)
  except ValueError:
   unsafe.append(value)
   continue
  if target.is_file():
   result[value]={'sha256':hashlib.sha256(target.read_bytes()).hexdigest(),'mode':target.stat().st_mode & 0o777}
  elif not target.exists():
   result[value]=None
  else:
   result[value]='unsupported'
print(json.dumps({'files':result,'unsafe':unsafe}))
'''
        result = command(['docker', 'exec', 'bookoasis', 'python3', '-c', code, json.dumps(paths)], timeout=60)
        try:
            running_files = json.loads(result.stdout.splitlines()[-1])
            actual = running_files['files']
        except Exception as error:
            raise UpdateError('실행 중인 서버 파일을 비교하지 못해 업데이트를 보류했습니다.') from error
        if running_files.get('unsafe'):
            raise UpdateError('서버 변경 파일 경로가 안전하지 않아 자동 업데이트를 중단했습니다.')

        conflicts = []
        merged = {}
        merged_bytes = 0
        live_dir = pathlib.Path(stage) / 'live-files'
        live_dir.mkdir(parents=True, exist_ok=True)
        for file_index, item in enumerate(changes):
            path = item['path']
            relative_parts = pathlib.PurePosixPath(path).parts
            base_file = pathlib.Path(base_source).joinpath(*relative_parts)
            target_file = pathlib.Path(target_source).joinpath(*relative_parts)
            base_bytes = base_file.read_bytes() if base_file.is_file() and not base_file.is_symlink() else None
            target_bytes = target_file.read_bytes() if target_file.is_file() and not target_file.is_symlink() else None
            expected = hashlib.sha256(base_bytes).hexdigest() if base_bytes is not None else None
            target_hash = hashlib.sha256(target_bytes).hexdigest() if target_bytes is not None else None
            current = actual.get(path)
            current_hash = current.get('sha256') if isinstance(current, dict) else current
            if current_hash == expected or current_hash == target_hash:
                continue
            if not isinstance(current, dict) or current_hash == 'unsupported':
                if (version == REVIEWED_LOCAL_REPLACEMENT_VERSION
                        and path in REVIEWED_LOCAL_REPLACEMENT_PATHS and target_bytes is not None):
                    merged[path] = {'content': target_bytes,
                                    'mode': (target_file.stat().st_mode & 0o777)
                                    if target_file.is_file() else 0o644}
                    continue
                if current is None and target_bytes is not None and (
                    path in {
                        'tools/bookoasis_host_updater.py',
                        'tools/install_bookoasis_host_updater.sh',
                    }
                    or (base_bytes is not None and path.startswith('plugin_data_relay/'))
                ):
                    # Host tooling and the separately deployed relay may be absent
                    # from the app image. The host worker still refreshes itself
                    # from the downloaded release after validating the app image.
                    merged[path] = {'preserve_deletion': True}
                    continue
                conflicts.append(path)
                continue

            if (version == REVIEWED_LOCAL_REPLACEMENT_VERSION
                    and path in REVIEWED_LOCAL_REPLACEMENT_PATHS and target_bytes is not None):
                # The custom-to-collaboration merge for this release was reviewed
                # as a whole. Its GitHub file already carries the reconciled
                # behavior; use it for these known overlaps only once.
                merged[path] = {
                    'content': target_bytes,
                    'mode': (target_file.stat().st_mode & 0o777)
                    if target_file.is_file() else int(current.get('mode') or 0o644),
                }
                continue

            live_file = live_dir / f'{file_index:05d}.bin'
            command(['docker', 'cp', f'bookoasis:/app/{path}', str(live_file)], timeout=60)
            try:
                local_bytes = live_file.read_bytes()
            except OSError:
                conflicts.append(path)
                continue

            if target_bytes is None:
                # Preserve a local file when GitHub removes or renames it.
                merged_content = local_bytes
                merged_mode = int(current.get('mode') or 0o644)
            else:
                merged_content = merge_text_three_way(base_bytes or b'', local_bytes, target_bytes)
                if merged_content is None:
                    conflicts.append(path)
                    continue
                if merged_content == target_bytes:
                    continue
                merged_mode = (target_file.stat().st_mode & 0o777) if target_file.is_file() else int(current.get('mode') or 0o644)

            merged_bytes += len(merged_content)
            if merged_bytes > MAX_AUTO_MERGE_TOTAL_BYTES:
                raise UpdateError('서버 커스텀 변경 병합 크기가 제한을 넘어 업데이트를 중단했습니다.')
            merged[path] = {'content': merged_content, 'mode': merged_mode}
        if conflicts:
            shown = ', '.join(conflicts[:8])
            suffix = f' 외 {len(conflicts) - 8}개' if len(conflicts) > 8 else ''
            raise UpdateError(f'서버 변경과 GitHub 변경이 겹쳤거나 자동 병합을 지원하지 않습니다: {shown}{suffix}. 겹친 파일은 보존했습니다.')
        return merged

    def installed_record(self):
        marker = self.logs / 'bookoasis-update-installed.json'
        try:
            data = read_json(marker)
        except Exception as error:
            raise UpdateError('현재 설치 커밋 기록을 찾지 못했습니다. 호스트 업데이트 설정을 확인해 주세요.') from error
        commit = str(data.get('commit') or '').strip().lower()
        if not re.fullmatch(r'[0-9a-f]{40}', commit):
            raise UpdateError('현재 설치 커밋 기록이 올바르지 않습니다. 호스트 업데이트 설정을 확인해 주세요.')
        deferred = data.get('preserved_deployment_files', [])
        if not isinstance(deferred, list):
            raise UpdateError('보존된 서버 설정 기록이 올바르지 않습니다. 호스트 업데이트 설정을 확인해 주세요.')
        preserved = []
        for path in deferred:
            path = _validate_release_path(path)
            if not _is_deployment_config_path(path):
                raise UpdateError('보존 설정 기록에 지원하지 않는 파일이 있습니다.')
            preserved.append(path)
        return {**data, 'commit': commit, 'preserved_deployment_files': sorted(set(preserved))}

    def installed_commit(self):
        return self.installed_record()['commit']

    def build_candidate(self, source, commit, changes, base_image, stage, merged_overrides=None):
        tag = f'bookoasis:github-update-{commit[:12]}'
        context = stage / 'image-patch'
        payload_root = context / 'payload'
        payload_root.mkdir(parents=True, exist_ok=True)
        (payload_root / '.patch-placeholder').write_text('', encoding='utf-8')
        merged_overrides = merged_overrides or {}
        changed_bytes = 0
        requirements_changed = False
        effective_changes = []
        for change in changes:
            rel = pathlib.PurePosixPath(change['path'])
            override = merged_overrides.get(rel.as_posix())
            if override is not None and override.get('preserve_deletion'):
                continue
            effective_change = dict(change)
            if override is not None:
                effective_change['status'] = 'modified'
            effective_changes.append(effective_change)
            if rel.as_posix() == 'requirements.txt' and effective_change['status'] != 'removed':
                requirements_changed = True
            if effective_change['status'] == 'removed':
                continue
            if override is not None:
                content = override['content']
                mode = int(override.get('mode') or 0o644)
            else:
                source_file = (source.joinpath(*rel.parts)).resolve()
                if not is_within(source_file, source.resolve()) or not source_file.is_file() or source_file.is_symlink():
                    raise UpdateError(f'GitHub에서 변경된 파일을 안전하게 찾지 못했습니다: {rel.as_posix()}')
                content = source_file.read_bytes()
                mode = source_file.stat().st_mode & 0o777
            changed_bytes += len(content)
            if changed_bytes > MAX_CHANGED_BYTES:
                raise UpdateError('변경 파일 크기가 허용 범위를 넘어 자동 업데이트를 중단했습니다.')
            target = payload_root.joinpath(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            os.chmod(target, mode)

        (context / 'changes.json').write_text(json.dumps(effective_changes), encoding='utf-8')
        apply_patch_script = '''import json,pathlib,shutil,sys
root=pathlib.Path('/app').resolve()
payload=pathlib.Path('/tmp/bookoasis-update/payload').resolve()
changes=json.loads(pathlib.Path('/tmp/bookoasis-update/changes.json').read_text(encoding='utf-8'))
for item in changes:
 parts=pathlib.PurePosixPath(item['path']).parts
 if not parts or any(part in ('','.', '..') for part in parts): raise SystemExit('unsafe release path')
 lexical=root.joinpath(*parts)
 cursor=root
 for part in parts:
  cursor=cursor/part
  if cursor.is_symlink(): raise SystemExit('release path traverses symlink')
 target=lexical.resolve()
 try: target.relative_to(root)
 except ValueError: raise SystemExit('release path escapes app root')
 if item['status']=='removed':
  if target.is_file() or target.is_symlink(): target.unlink()
  parent=target.parent
  while parent!=root:
   try: parent.rmdir()
   except OSError: break
   parent=parent.parent
 else:
  source=(payload.joinpath(*parts)).resolve()
  try: source.relative_to(payload)
  except ValueError: raise SystemExit('missing release payload')
  if not source.is_file() or source.is_symlink(): raise SystemExit('missing release payload')
  target.parent.mkdir(parents=True,exist_ok=True)
  shutil.copy2(source,target)
'''
        (context / 'apply_patch.py').write_text(apply_patch_script, encoding='utf-8')
        dockerfile = [
            f'FROM {base_image}',
            'COPY payload/ /tmp/bookoasis-update/payload/',
            'COPY changes.json /tmp/bookoasis-update/changes.json',
            'COPY apply_patch.py /tmp/bookoasis-update/apply_patch.py',
            'RUN python3 /tmp/bookoasis-update/apply_patch.py',
        ]
        if requirements_changed:
            dockerfile.append('RUN pip install --no-cache-dir -r /app/requirements.txt')
        (context / 'Dockerfile').write_text('\n'.join(dockerfile) + '\n', encoding='utf-8')
        network = 'default' if requirements_changed else 'none'
        command(['docker', 'build', '--network', network, '--pull=false', '-t', tag,
                 '-f', str(context / 'Dockerfile'), str(context)], cwd=self.root, timeout=2400)
        return tag

    def validate_candidate(self, image, expected_version):
        code = (
            "import pathlib,re,sys; "
            "text=pathlib.Path('/app/VERSION').read_text(encoding='utf-8-sig'); "
            "match=re.search(r'\\\"dashboard\\\"\\s*:\\s*\\\"([^\\\"]+)\\\"',text); "
            "assert match and match.group(1)==sys.argv[1], 'candidate version mismatch'; "
            "print(match.group(1))"
        )
        result = command(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python3', image, '-c', code, expected_version], timeout=120)
        if result.stdout.strip().splitlines()[-1] != expected_version:
            raise UpdateError('새 서버 이미지의 버전을 확인하지 못했습니다.')

    def wait_ready(self, timeout_seconds=180):
        deadline = time.monotonic() + timeout_seconds
        last = ''
        while time.monotonic() < deadline:
            last = self.health_status()
            if last == 'running healthy':
                try:
                    with urllib.request.urlopen('http://127.0.0.1:5930/login', timeout=5) as response:
                        if response.status == 200:
                            return
                except OSError:
                    pass
            if last.startswith(('exited', 'dead')):
                raise UpdateError(f'BookOasis 컨테이너가 시작되지 않았습니다. ({last})')
            time.sleep(2)
        raise UpdateError(f'BookOasis 정상 상태 확인 시간이 초과됐습니다. ({last})')

    def install_worker_from_source(self, source):
        source_worker = source / 'tools' / 'bookoasis_host_updater.py'
        if not source_worker.is_file() or not self.worker_path:
            return None
        old_bytes = self.worker_path.read_bytes() if self.worker_path.is_file() else None
        self.worker_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix='.updater-', suffix='.tmp', dir=str(self.worker_path.parent))
        try:
            with os.fdopen(fd, 'wb') as output, open(source_worker, 'rb') as input_file:
                shutil.copyfileobj(input_file, output)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temp_name, 0o750)
            os.replace(temp_name, self.worker_path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        return old_bytes

    def restore_worker(self, old_bytes):
        if old_bytes is None or not self.worker_path:
            return
        self.worker_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix='.updater-rollback-', suffix='.tmp', dir=str(self.worker_path.parent))
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(old_bytes)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temp_name, 0o750)
            os.replace(temp_name, self.worker_path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def process(self):
        if not self.request_path.exists():
            return False

        lock_path = self.update_root / 'worker.lock'
        with open(lock_path, 'w', encoding='utf-8') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not self.request_path.exists():
                return False
            request = read_json(self.request_path)
            request_id = str(request.get('request_id') or '')
            commit = str(request.get('commit') or '').lower()
            version = str(request.get('version') or '')
            if not re.fullmatch(r'[0-9a-f]{32}', request_id) or not re.fullmatch(r'[0-9a-f]{40}', commit):
                self.request_path.unlink(missing_ok=True)
                raise UpdateError('업데이트 요청의 식별자 형식이 올바르지 않습니다.')
            if not re.fullmatch(r'\d+\.\d+\.\d+(?:\.[a-z])?', version, re.I):
                self.request_path.unlink(missing_ok=True)
                raise UpdateError('업데이트 요청의 버전 형식이 올바르지 않습니다.')

            move_request_file(self.request_path, self.processing_path)
            stage = self.update_root / f'job-{request_id}'
            candidate_image = None
            old_image = None
            container_switched = False
            worker_backup = None
            rollback_error = None
            try:
                self.status(request_id, 'checking', '서버와 GitHub 커밋을 확인하고 있습니다.', version=version)
                if self.health_status() != 'running healthy':
                    raise UpdateError('현재 BookOasis 서버가 정상 상태가 아니어서 업데이트를 중단했습니다.')
                current_main = latest_main_commit()
                if current_main != commit:
                    raise UpdateError('GitHub main이 확인 후 변경됐습니다. 업데이트를 다시 확인해 주세요.')
                installed = self.installed_record()
                base_commit = installed['commit']
                if base_commit == commit:
                    raise UpdateError('이 GitHub 커밋은 이미 설치되어 있습니다.')
                changes, newly_preserved = compare_release_commits(base_commit, commit)
                preserved_deployment_files = sorted(
                    set(installed['preserved_deployment_files']) | set(newly_preserved)
                )
                if newly_preserved:
                    self.status(
                        request_id, 'checking',
                        f'서버 Docker 설정 {len(newly_preserved)}개를 보존하고 앱 소스 변경만 반영합니다.',
                        version=version, preserved_deployment_files=preserved_deployment_files,
                    )

                active = self.active_scans()
                if active:
                    self.status(request_id, 'waiting', f'진행 중인 스캔 {len(active)}건이 끝나기를 기다리고 있습니다.', version=version)
                    self.wait_for_idle(request_id)

                stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                stage.mkdir(parents=True, exist_ok=False)
                source = stage / 'source'
                source.mkdir()
                base_source = stage / 'base-source'
                base_source.mkdir()
                self.status(request_id, 'downloading', 'GitHub에서 승인된 소스 커밋을 내려받고 있습니다.', version=version)
                base_archive = self.download_source(base_commit, stage)
                safe_extract_github_tarball(base_archive, base_source)
                archive = self.download_source(commit, stage)
                safe_extract_github_tarball(archive, source)
                validate_version_file(source / 'VERSION', version)
                self.status(request_id, 'checking', '서버의 별도 수정 파일을 확인하고 있습니다.', version=version)
                merged_overrides = self.ensure_server_files_match_base(
                    base_source, source, changes, stage, version=version)
                self.status(
                    request_id, 'checking',
                    f'서버 변경 파일 {len(merged_overrides)}개를 보존해 GitHub 변경과 병합했습니다.'
                    if merged_overrides else '서버 파일이 GitHub 업데이트와 일치합니다.',
                    version=version, merged_files=sorted(merged_overrides),
                    preserved_deployment_files=preserved_deployment_files,
                )

                compose_hash = command(['docker', 'compose', 'config', '--hash', 'bookoasis'], cwd=self.root).stdout.strip()
                old_image = self.image_id()
                rollback_tag = f'bookoasis:rollback-{datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ").lower()}'
                command(['docker', 'tag', old_image, rollback_tag], timeout=30)
                self.status(request_id, 'building', '새 서버 이미지를 만들고 검사하고 있습니다.', version=version)
                candidate_image = self.build_candidate(
                    source, commit, changes, rollback_tag, stage, merged_overrides)
                self.validate_candidate(candidate_image, version)

                self.wait_for_idle(request_id)
                if command(['docker', 'compose', 'config', '--hash', 'bookoasis'], cwd=self.root).stdout.strip() != compose_hash:
                    raise UpdateError('업데이트 준비 중 Docker Compose 설정이 바뀌어 적용을 중단했습니다.')
                if self.image_id() != old_image:
                    raise UpdateError('업데이트 준비 중 실행 중인 이미지가 바뀌어 적용을 중단했습니다.')

                worker_backup = self.install_worker_from_source(source)
                command(['docker', 'tag', candidate_image, 'bookoasis:local'], timeout=30)
                container_switched = True
                self.status(request_id, 'restarting', '새 이미지로 BookOasis를 재시작하고 있습니다.', version=version)
                command(['docker', 'compose', 'up', '-d', '--no-deps', '--no-build', 'bookoasis'], cwd=self.root, timeout=180)
                self.status(request_id, 'verifying', '로그인 화면과 컨테이너 상태를 확인하고 있습니다.', version=version)
                self.wait_ready()
                running_image = self.image_id()
                if running_image != command(['docker', 'image', 'inspect', '--format', '{{.Id}}', candidate_image]).stdout.strip():
                    raise UpdateError('새 버전 이미지가 실행 중인지 확인하지 못했습니다.')

                atomic_json(self.logs / 'bookoasis-update-installed.json', {
                    'version': version, 'commit': commit, 'installed_at': utc_now(),
                    'preserved_deployment_files': preserved_deployment_files,
                })
                completion_message = f'BookOasis v{version} 업데이트를 완료했습니다. 화면을 새로고침해 주세요.'
                if newly_preserved:
                    completion_message += f' Dockerfile·Compose {len(newly_preserved)}개는 현재 서버 설정으로 유지했습니다.'
                self.status(request_id, 'complete', completion_message,
                            version=version, commit=commit, image=running_image,
                            preserved_deployment_files=preserved_deployment_files)
                self.processing_path.unlink(missing_ok=True)
                shutil.rmtree(stage, ignore_errors=True)
                return True
            except Exception as error:
                if container_switched:
                    try:
                        candidate_logs = command(
                            ['docker', 'logs', '--timestamps', '--tail', '250', 'bookoasis'],
                            timeout=20, check=False,
                        )
                        diagnostic = (candidate_logs.stdout or '') + (candidate_logs.stderr or '')
                        if diagnostic.strip():
                            diagnostic_path = self.update_root / f'failure-{request_id}-container.log'
                            diagnostic_path.write_text(diagnostic, encoding='utf-8')
                            os.chmod(diagnostic_path, 0o600)
                    except Exception:
                        pass
                if container_switched and old_image:
                    try:
                        command(['docker', 'tag', old_image, 'bookoasis:local'], timeout=30)
                        command(['docker', 'compose', 'up', '-d', '--no-deps', '--no-build', 'bookoasis'], cwd=self.root, timeout=180)
                        self.wait_ready()
                    except Exception as rollback:
                        rollback_error = f' 이전 버전 복구도 실패했습니다: {type(rollback).__name__}'
                if worker_backup is not None:
                    try:
                        self.restore_worker(worker_backup)
                    except Exception as rollback:
                        rollback_error = (rollback_error or '') + f' 업데이트 작업 복구도 실패했습니다: {type(rollback).__name__}'
                message = str(error)[:700]
                if rollback_error:
                    message += rollback_error
                self.status(request_id, 'failed', message, version=version, rolled_back=container_switched and not rollback_error)
                self.processing_path.unlink(missing_ok=True)
                shutil.rmtree(stage, ignore_errors=True)
                return False


def main():
    parser = argparse.ArgumentParser(description='BookOasis GitHub host updater')
    parser.add_argument('--watch', action='store_true', help='Poll the host request file and apply queued updates.')
    parser.add_argument('--root', default=update_setting('ROOT'), help='BookOasis Compose project directory.')
    parser.add_argument('--worker-path', default=update_setting('WORKER_PATH'), help='Installed worker file to refresh after updates.')
    parser.add_argument('--poll-seconds', type=float, default=2.0)
    args = parser.parse_args()
    if not args.root:
        parser.error('Set KIWIKI_UPDATE_ROOT, BOOKOASIS_UPDATE_ROOT, or pass --root.')
    updater = HostUpdater(args.root, args.worker_path or None)
    updater.recover_interrupted_request()
    if not args.watch:
        return 0

    while True:
        try:
            changed = updater.process()
            if changed and updater.worker_path and updater.worker_path.is_file():
                os.execv(sys.executable, [sys.executable, str(updater.worker_path), '--watch'])
        except BlockingIOError:
            pass
        except Exception as error:
            print(f'[BookOasis Updater] {type(error).__name__}: {error}', flush=True)
            try:
                if updater.request_path.exists():
                    request = read_json(updater.request_path)
                    request_id = str(request.get('request_id') or '')
                    if re.fullmatch(r'[0-9a-f]{32}', request_id):
                        updater.status(request_id, 'failed', str(error)[:700])
                        updater.request_path.unlink(missing_ok=True)
            except Exception:
                pass
        time.sleep(max(0.5, min(args.poll_seconds, 30.0)))


if __name__ == '__main__':
    raise SystemExit(main())
