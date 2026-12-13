#Requires -Version 7.0
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$DeploymentRoot,
    [Parameter(Mandatory)][string]$PythonExe,
    [switch]$PreflightOnly,
    [switch]$UploadsPaused,
    [switch]$ArchiveFailedAttempt
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'DeploymentPaths.ps1')
$manage = Join-Path $PSScriptRoot 'Manage-LemonDashboard.ps1'
$runner = Join-Path $PSScriptRoot 'run_dashboard.py'
$sourceRepo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$branch = 'feature/direct-ingestion'
$origin = 'https://github.com/OuYa01/lemon-growth-dashboard.git'
$legacy = [Environment]::GetFolderPath('CommonApplicationData')
$destination = Get-LemonDeploymentRoot $DeploymentRoot
$repository = Join-Path $destination 'repository'
$sourceDB = Join-Path $legacy 'LemonDashboard\state\ingestion.sqlite3'
$destDB = Join-Path $destination 'LemonDashboard\state\ingestion.sqlite3'
$sourceExperiments = Join-Path $legacy 'LemonDashboard\experiment-state\experiments.sqlite3'
$destExperiments = Join-Path $destination 'LemonDashboard\experiment-state\experiments.sqlite3'
$services = @(
    @{ Folder='LemonDashboard'; Port=8787; Public=$false },
    @{ Folder='LemonDashboardPublic'; Port=8788; Public=$true }
)

function Invoke-LemonCutover($StopOld, $PrepareNew, $StartNew, $StopNew, $RestoreOld) {
    try {
        & $StopOld
        & $PrepareNew
        & $StartNew
    } catch {
        $failure = $_
        try {
            & $StopNew
            & $RestoreOld
        } catch {
            throw "Migration failed: $failure. Automatic rollback stopped: $_. Keep uploads paused and preserve both deployments."
        }
        throw "Migration failed and the original tasks were restarted: $failure"
    }
}

function Copy-ReviewedRepository($sourceRepo, $repository, $branch, $origin, $head) {
    & git clone --no-local --single-branch --branch $branch -- $sourceRepo $repository
    if ($LASTEXITCODE -ne 0) { throw 'Could not clone the dashboard source to the destination.' }
    & git -C $repository remote set-url origin $origin
    if ($LASTEXITCODE -ne 0) { throw 'Could not record the canonical Git remote.' }
    $cloned = & git -C $repository rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $cloned -cne $head) { throw 'Destination checkout does not match the reviewed source commit.' }
}

function Get-Manifest([string]$Database) {
    $text = & $PythonExe -I -B $runner manifest $Database
    if ($LASTEXITCODE -ne 0) { throw 'Cannot verify database integrity and snapshot manifest.' }
    return $text | ConvertFrom-Json
}

function Assert-SameManifest($Expected, [string]$Database) {
    $actual = Get-Manifest $Database
    if ($actual.sha256 -cne $Expected.sha256 -or $actual.batches -ne $Expected.batches) {
        throw "Batch history differs in $Database"
    }
}

function Get-ExperimentManifest([string]$Database) {
    if (Test-Path -LiteralPath $Database) { return Get-Manifest $Database }
    return $null
}

function Assert-SameExperiments($Expected, [string]$Database) {
    $actual = Get-ExperimentManifest $Database
    if (($null -eq $actual) -ne ($null -eq $Expected) -or $actual.sha256 -cne $Expected.sha256 -or
        $actual.batches -ne $Expected.batches) {
        throw "Private experiment history or writer grants differ in $Database"
    }
}

function Assert-PublicOffline {
    $status = & tailscale serve status --json
    if ($LASTEXITCODE -ne 0) { throw 'Cannot verify Tailscale Serve and Funnel state.' }
    if (Test-LemonPublicMapping ($status | ConvertFrom-Json -AsHashtable)) {
        throw 'Turn off public Funnel on 8443 and remove any other public mapping before cutover.'
    }
}

function Assert-NewService($Service) {
    $folder = Join-Path $destination $Service.Folder
    $app = Join-Path $folder 'app'
    $entry = Join-Path $app 'run_dashboard.py'
    $task = Get-ScheduledTask -TaskName (Get-LemonTaskName $destination $Service.Folder)
    if ($task.State -ne 'Running' -or -not $task.Settings.Enabled -or @($task.Actions).Count -ne 1 -or
        $task.Actions[0].WorkingDirectory -ne $app -or $task.Actions[0].Execute -ne $PythonExe -or
        -not $task.Actions[0].Arguments.Contains('"' + $entry + '"')) {
        throw "Unexpected scheduled action or state for $($task.TaskName)."
    }
    $listeners = @(Get-NetTCPConnection -LocalPort $Service.Port -State Listen)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') {
        throw "Expected a single localhost listener on port $($Service.Port)."
    }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($listeners[0].OwningProcess)"
    if (-not $process.CommandLine -or -not $process.CommandLine.Contains($entry)) {
        throw "Port $($Service.Port) is not served by $entry."
    }
    foreach ($relative in @('config.json','logs\dashboard.log','app\run_dashboard.py','packages')) {
        $item = Get-Item -LiteralPath (Join-Path $folder $relative)
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected link: $($item.FullName)" }
    }
}

function Assert-DisabledTask($Task, [string]$ExpectedApp) {
    if ($Task.Settings.Enabled -or $Task.State -ne 'Disabled' -or @($Task.Actions).Count -ne 1 -or
        $Task.Actions[0].WorkingDirectory -ne $ExpectedApp) {
        throw "Expected $($Task.TaskName) to be disabled at $ExpectedApp."
    }
}

function Read-View([int]$Port) {
    $response = Invoke-RestMethod "http://127.0.0.1:$Port/api/data" -TimeoutSec 3
    return [ordered]@{
        fleet = $response.fleet_daily; lemons = $response.lemon_daily
        scope = $response._meta.scope; rows = $response._meta.rows_kept
    } | ConvertTo-Json -Depth 20 -Compress
}

function Wait-ForView([int]$Port, [string]$Expected) {
    for ($i=0; $i -lt 20; $i++) {
        try { if ((Read-View $Port) -ceq $Expected) { return } } catch { }
        Start-Sleep -Seconds 1
    }
    throw "Dashboard on port $Port did not return the original scoped chart data."
}

function HistoryFiles([string]$Folder, [string]$Child, [string]$Filter) {
    $dir = Get-Item -LiteralPath (Join-Path $legacy "$Folder\$Child")
    if (-not $dir.PSIsContainer -or ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected source directory: $($dir.FullName)"
    }
    Get-ChildItem -LiteralPath $dir.FullName -File -Filter $Filter | ForEach-Object {
        if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Source history contains a link.' }
        $_
    }
}

if ([IO.Path]::GetPathRoot($destination) -eq [IO.Path]::GetPathRoot($legacy)) {
    throw 'Choose a deployment directory on a separate drive letter from ProgramData.'
}
$existing = Test-Path -LiteralPath $destination
if ($existing -and -not $ArchiveFailedAttempt) {
    throw 'Destination already exists. Use -ArchiveFailedAttempt only after the original deployment is restored.'
}
if ($ArchiveFailedAttempt -and -not $existing) { throw 'There is no destination to archive.' }
if ($existing) {
    # Validate only. Initialize never changes permissions on an existing root.
    & $manage Initialize -DeploymentRoot $destination
}
$head = & git -C $sourceRepo rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $head -cnotmatch '\A[0-9a-f]{40}\z') { throw 'Cannot identify the source Git commit.' }
$currentBranch = & git -C $sourceRepo branch --show-current
if ($LASTEXITCODE -ne 0 -or $currentBranch -cne $branch) { throw "Use the reviewed $branch checkout." }
$dirty = & git -C $sourceRepo status --porcelain=v1 --untracked-files=all
if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'The source checkout must be clean.' }
$PythonExe = (Get-Item -LiteralPath $PythonExe).FullName
if (-not $PythonExe.StartsWith([Environment]::GetFolderPath('ProgramFiles') + '\', [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($PythonExe) -ne 'python.exe') { throw 'Use all-users CPython under Program Files.' }
& $PythonExe -I -B -m pip --version
if ($LASTEXITCODE -ne 0) { throw 'The selected interpreter needs pip.' }
$views = @{}
$configs = @{}
$retryTasks = @()
foreach ($service in $services) {
    $folder = $service.Folder
    $previous = Get-ScheduledTask -TaskName (Get-LemonTaskName $destination $folder) -ErrorAction SilentlyContinue
    if ($previous) {
        if (-not $ArchiveFailedAttempt) { throw 'A destination scheduled task already exists.' }
        Assert-DisabledTask $previous (Join-Path $destination "$folder\app")
        $retryTasks += $previous
    }
    $old = Get-ScheduledTask -TaskName $folder
    $expectedApp = Join-Path $legacy "$folder\app"
    if ($old.State -ne 'Running' -or -not $old.Settings.Enabled -or @($old.Actions).Count -ne 1 -or
        $old.Actions[0].WorkingDirectory -ne $expectedApp) {
        throw "Expected the existing running $folder task in $expectedApp."
    }
    $config = Get-Content -LiteralPath (Join-Path $legacy "$folder\config.json") -Raw | ConvertFrom-Json
    if ($config.provenance -ne 'synthetic' -or
        $config.device_id -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z' -or
        $config.experiment_id -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z') {
        throw 'Migration of both services requires the existing synthetic scopes.'
    }
    $configs[$folder] = $config
    $views[$folder] = Read-View $service.Port
    $liveScope = ($views[$folder] | ConvertFrom-Json).scope
    if ($liveScope.device_id -cne $config.device_id -or $liveScope.experiment_id -cne $config.experiment_id -or
        $liveScope.dataset_provenance -cne 'synthetic') {
        throw "Running $folder scope differs from its saved configuration."
    }
}
& $PythonExe -I -B $runner check-public $sourceDB
if ($LASTEXITCODE -ne 0) { throw 'Original database must be readable, synthetic-only and in rollback mode.' }
$manifest = Get-Manifest $sourceDB
if ($existing -and (Test-Path -LiteralPath $destDB)) { Assert-SameManifest $manifest $destDB }
$experimentManifest = Get-ExperimentManifest $sourceExperiments
if ($existing -and (Test-Path -LiteralPath $destExperiments)) {
    Assert-SameExperiments $experimentManifest $destExperiments
}
$history = @(HistoryFiles 'LemonDashboard' 'backups' 'ingestion-*.sqlite3') +
    @(HistoryFiles 'LemonDashboard' 'backups' 'experiments-*.sqlite3')
$logFiles = @($services | ForEach-Object { HistoryFiles $_.Folder 'logs' 'dashboard.log*' })
$required = 2GB + 3 * (Get-Item -LiteralPath $sourceDB).Length
if ($experimentManifest) { $required += 3 * (Get-Item -LiteralPath $sourceExperiments).Length }
foreach ($item in @($history) + @($logFiles)) { $required += $item.Length }
$drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($destination))
if ($drive.AvailableFreeSpace -lt $required) { throw 'Destination lacks space for packages, history and database copies.' }
Write-Output "Preflight passed for $($manifest.batches) batches. Destination: $destination"
if ($PreflightOnly) { return }
if (-not $UploadsPaused) { throw 'Pause all Pi uploads and rerun with -UploadsPaused.' }

Assert-PublicOffline
if ($existing) {
    if (Test-Path -LiteralPath $destDB) { Assert-SameManifest (Get-Manifest $sourceDB) $destDB }
    if (Test-Path -LiteralPath $destExperiments) {
        Assert-SameExperiments (Get-ExperimentManifest $sourceExperiments) $destExperiments
    }
    foreach ($task in $retryTasks) { Unregister-ScheduledTask -TaskName $task.TaskName -Confirm:$false }
    $archive = $destination + '-failed-' + [guid]::NewGuid().ToString('N')
    [IO.Directory]::Move($destination, $archive)
    Write-Output "Preserved the failed attempt at $archive."
}
$cutover = @{ writerAttempted = $false; manifest = $null; experiments = $null; newManager = $manage }
Invoke-LemonCutover -StopOld {
    & $manage Stop -Public
    & $manage Stop
    $cutover.manifest = Get-Manifest $sourceDB
    $cutover.experiments = Get-ExperimentManifest $sourceExperiments
    & $PythonExe -I -B $runner check-public $sourceDB
    if ($LASTEXITCODE -ne 0) { throw 'Stopped source database failed public safety checks.' }
} -PrepareNew {
    & $manage Initialize -DeploymentRoot $destination
    Copy-ReviewedRepository $sourceRepo $repository $branch $origin $head
    $cutover.newManager = Join-Path $repository 'deploy\windows\Manage-LemonDashboard.ps1'
    foreach ($service in $services) {
        $cfg = $configs[$service.Folder]
        $options = @{
            DeploymentRoot=$destination; PythonExe=$PythonExe; DeviceId=$cfg.device_id
            ExperimentId=$cfg.experiment_id; Provenance='synthetic'; PrepareOnly=$true
        }
        if ($service.Public) { $options.Public = $true } else {
            $options.SourceDatabase = $sourceDB
            $oldCredential = Join-Path $legacy 'LemonDashboard\writer.dpapi'
            if (Test-Path -LiteralPath $oldCredential) { $options.WriterCredentialSource = $oldCredential }
        }
        & $cutover.newManager Install @options
        foreach ($log in (HistoryFiles $service.Folder 'logs' 'dashboard.log*')) {
            Copy-Item -LiteralPath $log.FullName -Destination (Join-Path $destination "$($service.Folder)\logs\prior-$($log.Name)")
        }
    }
    if ($cutover.experiments) {
        & $cutover.newManager RestoreExperiments -DeploymentRoot $destination -SourceDatabase $sourceExperiments
    }
    Assert-SameExperiments $cutover.experiments $destExperiments
    Assert-SameManifest $cutover.manifest $destDB
    $oldToken = Join-Path $legacy 'LemonDashboard\writer.dpapi'
    $newToken = Join-Path $destination 'LemonDashboard\writer.dpapi'
    if ((Test-Path -LiteralPath $oldToken) -and
        (Get-FileHash -LiteralPath $oldToken).Hash -cne (Get-FileHash -LiteralPath $newToken).Hash) {
        throw 'Saved credential was not preserved exactly.'
    }
    $backupDir = Join-Path $destination 'LemonDashboard\backups'
    $baseline = Join-Path $backupDir 'migration-baseline.sqlite3'
    & $PythonExe -I -B $runner backup $destDB $baseline
    if ($LASTEXITCODE -ne 0) { throw 'Could not create verified destination backup.' }
    Assert-SameManifest $cutover.manifest $baseline
    if ($cutover.experiments) {
        $experimentBackup = & $cutover.newManager BackupExperiments -DeploymentRoot $destination
        Assert-SameExperiments $cutover.experiments $experimentBackup
    }
    foreach ($oldBackup in $history) {
        & $PythonExe -I -B $runner backup $oldBackup.FullName (Join-Path $backupDir $oldBackup.Name)
        if ($LASTEXITCODE -ne 0) { throw "Unable to copy historical backup $($oldBackup.Name)." }
    }
} -StartNew {
    $cutover.writerAttempted = $true
    & $cutover.newManager Start -DeploymentRoot $destination
    Wait-ForView 8787 $views.LemonDashboard
    Assert-NewService $services[0]
    Assert-PublicOffline
    & $cutover.newManager Start -DeploymentRoot $destination -Public
    Wait-ForView 8788 $views.LemonDashboardPublic
    Assert-NewService $services[1]
    $denied = Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck -TimeoutSec 3
    if ([int]$denied.StatusCode -ne 404) { throw 'Public ingestion check did not return 404.' }
    Assert-SameManifest $cutover.manifest $destDB
    Assert-SameExperiments $cutover.experiments $destExperiments
    foreach ($service in $services) {
        Assert-DisabledTask (Get-ScheduledTask -TaskName $service.Folder) (Join-Path $legacy "$($service.Folder)\app")
    }
    Assert-PublicOffline
} -StopNew {
    foreach ($service in $services[1], $services[0]) {
        $name = Get-LemonTaskName $destination $service.Folder
        $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($task) {
            & $cutover.newManager Stop -DeploymentRoot $destination -Public:$service.Public
            Assert-DisabledTask (Get-ScheduledTask -TaskName $name) (Join-Path $destination "$($service.Folder)\app")
        }
    }
} -RestoreOld {
    if ($cutover.writerAttempted) {
        # Never bring a stale writer back online if new batches were accepted.
        Assert-SameManifest $cutover.manifest $destDB
        Assert-SameManifest $cutover.manifest $sourceDB
        Assert-SameExperiments $cutover.experiments $destExperiments
        Assert-SameExperiments $cutover.experiments $sourceExperiments
    }
    foreach ($service in $services) {
        & $manage Start -Public:$service.Public
        Wait-ForView $service.Port $views[$service.Folder]
    }
}
Write-Output "Both tasks verified at $destination. Original tasks are disabled and their files are preserved."
Write-Output 'Funnel is off. Verify private HTTPS, then explicitly restore and verify public Funnel before resuming uploads.'
