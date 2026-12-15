# Automatic SQLite backups

The backup task runs daily at 23:00 workstation time as SYSTEM using the
existing all-users Python. It can run without a logged-in user and can
catch up when the workstation becomes available after a missed run.
Task Scheduler ignores overlapping starts. The dashboard tasks and
their permissions stay in place.

Each verified set in E:\CitrusGrowthMonitor\Backups\Automatic contains
ingestion.sqlite3 and experiments.sqlite3. SQLite creates a consistent
online copy of each database and checks its integrity. These are separate
database snapshots taken during the same run. Only after both succeed does
the task publish the pair and remove completed automatic sets older than
30 days. Manual backups, unrecognized files and incomplete directories
are outside retention. Both the backup and log directories restrict access
to Administrators and SYSTEM. [Task Scheduler settings](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset)

## Install and verify

Use elevated PowerShell 7 after updating the dashboard feature checkout.

~~~powershell
$root = 'E:\CitrusGrowthMonitor'
Set-Location "$root\repository"
$backup = '.\deploy\windows\Manage-LemonBackups.ps1'
& $backup Install -DeploymentRoot $root
& $backup Run -DeploymentRoot $root
& $backup Status -DeploymentRoot $root
~~~

Run Status again after the task finishes. Expect LastTaskResult to be zero
and the log to list both verified databases. Then verify the newest pair:

~~~powershell
& $backup Verify -DeploymentRoot $root
~~~

The same Run and Status commands trigger and inspect later runs.
Inspect the rotating backup.log in Backups\Automatic if a run fails.
Installation requires both production database files and a protected
deployment root. If the backup directories already exist with unexpected
permissions, review and preserve them before installing. The script
does not widen existing permissions.

## Remove the schedule

~~~powershell
& $backup Remove -DeploymentRoot $root
~~~

Wait for a running backup to finish before removing the task. Removal
keeps all backups, logs, and installed backup scripts. Reinstall after
Windows recovery to recreate the task. E: backups are on the same physical
disk as production data. Keep separate protected copies off that disk.
