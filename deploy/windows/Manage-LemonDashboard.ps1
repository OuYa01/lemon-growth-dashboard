#Requires -Version 7.0
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Status','Start','Stop','Restart','Uninstall','Backup','SetToken')]
    [string]$Action,
    [string]$PythonExe,
    [string]$SourceDatabase,
    [string]$DeviceId,
    [string]$ExperimentId,
    [ValidateSet('synthetic','operator_provided','demonstration','unknown')]
    [string]$Provenance = 'synthetic'
)

$ErrorActionPreference = 'Stop'
$taskName = 'LemonDashboard'
$root = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'LemonDashboard'
$runner = Join-Path $root 'app\run_dashboard.py'
$database = Join-Path $root 'state\ingestion.sqlite3'
$localService = [Security.Principal.SecurityIdentifier]::new('S-1-5-19')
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
            $localService, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    } elseif ($Access -eq 'Write') {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $localService, 'ReadAndExecute,Write', 'None', 'None', 'Allow'))
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $localService, 'Modify', 'ContainerInherit,ObjectInherit', 'InheritOnly', 'Allow'))
    }
    [IO.FileSystemAclExtensions]::CreateDirectory($acl, $Path) | Out-Null
}

function Assert-ProtectedRoot {
    $item = Get-Item -LiteralPath $root
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Deployment root must be a real directory.'
    }
    $acl = Get-Acl -LiteralPath $root
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins,$system)) {
        throw 'Deployment root has unexpected ownership or inheritance.'
    }
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if ($rules.Count -ne 3) { throw 'Deployment root has unexpected access rules.' }
    foreach ($rule in $rules) {
        $expected = if ($rule.IdentityReference -eq $localService) { 'ReadAndExecute,Synchronize' } else { 'FullControl' }
        if ($rule.IdentityReference -notin @($admins,$system,$localService) -or
            $rule.AccessControlType -ne 'Allow' -or $rule.FileSystemRights -ne [Security.AccessControl.FileSystemRights]$expected) {
            throw 'Deployment root has unexpected access rules.'
        }
    }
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

function Stop-Dashboard {
    $task = Get-ScheduledTask -TaskName $taskName
    Disable-ScheduledTask -TaskName $taskName | Out-Null
    if ($task.State -eq 'Running') { Stop-ScheduledTask -TaskName $taskName }
    for ($attempt=0; $attempt -lt 30; $attempt++) {
        if (-not (Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue)) {
            return
        }
        Start-Sleep -Milliseconds 500
    }
    throw 'Port 8787 is still listening. Check for a running dashboard or another process.'
}

function Start-Dashboard {
    Enable-ScheduledTask -TaskName $taskName | Out-Null
    Start-ScheduledTask -TaskName $taskName
}

if ($Action -eq 'Install') {
    if (Test-Path -LiteralPath $root) { throw "Deployment directory already exists: $root. Preserve it and see README.md." }
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { throw 'Task already exists.' }
    if (-not $PythonExe -or -not $SourceDatabase) { throw 'Install requires -PythonExe and -SourceDatabase.' }
    foreach ($value in @($DeviceId,$ExperimentId)) {
        if ($value -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z') { throw 'Device and experiment IDs are required.' }
    }
    $python = (Get-Item -LiteralPath $PythonExe).FullName
    $programFiles = [Environment]::GetFolderPath('ProgramFiles') + '\'
    if (-not $python.StartsWith($programFiles, [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetFileName($python) -ne 'python.exe') {
        throw 'Use an all-users CPython python.exe installed under Program Files.'
    }
    $source = (Get-Item -LiteralPath $SourceDatabase).FullName
    if (Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Stop the existing Waitress process before copying its database.'
    }

    New-ProtectedDirectory $root Read
    Assert-ProtectedRoot
    New-ProtectedDirectory (Join-Path $root 'state') Write
    New-ProtectedDirectory (Join-Path $root 'logs') Write
    New-ProtectedDirectory (Join-Path $root 'backups') Admin
    $app = Join-Path $root 'app'
    New-Item -ItemType Directory -Path $app | Out-Null
    $repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
    foreach ($relative in @('server.py','ingestion.py','daily_contract.py','sync_measurements.py',
                           'requirements.txt','templates\index.html','static\dashboard.js','static\style.css')) {
        $target = Join-Path $app $relative
        [IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null
        Copy-Item -LiteralPath (Join-Path $repo $relative) -Destination $target
    }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'run_dashboard.py') -Destination $runner
    & $python -I -B -m pip --isolated install --target (Join-Path $root 'packages') -r (Join-Path $app 'requirements.txt') 'waitress==3.0.2' tzdata
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    # pip can move files from its temporary directory. Normalize inherited ACLs.
    $icacls = Join-Path ([Environment]::SystemDirectory) 'icacls.exe'
    foreach ($path in @($app, (Join-Path $root 'packages'))) {
        & $icacls $path /reset /T /Q
        if ($LASTEXITCODE -ne 0) { throw 'Could not apply deployment ACLs.' }
    }
    & $python -I -B $runner backup $source $database
    if ($LASTEXITCODE -ne 0) { throw 'Database migration failed. The original database remains in place.' }
    @{device_id=$DeviceId; experiment_id=$ExperimentId; provenance=$Provenance} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'config.json') -Encoding utf8
    Set-Content -LiteralPath (Join-Path $root 'python.path') -Value $python -Encoding utf8
    Set-WriterToken

    $process = New-ScheduledTaskAction -Execute $python -Argument ('-I -B "' + $runner + '"') -WorkingDirectory $app
    $principal = New-ScheduledTaskPrincipal -UserId 'LOCALSERVICE' -LogonType ServiceAccount -RunLevel Limited
    $boot = New-ScheduledTaskTrigger -AtStartup
    $options = @{
        ExecutionTimeLimit = [TimeSpan]::Zero
        RestartCount = 10
        RestartInterval = New-TimeSpan -Minutes 1
        MultipleInstances = 'IgnoreNew'
        StartWhenAvailable = $true
    }
    $settings = New-ScheduledTaskSettingsSet @options
    Register-ScheduledTask -TaskName $taskName -Action $process -Principal $principal -Trigger $boot -Settings $settings | Out-Null
    Start-Dashboard
    Write-Output "Task created. Run Status to verify startup. Original database: $source"
    return
}

Assert-ProtectedRoot
switch ($Action) {
    'Status' {
        Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State,
            @{n='Identity';e={$_.Principal.UserId}}
        Get-ScheduledTaskInfo -TaskName $taskName | Select-Object LastRunTime, LastTaskResult
        try {
            Invoke-RestMethod 'http://127.0.0.1:8787/api/status' -TimeoutSec 5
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
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Remove-Item -LiteralPath (Join-Path $root 'writer.dpapi')
        Write-Output "Task and saved writer token removed. Database, logs and backups retained in $root."
    }
    'Backup' {
        $python = (Get-Content -LiteralPath (Join-Path $root 'python.path') -Raw).Trim()
        $backup = Join-Path $root ('backups\ingestion-' + [guid]::NewGuid().ToString() + '.sqlite3')
        & $python -I -B $runner backup $database $backup
        if ($LASTEXITCODE -ne 0) { throw 'Backup failed.' }
        Write-Output $backup
    }
}
