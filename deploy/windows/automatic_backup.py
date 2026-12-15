"""Create and retain a verified pair of laboratory SQLite backups."""
from datetime import datetime, timedelta, timezone
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory

if __name__ == '__main__':
    # The task uses isolated Python. Import only the adjacent installed helper.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from run_dashboard import backup_database, database_manifest
else:
    from .run_dashboard import backup_database, database_manifest


SOURCES = {
    'ingestion.sqlite3': Path('LemonDashboard/state/ingestion.sqlite3'),
    'experiments.sqlite3': Path('LemonDashboard/experiment-state/experiments.sqlite3'),
}
SET_FORMAT = 'backup-%Y%m%dT%H%M%S%fZ'
LOG = logging.getLogger(__name__)


def plain_item(path, mode):
    info = path.lstat()
    return mode(info.st_mode) and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def completed_sets(output):
    """Only sets with our exact name and two regular database files are managed."""
    for folder in output.iterdir():
        if not re.fullmatch(r'backup-[0-9]{8}T[0-9]{12}Z', folder.name):
            continue
        try:
            stamp = datetime.strptime(folder.name, SET_FORMAT).replace(tzinfo=timezone.utc)
            if (not plain_item(folder, stat.S_ISDIR)
                    or {item.name for item in folder.iterdir()} != SOURCES.keys()
                    or not all(plain_item(folder / name, stat.S_ISREG) for name in SOURCES)):
                continue
        except (ValueError, FileNotFoundError):
            continue
        yield stamp, folder


def create_backup_set(root, now=None):
    output = root / 'Backups' / 'Automatic'
    try:
        for folder in (output.parent, output):
            if not plain_item(folder, stat.S_ISDIR):
                raise ValueError('Backup path must be a regular directory')
        with TemporaryDirectory(dir=output, prefix='.pending-') as temporary:
            staging = Path(temporary) / 'pair'
            staging.mkdir()
            counts = {}
            for name, relative in SOURCES.items():
                LOG.info('Verifying backup of %s', name)
                counts[name] = backup_database(root / relative, staging / name)
            # The staging parent survives this rename, so TemporaryDirectory
            # can clean up an incomplete run without touching published sets.
            stamp = now if now is not None else datetime.now(timezone.utc)
            destination = output / stamp.strftime(SET_FORMAT)
            if destination.exists():
                raise FileExistsError('A verified backup set already has this name')
            staging.rename(destination)
        LOG.info('Verified %s (%d ingestion batches, %d experiment batches)',
                 destination.name, *counts.values())
        cutoff = stamp - timedelta(days=30)
        for created, folder in completed_sets(output):
            if created < cutoff:
                for name in SOURCES:
                    (folder / name).unlink()
                folder.rmdir()
                LOG.info('Removed expired set %s', folder.name)
        return destination
    except (OSError, ValueError, sqlite3.Error) as exc:
        LOG.error('Backup task failed (%s, %s)', type(exc).__name__,
                  getattr(exc, 'sqlite_errorname', None) or getattr(exc, 'errno', None) or 'verification')
        raise


def verify_latest(output):
    latest = max(completed_sets(output), default=None)
    if latest is None:
        raise ValueError('No complete backup set found')
    _, folder = latest
    return folder.name, {name: database_manifest(folder / name)['batches'] for name in SOURCES}


def main():
    output = Path(__file__).resolve().parent
    if sys.argv[1:] == ['verify']:
        try:
            name, counts = verify_latest(output)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f'Backup verification failed ({type(exc).__name__}).', file=sys.stderr)
            return 1
        print(f'Verified {name}: {counts}')
        return 0
    if sys.argv[1:]:
        return 2
    handler = RotatingFileHandler(output / 'backup.log', maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    try:
        create_backup_set(output.parents[1])
    except (OSError, ValueError, sqlite3.Error):
        return 1
    finally:
        LOG.removeHandler(handler)
        handler.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
