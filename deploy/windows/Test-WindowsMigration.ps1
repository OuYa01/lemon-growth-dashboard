#Requires -Version 7.0
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'DeploymentPaths.ps1')
function Assert-Equal($Actual, $Expected) {
    if ("$Actual" -cne "$Expected") { throw "Expected $Expected, got $Actual" }
}
$legacy = [Environment]::GetFolderPath('CommonApplicationData')
Assert-Equal (Get-LemonTaskName $legacy 'LemonDashboard') 'LemonDashboard'
$first = Get-LemonTaskName 'E:\Citrus Growth Monitor' 'LemonDashboard'
Assert-Equal $first (Get-LemonTaskName 'e:\citrus growth monitor\' 'LemonDashboard')
if ($first -eq (Get-LemonTaskName 'E:\Other Folder' 'LemonDashboard') -or
    $first -eq (Get-LemonTaskName 'E:\Citrus Growth Monitor' 'LemonDashboardPublic')) {
    throw 'Deployment tasks collide.'
}
$drive = [IO.Path]::GetPathRoot($PSScriptRoot)
$path = Join-Path $drive 'Citrus Growth Monitor Test'
Assert-Equal (Get-LemonDeploymentRoot $path) $path
try { Get-LemonDeploymentRoot 'relative\path'; throw 'Unexpected accepted path' }
catch { if ($_.Exception.Message -notlike 'DeploymentRoot must*') { throw } }

Assert-Equal (Test-LemonServiceTaskName $first 'LemonDashboard') $true
Assert-Equal (Test-LemonServiceTaskName 'LemonDashboardPublic-0123456789AB' 'LemonDashboard') $false
$privateOnly = '{"TCP":{"443":{"HTTPS":true}},"Web":{"node.example:443":{}}}' | ConvertFrom-Json -AsHashtable
$public = '{"TCP":{"8443":{"HTTPS":true}}}' | ConvertFrom-Json -AsHashtable
$foreground = '{"Foreground":{"open":{"AllowFunnel":{"node.example:443":true}}}}' | ConvertFrom-Json -AsHashtable
$service = '{"Services":{"svc:view":{"Web":{"node.example:8443":{}}}}}' | ConvertFrom-Json -AsHashtable
Assert-Equal (Test-LemonPublicMapping $privateOnly) $false
Assert-Equal (Test-LemonPublicMapping $public) $true
Assert-Equal (Test-LemonPublicMapping $foreground) $true
Assert-Equal (Test-LemonPublicMapping $service) $true
Assert-Equal (Test-LemonPublicMapping @{}) $false

foreach ($file in @('Manage-LemonBackups.ps1','Manage-LemonDashboard.ps1','Move-LemonDashboard.ps1')) {
    $tokens = $null; $errors = $null
    $parsed = [Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot $file), [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw ($errors | Out-String) }
    if ($file -eq 'Manage-LemonDashboard.ps1') { $managerAst = $parsed }
}
# Import just the control-flow function. Never invoke a task or installer here.
$definition = $parsed.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-LemonCutover'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))
$events = [Collections.Generic.List[string]]::new()
$operations = @{
    StopOld = { $events.Add('stop-old') }
    PrepareNew = { $events.Add('prepare-new') }
    StartNew = { $events.Add('verify-new') }
    StopNew = { $events.Add('stop-new') }
    RestoreOld = { $events.Add('restore-old') }
}
Invoke-LemonCutover @operations
Assert-Equal ($events -join ',') 'stop-old,prepare-new,verify-new'
$events.Clear()
$operations.StartNew = { throw 'simulated failed verification' }
try { Invoke-LemonCutover @operations; throw 'Unexpected success' }
catch { if ($_.Exception.Message -notlike '*original tasks were restarted*') { throw } }
Assert-Equal ($events -join ',') 'stop-old,prepare-new,stop-new,restore-old'
$operations.StopNew = { throw 'new writer could not be stopped' }
$operations.RestoreOld = { throw 'unsafe restoration' }
try { Invoke-LemonCutover @operations; throw 'Unexpected success' }
catch { if ($_.Exception.Message -notlike '*new writer could not be stopped*') { throw } }


$definition = $parsed.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Copy-ReviewedRepository'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))
$temp = Join-Path ([IO.Path]::GetTempPath()) ('Lemon dashboard migration ' + [guid]::NewGuid().ToString('N'))
$source = Join-Path $temp 'source checkout'
$copy = Join-Path $temp 'migration root\repository'
$branch = 'feature/direct-ingestion'
$origin = 'https://example.invalid/dashboard.git'
try {
    & git init -q -b $branch -- $source
    if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize Git fixture' }
    Set-Content -LiteralPath (Join-Path $source 'fixture.txt') -Value 'synthetic test fixture'
    & git -C $source add fixture.txt
    if ($LASTEXITCODE -ne 0) { throw 'Cannot stage Git fixture' }
    & git -C $source -c user.name=Fixture -c user.email=test@example.invalid -c commit.gpgsign=false -c core.hooksPath=NUL commit -qm fixture
    if ($LASTEXITCODE -ne 0) { throw 'Cannot commit Git fixture' }
    $head = & git -C $source rev-parse HEAD
    Copy-ReviewedRepository $source $copy $branch $origin $head
    Assert-Equal (& git -C $copy remote get-url origin) $origin
    Assert-Equal (& git -C $copy status --porcelain) ''
    Assert-Equal (Test-Path -LiteralPath (Join-Path $copy '.git\objects\info\alternates')) $false
} finally {
    if ((Test-Path -LiteralPath $temp) -and
        ([IO.Path]::GetDirectoryName((Resolve-Path -LiteralPath $temp).Path) -eq
            [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetTempPath()))) {
        Remove-Item -LiteralPath $temp -Recurse -Force
    }
}

$definition = $managerAst.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Start-Dashboard'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))
# Exercise the real manager guard with task commands replaced by local stubs.
$port = 8787
$taskName = $first
$serviceFolder = 'LemonDashboard'
$sibling = @{ TaskName='LemonDashboard'; State='Ready'; Settings=@{ Enabled=$true } }
function Get-ScheduledTask([string]$TaskName) {
    if ($TaskName.EndsWith('*')) { return $sibling }
    return @{ TaskName=$TaskName; State='Disabled'; Settings=@{ Enabled=$false } }
}
function Get-NetTCPConnection { }
function Enable-ScheduledTask { $events.Add('enable') }
function Start-ScheduledTask { $events.Add('start') }
$events.Clear()
try { Start-Dashboard; throw 'Unexpected success' }
catch { if ($_.Exception.Message -notlike 'Disable the other*') { throw } }
Assert-Equal $events.Count 0
$sibling.Settings.Enabled = $false
$sibling.State = 'Disabled'
Start-Dashboard
Assert-Equal ($events -join ',') 'enable,start'
Write-Output 'Deployment path, Funnel gate, exclusive startup and simulated cutover/rollback tests passed.'
