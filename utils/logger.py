# -*- coding: utf-8 -*-
import sys
import os
import datetime
import zipfile
import re
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

from utils import file_lock

TIMESTAMP_REGEX = re.compile(r'^(?:\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]|\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')

DEFAULT_ARCHIVE_MAX_FILES = 10
DEFAULT_ARCHIVE_MAX_MB = 200

LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()


def debug(*args, **kwargs):
    """LOG_LEVEL=DEBUG일 때만 출력되는 상세 로그. 운영 컨테이너에서는 기본적으로 무음."""
    if LOG_LEVEL == 'DEBUG':
        print('[DEBUG]', *args, **kwargs)


def _read_nonnegative_int_env(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default

class ZipRotatingLogger:
    def __init__(self, filepath, max_bytes, archive_max_files=None, archive_max_bytes=None):
        self.filepath = filepath
        self.max_bytes = max_bytes
        self.log_dir = os.path.dirname(filepath) or "."
        self.filename = os.path.basename(filepath)
        self.archive_max_files = (
            _read_nonnegative_int_env('LOG_ARCHIVE_MAX_FILES', DEFAULT_ARCHIVE_MAX_FILES)
            if archive_max_files is None else max(0, int(archive_max_files))
        )
        self.archive_max_bytes = (
            _read_nonnegative_int_env('LOG_ARCHIVE_MAX_MB', DEFAULT_ARCHIVE_MAX_MB) * 1024 * 1024
            if archive_max_bytes is None else max(0, int(archive_max_bytes))
        )
        self._archive_pattern = re.compile(
            rf'^{re.escape(self.filename)}_\d{{8}}_\d{{6}}(?:_\d{{6}})?\.zip$'
        )
        os.makedirs(self.log_dir, exist_ok=True)
        self._at_line_start = True
        try:
            with self._locked_log():
                self._cleanup_archives()
        except OSError:
            pass

    @contextmanager
    def _locked_log(self):
        with open(self.filepath + '.lock', 'a+b') as lock:
            file_lock.flock(lock, file_lock.LOCK_EX)
            yield

    def _list_archives(self):
        archives = []
        try:
            entries = os.scandir(self.log_dir)
        except OSError:
            return archives

        with entries:
            for entry in entries:
                try:
                    if entry.is_file() and self._archive_pattern.match(entry.name):
                        stat = entry.stat()
                        archives.append((stat.st_mtime, entry.name, entry.path, stat.st_size))
                except OSError:
                    continue
        archives.sort(key=lambda archive: (archive[0], archive[1]))
        return archives

    def _cleanup_archives(self):
        archives = self._list_archives()
        total_bytes = sum(archive[3] for archive in archives)

        while archives and (
            len(archives) > self.archive_max_files
            or total_bytes > self.archive_max_bytes
        ):
            _, _, archive_path, archive_size = archives.pop(0)
            try:
                os.remove(archive_path)
                total_bytes -= archive_size
            except OSError:
                continue

    def _rotate(self):
        now = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        serial = 0
        while True:
            archive_name = f'{self.filename}_{now}_{serial:06d}.zip'
            archive = os.path.join(self.log_dir, archive_name)
            if not os.path.exists(archive):
                break
            serial += 1

        temporary = None
        try:
            with NamedTemporaryFile(prefix=self.filename + '.', suffix='.tmp',
                                    dir=self.log_dir, delete=False) as draft:
                temporary = draft.name
            with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as compressed:
                compressed.write(self.filepath, self.filename)
            os.replace(temporary, archive)
            # Leave the source intact until a complete archive is visible.
            with open(self.filepath, 'wb'):
                pass
            self._cleanup_archives()
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _format(self, message):
        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        chunks = []
        lines = message.split('\n')
        for index, line in enumerate(lines):
            if self._at_line_start and line.strip() and not TIMESTAMP_REGEX.match(line.strip()):
                line = f'[{now}] {line}'
            chunks.append(line)
            if index < len(lines) - 1:
                chunks.append('\n')
                self._at_line_start = True
            elif line:
                self._at_line_start = False
        return ''.join(chunks).encode('utf-8', errors='replace')

    def write(self, msg):
        if not msg:
            return
        try:
            message = str(msg)
        except Exception:
            message = repr(msg)

        try:
            with self._locked_log():
                data = self._format(message)
                try:
                    size = os.path.getsize(self.filepath)
                except FileNotFoundError:
                    size = 0
                if size and size + len(data) > self.max_bytes:
                    self._rotate()
                with open(self.filepath, 'ab') as current:
                    current.write(data)
        except OSError:
            pass

    def flush(self):
        pass

def print_msg(msg):
    """Timestamped print helper"""
    now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    msg_str = str(msg)
    if not TIMESTAMP_REGEX.match(msg_str.strip()):
        print(f"[{now_str}] {msg_str}")
    else:
        print(msg_str)

def setup_rotating_logger():
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    LOG_DIR = os.path.join(BASE_DIR, 'logs')
    LOG_FILE = os.path.join(LOG_DIR, 'media_server.log')

    zip_logger = ZipRotatingLogger(LOG_FILE, 10 * 1024 * 1024)
    sys.stdout = zip_logger
    sys.stderr = zip_logger
