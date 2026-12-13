# Pure naming plus local path validation shared by the manager and migration tool.
function Get-LemonDeploymentRoot([string]$Path) {
    if (-not [IO.Path]::IsPathFullyQualified($Path) -or $Path -notmatch '^[A-Za-z]:\\') {
        throw 'DeploymentRoot must be an absolute path on a local Windows drive.'
    }
    $normalized = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($Path))
    $driveRoot = [IO.Path]::GetPathRoot($normalized)
    $drive = [IO.DriveInfo]::new($driveRoot)
    if (-not $drive.IsReady -or $drive.DriveType -ne 'Fixed' -or $drive.DriveFormat -ne 'NTFS') {
        throw 'DeploymentRoot must be on a ready, fixed NTFS drive.'
    }
    $defaultRoot = [Environment]::GetFolderPath('CommonApplicationData')
    if ($normalized -ne $defaultRoot -and [IO.Path]::GetDirectoryName($normalized) -ne $driveRoot) {
        throw 'Use a named directory directly under the drive root, such as E:\CitrusGrowthMonitor.'
    }
    $leaf = [IO.Path]::GetFileName($normalized)
    if (-not $leaf -or $leaf.EndsWith('.') -or $leaf.EndsWith(' ') -or
        $leaf -match '[:*?"<>|]' -or $leaf -match '^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)') {
        throw 'DeploymentRoot needs an unambiguous directory name.'
    }
    if ((Test-Path -LiteralPath $normalized) -and
        ((Get-Item -LiteralPath $normalized).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'DeploymentRoot must not be a junction or symlink.'
    }
    return $normalized
}

function Get-LemonTaskName([string]$Base, [string]$ServiceFolder) {
    $normalized = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($Base))
    if ($normalized -eq [Environment]::GetFolderPath('CommonApplicationData')) { return $ServiceFolder }
    $encoded = [Text.Encoding]::UTF8.GetBytes($normalized.ToUpperInvariant())
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($encoded))
    return $ServiceFolder + '-' + $hash.Substring(0, 12)
}


function Test-LemonServiceTaskName([string]$Name, [string]$Folder) {
    return $Name -match ('\A' + [regex]::Escape($Folder) + '(?:-[0-9a-f]{12})?\z')
}

function Test-LemonPublicMapping($Config) {
    if ($Config -isnot [System.Collections.IDictionary]) { throw 'Unexpected Tailscale Serve status format.' }
    foreach ($configMap in @($Config.Foreground, $Config.Services)) {
        foreach ($child in $configMap.Values) {
            if (Test-LemonPublicMapping $child) { return $true }
        }
    }
    if ($Config.TCP -and $Config.TCP.Contains('8443')) { return $true }
    # Reject all active Funnel listeners and any mapping on the designated public port.
    if (@($Config.Web.Keys | Where-Object { $_ -match ':8443$' }).Count) { return $true }
    return [bool]@($Config.AllowFunnel.Values | Where-Object { $_ }).Count
}
