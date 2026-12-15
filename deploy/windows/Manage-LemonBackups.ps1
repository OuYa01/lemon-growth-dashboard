#Requires -Version 7.0
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Run','Status','Verify','Remove')]
    [string]$Action,
    [Parameter(Mandatory)]
    [string]$DeploymentRoot
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'DeploymentPaths.ps1')
$base = Get-LemonDeploymentRoot $DeploymentRoot
$privateRoot = Join-Path $base 'LemonDashboard'
$backups = Join-Path $base 'Backups'
$output = Join-Path $backups 'Automatic'
$job = Join-Path $output 'automatic_backup.py'
$task = @{TaskName = (Get-LemonTaskName $base 'LemonDashboardBackup'); TaskPath = '\'}
$admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')

function Get-PlainItem([string]$Path, [bool]$Directory) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -ne $Directory -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected file type or reparse point: $Path"
    }
    return $item
}

function Use-ProtectedDirectory([string]$Path, [switch]$Create) {
    if ($Create -and -not (Test-Path -LiteralPath $Path)) {
        $acl = [Security.AccessControl.DirectorySecurity]::new()
        $acl.SetAccessRuleProtection($true, $false)
        $acl.SetOwner($admins)
        foreach ($sid in @($admins, $system)) {
            $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
        }
        [IO.FileSystemAclExtensions]::CreateDirectory($acl, $Path) | Out-Null
    }
    Get-PlainItem $Path $true | Out-Null
    $acl = Get-Acl -LiteralPath $Path
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins,$system) -or
        $rules.Count -ne 2) { throw "Expected administrator-only storage: $Path" }
    foreach ($sid in @($admins, $system)) {
        $matching = @($rules | Where-Object {
            $_.IdentityReference -eq $sid -and $_.AccessControlType -eq 'Allow' -and
            $_.FileSystemRights -eq 'FullControl' -and $_.InheritanceFlags -eq 'ContainerInherit,ObjectInherit' -and
            $_.PropagationFlags -eq 'None'
        })
        if ($matching.Count -ne 1) { throw "Unexpected backup permissions: $Path" }
    }
}

function Get-BackupPython {
    $pathFile = (Get-PlainItem (Join-Path $privateRoot 'python.path') $false).FullName
    $path = (Get-Content -LiteralPath $pathFile -Raw).Trim()
    if (-not [IO.Path]::IsPathFullyQualified($path)) { throw 'Expected absolute installed Python path.' }
    $python = (Get-PlainItem $path $false).FullName
    if (-not $python.StartsWith([Environment]::GetFolderPath('ProgramFiles') + '\',
                               [StringComparison]::OrdinalIgnoreCase) -or [IO.Path]::GetFileName($python) -ne 'python.exe') {
        throw 'Expected all-users CPython under Program Files.'
    }
    return $python
}

if ($Action -eq 'Install') {
    if (Get-ScheduledTask @task -ErrorAction SilentlyContinue) { throw 'Backup task already installed.' }
    Get-PlainItem $privateRoot $true | Out-Null
    foreach ($relative in @('state\ingestion.sqlite3', 'experiment-state\experiments.sqlite3')) {
        $source = Join-Path $privateRoot $relative
        Get-PlainItem (Split-Path -Parent $source) $true | Out-Null
        Get-PlainItem $source $false | Out-Null
    }
    $python = Get-BackupPython
    Use-ProtectedDirectory $base
    Use-ProtectedDirectory $backups -Create
    Use-ProtectedDirectory $output -Create
    foreach ($file in @('automatic_backup.py','run_dashboard.py')) {
        $target = Join-Path $output $file
        if (Test-Path -LiteralPath $target) {
            Get-PlainItem $target $false | Out-Null
            Remove-Item -LiteralPath $target
        }
        # A new file inherits only the protected directory's permissions.
        [IO.File]::WriteAllBytes($target, [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $file)))
    }
    $process = New-ScheduledTaskAction -Execute $python -Argument ('-I -B "' + $job + '"') -WorkingDirectory $output
    $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours(23))
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount
    $options = @{
        StartWhenAvailable = $true
        MultipleInstances = 'IgnoreNew'
        ExecutionTimeLimit = New-TimeSpan -Minutes 15
        AllowStartIfOnBatteries = $true
        DontStopIfGoingOnBatteries = $true
    }
    $settings = New-ScheduledTaskSettingsSet @options
    Register-ScheduledTask @task -Action $process -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
    Write-Output "Installed $($task.TaskName) for 23:00 workstation time."
    return
}

switch ($Action) {
    'Run' { Start-ScheduledTask @task }
    'Status' {
        $current = Get-ScheduledTask @task
        $info = Get-ScheduledTaskInfo @task
        [pscustomobject]@{
            TaskName = $current.TaskName
            State = $current.State
            LastRunTime = $info.LastRunTime
            LastTaskResult = $info.LastTaskResult
            NextRunTime = $info.NextRunTime
        }
        $log = Join-Path $output 'backup.log'
        if (Test-Path -LiteralPath $log) {
            $file = Get-PlainItem $log $false
            Get-Content -LiteralPath $file.FullName -Tail 20
        }
    }
    'Verify' {
        Use-ProtectedDirectory $backups
        Use-ProtectedDirectory $output
        Get-PlainItem $privateRoot $true | Out-Null
        Get-PlainItem $job $false | Out-Null
        $python = Get-BackupPython
        & $python -I -B $job verify
        if ($LASTEXITCODE -ne 0) { throw 'Automatic backup verification failed.' }
    }
    'Remove' {
        $existing = Get-ScheduledTask @task
        if ($existing.State -in @('Running','Queued')) { throw 'Wait for the active backup before removing its task.' }
        Unregister-ScheduledTask @task -Confirm:$false
        Write-Output "Backup task removed. Files retained in $output."
    }
}
