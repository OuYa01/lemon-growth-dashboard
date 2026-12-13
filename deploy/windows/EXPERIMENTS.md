# Private experiment scopes

Use the [Tailscale ingestion procedure](TAILNET_INGESTION.md) on the
laboratory Windows services. The writer-token commands below are for
legacy token-mode deployments. For the Windows dashboard, use
CreateExperiment and manage write access in tailnet policy.

The original synthetic scope and DPAPI writer stay on the existing database.
The public service continues to use that database and its pinned synthetic
scope. Additional experiments, their writer digests, and approved research
readers live in the separate private experiment-state\experiments.sqlite3
database. NetworkService receives no access to this directory. A writer
authorizes exactly one device ID, experiment ID, and provenance. All writes
still use POST /api/ingest and the v3 contract.

Private dashboard users can choose synthetic experiments. A research
experiment appears only for a login explicitly allowed for that experiment.
The private service accepts the reader identity from the localhost Tailscale
Serve proxy. Tailscale supplies and sanitizes the identity header for
authenticated Serve traffic. Tagged clients without that header can upload
with an authorized writer. They cannot view research through the browser.
Keep the workstation and its other local processes trusted, since the reverse
proxy and local processes can both reach the loopback service.
[Tailscale Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

## Activate the code

After the reviewed source is available in the checkout, use elevated
PowerShell 7 on the workstation. Take a verified backup and copy it to an
approved backup destination on another physical disk. The upgrade stages
the app locally, then restarts only the private task to switch code. The
existing public task, port mappings, legacy SQLite database and original
writer stay in place. If the new private app fails its default-scope health
check, the command attempts to restore the previous app without reverting
either database. Schedule the brief private interruption.

~~~powershell
$ErrorActionPreference = 'Stop'
$root = 'E:\CitrusGrowthMonitor'
Set-Location "$root\repository"
$manage = Join-Path $PWD 'deploy\windows\Manage-LemonDashboard.ps1'
& $manage Backup -DeploymentRoot $root
tailscale serve status
tailscale funnel status
~~~

Confirm 443 maps privately to 127.0.0.1:8787 and Funnel 8443 points only to
127.0.0.1:8788. Save the printed backup off the disk before proceeding.

~~~powershell
& $manage UpgradePrivate -DeploymentRoot $root
(Invoke-RestMethod 'http://127.0.0.1:8787/api/data').summary
(Invoke-RestMethod 'http://127.0.0.1:8788/api/data').summary
(Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck).StatusCode
~~~

Expect 12 existing fruit-day measurements on the two default views and 404
from public ingestion, assuming the original dataset remains at the stated
four batches. Verify both HTTPS URLs from their usual clients.

## Create, rotate and revoke writers

Generate a fresh 32-byte random writer token encoded as 64 lowercase hex
characters using the approved credential manager. Enter it at the hidden
console prompt and transfer it to the intended Pi through the approved
credential channel. The command receives scope identifiers as arguments.
It stores a SHA-256 digest of the random writer token. Keep the raw token
in the credential manager and the selected monitor configuration's protected
writer file. Never enter the token as a shell parameter. Changes take effect
on the next request without restarting either task.

Create a disposable synthetic scope for the automation trial:

~~~powershell
$trial = @{
    DeploymentRoot = $root
    DeviceId = 'audit-pi'
    ExperimentId = 'automation-test-01'
    Provenance = 'synthetic'
}
& $manage CreateWriter @trial
~~~

Use those exact identifiers and the new writer in the monitor's isolated
synthetic trial. Select the trial in the private browser dashboard. The public
dashboard should still show only the original dataset.

Create a research writer only after approving the data scope, authorized
viewers and operator responsible for the credential. Use the exact,
case-sensitive Tailscale login for each approved viewer:

~~~powershell
$research = @{
    DeploymentRoot = $root
    DeviceId = Read-Host 'Approved research device ID'
    ExperimentId = Read-Host 'Approved research experiment ID'
    Provenance = 'operator_provided'
}
$readers = @((Read-Host 'Approved Tailscale reader login'))
& $manage CreateWriter @research -ReaderLogin $readers
~~~

Check from an approved and an unapproved private Tailscale account before
sending research data. An unapproved account cannot list the research
experiment or open its chart, status, anomaly or CSV route. Use the actual
private HTTPS URL for this check, since a direct browser connection to
localhost does not receive a Tailscale login.

Run only the desired operation below. Rotation replaces the writer and
revocation immediately blocks subsequent writes. Neither operation changes
saved snapshots, acknowledgements or reader permissions. The research
reader list can be replaced independently, and omitting ReaderLogin from
SetReaders removes all research readers.

~~~powershell
& $manage RotateWriter @trial
& $manage RevokeWriter @trial
& $manage SetReaders @research -ReaderLogin $readers
& $manage SetReaders @research
~~~

On the Pi, atomically replace the selected synthetic or research writer file
when rotating. This also releases the monitor's writer-rejection hold. Keep the
Pi's runtime, endpoint and receipts in place.

## Back up and recover

Run both backups. Store the copies with the appropriate research-data
protection off the physical disk. The additional backup contains the reader
allowlists and writer digests as well as the complete scope data. Neither
backup contains the legacy DPAPI blob or a plain writer token.

~~~powershell
& $manage Backup -DeploymentRoot $root
& $manage BackupExperiments -DeploymentRoot $root
~~~

During Windows recovery, reinstall the existing service with PrepareOnly and
restore the legacy SQLite and DPAPI writer using the
[drive recovery procedure](MIGRATION.md). Restore the private experiment
backup before starting the new private task:

~~~powershell
$experimentBackup = Read-Host 'Path to the verified private experiment backup'
& $manage RestoreExperiments -DeploymentRoot $root -SourceDatabase $experimentBackup
~~~

Restore refuses to overwrite an existing experiment database. When the
backup predates a writer or reader change, reconcile or revoke the restored
grants while the private task is still stopped. Writer digests for additional
scopes can survive a Windows recovery. The original DPAPI credential may
need to be entered again on the new Windows installation. During a drive
migration, freeze both uploads and access changes. The migration compares
both databases, including private grants, before completing or rolling back.
