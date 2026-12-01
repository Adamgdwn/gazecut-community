[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [string]$InstallDirectory = $PSScriptRoot,
    [string]$ApplicationsRoot = (Join-Path $env:LOCALAPPDATA 'Programs\GazeCut'),
    [string]$StartMenuDirectory = (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'),
    [string]$DesktopDirectory = [Environment]::GetFolderPath(
        [Environment+SpecialFolder]::DesktopDirectory
    ),
    [switch]$PassThru
)

$ErrorActionPreference = 'Stop'
$managedShortcutPrefix = 'Managed by the GazeCut package installer'

function Get-AbsolutePath {
    param([Parameter(Mandatory)][string]$Path)

    return [IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
}

function Assert-DirectChildPath {
    param(
        [Parameter(Mandatory)][string]$Parent,
        [Parameter(Mandatory)][string]$Child
    )

    $parentPath = Get-AbsolutePath -Path $Parent
    $childPath = Get-AbsolutePath -Path $Child
    $childParent = [IO.Path]::GetDirectoryName($childPath)
    if (-not $childParent.Equals($parentPath, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The uninstall target must be one direct child of the GazeCut applications directory.'
    }
}

function Assert-GazeCutApplicationsRoot {
    param([Parameter(Mandatory)][string]$Path)

    $rootPath = Get-AbsolutePath -Path $Path
    if (-not (Split-Path -Leaf $rootPath).Equals(
        'GazeCut',
        [StringComparison]::OrdinalIgnoreCase
    )) {
        throw 'The applications directory must end in a dedicated GazeCut folder.'
    }
    if ([string]::IsNullOrWhiteSpace((Split-Path -Parent $rootPath))) {
        throw 'The applications directory is too broad.'
    }
}

function Assert-FileHash {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Expected,
        [Parameter(Mandatory)][string]$Kind
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "The installed package is missing $Kind."
    }
    if ($Expected -notmatch '^[a-fA-F0-9]{64}$') {
        throw "The installed package has an invalid hash for $Kind."
    }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    if (-not $actual.Equals($Expected, [StringComparison]::OrdinalIgnoreCase)) {
        throw "The installed package integrity check failed for $Kind."
    }
}

function Get-ValidatedInstallation {
    param([Parameter(Mandatory)][string]$Root)

    $rootPath = Get-AbsolutePath -Path $Root
    if (-not (Test-Path -LiteralPath $rootPath -PathType Container)) {
        throw 'The versioned GazeCut installation directory does not exist.'
    }
    if (
        ((Get-Item -LiteralPath $rootPath -Force).Attributes -band
            [IO.FileAttributes]::ReparsePoint) -ne 0
    ) {
        throw 'The versioned GazeCut installation directory cannot be a filesystem link.'
    }
    $manifestPath = Join-Path $rootPath 'BUILD_MANIFEST.json'
    if (
        -not (Test-Path -LiteralPath $manifestPath -PathType Leaf) -or
        (Get-Item -LiteralPath $manifestPath).Length -gt 131072
    ) {
        throw 'The versioned GazeCut installation has no valid build manifest.'
    }
    try {
        $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    }
    catch {
        throw 'The versioned GazeCut build manifest is not readable JSON.'
    }
    if (
        $manifest.schema_version -ne 2 -or
        $manifest.application.name -ne 'GazeCut' -or
        $manifest.application.platform -ne 'windows-x64'
    ) {
        throw 'The uninstall target does not match its GazeCut build manifest.'
    }
    $version = [string]$manifest.application.version
    $sourceCommit = [string]$manifest.application.source_commit
    if (
        $version.Length -gt 64 -or
        $version -notmatch '^[A-Za-z0-9][A-Za-z0-9.-]*$' -or
        $version.Contains('..') -or
        $sourceCommit -notmatch '^[a-f0-9]{40}$'
    ) {
        throw 'The installed package identity is invalid.'
    }
    $installId = "$version-$($sourceCommit.Substring(0, 12))"
    if ($installId -ne (Split-Path -Leaf $rootPath)) {
        throw 'The uninstall target does not match its exact GazeCut build identity.'
    }

    $executablePath = Join-Path $rootPath 'GazeCut.exe'
    Assert-FileHash `
        -Path $executablePath `
        -Expected ([string]$manifest.assets.gazecut_exe_sha256) `
        -Kind 'GazeCut.exe'
    Assert-FileHash `
        -Path (Join-Path $rootPath 'Install-GazeCut.ps1') `
        -Expected ([string]$manifest.assets.windows_installer_sha256) `
        -Kind 'Install-GazeCut.ps1'
    Assert-FileHash `
        -Path (Join-Path $rootPath 'Uninstall-GazeCut.ps1') `
        -Expected ([string]$manifest.assets.windows_uninstaller_sha256) `
        -Kind 'Uninstall-GazeCut.ps1'

    $reparsePoint = Get-ChildItem -LiteralPath $rootPath -Recurse -Force |
        Where-Object { ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 } |
        Select-Object -First 1
    if ($null -ne $reparsePoint) {
        throw 'The installed GazeCut directory contains an unsupported filesystem link.'
    }

    return [pscustomobject]@{
        Root = $rootPath
        Version = $version
        SourceCommit = $sourceCommit
        InstallId = $installId
        ExecutablePath = $executablePath
    }
}

function Remove-OwnedShortcut {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$ExpectedTarget
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $sameTarget = $shortcut.TargetPath.Equals(
        $ExpectedTarget,
        [StringComparison]::OrdinalIgnoreCase
    )
    $managed = $shortcut.Description.StartsWith(
        $managedShortcutPrefix,
        [StringComparison]::Ordinal
    )
    if ($sameTarget -and $managed) {
        Remove-Item -LiteralPath $Path -Force
    }
}

if ($env:OS -ne 'Windows_NT') {
    throw 'The GazeCut Windows package uninstaller can run only on Windows.'
}
if ([string]::IsNullOrWhiteSpace($ApplicationsRoot)) {
    throw 'The GazeCut applications directory is unavailable.'
}

$applicationsPath = Get-AbsolutePath -Path $ApplicationsRoot
Assert-GazeCutApplicationsRoot -Path $applicationsPath
if (
    (Test-Path -LiteralPath $applicationsPath) -and
    (((Get-Item -LiteralPath $applicationsPath -Force).Attributes -band
        [IO.FileAttributes]::ReparsePoint) -ne 0)
) {
    throw 'The GazeCut applications directory cannot be a filesystem link.'
}
$installationPath = Get-AbsolutePath -Path $InstallDirectory
Assert-DirectChildPath -Parent $applicationsPath -Child $installationPath
$installation = Get-ValidatedInstallation -Root $installationPath

$runningProcess = Get-Process -Name 'GazeCut' -ErrorAction SilentlyContinue |
    Where-Object {
        try {
            $_.Path.Equals($installation.ExecutablePath, [StringComparison]::OrdinalIgnoreCase)
        }
        catch {
            $false
        }
    } |
    Select-Object -First 1
if ($null -ne $runningProcess) {
    throw "Close GazeCut $($installation.Version) before uninstalling it."
}

$shortcutPaths = @(
    Join-Path (Get-AbsolutePath -Path $StartMenuDirectory) 'GazeCut.lnk'
)
if (-not [string]::IsNullOrWhiteSpace($DesktopDirectory)) {
    $shortcutPaths += Join-Path (Get-AbsolutePath -Path $DesktopDirectory) 'GazeCut.lnk'
}

$operationApplied = $false
if ($PSCmdlet.ShouldProcess(
    $installationPath,
    "Uninstall GazeCut $($installation.InstallId) and preserve user data"
)) {
    foreach ($shortcutPath in $shortcutPaths) {
        Remove-OwnedShortcut `
            -Path $shortcutPath `
            -ExpectedTarget $installation.ExecutablePath
    }

    $currentLocation = Get-AbsolutePath -Path (Get-Location).Path
    $targetPrefix = $installationPath + [IO.Path]::DirectorySeparatorChar
    if (
        $currentLocation.Equals($installationPath, [StringComparison]::OrdinalIgnoreCase) -or
        $currentLocation.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)
    ) {
        $safeLocation = Split-Path -Parent $applicationsPath
        Set-Location -LiteralPath $safeLocation
    }

    Assert-DirectChildPath -Parent $applicationsPath -Child $installationPath
    Remove-Item -LiteralPath $installationPath -Recurse -Force
    if (Test-Path -LiteralPath $installationPath) {
        throw 'Windows did not remove the versioned GazeCut application directory.'
    }
    if (
        (Test-Path -LiteralPath $applicationsPath -PathType Container) -and
        @(Get-ChildItem -LiteralPath $applicationsPath -Force).Count -eq 0
    ) {
        Remove-Item -LiteralPath $applicationsPath -Force
    }
    $operationApplied = $true
}

if ($operationApplied) {
    Write-Host "GazeCut $($installation.InstallId) application files were removed."
    Write-Host 'Recordings, calibration profiles, settings, and logs were preserved.'
}
else {
    Write-Host "GazeCut $($installation.InstallId) application files were not changed."
}
if ($PassThru) {
    [pscustomobject]@{
        Version = $installation.Version
        SourceCommit = $installation.SourceCommit
        InstallId = $installation.InstallId
        RemovedDirectory = $installationPath
        UserDataPreserved = $true
        Applied = $operationApplied
    }
}
