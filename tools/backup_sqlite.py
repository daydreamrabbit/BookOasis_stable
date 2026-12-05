"""Create and verify online BookOasis SQLite backups for a maintenance job."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from uuid import uuid4


MEDIA_NAMES = tuple(f'media_{kind}.db' for kind in ('general', 'adult', 'audiobook', 'video'))
AUXILIARY_NAMES = ('folder_watch.db', 'metadata_collection_history.db')
MANIFEST_NAME = 'manifest.json'


def readonly_connection(path):
    uri = path.as_uri()
    if path.drive.startswith('\\\\'):
        # On Windows SQLite needs an empty URI authority for UNC shares.
        uri = 'file:////' + uri[len('file://'):]
    return sqlite3.connect(uri + '?mode=ro', uri=True, timeout=1.0)


def digest(path):
    check = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            check.update(chunk)
    return check.hexdigest()


def integrity(connection, name):
    if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError(f'SQLite integrity check failed for {name}')
    return sum(1 for _ in connection.execute('PRAGMA foreign_key_check'))


def copy_database(source, target, deadline):
    started_at = datetime.now(timezone.utc).isoformat()
    target.touch(mode=0o600, exist_ok=False)

    def check_deadline(_status, _remaining, _total):
        if time.monotonic() >= deadline:
            raise TimeoutError(f'SQLite backup timed out for {source.name}')

    with closing(readonly_connection(source)) as incoming, closing(sqlite3.connect(target)) as copy:
        incoming.backup(copy, pages=128, progress=check_deadline, sleep=0.05)
        mode, = copy.execute('PRAGMA journal_mode=DELETE').fetchone()
        if mode.lower() != 'delete':
            raise ValueError(f'Could not make a standalone backup of {source.name}')
        foreign_key_issues = integrity(copy, source.name)
    return {
        'sha256': digest(target),
        'bytes': target.stat().st_size,
        'foreign_key_issues': foreign_key_issues,
        'snapshot_start_utc': started_at,
    }


def create_backup(source, destination_root, *, auxiliary_only=False, timeout=300.0):
    source = Path(source).resolve(strict=True)
    destination_root = Path(destination_root).resolve(strict=True)
    if not source.is_dir() or not destination_root.is_dir():
        raise ValueError('Source and destination root must be existing directories')
    if destination_root == source or source in destination_root.parents:
        raise ValueError('Choose a destination outside the source directory')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Backup timeout must be positive and finite')

    mode = 'auxiliary' if auxiliary_only else 'sqlite'
    optional_names = [name for name in AUXILIARY_NAMES if (source / name).exists()]
    names = optional_names if auxiliary_only else [*MEDIA_NAMES, *optional_names]
    if not names:
        raise ValueError('No BookOasis auxiliary SQLite databases found')
    for name in names:
        candidate = source / name
        if not candidate.is_file() or candidate.stat().st_size == 0:
            raise ValueError(f'Missing or empty SQLite database: {name}')

    started = datetime.now(timezone.utc)
    deadline = time.monotonic() + timeout
    folder_name = 'bookoasis-' + started.strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid4().hex[:8]
    final = destination_root / folder_name
    manifest = {
        'format': 1,
        'mode': mode,
        'start_utc': started.isoformat(),
        'absent_auxiliary_files': [name for name in AUXILIARY_NAMES if name not in optional_names],
        'files': {},
    }
    with tempfile.TemporaryDirectory(dir=destination_root, prefix='.bookoasis-backup-') as staging:
        bundle = Path(staging) / 'bundle'
        bundle.mkdir(mode=0o700)
        for name in names:
            manifest['files'][name] = copy_database((source / name).resolve(strict=True), bundle / name, deadline)
        manifest['completed_utc'] = datetime.now(timezone.utc).isoformat()
        manifest_path = bundle / MANIFEST_NAME
        manifest_path.touch(mode=0o600, exist_ok=False)
        with manifest_path.open('w', encoding='utf-8') as stream:
            json.dump(manifest, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        bundle.rename(final)
    return final, manifest


def verify_backup(directory):
    directory = Path(directory).resolve(strict=True)
    manifest_path = directory / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise ValueError('The backup manifest must be a file in this backup')
    manifest = json.loads(manifest_path.read_text('utf-8'))
    if not isinstance(manifest, dict) or manifest.get('format') != 1:
        raise ValueError('Unrecognized backup manifest')
    mode = manifest.get('mode')
    files = manifest.get('files')
    absent = manifest.get('absent_auxiliary_files')
    if (mode not in ('sqlite', 'auxiliary') or not isinstance(files, dict) or not files
            or not isinstance(absent, list) or any(name not in AUXILIARY_NAMES for name in absent)):
        raise ValueError('Invalid backup manifest')
    required = set(MEDIA_NAMES) if mode == 'sqlite' else set()
    if set(files) != (required | (set(AUXILIARY_NAMES) - set(absent))):
        raise ValueError('Backup files do not match the manifest mode')

    for name, description in files.items():
        file = directory / name
        if file.is_symlink() or not file.is_file():
            raise ValueError(f'Missing backup database: {name}')
        if (not isinstance(description, dict) or description.get('bytes') != file.stat().st_size
                or description.get('sha256') != digest(file)):
            raise ValueError(f'Backup size or SHA-256 mismatch for {name}')
        with closing(readonly_connection(file)) as connection:
            foreign_key_issues = integrity(connection, name)
        if description.get('foreign_key_issues') != foreign_key_issues:
            raise ValueError(f'Unexpected foreign-key check result for {name}')
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('create', help='publish a new timestamped backup after validation')
    create.add_argument('source', type=Path, help='BookOasis database directory')
    create.add_argument('destination_root', type=Path, help='existing backup volume directory')
    create.add_argument('--auxiliary-only', action='store_true', help='SQLite side databases for a MariaDB install')
    create.add_argument('--timeout', type=float, default=300, help='maximum seconds spent copying SQLite data')
    verify = commands.add_parser('verify', help='verify a completed backup before restoring')
    verify.add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'create':
            location, manifest = create_backup(
                args.source, args.destination_root, auxiliary_only=args.auxiliary_only, timeout=args.timeout,
            )
        else:
            location, manifest = args.directory, verify_backup(args.directory)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f'BookOasis backup error: {error}', file=sys.stderr)
        return 1

    foreign_key_issues = sum(file['foreign_key_issues'] for file in manifest['files'].values())
    print(f'{location} | {len(manifest["files"])} SQLite files verified | foreign-key issues: {foreign_key_issues}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
