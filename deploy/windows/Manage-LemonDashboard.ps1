#Requires -Version 7.0
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Status','Start','Stop','Restart','Uninstall','Backup','SetToken','Initialize',
                 'UpgradePrivate','PublishResearch','CreateExperiment','CreateWriter','RotateWriter','RevokeWriter','SetReaders','BackupExperiments','RestoreExperiments')]
    [string]$Action,
    [switch]$Public,
    [string]$DeploymentRoot,
    [switch]$PrepareOnly,
    [string]$PythonExe,
    [string]$SourceDatabase,
    [string]$WriterCredentialSource,
    [string]$DeviceId,
    [string]$ExperimentId,
    [string[]]$ReaderLogin,
    [ValidateSet('synthetic','operator_provided','demonstration','unknown')]
    [string]$Provenance = 'synthetic'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'DeploymentPaths.ps1')
$serviceFolder = if ($Public) { 'LemonDashboardPublic' } else { 'LemonDashboard' }
$port = if ($Public) { 8788 } else { 8787 }
$programData = [Environment]::GetFolderPath('CommonApplicationData')
$base = if ($DeploymentRoot) { Get-LemonDeploymentRoot $DeploymentRoot } else { $programData }
$custom = $base -ne $programData
$taskName = Get-LemonTaskName $base $serviceFolder
$root = Join-Path $base $serviceFolder
$privateState = Join-Path $base 'LemonDashboard\state'
$experimentState = Join-Path $root 'experiment-state'
$experimentDB = Join-Path $experimentState 'experiments.sqlite3'
$networkService = [Security.Principal.SecurityIdentifier]::new('S-1-5-20')
$runner = Join-Path $root 'app\run_dashboard.py'
$database = Join-Path $root 'state\ingestion.sqlite3'
$serviceSid = if ($Public) { $networkService } else { [Security.Principal.SecurityIdentifier]::new('S-1-5-19') }
$serviceName = if ($Public) { 'NETWORKSERVICE' } else { 'LOCALSERVICE' }
$admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')

function New-ProtectedDirectory([string]$Path, [ValidateSet('Read','Write','Admin')][string]$Access) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($admins)
    foreach ($identity in @($admins, $system)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $identity, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    if ($Access -eq 'Read') {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $serviceSid, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    } elseif ($Access -eq 'Write') {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $serviceSid, 'ReadAndExecute,Write', 'None', 'None', 'Allow'))
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $serviceSid, 'Modify', 'ContainerInherit,ObjectInherit', 'InheritOnly', 'Allow'))
    }
    [IO.FileSystemAclExtensions]::CreateDirectory($acl, $Path) | Out-Null
}

function Assert-ProtectedRoot([string]$Path = $root, [switch]$BaseOnly) {
    $item = Get-Item -LiteralPath $Path
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Deployment root must be a real directory.'
    }
    $acl = Get-Acl -LiteralPath $Path
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins,$system)) {
        throw 'Deployment root has unexpected ownership or inheritance.'
    }
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    $identities = if ($BaseOnly) { @($admins, $system) } else { @($admins, $system, $serviceSid) }
    if ($rules.Count -ne $identities.Count) { throw 'Deployment root has unexpected access rules.' }
    foreach ($rule in $rules) {
        $expected = if ($rule.IdentityReference -eq $serviceSid) { 'ReadAndExecute,Synchronize' } else { 'FullControl' }
        if ($rule.IdentityReference -notin $identities -or
            $rule.AccessControlType -ne 'Allow' -or $rule.FileSystemRights -ne [Security.AccessControl.FileSystemRights]$expected) {
            throw 'Deployment root has unexpected access rules.'
        }
    }
}

function Set-PublicDatabaseAccess([bool]$Enable) {
    # Only share the database directory. Credential, app config and logs keep their private ACLs.
    foreach ($path in @((Split-Path -Parent $privateState), $privateState)) {
        $item = Get-Item -LiteralPath $path
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'The private deployment and database directories must be real directories.'
        }
    }
    $acl = Get-Acl -LiteralPath $privateState
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins,$system)) {
        throw 'The private database directory must have its original protected ACL.'
    }
    $oldRule = [Security.AccessControl.FileSystemAccessRule]::new(
        $networkService, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $traverse = [Security.AccessControl.FileSystemAccessRule]::new(
        $networkService, 'Traverse,ReadAttributes', 'None', 'None', 'Allow')
    $readFiles = [Security.AccessControl.FileSystemAccessRule]::new(
        $networkService, 'Read', 'ObjectInherit', 'InheritOnly,NoPropagateInherit', 'Allow')
    foreach ($rule in @($oldRule, $traverse, $readFiles)) {
        $acl.RemoveAccessRuleSpecific($rule)
    }
    if ($Enable) {
        $db = Get-Item -LiteralPath (Join-Path $privateState 'ingestion.sqlite3')
        if ($db.PSIsContainer -or ($db.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-Acl -LiteralPath $db.FullName).AreAccessRulesProtected) {
            throw 'The private database must be a regular file inheriting the state-directory ACL.'
        }
        $acl.AddAccessRule($traverse)
        $acl.AddAccessRule($readFiles)
    }
    Set-Acl -LiteralPath $privateState -AclObject $acl
}

if ($Action -eq 'PublishResearch' -and -not $Public) {
    throw 'PublishResearch requires -Public and an explicit approved research scope.'
}
if ($Public -and $Action -in @('Backup','SetToken','UpgradePrivate','CreateExperiment','CreateWriter','RotateWriter',
                               'RevokeWriter','SetReaders','BackupExperiments','RestoreExperiments')) {
    throw 'Run this action on the private instance without -Public.'
}

function Set-WriterToken {
    $secure = Read-Host 'Writer token (32-256 ASCII characters)' -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $text = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
        if ($text -cnotmatch '\A[\x21-\x7e]{32,256}\z') { throw 'Use 32-256 printable ASCII characters without spaces.' }
        $bytes = [Text.Encoding]::ASCII.GetBytes($text)
        try {
            $encrypted = [Security.Cryptography.ProtectedData]::Protect(
                $bytes, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
            $temp = Join-Path $root ([IO.Path]::GetRandomFileName())
            try {
                [IO.File]::WriteAllBytes($temp, $encrypted)
                [IO.File]::Move($temp, (Join-Path $root 'writer.dpapi'), $true)
            } finally {
                if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
            }
        } finally {
            [Array]::Clear($bytes, 0, $bytes.Length)
        }
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
        $secure.Dispose()
    }
}

function Import-WriterCredential([string]$Path) {
    $item = Get-Item -LiteralPath $Path
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Expected a regular saved writer credential file.'
    }
    $encrypted = [IO.File]::ReadAllBytes($item.FullName)
    $clear = [Security.Cryptography.ProtectedData]::Unprotect(
        $encrypted, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
    try {
        if ($clear.Length -lt 32 -or $clear.Length -gt 256 -or @($clear | Where-Object { $_ -lt 33 -or $_ -gt 126 }).Count) {
            throw 'Saved writer credential is invalid.'
        }
        [IO.File]::WriteAllBytes((Join-Path $root 'writer.dpapi'), $encrypted)
    } finally {
        [Array]::Clear($clear, 0, $clear.Length)
    }
}

function Copy-DashboardApp([string]$Path) {
    New-Item -ItemType Directory -Path $Path | Out-Null
    $repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
    foreach ($relative in @('server.py','ingestion.py','scope_store.py','daily_contract.py','sync_measurements.py',
                           'requirements.txt','templates\index.html','static\dashboard.js','static\style.css')) {
        $target = Join-Path $Path $relative
        [IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null
        Copy-Item -LiteralPath (Join-Path $repo $relative) -Destination $target
    }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'run_dashboard.py') -Destination (Join-Path $Path 'run_dashboard.py')
}

function Initialize-ExperimentState {
    if (-not (Test-Path -LiteralPath $experimentState)) { New-ProtectedDirectory $experimentState Write }
    $item = Get-Item -LiteralPath $experimentState
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'The private experiment directory must be a real directory.'
    }
    $acl = Get-Acl -LiteralPath $experimentState
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if (-not $acl.AreAccessRulesProtected -or
        $acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins,$system) -or
        $rules.Count -ne 4 -or @($rules | Where-Object {
            $_.IdentityReference -notin @($admins,$system,$serviceSid) -or $_.AccessControlType -ne 'Allow'
        }).Count) {
        throw 'Unexpected experiment storage ACL. Stop and review private storage permissions.'
    }
    if (Test-Path -LiteralPath $experimentDB) {
        $db = Get-Item -LiteralPath $experimentDB
        if ($db.PSIsContainer -or ($db.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'The experiment database must be a regular file.'
        }
        $dbAcl = Get-Acl -LiteralPath $experimentDB
        if ($dbAcl.AreAccessRulesProtected -or @(
            $dbAcl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
                Where-Object { $_.IdentityReference -notin @($admins,$system,$serviceSid) }
        ).Count) {
            throw 'The experiment database must inherit only the private storage ACL.'
        }
    }
}

function Wait-DashboardScope($Scope) {
    for ($attempt=0; $attempt -lt 20; $attempt++) {
        try {
            $view = Invoke-RestMethod "http://127.0.0.1:$port/api/data" -TimeoutSec 2
            if ($view._meta.scope.device_id -ceq $Scope.device_id -and
                $view._meta.scope.experiment_id -ceq $Scope.experiment_id -and
                $view._meta.scope.dataset_provenance -ceq $Scope.dataset_provenance) { return }
        } catch { }
        Start-Sleep -Seconds 1
    }
    throw 'The dashboard did not serve the expected scope.'
}

function Write-DeploymentBytes([string]$Path, [byte[]]$Bytes) {
    $temp = Join-Path (Split-Path -Parent $Path) ([IO.Path]::GetRandomFileName())
    try {
        [IO.File]::WriteAllBytes($temp, $Bytes)
        [IO.File]::Move($temp, $Path, $true)
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
    }
}

function Assert-FunnelOffline {
    $status = & tailscale serve status --json
    if ($LASTEXITCODE -ne 0 -or (Test-LemonPublicMapping ($status | ConvertFrom-Json -AsHashtable))) {
        throw 'Turn off public Funnel on port 8443 before changing the published experiment.'
    }
}

function Stop-Dashboard {
    $before = Get-ScheduledTask -TaskName $taskName
    Disable-ScheduledTask -TaskName $taskName | Out-Null
    $task = Get-ScheduledTask -TaskName $taskName
    if ($before.State -in @('Running','Queued') -or $task.State -in @('Running','Queued')) {
        Stop-ScheduledTask -TaskName $taskName
    }
    for ($attempt=0; $attempt -lt 30; $attempt++) {
        $current = Get-ScheduledTask -TaskName $taskName
        if (-not $current.Settings.Enabled -and $current.State -eq 'Disabled' -and
            -not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "Task $taskName or port $port is still active. Check the dashboard before starting another instance."
}

function Start-Dashboard {
    $mutex = [Threading.Mutex]::new($false, "Global\LemonDashboard-Start-$port")
    try {
        try { $locked = $mutex.WaitOne([TimeSpan]::FromSeconds(20)) }
        catch [Threading.AbandonedMutexException] { $locked = $true }
        if (-not $locked) { throw "Another start is in progress for port $port." }
        $siblings = Get-ScheduledTask -TaskName "$serviceFolder*" -ErrorAction SilentlyContinue |
            Where-Object {
                $_.TaskName -ne $taskName -and (Test-LemonServiceTaskName $_.TaskName $serviceFolder) -and
                ($_.Settings.Enabled -or $_.State -ne 'Disabled')
            }
        if ($siblings) { throw "Disable the other $serviceFolder deployment before starting $taskName." }
        $current = Get-ScheduledTask -TaskName $taskName
        if ($current.Settings.Enabled -and $current.State -in @('Running','Queued')) { return }
        if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
            throw "Port $port is already in use."
        }
        Enable-ScheduledTask -TaskName $taskName | Out-Null
        try { Start-ScheduledTask -TaskName $taskName }
        catch { Disable-ScheduledTask -TaskName $taskName | Out-Null; throw }
    } finally {
        if ($locked) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

if ($PrepareOnly -and $Action -ne 'Install') { throw '-PrepareOnly is only valid with Install.' }
if ($WriterCredentialSource -and ($Public -or $Action -ne 'Install')) {
    throw '-WriterCredentialSource applies only to private installation on the same Windows system.'
}
if ($Action -eq 'Initialize') {
    if (-not $custom -or $Public) { throw 'Initialize requires an explicit custom deployment root.' }
    if (-not (Test-Path -LiteralPath $base)) { New-ProtectedDirectory $base Admin }
    Assert-ProtectedRoot -Path $base -BaseOnly
    return
}
if ($Action -eq 'Install') {
    if ($custom -and (Test-Path -LiteralPath $base)) { Assert-ProtectedRoot -Path $base -BaseOnly }
    if (Test-Path -LiteralPath $root) { throw "Deployment directory already exists: $root. Preserve it and see README.md." }
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { throw 'Task already exists.' }
    if (-not $PythonExe -or (-not $Public -and -not $SourceDatabase)) { throw 'Install requires -PythonExe and private installs require -SourceDatabase.' }
    if ($Public -and ($SourceDatabase -or $Provenance -ne 'synthetic')) {
        throw 'Public install uses the existing private synthetic database and accepts no -SourceDatabase.'
    }
    foreach ($value in @($DeviceId,$ExperimentId)) {
        if ($value -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z') { throw 'Device and experiment IDs are required.' }
    }
    $python = (Get-Item -LiteralPath $PythonExe).FullName
    $programFiles = [Environment]::GetFolderPath('ProgramFiles') + '\'
    if (-not $python.StartsWith($programFiles, [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetFileName($python) -ne 'python.exe') {
        throw 'Use an all-users CPython python.exe installed under Program Files.'
    }
    $source = if ($Public) { Join-Path $privateState 'ingestion.sqlite3' } else { (Get-Item -LiteralPath $SourceDatabase).FullName }
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use."
    }
    if ($Public) {
        & $python -I -B (Join-Path $PSScriptRoot 'run_dashboard.py') check-public $source
        if ($LASTEXITCODE -ne 0) { throw 'Public install requires the existing synthetic-only private database.' }
    }

    if ($custom -and -not (Test-Path -LiteralPath $base)) {
        New-ProtectedDirectory $base Admin
        Assert-ProtectedRoot -Path $base -BaseOnly
    }
    New-ProtectedDirectory $root Read
    Assert-ProtectedRoot
    New-ProtectedDirectory (Join-Path $root 'logs') Write
    if (-not $Public) {
        New-ProtectedDirectory (Join-Path $root 'state') Write
        New-ProtectedDirectory (Join-Path $root 'backups') Admin
        Initialize-ExperimentState
    }
    $app = Join-Path $root 'app'
    Copy-DashboardApp $app
    & $python -I -B -m pip --isolated install --no-cache-dir --target (Join-Path $root 'packages') -r (Join-Path $app 'requirements.txt') 'waitress==3.0.2' tzdata
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    # pip can move files from its temporary directory. Normalize inherited ACLs.
    $icacls = Join-Path ([Environment]::SystemDirectory) 'icacls.exe'
    foreach ($path in @($app, (Join-Path $root 'packages'))) {
        & $icacls $path /reset /T /Q
        if ($LASTEXITCODE -ne 0) { throw 'Could not apply deployment ACLs.' }
    }
    if (-not $Public) {
        & $python -I -B $runner backup $source $database
        if ($LASTEXITCODE -ne 0) { throw 'Database migration failed. The original database remains in place.' }
    }
    @{device_id=$DeviceId; experiment_id=$ExperimentId; provenance=$Provenance} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'config.json') -Encoding utf8
    Set-Content -LiteralPath (Join-Path $root 'python.path') -Value $python -Encoding utf8
    if (-not $Public) {
        if ($WriterCredentialSource) { Import-WriterCredential $WriterCredentialSource }
    }

    $arguments = '-I -B "' + $runner + '"'
    if ($Public) { $arguments += ' public' }
    $process = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $app
    $principal = New-ScheduledTaskPrincipal -UserId $serviceName -LogonType ServiceAccount -RunLevel Limited
    $boot = New-ScheduledTaskTrigger -AtStartup
    $options = @{
        ExecutionTimeLimit = [TimeSpan]::Zero
        RestartCount = 10
        RestartInterval = New-TimeSpan -Minutes 1
        MultipleInstances = 'IgnoreNew'
        StartWhenAvailable = $true
        Disable = $true
    }
    $settings = New-ScheduledTaskSettingsSet @options
    Register-ScheduledTask -TaskName $taskName -Action $process -Principal $principal -Trigger $boot -Settings $settings | Out-Null
    try {
        if ($Public) { Set-PublicDatabaseAccess $true }
        if (-not $PrepareOnly) { Start-Dashboard }
    } catch {
        # Keep a failed installation disabled for inspection.
        Disable-ScheduledTask -TaskName $taskName | Out-Null
        throw
    }
    Write-Output "Task created: $taskName. Deployment path: $root. Original database: $source"
    if ($PrepareOnly) { Write-Output 'Task is disabled until Start is requested.' }
    return
}

if ($custom) { Assert-ProtectedRoot -Path $base -BaseOnly }
Assert-ProtectedRoot
switch ($Action) {
    { $_ -in @('UpgradePrivate','PublishResearch') } {
        $publishing = $Action -eq 'PublishResearch'
        $before = (Invoke-RestMethod "http://127.0.0.1:$port/api/data" -TimeoutSec 5)._meta.scope
        if (-not $before.device_id) { throw 'Expected a running direct dashboard.' }
        $expected = $before
        if ($publishing) {
            Assert-FunnelOffline
            if ($Provenance -cne 'operator_provided' -or
                $DeviceId -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z' -or
                $ExperimentId -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z') {
                throw 'Select the approved device, experiment and operator_provided provenance.'
            }
            $expected = @{device_id=$DeviceId; experiment_id=$ExperimentId; dataset_provenance=$Provenance}
            $privateRoot = Join-Path $base 'LemonDashboard'
            $privateItem = Get-Item -LiteralPath $privateRoot
            if (-not $privateItem.PSIsContainer -or ($privateItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Expected a real private deployment directory.'
            }
            $approval = Join-Path $privateRoot 'published-research.json'
            $config = Join-Path $root 'config.json'
            $previousConfig = [IO.File]::ReadAllBytes($config)
            $previousApproval = if (Test-Path -LiteralPath $approval) { [IO.File]::ReadAllBytes($approval) }
            $approvedConfig = @{device_id=$DeviceId; experiment_id=$ExperimentId
                                provenance=$Provenance; publish_research=$true}
        } else {
            Initialize-ExperimentState
        }
        $app = Join-Path $root 'app'
        $id = [guid]::NewGuid().ToString('N')
        $staging = Join-Path $root "app-staged-$id"
        $previous = Join-Path $root "app-before-$id"
        Copy-DashboardApp $staging
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        & $python -I -B -c 'import pathlib,sys; [compile(p.read_bytes(),p.name,"exec") for p in pathlib.Path(sys.argv[1]).glob("*.py")]' $staging
        if ($LASTEXITCODE -ne 0) { throw 'Staged Python files did not compile.' }
        Stop-Dashboard
        try {
            [IO.Directory]::Move($app, $previous)
            [IO.Directory]::Move($staging, $app)
            if ($publishing) {
                Write-DeploymentBytes $approval ([Text.Encoding]::UTF8.GetBytes(($expected | ConvertTo-Json -Compress)))
                Write-DeploymentBytes $config ([Text.Encoding]::UTF8.GetBytes(($approvedConfig | ConvertTo-Json -Compress)))
                Set-PublicDatabaseAccess $false
            }
            Start-Dashboard
            Wait-DashboardScope $expected
            if ($publishing) {
                $post = Invoke-WebRequest 'http://127.0.0.1:8788/api/ingest' -Method Post -SkipHttpErrorCheck -TimeoutSec 3
                if ([int]$post.StatusCode -ne 404) { throw 'Public ingestion must return 404.' }
                Assert-FunnelOffline
            }
        } catch {
            $failure = $_
            if (Test-Path -LiteralPath $previous) {
                Stop-Dashboard
                if (Test-Path -LiteralPath $app) {
                    [IO.Directory]::Move($app, (Join-Path $root "app-failed-$id"))
                }
                [IO.Directory]::Move($previous, $app)
                if ($publishing) {
                    Write-DeploymentBytes $config $previousConfig
                    if ($null -ne $previousApproval) {
                        Write-DeploymentBytes $approval $previousApproval
                    } elseif (Test-Path -LiteralPath $approval) {
                        Remove-Item -LiteralPath $approval
                    }
                    Set-PublicDatabaseAccess ($before.dataset_provenance -eq 'synthetic')
                }
            }
            Start-Dashboard
            Wait-DashboardScope $before
            throw "Upgrade failed. Original application and scope restored. $failure"
        }
        Write-Output "Dashboard upgraded. Previous application: $previous"
    }
    { $_ -in @('CreateExperiment','CreateWriter','RotateWriter','RevokeWriter','SetReaders') } {
        Initialize-ExperimentState
        $verb = @{ CreateExperiment='provision'; CreateWriter='create'; RotateWriter='rotate'; RevokeWriter='revoke'; SetReaders='readers' }[$Action]
        if (-not $DeviceId -or -not $ExperimentId -or -not $PSBoundParameters.ContainsKey('Provenance')) {
            throw 'Explicit device, experiment and provenance are required.'
        }
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        & $python -I -B $runner writer $verb $DeviceId $ExperimentId $Provenance @ReaderLogin
        if ($LASTEXITCODE -ne 0) { throw 'Experiment writer operation failed.' }
    }
    'BackupExperiments' {
        Initialize-ExperimentState
        if (-not (Test-Path -LiteralPath $experimentDB)) { throw 'No private experiment database exists.' }
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        $backup = Join-Path $root ('backups\experiments-' + [guid]::NewGuid().ToString() + '.sqlite3')
        & $python -I -B $runner backup $experimentDB $backup | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Private experiment backup failed.' }
        Write-Output $backup
    }
    'RestoreExperiments' {
        Initialize-ExperimentState
        if (-not $SourceDatabase -or
            (Get-ScheduledTask -TaskName $taskName).State -ne 'Disabled' -or
            (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
            throw 'Restore requires a stopped private service, source backup and a fresh destination.'
        }
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        & $python -I -B $runner restore-experiments $SourceDatabase $experimentDB
        if ($LASTEXITCODE -ne 0) { throw 'Private experiment restore failed.' }
    }
    'Status' {
        Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State,
            @{n='Identity';e={$_.Principal.UserId}}
        Get-ScheduledTaskInfo -TaskName $taskName | Select-Object LastRunTime, LastTaskResult
        try {
            if ($Public) {
                (Invoke-RestMethod "http://127.0.0.1:$port/api/data" -TimeoutSec 5).summary
            } else {
                Invoke-RestMethod "http://127.0.0.1:$port/api/status" -TimeoutSec 5
            }
        } catch { Write-Warning 'Dashboard status endpoint is unavailable.' }
        $log = Join-Path $root 'logs\dashboard.log'
        if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 15 }
    }
    'Start' { Start-Dashboard }
    'Stop' { Stop-Dashboard }
    'Restart' { Stop-Dashboard; Start-Dashboard }
    'SetToken' { Set-WriterToken; Stop-Dashboard; Start-Dashboard }
    'Uninstall' {
        Stop-Dashboard
        if ($Public) { Set-PublicDatabaseAccess $false }
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        if ($Public) {
            Write-Output "Public task and its database access removed. Public logs retained in $root."
        } else {
            $saved = Join-Path $root 'writer.dpapi'
            if (Test-Path -LiteralPath $saved) { Remove-Item -LiteralPath $saved }
            Write-Output "Task and saved writer token removed. Database, logs and backups retained in $root."
        }
    }
    'Backup' {
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        $backup = Join-Path $root ('backups\ingestion-' + [guid]::NewGuid().ToString() + '.sqlite3')
        & $python -I -B $runner backup $database $backup
        if ($LASTEXITCODE -ne 0) { throw 'Backup failed.' }
        Write-Output $backup
    }
}
