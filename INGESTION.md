# Direct ingestion API

Ingestion is opt-in. The existing CSV, demo and Google Sheets chart paths remain
available. Direct mode reads the ingestion database. The current Pi uploader
still targets Google Apps Script.

## HTTP contract

Send POST /api/ingest with Content-Type: application/json and a Content-Length
of at most 1,000,000 UTF-8 bytes. The envelope contains exactly these fields.

~~~json
{"op":"submit_daily","token":"<writer token>","snapshot":{}}
~~~

Replace the empty object with the complete monitor v3 daily snapshot. The
dashboard includes a copy of the monitor's dependency-free validator in
[daily_contract.py](daily_contract.py). Keep that copy aligned when changing the
contract. The server binds each writer to one configured device, experiment
and provenance.

New batches and identical retries return HTTP 200 with the same acknowledgement
fields as the Sheets receiver.

~~~json
{
  "ok": true, "v": 3, "status": "committed",
  "device_id": "test-pi", "experiment_id": "run-01",
  "dataset_provenance": "synthetic", "date": "2026-12-12",
  "batch_id": "3c6861b3-1bdd-4fa3-8587-2d9cd097c348", "revision": 1, "rows": 1
}
~~~

Errors return {"ok":false,"code":"..."}. Status codes include 400 for invalid
JSON or v3 snapshots, 401 for bad credentials, 403 for a scope mismatch, 409
for conflicting or stale revisions, 411 for missing length, 413 for large
bodies, 415 for a non-JSON request, and 503 for storage failure. Retry
transport failures and 503 responses with the same snapshot. Resolve 409
conflicts before submitting a different revision.

## SQLite

The default database is runtime/ingestion.sqlite3. The LEMON_INGEST_DB
environment variable selects another local path. The daily_batches table holds
batch_id (primary key), device_id, experiment_id, dataset_provenance, date,
revision, received_at_utc and snapshot_json (the full validated v3 snapshot).
The indexed unique key is (device_id, experiment_id, dataset_provenance, date,
revision). Query the highest revision for the selected scope and date when
reading current data. This retains all committed revisions, including
provenance, health, and validation details.

Each write uses BEGIN IMMEDIATE and acknowledges only after commit. An exact
retry returns the original acknowledgement even after a newer revision. An
unseen lower revision, a competing batch at the current revision, and a
changed snapshot using a known UUID all fail without overwriting history.
The request token is excluded from storage and responses. Keep the database,
authorized backups and tokens outside Git.

## Dashboard direct mode

Set LEMON_MODE=direct and select one dataset with LEMON_DEVICE_ID,
LEMON_EXPERIMENT_ID and LEMON_DATA_PROVENANCE. LEMON_INGEST_DB selects the
database for both ingestion and reads, defaulting to runtime/ingestion.sqlite3.
Reading needs no writer token. Ingestion still uses its own LEMON_INGEST_*
scope settings and writer token.

Each API request reads the highest committed revision per scoped day. A
health-only revision can replace an earlier day with measurements. The
charts, status, anomalies and download use these same rows and the existing
0.70 confidence filter. Diameters remain in centimeters. CSV timestamps
represent the measurement day. Missing or empty databases yield an empty
view. Database errors return 503. Direct mode never falls back to demo data.
Corrected diameters above 1,000 cm are retained in SQLite but the dashboard
returns 503 for that scope. This protects chart calculations and rendering.
Anomalies compare consecutive available measured days, even across gaps.

Use LEMON_MODE=remote for Sheets-synchronized CSV or LEMON_MODE=demo for
the existing local sources and demo fallback. Restrict network access to
dashboard read routes when serving research measurements.

## Local Windows test

In PowerShell 7 from the dashboard checkout, run the isolated suite.

~~~powershell
python -B -m unittest discover -v
~~~

For an optional loopback HTTP check, start the local development server with a
throwaway token. Paste the same throwaway token into both prompts.

~~~powershell
$env:LEMON_INGEST_TOKEN = Read-Host -MaskInput 'Temporary ASCII writer token (32+ characters)'
$env:LEMON_MODE = 'direct'
$env:LEMON_DEVICE_ID = 'test-pi'
$env:LEMON_EXPERIMENT_ID = 'run-01'
$env:LEMON_DATA_PROVENANCE = 'synthetic'
$env:LEMON_INGEST_DEVICE_ID = 'test-pi'
$env:LEMON_INGEST_EXPERIMENT_ID = 'run-01'
$env:LEMON_INGEST_DATASET_PROVENANCE = 'synthetic'
$env:LEMON_INGEST_DB = Join-Path ([IO.Path]::GetTempPath()) ("lemon-ingest-" + [guid]::NewGuid() + ".sqlite3")
try { python -B server.py } finally { Remove-Item Env:LEMON_INGEST_TOKEN }
~~~

From another PowerShell terminal in the same checkout:

~~~powershell
$batch = python -B -c 'import json; from test_ingestion import snapshot; print(json.dumps(snapshot()))' | ConvertFrom-Json
$writer = Read-Host -MaskInput 'Same temporary writer token'
try {
    $body = @{op='submit_daily'; token=$writer; snapshot=$batch} | ConvertTo-Json -Depth 15 -Compress
    1..2 | ForEach-Object {
        Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:5000/api/ingest' -ContentType 'application/json' -Body $body
    }
} finally { Remove-Variable writer, body -ErrorAction SilentlyContinue }
~~~

Both replies should acknowledge the same UUID. Check the new row without
restarting the server.

~~~powershell
Invoke-RestMethod 'http://127.0.0.1:5000/api/data'
Invoke-RestMethod 'http://127.0.0.1:5000/api/anomalies'
Invoke-RestMethod 'http://127.0.0.1:5000/api/download'
~~~

Open the dashboard at http://127.0.0.1:5000 and click **Refresh Data** after later
uploads. Keep the Flask development server on loopback. For deployment, use a production WSGI server with TLS
termination and tailnet access rules. Keep debug mode off and exclude request
bodies from proxy and application logs. Plan database backups. SQLite
serializes writes and can return 503 when busy. A process accepts one write
scope, so use separate configuration and tokens for test and research data.
