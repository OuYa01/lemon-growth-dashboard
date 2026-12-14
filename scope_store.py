"""Administration and lookup for experiments in the private database."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import daily_contract as contract


SCOPE = ('device_id', 'experiment_id', 'dataset_provenance')
PROVENANCE = ('synthetic', 'operator_provided')
GRANTS = """
CREATE TABLE IF NOT EXISTS experiment_writers (
    scope_id TEXT PRIMARY KEY NOT NULL,
    device_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    dataset_provenance TEXT NOT NULL CHECK (dataset_provenance IN ('synthetic', 'operator_provided')),
    writer_digest TEXT UNIQUE,
    reader_logins TEXT NOT NULL,
    UNIQUE (device_id, experiment_id, dataset_provenance)
)
"""


def scope_identifier(scope):
    contract.fields(scope, set(SCOPE))
    for key in SCOPE[:2]:
        contract.identifier(scope[key])
    if scope[SCOPE[2]] not in PROVENANCE:
        raise ValueError('Unsupported private experiment provenance')
    return hashlib.sha256(json.dumps([scope[key] for key in SCOPE]).encode()).hexdigest()


def token_digest(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def validate_readers(logins):
    if (not isinstance(logins, list) or len(logins) > 100 or
            any(not isinstance(login, str) or not re.fullmatch(r'[A-Za-z0-9_.+@-]{1,254}', login)
                for login in logins) or len(set(logins)) != len(logins)):
        raise ValueError('Invalid Tailscale reader login list')


def readers(path, login=None, *, include_all=False):
    """List explicitly provisioned scopes, including scopes with revoked writers."""
    if not path.exists():
        return {}
    uri = path.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        rows = db.execute("""
            SELECT scope_id, device_id, experiment_id, dataset_provenance, reader_logins
            FROM experiment_writers ORDER BY device_id, experiment_id, dataset_provenance
            """).fetchall()
    result = {}
    for key, device, experiment, provenance, stored in rows:
        scope = dict(zip(SCOPE, (device, experiment, provenance)))
        if key != scope_identifier(scope):
            raise ValueError('Invalid private experiment registry')
        logins = contract.loads(stored)
        validate_readers(logins)
        if include_all or provenance == 'synthetic' or login in logins:
            result[key] = scope
    return result


def authorized_scope(db, digest):
    row = db.execute("""
        SELECT device_id, experiment_id, dataset_provenance
        FROM experiment_writers WHERE writer_digest = ?
        """, (digest,)).fetchone()
    return dict(zip(SCOPE, row)) if row else None


def writer_scope(path, digest):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro',
                                 uri=True, timeout=5)) as db:
        return authorized_scope(db, digest)


def change_writer(path, action, scope, digest=None, *, reader_logins=()):
    """Provision a scope or update its single writer without restarting Waitress."""
    from ingestion import SCHEMA

    key = scope_identifier(scope)
    logins = list(reader_logins)
    validate_readers(logins)
    if (action not in ('create', 'provision', 'rotate', 'revoke', 'readers')
            or (action in ('revoke', 'readers', 'provision')) != (digest is None)
            or (scope[SCOPE[2]] == 'synthetic' and (logins or action == 'readers'))
            or (logins and action not in ('create', 'provision', 'readers'))
            or (action in ('create', 'provision') and scope[SCOPE[2]] == 'operator_provided' and not logins)):
        raise ValueError('Invalid writer or reader operation')
    if digest is not None:
        contract.digest(digest)
    if not path.parent.is_dir() or (action not in ('create', 'provision') and not path.is_file()):
        raise ValueError('Expected the existing private experiment storage')
    with closing(sqlite3.connect(path, isolation_level=None, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(GRANTS)
        db.execute(SCHEMA)
        if action in ('create', 'provision'):
            if action == 'provision':
                existing = db.execute(
                    'SELECT reader_logins FROM experiment_writers WHERE scope_id = ?', (key,)
                ).fetchone()
                if existing is not None:
                    if contract.loads(existing[0]) != sorted(logins):
                        raise ValueError('Experiment already exists with different reader grants; use SetReaders.')
                    return key
            db.execute('INSERT INTO experiment_writers VALUES (?, ?, ?, ?, ?, ?)',
                       (key, *(scope[k] for k in SCOPE), digest, json.dumps(sorted(logins))))
        elif action == 'readers':
            if not db.execute('UPDATE experiment_writers SET reader_logins = ? WHERE scope_id = ?',
                              (json.dumps(sorted(logins)), key)).rowcount:
                raise ValueError('Unknown scope')
        else:
            previous = db.execute('SELECT writer_digest FROM experiment_writers WHERE scope_id = ?', (key,)).fetchone()
            if previous is None or (action == 'rotate' and previous[0] == digest):
                raise ValueError('Unknown scope or unchanged writer')
            db.execute('UPDATE experiment_writers SET writer_digest = ? WHERE scope_id = ?', (digest, key))
    return key


def verify_store(path: Path):
    """Check that the additional database contains only registered measurements."""
    registry = readers(path, include_all=True)
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro',
                                 uri=True, timeout=5)) as db:
        scopes = db.execute('SELECT DISTINCT device_id, experiment_id, dataset_provenance FROM daily_batches').fetchall()
    for row in scopes:
        if scope_identifier(dict(zip(SCOPE, row))) not in registry:
            raise ValueError('Private measurement scope is not registered')
