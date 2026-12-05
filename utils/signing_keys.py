"""Session-key persistence and purpose-separated OPDS signing."""
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from utils.file_lock import LOCK_EX, flock


# This value shipped verbatim in older example .env files.
_OLD_EXAMPLE_KEY = 'yoursupersecretfixedkey12345!'
_OPDS_CONTEXT = b'BookOasis:OPDS:download:v1'


def _configured_key(name):
    value = os.environ.get(name, '')
    return value if value.strip() and value.strip() != _OLD_EXAMPLE_KEY else None


def _read_session_key(path):
    if path.is_symlink():
        raise ValueError('Unexpected key file type')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name == 'posix' and info.st_mode & 0o077):
            raise ValueError('Unsafe key file permissions')
        data = handle.read(66)
    if not re.fullmatch(rb'[0-9a-f]{64}\n?', data):
        raise ValueError('Invalid key file')
    return data.rstrip(b'\n').decode('ascii')


def session_signing_key(db_dir=None):
    """Keep injected keys byte-for-byte; create a private, durable key for other installs."""
    configured = _configured_key('SECRET_KEY')
    if configured is not None:
        return configured
    if db_dir is None:
        db_dir = Path(__file__).resolve().parents[1] / 'db'
    directory = Path(db_dir) / '.signing-keys'
    path = directory / 'session.key'
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or (os.name == 'posix' and info.st_mode & 0o022):
            raise ValueError('Unsafe key directory')
        existing = _read_session_key(path)
        if existing is not None:
            return existing

        # The stable sidecar coordinates creators. Re-read once the lock is held.
        lock_path = directory / 'session.lock'
        if lock_path.is_symlink():
            raise ValueError('Unexpected lock file type')
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(lock_path, flags, 0o600), 'r+b') as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError('Unexpected lock file type')
            flock(lock, LOCK_EX)
            existing = _read_session_key(path)
            if existing is not None:
                return existing

            key = secrets.token_hex(32)
            fd, temporary = tempfile.mkstemp(dir=directory, prefix='.session-')
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(key.encode('ascii') + b'\n')
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return key
    except (OSError, ValueError):
        raise RuntimeError('Cannot safely load or create the session key. Check db/.signing-keys permissions and the key file.') from None


def opds_signing_key(session_key):
    """Preserve a dedicated OPDS key. Derive a separate key when sharing the session secret."""
    explicit = _configured_key('SIGN_SECRET')
    session_bytes = session_key.encode('utf-8') if isinstance(session_key, str) else session_key
    if explicit is not None and explicit.encode('utf-8') != session_bytes:
        return explicit.encode('utf-8')
    return hmac.digest(session_bytes, _OPDS_CONTEXT, hashlib.sha256)
