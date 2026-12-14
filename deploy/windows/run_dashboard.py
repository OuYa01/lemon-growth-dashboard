"""Task Scheduler entry point and SQLite backup utility."""
from contextlib import closing
import ctypes
import hashlib
import getpass
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4
import re
import warnings

ROOT = Path(__file__).resolve().parents[1]


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def read_token(path):
    encrypted = path.read_bytes()
    buffer = (ctypes.c_ubyte * len(encrypted)).from_buffer_copy(encrypted)
    source, clear = Blob(len(buffer), buffer), Blob()
    decrypt = ctypes.WinDLL('crypt32', use_last_error=True).CryptUnprotectData
    decrypt.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    decrypt.restype = wintypes.BOOL
    if not decrypt(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(clear)):
        raise ctypes.WinError(ctypes.get_last_error())
    release = ctypes.WinDLL('kernel32').LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(clear.data, clear.size).decode('ascii')
    finally:
        ctypes.memset(clear.data, 0, clear.size)
        release(clear.data)


def backup_database(source, destination):
    """Make a consistent copy without overwriting either input or an existing backup."""
    source, destination = Path(source), Path(destination)
    uri = source.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as original:
        original.execute('SELECT 1 FROM daily_batches LIMIT 1').fetchone()
        with destination.open('xb'):
            pass
        try:
            deadline = time.monotonic() + 60

            def check_time(*_):
                if time.monotonic() >= deadline:
                    raise TimeoutError('SQLite backup exceeded 60 seconds')

            with closing(sqlite3.connect(destination)) as copy:
                original.backup(copy, pages=128, progress=check_time)
                if copy.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError('SQLite backup integrity check failed')
                return copy.execute('SELECT COUNT(*) FROM daily_batches').fetchone()[0]
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def database_manifest(database):
    """Digest all committed batch records, including their original receive time."""
    uri = Path(database).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute('BEGIN')
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity check failed')
        digest = hashlib.sha256()
        batches = 0
        for row in db.execute("""
            SELECT batch_id, device_id, experiment_id, dataset_provenance, date,
                   revision, received_at_utc, snapshot_json
            FROM daily_batches ORDER BY batch_id
            """):
            digest.update(json.dumps(row, ensure_ascii=True, separators=(',', ':')).encode() + b'\n')
            batches += 1
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'experiment_writers' AND type = 'table'").fetchone():
            digest.update(b'experiment writer registry\n')
            for row in db.execute('SELECT * FROM experiment_writers ORDER BY scope_id'):
                digest.update(json.dumps(row, ensure_ascii=True, separators=(',', ':')).encode() + b'\n')
    return {'batches': batches, 'sha256': digest.hexdigest()}


def check_public_database(database):
    uri = Path(database).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        # The public account cannot create WAL or shared-memory sidecars.
        if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
            raise ValueError('Public deployment requires a rollback-journal database; see PUBLIC.md')
        if db.execute("SELECT 1 FROM daily_batches WHERE dataset_provenance <> 'synthetic' LIMIT 1").fetchone():
            raise ValueError('Public deployment requires a synthetic-only database')


def restore_experiments(source, destination):
    from scope_store import verify_store

    destination = Path(destination)
    staging = destination.with_name(f'.restore-{uuid4().hex}.sqlite3')
    try:
        backup_database(source, staging)
        verify_store(staging)
        # Publish a verified file without overwriting an existing database.
        os.link(staging, destination)
    finally:
        staging.unlink(missing_ok=True)


def load_admin_modules():
    app = ROOT / 'app'
    source = app if (app / 'scope_store.py').is_file() else Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(source), str(ROOT / 'packages')]


def manage_writer(action, device, experiment, provenance, *reader_logins):
    from scope_store import change_writer, scope_identifier, token_digest

    scope = {'device_id': device, 'experiment_id': experiment, 'dataset_provenance': provenance}
    scope_identifier(scope)
    legacy = json.loads((ROOT / 'config.json').read_text(encoding='utf-8-sig'))
    if (device, experiment, provenance) == (legacy['device_id'], legacy['experiment_id'], legacy['provenance']):
        raise ValueError('Use legacy writer management for the default scope')
    digest = None
    if action in ('create', 'rotate'):
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            token = getpass.getpass('New writer token (64 lowercase hex characters): ')
            if not re.fullmatch(r'[0-9a-f]{64}', token):
                raise ValueError('Use a fresh 32-byte random writer token in lowercase hex')
            digest = token_digest(token)
        if digest == token_digest(read_token(ROOT / 'writer.dpapi')):
            raise ValueError('Generate a different writer for this scope')
    change_writer(ROOT / 'experiment-state' / 'experiments.sqlite3', action, scope, digest,
                  reader_logins=reader_logins)


def writer_diagnostic(exc):
    """Report actionable failures without printing credentials or configuration values."""
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, 'sqlite_errorname', type(exc).__name__)
        if isinstance(exc, sqlite3.IntegrityError):
            detail = 'Check for an existing scope or writer.'
        elif code.startswith(('SQLITE_CANTOPEN', 'SQLITE_READONLY', 'SQLITE_PERM', 'SQLITE_IOERR')):
            detail = 'Check write access to experiment-state, the database and SQLite journal files.'
        elif code.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')):
            detail = 'The experiment database is busy; retry.'
        else:
            detail = 'Check the private experiment database and schema.'
        return f'{code}: {detail}'
    if isinstance(exc, OSError):
        return (f'{type(exc).__name__} (errno {exc.errno}): '
                'Check installed config.json and permissions on the private experiment store.')
    if isinstance(exc, (getpass.GetPassWarning, EOFError)):
        return 'A secure interactive console is required for this writer action.'
    if isinstance(exc, (KeyError, json.JSONDecodeError)):
        return 'The installed config.json is malformed or missing a required field.'
    if str(exc) in {
        'Experiment already exists with different reader grants; use SetReaders.',
        'Expected the existing private experiment storage',
        'Use legacy writer management for the default scope',
        'Invalid writer or reader operation',
        'Invalid Tailscale reader login list',
        'Unsupported private experiment provenance',
        'Use a fresh 32-byte random writer token in lowercase hex',
        'Generate a different writer for this scope',
        'Unknown scope or unchanged writer',
    }:
        return str(exc)
    return 'Invalid scope arguments or experiment configuration.'


def serve(*, public=False):
    handler = RotatingFileHandler(ROOT / 'logs' / 'dashboard.log', maxBytes=5_000_000,
                                  backupCount=3, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format='%(asctime)s %(levelname)s %(name)s %(message)s')
    port = 8788 if public else 8787
    try:
        scope = json.loads((ROOT / 'config.json').read_text(encoding='utf-8-sig'))
        for key in list(os.environ):
            if key.startswith('LEMON_'):
                del os.environ[key]
        database = (ROOT.parent / 'LemonDashboard' if public else ROOT) / 'state' / 'ingestion.sqlite3'
        public_research = public and scope.get('publish_research') is True
        if public and scope['provenance'] != ('operator_provided' if public_research else 'synthetic'):
            raise ValueError('Invalid public publication configuration')
        os.environ.update(LEMON_MODE='direct', LEMON_DEVICE_ID=scope['device_id'],
                          LEMON_EXPERIMENT_ID=scope['experiment_id'], LEMON_DATA_PROVENANCE=scope['provenance'])
        if not public_research:
            os.environ['LEMON_INGEST_DB'] = str(database)
        if public:
            os.environ['LEMON_PUBLIC_READ_ONLY'] = '1'
            if public_research:
                os.environ['LEMON_PUBLIC_RESEARCH'] = '1'
        else:
            os.environ['LEMON_PUBLICATION_FILE'] = str(ROOT / 'published-research.json')
            os.environ['LEMON_EXPERIMENT_DB'] = str(ROOT / 'experiment-state' / 'experiments.sqlite3')
            os.environ.update(LEMON_INGEST_AUTH='tailnet',
                              LEMON_INGEST_DEVICE_ID=scope['device_id'],
                              LEMON_INGEST_EXPERIMENT_ID=scope['experiment_id'],
                              LEMON_INGEST_DATASET_PROVENANCE=scope['provenance'])
        sys.path[:0] = [str(ROOT / 'app'), str(ROOT / 'packages')]
        from server import app
        from waitress import serve as waitress_serve
        logging.info('Starting dashboard on 127.0.0.1:%d', port)
        # Let the public route gate return 404 for normal v3 POSTs before Flask dispatch.
        waitress_serve(app, listen=f'127.0.0.1:{port}', max_request_body_size=1_000_000,
                       expose_tracebacks=False)
        logging.error('Waitress returned unexpectedly')
    except Exception as exc:
        logging.error('Dashboard startup or runtime failure (%s)', type(exc).__name__)
    return 1


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == 'backup':
        count = backup_database(sys.argv[2], sys.argv[3])
        print(f'SQLite backup verified: {count} batches.')
    elif len(sys.argv) == 3 and sys.argv[1] == 'manifest':
        print(json.dumps(database_manifest(sys.argv[2])))
    elif len(sys.argv) == 3 and sys.argv[1] == 'check-public':
        check_public_database(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == 'restore-experiments':
        load_admin_modules()
        try:
            restore_experiments(*sys.argv[2:])
        except (OSError, ValueError, sqlite3.Error):
            print('Restore refused. Check the source and use a fresh private destination.', file=sys.stderr)
            raise SystemExit(2)
    elif len(sys.argv) >= 6 and sys.argv[1] == 'writer':
        load_admin_modules()
        try:
            manage_writer(*sys.argv[2:])
        except (OSError, ValueError, KeyError, sqlite3.Error, getpass.GetPassWarning, EOFError) as exc:
            print(f'Experiment operation refused: {writer_diagnostic(exc)}', file=sys.stderr)
            raise SystemExit(2)
        print('Experiment access updated.')
    elif sys.argv[1:] == ['public']:
        raise SystemExit(serve(public=True))
    elif len(sys.argv) == 1:
        raise SystemExit(serve())
    else:
        raise SystemExit('Usage: run_dashboard.py [public | manifest DATABASE | check-public DATABASE | backup SOURCE DESTINATION | restore-experiments SOURCE DESTINATION | writer ACTION DEVICE EXPERIMENT PROVENANCE]')
