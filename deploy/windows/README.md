# Windows boot deployment

For the current Windows receiver, follow the
[Tailscale ingestion procedure](TAILNET_INGESTION.md). The receiver uses
the private Serve capability grant. Old DPAPI files can remain for
rollback to the previous software.

This kit creates the LemonDashboard startup task under NT AUTHORITY\LocalService
with limited privileges and no interactive logon. After a failure, Task
Scheduler retries up to ten times at one-minute intervals. Waitress listens
only on 127.0.0.1:8787. The task uses the same local port as the existing
Tailscale Serve mapping. Existing networking and power settings stay in place.

## Install on the workstation

Use an elevated PowerShell 7 window. Review the checkout before running the
installer. Use all-users CPython under Program Files, readable by LocalService.
If the current interpreter is a per-user install, install CPython for all users
first. The installer builds a separate package directory for the task and keeps
the existing interactive virtual environment available for rollback.

Pause uploads and stop the current interactive Waitress with Ctrl+C. Record
the actual active SQLite path from its LEMON_INGEST_DB setting before closing
that terminal. If it was unset, Flask used runtime/ingestion.sqlite3 under the
checkout. The example below uses the synthetic scope from the deployment audit.
Use the exact identifiers that were used for the four successful uploads.

~~~powershell
Set-Location 'C:\Users\PC\lemon-growth-dashboard'
$deploy = '.\deploy\windows\Manage-LemonDashboard.ps1'
$python = Read-Host 'Full path to all-users python.exe under Program Files'
$sourceDb = Read-Host 'Full path to the active synthetic SQLite database'
$scope = @{
    DeviceId = 'audit-pi'
    ExperimentId = 'audit-10d'
    Provenance = 'synthetic'
}
& $deploy Install -PythonExe $python -SourceDatabase $sourceDb @scope
& $deploy Status
~~~

Enter the current writer token at the secure prompt to preserve the Pi's
configuration. The installer copies only dashboard source and static assets,
uses SQLite's backup API to migrate the complete database, and retains the
original database as a point-in-time copy. Resume uploads only after the new
dashboard shows the original scope and measurements. Existing data is never
overwritten by Install. The installer refuses a second install over the same
directory. If installation fails, preserve the directory and database. Before
retrying, resolve the failure, unregister any partial task, and move the old
protected directory to a separate archive. Use the newest verified database as
SourceDatabase. Keep backups and the archive outside the checkout.

ProgramData\LemonDashboard holds the installed app and packages, config.json,
writer.dpapi, state\ingestion.sqlite3, backups and rotating logs. Only SYSTEM
and Administrators have full access. LocalService can read executable files,
configuration and the DPAPI blob. It can write database state and logs.
Machine-scope DPAPI supports a noninteractive task on the same workstation.
The file ACL is essential because machine-scope DPAPI alone does not isolate
users. Other processes running under LocalService share that identity. The
token is removed from the process environment after Flask captures it and is
not written to configuration, task arguments or logs.

## Operate and verify

From the same elevated PowerShell checkout window:

~~~powershell
& $deploy Status
& $deploy Stop
& $deploy Start
& $deploy Restart
& $deploy Backup
& $deploy SetToken
& $deploy Uninstall
~~~

Choose a command as needed. Stop disables automatic startup until Start or
Restart re-enables it. SetToken prompts for a replacement and restarts the
task. Uninstall stops and unregisters the task and removes its saved token.
It retains the database, backups, installed files and logs.

Status reports task identity, state, scheduler result, the local endpoint and
recent log lines. Logs rotate at roughly 5 MB with three retained copies.
Backup uses SQLite's online backup API, checks integrity, and prints the
verified copy's path in the administrator-only backups directory. Store
periodic protected copies off the workstation as well. For restore, stop the
task, preserve the active DB and its SQLite sidecars, and use a verified
backup with matching scope. Reconcile Pi receipts if the restored backup
predates acknowledged uploads. To roll back to the interactive environment,
uninstall the task, then configure the previous Waitress command to read the
latest verified copy. The original pre-migration database remains available.

After the next planned reboot, open the existing Tailscale HTTPS dashboard
from an authorized viewer before anyone signs in to Windows. Check that it
shows the same synthetic scope and measurements. At the console, use:

~~~powershell
Set-Location 'C:\Users\PC\lemon-growth-dashboard'
.\deploy\windows\Manage-LemonDashboard.ps1 Status
Invoke-RestMethod 'http://127.0.0.1:8787/api/status'
tailscale serve status
~~~

Verify that the task is Running as LocalService and that LastRunTime and the
log startup time follow the reboot. Verify that the SQLite row count matches
the pre-reboot view and that an authorized synthetic upload is visible. Keep
the existing tailnet access controls. Public browser access is outside this kit.

Run local software tests from a clean configuration:

~~~powershell
python -B -m unittest discover -v
~~~

See [Public synthetic dashboard](PUBLIC.md) for the separate port 8788 task and Funnel instructions.

See [Drive migration and recovery](MIGRATION.md) for moving both tasks and data to a separate NTFS deployment root.

See [Private experiment scopes](EXPERIMENTS.md) for the private-only upgrade, separate writers and recovery.

See [Automatic database backups](BACKUPS.md) for the independent 23:00 backup task.
