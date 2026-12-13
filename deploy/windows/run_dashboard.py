"""Task Scheduler entry point and SQLite backup utility."""
from contextlib import closing
import ctypes
import hashlib
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import sys
import time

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
    return {'batches': batches, 'sha256': digest.hexdigest()}


def check_public_database(database):
    uri = Path(database).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        # The public account cannot create WAL or shared-memory sidecars.
        if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
            raise ValueError('Public deployment requires a rollback-journal database; see PUBLIC.md')
        if db.execute("SELECT 1 FROM daily_batches WHERE dataset_provenance <> 'synthetic' LIMIT 1").fetchone():
            raise ValueError('Public deployment requires a synthetic-only database')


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
        if public and scope['provenance'] != 'synthetic':
            raise ValueError('Public deployment requires synthetic provenance')
        os.environ.update(LEMON_MODE='direct', LEMON_INGEST_DB=str(database),
                          LEMON_DEVICE_ID=scope['device_id'], LEMON_EXPERIMENT_ID=scope['experiment_id'],
                          LEMON_DATA_PROVENANCE=scope['provenance'])
        if public:
            os.environ['LEMON_PUBLIC_READ_ONLY'] = '1'
        else:
            os.environ.update(LEMON_INGEST_TOKEN=read_token(ROOT / 'writer.dpapi'),
                              LEMON_INGEST_DEVICE_ID=scope['device_id'],
                              LEMON_INGEST_EXPERIMENT_ID=scope['experiment_id'],
                              LEMON_INGEST_DATASET_PROVENANCE=scope['provenance'])
        sys.path[:0] = [str(ROOT / 'app'), str(ROOT / 'packages')]
        try:
            from server import app
        finally:
            os.environ.pop('LEMON_INGEST_TOKEN', None)
        from waitress import serve as waitress_serve
        logging.info('Starting dashboard on 127.0.0.1:%d', port)
        waitress_serve(app, listen=f'127.0.0.1:{port}', max_request_body_size=1024 if public else 1_000_000,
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
    elif sys.argv[1:] == ['public']:
        raise SystemExit(serve(public=True))
    elif len(sys.argv) == 1:
        raise SystemExit(serve())
    else:
        raise SystemExit('Usage: run_dashboard.py [public | manifest DATABASE | check-public DATABASE | backup SOURCE DESTINATION]')
