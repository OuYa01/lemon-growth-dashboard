# Move the Windows dashboard to E: and recover after reinstalling Windows

## Move the existing deployment

Use elevated PowerShell 7 on the lab workstation. Coordinate one maintenance
window and avoid running other installation or task-management commands during
cutover. Both existing ProgramData tasks must be running. Both scopes and the
entire SQLite database must be synthetic.

~~~powershell
$ErrorActionPreference = 'Stop'
Set-Location 'C:\Users\PC\lemon-growth-dashboard'
git switch feature/direct-ingestion
if ($LASTEXITCODE -ne 0) { throw 'Cannot select the deployment branch' }
git pull --ff-only origin feature/direct-ingestion
if ($LASTEXITCODE -ne 0) { throw 'Cannot update the deployment branch' }
git log -1 --oneline
$windows = Join-Path $PWD 'deploy\windows'
$move = Join-Path $windows 'Move-LemonDashboard.ps1'
$legacyManage = Join-Path $windows 'Manage-LemonDashboard.ps1'
$root = 'E:\CitrusGrowthMonitor'
$python = 'C:\Program Files\Python313\python.exe'
& $move -DeploymentRoot $root -PythonExe $python -PreflightOnly
& $legacyManage Backup
~~~

Check the displayed Git commit against the approved deployment commit. Save the
verified backup printed by the last command to a protected destination on a
different physical disk or an approved backup service. E: and C: share a disk.
Preserve an independently secured copy of the writer token and the clean source
repository for disaster recovery.

Pause Pi uploads and any other writers without altering their runtime files or
receipts. Freeze experiment writer and reader changes during the migration. Then turn off public Funnel. Keep private Serve on 443. Run these
commands with uploads paused:

~~~powershell
tailscale funnel --https=8443 off
if ($LASTEXITCODE -ne 0) { throw 'Verify that public Funnel is off before proceeding' }
& $move -DeploymentRoot $root -PythonExe $python -UploadsPaused
Set-Location "$root\repository"
$manage = Join-Path $PWD 'deploy\windows\Manage-LemonDashboard.ps1'
git status --short --branch
& $manage Status -DeploymentRoot $root
& $manage Status -DeploymentRoot $root -Public
Invoke-RestMethod 'http://127.0.0.1:8787/api/status'
(Invoke-RestMethod 'http://127.0.0.1:8788/api/data').summary
(Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck).StatusCode
tailscale serve status
~~~

The migration clones the reviewed commit independently into
E:\CitrusGrowthMonitor\repository and uses that checkout to install both
E: services. It recreates dependency directories with all-users Python.
Both scheduled tasks are registered disabled. The migration verifies the task
actions and localhost listener processes, scoped chart data, public ingestion
block and complete SQLite batch history against the legacy database. It creates
a verified migration-baseline.sqlite3 under the private E: backups and copies
the existing kit-managed logs and backups. Active app files, configuration,
credential, database, logs and backups live on E:. Windows, the Task Scheduler
service, all-users Python and Tailscale remain system prerequisites.

Expect the same four batches and 12 fruit-day measurements for the original
synthetic setup and 404 from public ingestion. Verify the existing private URL
from an authorized tailnet client, then explicitly restore Funnel:

~~~powershell
tailscale funnel --bg --https=8443 http://127.0.0.1:8788
if ($LASTEXITCODE -ne 0) { throw 'Public Funnel restore failed' }
tailscale funnel status
~~~

From a browser off the tailnet, check the HTTPS dashboard on port 8443 and
confirm that a token-free POST to /api/ingest still returns 404. Then resume
uploads. The migration keeps the same HTTPS upload URL and copies the original
machine-scope DPAPI credential on this Windows installation. It preserves
batch UUIDs, revisions and receipt times. The Pi can keep its token, pending
files and endpoint-specific receipts. The old C: tasks stay disabled and all
original files remain available.

Use the E: checkout for ongoing operations and backup. Copy verified backups
off this physical disk regularly:

~~~powershell
& $manage Backup -DeploymentRoot $root
~~~

Verify startup after the next planned reboot by checking both HTTPS views
before anyone signs in and running both Status commands afterward.

## Failed attempt, retry and rollback

Funnel stays off on failure. The migration first stops and disables any new
tasks. If the E: writer might have run, it restarts the originals only when
both databases match the cutover baseline. If the original deployment is
healthy again and the failed E: attempt has no database or an identical one,
retry with the same $move, $root and $python values. The script checks the
destination tasks are disabled, archives the failed E: root as a sibling, and
starts fresh. It retains both histories if they differ.

~~~powershell
& $move -DeploymentRoot $root -PythonExe $python -PreflightOnly -ArchiveFailedAttempt
& $move -DeploymentRoot $root -PythonExe $python -UploadsPaused -ArchiveFailedAttempt
~~~

After an interruption or for manual rollback, keep uploads paused and Funnel
off. From the elevated shell, use the original checkout. Stop every new task
registered at the expected destination before examining either history:

~~~powershell
Set-Location 'C:\Users\PC\lemon-growth-dashboard'
$root = 'E:\CitrusGrowthMonitor'
$python = 'C:\Program Files\Python313\python.exe'
$manage = Join-Path $PWD 'deploy\windows\Manage-LemonDashboard.ps1'
$runner = Join-Path $PWD 'deploy\windows\run_dashboard.py'
tailscale funnel --https=8443 off
if ($LASTEXITCODE -ne 0) { throw 'Confirm that Funnel is off before rollback' }
. .\deploy\windows\DeploymentPaths.ps1
foreach ($folder in 'LemonDashboardPublic','LemonDashboard') {
    $name = Get-LemonTaskName $root $folder
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) {
        if ($task.Actions.WorkingDirectory -ne (Join-Path $root "$folder\app")) { throw 'Unexpected task path' }
        & $manage Stop -DeploymentRoot $root -Public:($folder -eq 'LemonDashboardPublic')
    }
}
$oldPath = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'LemonDashboard\state\ingestion.sqlite3'
$newPath = Join-Path $root 'LemonDashboard\state\ingestion.sqlite3'
$old = & $python -I -B $runner manifest $oldPath
if ($LASTEXITCODE -ne 0) { throw 'Original SQLite verification failed' }
if (Test-Path -LiteralPath $newPath) {
    $new = & $python -I -B $runner manifest $newPath
    if ($LASTEXITCODE -ne 0 -or $old -cne $new) { throw 'History differs. Preserve both databases and reconcile first.' }
}
$legacyBase = [Environment]::GetFolderPath('CommonApplicationData')
$oldExperiments = Join-Path $legacyBase 'LemonDashboard\experiment-state\experiments.sqlite3'
$newExperiments = Join-Path $root 'LemonDashboard\experiment-state\experiments.sqlite3'
if (Test-Path -LiteralPath $newExperiments) {
    if (-not (Test-Path -LiteralPath $oldExperiments)) { throw 'Private experiment histories differ' }
    $oldGrantState = & $python -I -B $runner manifest $oldExperiments
    if ($LASTEXITCODE -ne 0) { throw 'Old private experiment verification failed' }
    $newGrantState = & $python -I -B $runner manifest $newExperiments
    if ($LASTEXITCODE -ne 0 -or $oldGrantState -cne $newGrantState) {
        throw 'Private experiment data or grants differ. Preserve both databases and reconcile.'
    }
}
& $manage Start
Invoke-RestMethod 'http://127.0.0.1:8787/api/status'
& $manage Start -Public
(Invoke-RestMethod 'http://127.0.0.1:8788/api/data').summary
(Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck).StatusCode
~~~

Check the original synthetic scope and counts and public 404 before restoring
Funnel. If E: contains newer or different batches, preserve both copies and
keep uploads paused. Back up the authoritative database and check its batch
history against the Pi receipts before switching endpoints or restoring anything.
The manager refuses to start an instance while another managed task for the
same port remains enabled. Use the manager for operations on either deployment.

## Recover after formatting C:

Current releases use the [Tailscale ingest grant](TAILNET_INGESTION.md).
Verify the new workstation's exact Tailscale addresses and restore
capability forwarding before restarting Pi uploads. Legacy DPAPI writer
instructions below are relevant only when rolling back to token-mode code.

1. Restore E: in Windows Disk Management and verify the NTFS data. Reinstall
   PowerShell 7, Git for Windows, all-users CPython 3.13 with pip, and
   Tailscale using the approved installers. Sign into the approved tailnet,
   enable unattended Tailscale operation and review grants before recreating
   any endpoints. Keep uploads paused and Funnel off.
2. From an elevated PowerShell 7 window, rebuild the deployment using the
   archived repository and a verified current database. If recovering from an older backup, reconcile
   private writer and reader grants before starting. These commands assume
   Windows has no old dashboard tasks. Use the latest independent backup if
   the preserved drive is unavailable, and restore the same clean source
   commit into the archive's repository directory first. Do not import the
   old machine's DPAPI blob. At the install prompt enter the original writer
   token from the approved password store or enter a replacement for both ends.

~~~powershell
$ErrorActionPreference = 'Stop'
Set-Location 'E:\'
$root = 'E:\CitrusGrowthMonitor'
$archive = 'E:\CitrusGrowthMonitor-recovery-source'
$python = 'C:\Program Files\Python313\python.exe'
if (Test-Path -LiteralPath $archive) { throw 'Choose a fresh archive path' }
$private = Get-Content -LiteralPath "$root\LemonDashboard\config.json" -Raw | ConvertFrom-Json
$public = Get-Content -LiteralPath "$root\LemonDashboardPublic\config.json" -Raw | ConvertFrom-Json
$expectedCommit = git -C "$root\repository" rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Restore the reviewed repository before proceeding' }
Move-Item -LiteralPath $root -Destination $archive
& "$archive\repository\deploy\windows\Manage-LemonDashboard.ps1" Initialize -DeploymentRoot $root
git clone --no-local --single-branch --branch feature/direct-ingestion -- "$archive\repository" "$root\repository"
if ($LASTEXITCODE -ne 0) { throw 'Source recovery failed. Preserve the archive.' }
$restoredCommit = git -C "$root\repository" rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $restoredCommit -cne $expectedCommit) { throw 'Recovered source commit differs' }
git -C "$root\repository" remote set-url origin 'https://github.com/OuYa01/lemon-growth-dashboard.git'
if ($LASTEXITCODE -ne 0) { throw 'Cannot set the Git remote' }
Set-Location "$root\repository"
$manage = Join-Path $PWD 'deploy\windows\Manage-LemonDashboard.ps1'
$runner = Join-Path $PWD 'deploy\windows\run_dashboard.py'
$sourceDb = "$archive\LemonDashboard\state\ingestion.sqlite3"
& $manage Install -PrepareOnly -DeploymentRoot $root -PythonExe $python -SourceDatabase $sourceDb -DeviceId $private.device_id -ExperimentId $private.experiment_id -Provenance $private.provenance
& $manage Install -PrepareOnly -Public -DeploymentRoot $root -PythonExe $python -DeviceId $public.device_id -ExperimentId $public.experiment_id
$before = & $python -I -B $runner manifest $sourceDb
if ($LASTEXITCODE -ne 0) { throw 'Archived SQLite verification failed' }
$after = & $python -I -B $runner manifest "$root\LemonDashboard\state\ingestion.sqlite3"
if ($LASTEXITCODE -ne 0 -or $before -cne $after) { throw 'Recovered database does not match the archive' }
& $manage Backup -DeploymentRoot $root
$sourceExperiments = "$archive\LemonDashboard\experiment-state\experiments.sqlite3"
if (Test-Path -LiteralPath $sourceExperiments) {
    & $manage RestoreExperiments -DeploymentRoot $root -SourceDatabase $sourceExperiments
    & $manage BackupExperiments -DeploymentRoot $root
}
& $manage Start -DeploymentRoot $root
& $manage Status -DeploymentRoot $root
& $manage Start -Public -DeploymentRoot $root
& $manage Status -Public -DeploymentRoot $root
(Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck).StatusCode
~~~

3. Verify the expected charts and counts locally and public ingestion returning
   404. Recreate only the approved missing mappings. Verify private HTTPS from
   the tailnet with normal hostname and certificate validation before enabling
   public Funnel.

~~~powershell
tailscale status
tailscale serve status
tailscale serve --bg --https=443 --accept-app-caps=citrus-monitor.local/cap/ingest http://127.0.0.1:8787
# After verifying private HTTPS and checking the synthetic public scope:
tailscale funnel --bg --https=8443 http://127.0.0.1:8788
~~~

4. Prefer the original Tailscale HTTPS hostname if the tailnet administrator
   can restore it on the correct node. If the hostname changes, set the Pi's
   CITRUS_DIRECT_URL in ~/.config/citrus-monitor/device.conf to the verified
   private HTTPS URL ending in /api/ingest. If the token changes, update its
   secure source. Use the commands below for an isolated synthetic check
   after confirming the active device configuration points to the approved
   synthetic runtime and scope. Choose a pending batch or an existing day for
   a replay. An unchanged URL with a saved receipt can skip transmission.

~~~bash
cd /home/ouya01/citrus-growth-monitor
export CITRUS_UPLOAD_TRANSPORT=direct
unset CITRUS_DIRECT_ALLOW_HTTP_TEST
read -rp 'Verified private HTTPS URL ending in /api/ingest: ' CITRUS_DIRECT_URL
export CITRUS_DIRECT_URL
read -rsp 'Direct writer token: ' CITRUS_DIRECT_WRITE_TOKEN
printf '\n'
export CITRUS_DIRECT_WRITE_TOKEN
read -rp 'Synthetic measurement day (YYYY-MM-DD): ' day
./citrus.sh upload "$day"
unset CITRUS_DIRECT_WRITE_TOKEN
~~~

Receipts are URL-specific. Replaying an identical stored batch is idempotent.
If the recovered backup predates acknowledged uploads, retain the Pi's
snapshots and receipts and reconcile missing batches and later revisions
before resuming uploads.

## Local tests

~~~powershell
python -B -m unittest discover -v
.\deploy\windows\Test-WindowsMigration.ps1
git diff --check
~~~

The PowerShell tests exercise path handling, simulated cuts and rollback,
Funnel status checks and task startup guards without changing live services.
