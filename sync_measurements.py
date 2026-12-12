"""Synchronize one experiment's daily measurements from the private Sheets receiver."""
import csv
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

ROOT = Path(__file__).resolve().parent
SCOPE = {'device_id': 'LEMON_DEVICE_ID', 'experiment_id': 'LEMON_EXPERIMENT_ID',
         'dataset_provenance': 'LEMON_DATA_PROVENANCE'}
COLUMNS = ('timestamp', 'lemon_id', 'diameter_cm', 'confidence',
           *SCOPE, 'timezone', 'batch_id', 'revision')


def configuration(environ=None):
    env = os.environ if environ is None else environ
    scope = {key: env.get(setting, '') for key, setting in SCOPE.items()}
    for field in ('device_id', 'experiment_id'):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', scope[field]):
            raise ValueError('Invalid device or experiment ID')
    if scope['dataset_provenance'] not in ('operator_provided', 'synthetic', 'demonstration', 'unknown'):
        raise ValueError('Explicit dataset provenance required')
    return scope


def csv_path(scope):
    # Hash the exact case-sensitive scope, even on case-insensitive filesystems.
    name = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    return ROOT / 'runtime' / (name + '.csv')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(endpoint, message):
    opener = build_opener(NoRedirect())
    request = Request(endpoint, json.dumps(message).encode(), {'Content-Type': 'application/json'})
    try:
        response = opener.open(request, timeout=20)
    except HTTPError as exc:
        with exc:
            location = exc.headers.get('Location', '')
            if exc.code not in (302, 303) or not re.fullmatch(r'https://script\.googleusercontent\.com/[^\s#]+', location):
                raise
        # Google's response redirect is a GET; it does not receive the POST body.
        response = opener.open(location, timeout=20)
    with response:
        content = response.read(8_000_001)
        if response.status != 200 or len(content) > 8_000_000:
            raise ValueError('Invalid export response')
        return json.loads(content)


def csv_rows(reply, scope):
    expected = {'ok', 'v', 'days', *SCOPE}
    if (not isinstance(reply, dict) or set(reply) != expected or reply['ok'] is not True
            or type(reply['v']) is not int or reply['v'] != 3
            or any(reply[key] != value for key, value in scope.items())
            or not isinstance(reply['days'], list) or not reply['days']):
        raise ValueError('Expected at least one committed day for the selected scope')
    rows, dates, batch_ids = [], set(), set()
    for day in reply['days']:
        if not isinstance(day, dict) or set(day) != {'date', 'timezone', 'batch_id', 'revision', 'measurements'}:
            raise ValueError('Invalid export day')
        stamp, batch = day['date'], day['batch_id']
        if (not isinstance(stamp, str) or date.fromisoformat(stamp).isoformat() != stamp or stamp in dates
                or not isinstance(batch, str) or str(UUID(batch)) != batch or batch in batch_ids
                or type(day['revision']) is not int or day['revision'] < 1
                or not isinstance(day['timezone'], str)
                or not re.fullmatch(r'[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*', day['timezone'])
                or not isinstance(day['measurements'], list)):
            raise ValueError('Invalid day identity')
        dates.add(stamp)
        batch_ids.add(batch)
        fruits = set()
        for entry in day['measurements']:
            if not isinstance(entry, dict) or set(entry) != {'fruit_id', 'diameter_cm', 'model_confidence'}:
                raise ValueError('Invalid export measurement')
            fruit, diameter, confidence = (entry[key] for key in ('fruit_id', 'diameter_cm', 'model_confidence'))
            if (type(fruit) is not int or fruit < 0 or fruit in fruits
                    or type(diameter) not in (int, float) or not math.isfinite(diameter) or diameter <= 0
                    or type(confidence) not in (int, float) or not 0 <= confidence <= 1):
                raise ValueError('Invalid or duplicate fruit measurement')
            fruits.add(fruit)
            rows.append((stamp, fruit, diameter, confidence, *(scope[key] for key in SCOPE),
                         day['timezone'], batch, day['revision']))
    return sorted(rows, key=lambda row: (row[0], row[1]))


def synchronize(endpoint, token, scope, destination, *, download=fetch):
    # Keep overlapping syncs from replacing a newer export with an older one.
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = destination.with_suffix('.lock')
    with lock.open('x'):
        pass
    try:
        reply = download(endpoint, {'op': 'export_daily', 'token': token, **scope})
        rows = csv_rows(reply, scope)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='', delete=False,
                                         dir=destination.parent, suffix='.tmp') as stream:
            temp = Path(stream.name)
            try:
                writer = csv.writer(stream)
                writer.writerow(COLUMNS)
                writer.writerows(rows)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                os.replace(temp, destination)
            finally:
                stream.close()
                temp.unlink(missing_ok=True)
    finally:
        lock.unlink()
    return len(rows)


def main():
    try:
        scope = configuration()
        endpoint = os.environ.get('LEMON_SHEETS_URL', '')
        token = os.environ.get('LEMON_SHEETS_READ_TOKEN', '')
        if (not re.fullmatch(r'https://script\.google\.com/macros/s/[\w-]+/exec', endpoint)
                or not 32 <= len(token) <= 256):
            raise ValueError('Missing or invalid synchronization settings')
        count = synchronize(endpoint, token, scope, csv_path(scope))
    except (OSError, ValueError, OverflowError):
        print('Sync failed. Check the endpoint, reader access, scope and local sync lock. Previous CSV kept.',
              file=sys.stderr)
        return 1
    print(f'Synchronized {count} fruit-day measurements.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
