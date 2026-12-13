"""Authenticated, append-only ingestion of v3 daily snapshots."""
from contextlib import closing
from datetime import datetime, timezone
from email.header import decode_header, HeaderParseError
import hmac
import json
import os
from pathlib import Path
import sqlite3

from flask import jsonify, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

import daily_contract as contract

SCOPE = ('device_id', 'experiment_id', 'dataset_provenance')
MAX_BYTES = 1_000_000
TAILNET_CAPABILITY = 'citrus-monitor.local/cap/ingest'
DEFAULT_DB = Path(__file__).resolve().parent / 'runtime' / 'ingestion.sqlite3'
SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_batches (
    batch_id TEXT PRIMARY KEY NOT NULL,
    device_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    dataset_provenance TEXT NOT NULL,
    date TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    received_at_utc TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    UNIQUE (device_id, experiment_id, dataset_provenance, date, revision)
)
"""


def commit_snapshot(db_path, batch, *, writer_digest=None):
    """Serialize guard checks and insert under one SQLite write transaction."""
    snapshot = json.dumps(batch, sort_keys=True, separators=(',', ':'), allow_nan=False)
    scope_day = tuple(batch[key] for key in (*SCOPE, 'date'))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=5, isolation_level=None)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if writer_digest is not None:
            from scope_store import authorized_scope

            if authorized_scope(db, writer_digest) != {key: batch[key] for key in SCOPE}:
                return 'unauthorized'
        db.execute(SCHEMA)
        previous = db.execute('SELECT snapshot_json FROM daily_batches WHERE batch_id = ?',
                              (batch['batch_id'],)).fetchone()
        if previous is not None:
            # A retry of an already accepted old batch is safe after a newer revision.
            return None if previous[0] == snapshot else 'batch_conflict'
        latest = db.execute("""
            SELECT MAX(revision) FROM daily_batches
            WHERE device_id = ? AND experiment_id = ? AND dataset_provenance = ? AND date = ?
            """, scope_day).fetchone()[0]
        if latest is not None and batch['revision'] <= latest:
            return 'revision_conflict' if batch['revision'] == latest else 'stale_revision'
        db.execute("""
            INSERT INTO daily_batches
                (batch_id, device_id, experiment_id, dataset_provenance, date,
                 revision, received_at_utc, snapshot_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (batch['batch_id'], *scope_day, batch['revision'],
                  datetime.now(timezone.utc).isoformat(), snapshot))
    # The context manager commits before the caller can acknowledge success.
    return None


def latest_snapshots(db_path, scope, *, synthetic_only=False):
    """Read a consistent view of the latest committed batch per scoped day."""
    try:
        db_path.stat()
    except FileNotFoundError:
        return []
    uri = db_path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        # Keep the synthetic-only check and snapshot query in one read transaction.
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'daily_batches'").fetchone() is None:
            return []
        if synthetic_only:
            if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                raise ValueError("Public reads require a rollback-journal database")
            if scope["dataset_provenance"] != "synthetic" or db.execute(
                    "SELECT 1 FROM daily_batches WHERE dataset_provenance <> 'synthetic' LIMIT 1").fetchone():
                raise ValueError("The public database must contain only synthetic data")
        rows = db.execute("""
            SELECT b.date, b.revision, b.batch_id, b.snapshot_json
            FROM daily_batches AS b
            WHERE b.device_id = ? AND b.experiment_id = ? AND b.dataset_provenance = ?
              AND b.revision = (
                  SELECT MAX(r.revision) FROM daily_batches AS r
                  WHERE r.device_id = b.device_id AND r.experiment_id = b.experiment_id
                    AND r.dataset_provenance = b.dataset_provenance AND r.date = b.date
              )
            ORDER BY b.date
            """, tuple(scope[key] for key in SCOPE)).fetchall()

    snapshots = []
    for day, revision, batch_id, text in rows:
        batch = contract.validate_payload(contract.loads(text))
        if (any(batch[key] != scope[key] for key in SCOPE)
                or (batch['date'], batch['revision'], batch['batch_id']) != (day, revision, batch_id)):
            raise ValueError('Stored snapshot metadata differs from its index')
        snapshots.append(batch)
    return snapshots


def error(code, status):
    return jsonify(ok=False, code=code), status


def tailnet_scopes(req):
    """Accept only exact scope grants forwarded by the trusted loopback Serve proxy."""
    if req.remote_addr not in ('127.0.0.1', '::1'):
        return []
    raw = req.headers.get('Tailscale-App-Capabilities', '')
    if not raw or len(raw) > 8192:
        return []
    try:
        if raw.startswith('=?'):
            raw = ''.join(part.decode('ascii') if isinstance(part, bytes) else part
                          for part, _ in decode_header(raw))
        capabilities = contract.loads(raw)
        scopes = capabilities.get(TAILNET_CAPABILITY) if isinstance(capabilities, dict) else None
        if not isinstance(scopes, list):
            return []
        for scope in scopes:
            contract.fields(scope, set(SCOPE))
            contract.identifier(scope['device_id'])
            contract.identifier(scope['experiment_id'])
            if scope['dataset_provenance'] not in ('synthetic', 'operator_provided'):
                return []
        return scopes
    except (ValueError, HeaderParseError, RecursionError):
        return []


def register_ingestion(app, environ=None):
    env = os.environ if environ is None else environ
    auth = env.get('LEMON_INGEST_AUTH', 'token')
    if auth not in ('token', 'tailnet'):
        raise ValueError('Unknown ingestion authentication mode')
    tailnet = auth == 'tailnet'
    token_bytes = None
    if not tailnet:
        token = env.get('LEMON_INGEST_TOKEN')
        if token is None:
            return
        if not 32 <= len(token) <= 256 or not token.isascii():
            raise ValueError('LEMON_INGEST_TOKEN must contain 32–256 ASCII characters')
        token_bytes = token.encode()
    scope = {key: env.get(f'LEMON_INGEST_{key.upper()}') for key in SCOPE}
    contract.identifier(scope['device_id'])
    contract.identifier(scope['experiment_id'])
    if scope['dataset_provenance'] not in contract.PROVENANCE:
        raise ValueError('Set LEMON_INGEST_DATASET_PROVENANCE to a v3 provenance value')
    db_path = Path(env.get('LEMON_INGEST_DB', DEFAULT_DB))
    private_db = Path(env['LEMON_EXPERIMENT_DB']) if env.get('LEMON_EXPERIMENT_DB') else None
    if private_db is not None:
        from scope_store import readers, scope_identifier, token_digest, writer_scope

        if db_path.resolve() == private_db.resolve():
            raise ValueError('Private experiments require a separate database')

    @app.post('/api/ingest')
    def ingest():
        grants = tailnet_scopes(request) if tailnet else []
        if tailnet and not grants:
            return error('unauthorized', 401)
        if request.mimetype != 'application/json':
            return error('unsupported_media_type', 415)
        if request.content_length is None:
            return error('length_required', 411)
        if request.content_length > MAX_BYTES:
            return error('payload_too_large', 413)
        try:
            envelope = contract.loads(request.get_data(cache=False).decode('utf-8'))
            contract.fields(envelope, {'op', 'snapshot'} if tailnet else {'op', 'token', 'snapshot'})
            if envelope['op'] != 'submit_daily':
                return error('invalid_request', 400)
        except RequestEntityTooLarge:
            return error('payload_too_large', 413)
        except (BadRequest, ValueError, RecursionError):
            return error('invalid_request', 400)

        target, allowed, digest = db_path, scope, None
        if not tailnet:
            supplied = envelope['token']
            if not isinstance(supplied, str) or not supplied.isascii() or not 32 <= len(supplied) <= 256:
                return error('unauthorized', 401)
            if not hmac.compare_digest(supplied.encode(), token_bytes):
                if private_db is None:
                    return error('unauthorized', 401)
                digest = token_digest(supplied)
                try:
                    allowed = writer_scope(private_db, digest)
                except (OSError, sqlite3.Error):
                    return error('storage_error', 503)
                if allowed is None:
                    return error('unauthorized', 401)
                if allowed == scope:
                    return error('unauthorized', 403)
                target = private_db
        try:
            batch = contract.validate_payload(envelope['snapshot'])
            if batch['revision'] > (1 << 63) - 1:
                raise ValueError('Revision exceeds SQLite integer range')
        except ValueError:
            return error('invalid_payload', 400)
        if tailnet:
            allowed = {key: batch[key] for key in SCOPE}
            if allowed not in grants:
                return error('unauthorized', 403)
            if allowed != scope:
                if private_db is None:
                    return error('unauthorized', 403)
                try:
                    if scope_identifier(allowed) not in readers(private_db, include_all=True):
                        return error('unauthorized', 403)
                except (OSError, ValueError, sqlite3.Error):
                    return error('storage_error', 503)
                target = private_db
        if any(batch[key] != value for key, value in allowed.items()):
            return error('unauthorized', 403)
        try:
            conflict = commit_snapshot(target, batch, writer_digest=digest)
        except (OSError, sqlite3.Error):
            return error('storage_error', 503)
        if conflict == 'unauthorized':
            return error(conflict, 401)
        if conflict:
            return error(conflict, 409)
        return jsonify(ok=True, v=3, status='committed', **allowed, date=batch['date'],
                       batch_id=batch['batch_id'], revision=batch['revision'],
                       rows=len(batch['measurements']))
