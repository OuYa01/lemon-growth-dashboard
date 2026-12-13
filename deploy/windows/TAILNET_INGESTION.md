# Token-free laboratory ingestion over Tailscale

The Windows private dashboard accepts v3 snapshots only through an exact
Tailscale application grant. The approved Pi sends JSON with op and snapshot.
Serve forwards the authenticated node's allowed scopes, and the receiver
checks the device, experiment, and provenance before writing. The public
Funnel instance keeps its existing routes and refuses ingestion.

## Restrict the grant to the Pi

Use a current patched Tailscale release on the Windows workstation. App
capability forwarding requires v1.92 or later. Run tailscale version and
tailscale ip -4 / tailscale ip -6 on the Pi and workstation to verify each
address. Merge the following **one object** into the existing tailnet grants
array, substituting the actual individual device addresses for the four
placeholders. Omit an IPv6 entry only if that device has no Tailscale IPv6
address. Keep existing viewer rules. Give this capability to the Pi addresses
only, without granting it to a user, group, wildcard, or subnet.

~~~json
{
  "src": ["<pi-ipv4>/32", "<pi-ipv6>/128"],
  "dst": ["<workstation-ipv4>/32", "<workstation-ipv6>/128"],
  "ip": ["tcp:443"],
  "app": {
    "citrus-monitor.local/cap/ingest": [
      {
        "device_id": "audit-pi",
        "experiment_id": "automation-test-01",
        "dataset_provenance": "synthetic"
      }
    ]
  }
}
~~~

Use the exact authorized values for the Pi's automation policy. Add the
original synthetic scope to this capability only if the Pi should continue
writing it. Before adding a research scope, provision its approved readers
and obtain approval for its actual scope and provenance. No grant change
relabels data already stored. Update the exact-address grant if the Pi is
re-enrolled under new Tailscale addresses.

Serve strips incoming capability headers and supplies its own. Waitress
must remain bound to localhost. Trust the Windows host and keep the private
listener behind Serve. The public mapping stays on port 8443 to localhost
8788. [Tailscale grants](https://tailscale.com/docs/reference/syntax/grants)
[Tailscale Serve application capabilities](https://tailscale.com/docs/features/tailscale-serve#app-capabilities-header)

## Windows activation

Use elevated PowerShell 7 after fetching the reviewed feature branch:

~~~powershell
$ErrorActionPreference = 'Stop'
$root = 'E:\CitrusGrowthMonitor'
Set-Location "$root\repository"
git switch feature/direct-ingestion
if ($LASTEXITCODE -ne 0) { throw 'Cannot select the dashboard branch' }
git pull --ff-only origin feature/direct-ingestion
if ($LASTEXITCODE -ne 0) { throw 'Cannot update the dashboard branch' }
$manage = Join-Path $PWD 'deploy\windows\Manage-LemonDashboard.ps1'
& $manage Backup -DeploymentRoot $root
tailscale version
tailscale serve status
tailscale funnel status
~~~

Copy the verified backup off the disk. If additional experiments already
exist, also run BackupExperiments and retain its verified copy. Then run:

~~~powershell
& $manage UpgradePrivate -DeploymentRoot $root
tailscale serve --bg --https=443 --accept-app-caps=citrus-monitor.local/cap/ingest http://127.0.0.1:8787
if ($LASTEXITCODE -ne 0) { throw 'Cannot configure private Serve' }
tailscale serve status
tailscale funnel status
~~~

The upgrade briefly restarts the private service. The new Windows runner
does not load the old DPAPI writer. Existing databases, batches, grants,
paths and the public task stay in place. Create a new scope only if it
does not already exist:

~~~powershell
& $manage CreateExperiment -DeploymentRoot $root -DeviceId audit-pi -ExperimentId automation-test-01 -Provenance synthetic
& $manage BackupExperiments -DeploymentRoot $root
~~~

For research, use the matching approved identifiers, -Provenance
operator_provided and -ReaderLogin containing the approved Tailscale
logins. Browser read access is separate from the ingest grant.

## Pi activation and verification

Run the monitor update from the Pi. Keep the existing runtime, authorized
scope and private HTTPS endpoint. Set CITRUS_DIRECT_AUTH=tailnet in the
selected device.conf only if using the manual upload command as well.
A configured older authorization for the same runtime, endpoint and scope
remains valid. Keep its snapshots and receipts.

~~~bash
cd /home/ouya01/citrus-growth-monitor
git fetch origin feature/direct-server-upload &&
git merge --ff-only FETCH_HEAD
./citrus.sh automation status
read -rp 'Private HTTPS URL ending in /api/ingest: ' endpoint
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H 'Content-Type: application/json' --data '{}' "$endpoint"
~~~

An authorized Pi should receive 400 for this intentionally incomplete
request. A different private tailnet client must receive 401 or be denied
by the network policy. Public HTTPS on port 8443 must return 404 for the
same request. No records are written by these checks.

Run ./citrus.sh automation run on the authorized Pi with a pending
synthetic snapshot. Confirm its scope in the private dashboard and run
again to verify receipt reuse. See the monitor's daily automation guide
for an isolated trial and cron installation. To suspend ingestion remove
the Pi's application grant. Restore the Serve capability forwarding after
Windows recovery before resuming uploads.
