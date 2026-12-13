# Public synthetic dashboard on Windows

Use this only for a synthetic database on an approved test workstation.
The public process has no visitor login. Its allowed routes are GET and HEAD
for /, /api/data, /api/anomalies, /static/dashboard.js and /static/style.css.
It denies all other routes and methods, including /api/ingest, /api/status
and the server CSV endpoint. The chart filters and browser CSV export still
work from the synthetic chart data. Public responses can reveal the selected
device and experiment labels. Use synthetic labels too.

## Local installation

The private Windows kit must already be running on 127.0.0.1:8787 using
ProgramData\LemonDashboard\state\ingestion.sqlite3. For an existing
interactive installation, first follow the private migration in
[the Windows setup guide](README.md) during an approved maintenance window.

Run in elevated PowerShell 7 after installing the approved dashboard checkout.
Use the all-users Python interpreter and the scope of the existing synthetic
batches. The private service can remain running while installing the public
task.

~~~powershell
Set-Location 'C:\Users\PC\lemon-growth-dashboard'
$deploy = '.\deploy\windows\Manage-LemonDashboard.ps1'
$python = Read-Host 'Full path to all-users python.exe under Program Files'
$device = Read-Host 'Synthetic device ID'
$experiment = Read-Host 'Synthetic experiment ID'
& $deploy Install -Public -PythonExe $python -DeviceId $device -ExperimentId $experiment
& $deploy Status -Public
Invoke-RestMethod 'http://127.0.0.1:8788/api/data'
Invoke-RestMethod 'http://127.0.0.1:8787/api/status'
curl.exe -s -o NUL -w '%{http_code}' -X POST 'http://127.0.0.1:8788/api/ingest'
~~~

Expect 404 for the last command. The LemonDashboardPublic task launches
Waitress at boot without login, runs as NetworkService, and listens only on
127.0.0.1:8788. The public install has its own code, packages, scope config
and logs under ProgramData\LemonDashboardPublic. It prompts for no token.
The task uses read permissions on the private SQLite state directory and
SQLite mode=ro. This requires normal Windows traverse permissions on parent
directories and data files that inherit the directory ACL. The public task
gets no permission to the private writer credential. The NetworkService
identity is shared by other software using that identity. The database must
remain synthetic-only while public service is enabled. The app returns 503
for chart data if any non-synthetic batch appears. Use a separate data store
before placing research data on a workstation with an active public demo.

### Database locking and permissions

The public task uses read-only SQLite URI connections and rollback journaling
(the kit default is DELETE). During an ordinary private write, the reader
can see the previous committed revision and then the new revision once the
write commits. If a lock persists beyond SQLite's timeout or private crash
recovery is pending, the public API returns 503 and can be refreshed after
the private writer recovers. Routine reads never recover or remove journals.
NetworkService can traverse the state directory and read its immediate
files, including rollback journals. It cannot create or change them and
receives no permissions on the writer credential.

The installer rejects WAL rather than requiring the public identity to create
or update WAL sidecars. If the preflight reports WAL, take a verified SQLite
backup, stop both instances, and have an administrator restore rollback mode
before restarting the private instance and retrying public installation.
From the checkout in elevated PowerShell, using the approved machine Python:

~~~powershell
$db = Join-Path $env:ProgramData 'LemonDashboard\state\ingestion.sqlite3'
& $python -I -B -c 'import sqlite3,sys; from contextlib import closing; from pathlib import Path; uri=Path(sys.argv[1]).resolve(strict=True).as_uri()+"?mode=rw"; db=sqlite3.connect(uri,uri=True,timeout=5); result=db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]; db.close(); print(result); raise SystemExit(0 if result=="delete" else 1)' $db
~~~

Use this recovery command only for the confirmed WAL case. Leave the
connection settings unchanged if the database is already in rollback mode.

For local operations:

~~~powershell
& $deploy Status -Public
& $deploy Restart -Public
& $deploy Stop -Public
& $deploy Start -Public
& $deploy Uninstall -Public
~~~

Uninstall removes the public task and its read grant to the database directory.
The private task, data, and backups stay in place. Use the private Backup
command without -Public.

## Funnel after separate approval

From elevated PowerShell, inspect both mappings. Confirm Serve on HTTPS 443
still targets 127.0.0.1:8787 and 8443 is free. Funnel requires MagicDNS, tailnet
HTTPS certificates and a policy allowing Funnel for the workstation. Review
any admin-console prompt before approving policy changes. Never point Funnel
at port 8787.

~~~powershell
tailscale serve status
tailscale funnel status
tailscale funnel --bg --https=8443 http://127.0.0.1:8788
tailscale funnel status
tailscale serve status
~~~

Open the displayed https://HOST.TAILNET.ts.net:8443/ URL from a browser
outside the tailnet. Verify the charts show only the expected synthetic
scope and that POST /api/ingest returns 404. Verify from an authorized
tailnet device that the private HTTPS port 443 still works. Funnel and Serve
use separate HTTPS ports. See the [Funnel CLI](https://tailscale.com/docs/reference/tailscale-cli/funnel).

To remove public exposure, disable the 8443 mapping only, then stop the
public task. Repeat the status checks to confirm the private mapping remains.

~~~powershell
tailscale funnel --https=8443 off
& $deploy Stop -Public
tailscale serve status
~~~

[Additional experiment scopes](EXPERIMENTS.md) use a separate private database.
The public instance continues to read its pinned synthetic scope from the
original database.
