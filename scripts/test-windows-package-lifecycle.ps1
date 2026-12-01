[CmdletBinding()]
param(
    [string]$PackagedRoot,
    [switch]$SkipPackagedSmoke
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$temporaryRoot = Join-Path (
    [IO.Path]::GetTempPath()
) "gazecut-package-lifecycle-test-$([Guid]::NewGuid().ToString('N'))"

function Assert-True {
    param(
        [Parameter(Mandatory)][bool]$Condition,
        [Parameter(Mandatory)][string]$Message
    )

    if (-not $Condition) {
        throw $Message
    }
}

function Assert-ShortcutTarget {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$ExpectedTarget
    )

    Assert-True `
        -Condition (Test-Path -LiteralPath $Path -PathType Leaf) `
        -Message "Expected shortcut was not created: $Path"
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    Assert-True `
        -Condition $shortcut.TargetPath.Equals(
            $ExpectedTarget,
            [StringComparison]::OrdinalIgnoreCase
        ) `
        -Message "Shortcut did not target the expected GazeCut build: $Path"
    Assert-True `
        -Condition ($shortcut.Arguments -eq '') `
        -Message "Packaged shortcut retained unexpected launch arguments: $Path"
}

function Invoke-ExpectedFailure {
    param(
        [Parameter(Mandatory)][scriptblock]$Action,
        [Parameter(Mandatory)][string]$Pattern
    )

    try {
        & $Action
    }
    catch {
        if ($_.Exception.Message -notmatch $Pattern) {
            throw
        }
        return
    }
    throw "Expected an operation to fail with: $Pattern"
}

function New-TestPackage {
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Version,
        [Parameter(Mandatory)][string]$CommitCharacter,
        [Parameter(Mandatory)][string]$Payload
    )

    New-Item -ItemType Directory -Path $Root | Out-Null
    $executable = Join-Path $Root 'GazeCut.exe'
    $installer = Join-Path $Root 'Install-GazeCut.ps1'
    $uninstaller = Join-Path $Root 'Uninstall-GazeCut.ps1'
    Set-Content -LiteralPath $executable -Value $Payload -Encoding utf8
    Copy-Item `
        -LiteralPath (Join-Path $repositoryRoot 'scripts\install-windows-package.ps1') `
        -Destination $installer
    Copy-Item `
        -LiteralPath (Join-Path $repositoryRoot 'scripts\uninstall-windows-package.ps1') `
        -Destination $uninstaller
    $manifest = [ordered]@{
        schema_version = 2
        application = [ordered]@{
            name = 'GazeCut'
            version = $Version
            platform = 'windows-x64'
            source_commit = $CommitCharacter * 40
        }
        assets = [ordered]@{
            gazecut_exe_sha256 = (
                Get-FileHash -LiteralPath $executable -Algorithm SHA256
            ).Hash.ToLowerInvariant()
            windows_installer_sha256 = (
                Get-FileHash -LiteralPath $installer -Algorithm SHA256
            ).Hash.ToLowerInvariant()
            windows_uninstaller_sha256 = (
                Get-FileHash -LiteralPath $uninstaller -Algorithm SHA256
            ).Hash.ToLowerInvariant()
        }
        validation = [ordered]@{
            packaged_transcription_runtime = $true
            packaged_transcription_inference = $true
        }
    }
    $manifest |
        ConvertTo-Json -Depth 5 |
        Set-Content -LiteralPath (Join-Path $Root 'BUILD_MANIFEST.json') -Encoding utf8
}

New-Item -ItemType Directory -Path $temporaryRoot | Out-Null
try {
    $packageA = Join-Path $temporaryRoot 'package-a'
    $packageAConflict = Join-Path $temporaryRoot 'package-a-conflict'
    $packageB = Join-Path $temporaryRoot 'package-b'
    $packageUnverified = Join-Path $temporaryRoot 'package-unverified'
    $applicationsRoot = Join-Path $temporaryRoot 'Programs\GazeCut'
    $startMenu = Join-Path $temporaryRoot 'Start Menu'
    $desktop = Join-Path $temporaryRoot 'Desktop'
    $preservedData = Join-Path $temporaryRoot 'User Data'
    New-Item -ItemType Directory -Path $startMenu, $desktop, $preservedData | Out-Null
    $sentinel = Join-Path $preservedData 'recordings-and-settings-stay.txt'
    Set-Content -LiteralPath $sentinel -Value 'preserve' -Encoding utf8
    New-TestPackage `
        -Root $packageA `
        -Version '0.1.0.dev0' `
        -CommitCharacter 'a' `
        -Payload 'candidate-a'
    New-TestPackage `
        -Root $packageAConflict `
        -Version '0.1.0.dev0' `
        -CommitCharacter 'a' `
        -Payload 'different-candidate-with-same-version'
    New-TestPackage `
        -Root $packageB `
        -Version '0.1.0b1' `
        -CommitCharacter 'b' `
        -Payload 'candidate-b'
    New-TestPackage `
        -Root $packageUnverified `
        -Version '0.1.0b2' `
        -CommitCharacter 'c' `
        -Payload 'candidate-unverified'
    $unverifiedManifestPath = Join-Path $packageUnverified 'BUILD_MANIFEST.json'
    $unverifiedManifest = Get-Content -LiteralPath $unverifiedManifestPath -Raw | ConvertFrom-Json
    $unverifiedManifest.validation.packaged_transcription_runtime = $false
    $unverifiedManifest |
        ConvertTo-Json -Depth 5 |
        Set-Content -LiteralPath $unverifiedManifestPath -Encoding utf8

    Invoke-ExpectedFailure `
        -Pattern 'not verified with its local transcription runtime' `
        -Action {
            & (Join-Path $packageUnverified 'Install-GazeCut.ps1') `
                -PackageRoot $packageUnverified `
                -ApplicationsRoot $applicationsRoot `
                -StartMenuDirectory $startMenu `
                -DesktopDirectory $desktop `
                -Confirm:$false
        }

    $installA = Join-Path $applicationsRoot "0.1.0.dev0-$('a' * 12)"
    $installB = Join-Path $applicationsRoot "0.1.0b1-$('b' * 12)"
    $startMenuShortcut = Join-Path $startMenu 'GazeCut.lnk'
    $desktopShortcut = Join-Path $desktop 'GazeCut.lnk'

    # Replacing a source launcher must remove Python's module arguments.
    $shell = New-Object -ComObject WScript.Shell
    foreach ($shortcutPath in @($startMenuShortcut, $desktopShortcut)) {
        $sourceShortcut = $shell.CreateShortcut($shortcutPath)
        $sourceShortcut.TargetPath = Join-Path $env:SystemRoot 'System32\notepad.exe'
        $sourceShortcut.Arguments = '-m gazecut'
        $sourceShortcut.Description = 'Launch GazeCut by Guided AI Labs'
        $sourceShortcut.Save()
    }
    Invoke-ExpectedFailure `
        -Pattern 'different shortcut' `
        -Action {
            & (Join-Path $packageA 'Install-GazeCut.ps1') `
                -PackageRoot $packageA `
                -ApplicationsRoot $applicationsRoot `
                -StartMenuDirectory $startMenu `
                -DesktopDirectory $desktop `
                -Confirm:$false
        }
    Assert-True `
        -Condition (-not (Test-Path -LiteralPath $installA)) `
        -Message 'Replacing an unrelated shortcut without approval installed application files.'

    & (Join-Path $packageA 'Install-GazeCut.ps1') `
        -PackageRoot $packageA `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -ReplaceShortcuts `
        -Confirm:$false
    Assert-True `
        -Condition (Test-Path -LiteralPath $installA -PathType Container) `
        -Message 'The first version was not installed.'
    Assert-ShortcutTarget `
        -Path $startMenuShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')
    Assert-ShortcutTarget `
        -Path $desktopShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')

    # An idempotent reinstall must also clear stale options on managed links.
    foreach ($shortcutPath in @($startMenuShortcut, $desktopShortcut)) {
        $staleShortcut = $shell.CreateShortcut($shortcutPath)
        $staleShortcut.Arguments = '--smoke-test'
        $staleShortcut.Save()
    }
    & (Join-Path $packageA 'Install-GazeCut.ps1') `
        -PackageRoot $packageA `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -Confirm:$false
    Assert-ShortcutTarget `
        -Path $startMenuShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')
    Assert-ShortcutTarget `
        -Path $desktopShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')

    Invoke-ExpectedFailure `
        -Pattern 'different GazeCut build' `
        -Action {
            & (Join-Path $packageAConflict 'Install-GazeCut.ps1') `
                -PackageRoot $packageAConflict `
                -ApplicationsRoot $applicationsRoot `
                -StartMenuDirectory $startMenu `
                -DesktopDirectory $desktop `
                -Confirm:$false
        }
    Assert-True `
        -Condition ((Get-Content -LiteralPath (Join-Path $installA 'GazeCut.exe')) -eq 'candidate-a') `
        -Message 'A conflicting same-version package changed the installed executable.'

    & (Join-Path $packageB 'Install-GazeCut.ps1') `
        -PackageRoot $packageB `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -Confirm:$false
    Assert-True `
        -Condition (
            (Test-Path -LiteralPath $installA -PathType Container) -and
            (Test-Path -LiteralPath $installB -PathType Container)
        ) `
        -Message 'Installing an upgrade did not retain both version directories.'
    Assert-ShortcutTarget `
        -Path $startMenuShortcut `
        -ExpectedTarget (Join-Path $installB 'GazeCut.exe')

    & (Join-Path $installA 'Install-GazeCut.ps1') `
        -PackageRoot $installA `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -Confirm:$false
    Assert-ShortcutTarget `
        -Path $startMenuShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')

    & (Join-Path $installB 'Uninstall-GazeCut.ps1') `
        -InstallDirectory $installB `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -Confirm:$false
    Assert-True `
        -Condition (
            -not (Test-Path -LiteralPath $installB) -and
            (Test-Path -LiteralPath $installA -PathType Container)
        ) `
        -Message 'Exact-version uninstall did not preserve the rollback version.'
    Assert-ShortcutTarget `
        -Path $startMenuShortcut `
        -ExpectedTarget (Join-Path $installA 'GazeCut.exe')

    Invoke-ExpectedFailure `
        -Pattern 'direct child' `
        -Action {
            & (Join-Path $installA 'Uninstall-GazeCut.ps1') `
                -InstallDirectory $applicationsRoot `
                -ApplicationsRoot $applicationsRoot `
                -StartMenuDirectory $startMenu `
                -DesktopDirectory $desktop `
                -Confirm:$false
        }

    & (Join-Path $installA 'Uninstall-GazeCut.ps1') `
        -InstallDirectory $installA `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -Confirm:$false
    Assert-True `
        -Condition (-not (Test-Path -LiteralPath $installA)) `
        -Message 'The final exact-version uninstall left application files.'
    Assert-True `
        -Condition (
            -not (Test-Path -LiteralPath $startMenuShortcut) -and
            -not (Test-Path -LiteralPath $desktopShortcut)
        ) `
        -Message 'The final uninstall left a managed shortcut.'
    Assert-True `
        -Condition (Test-Path -LiteralPath $sentinel -PathType Leaf) `
        -Message 'The package lifecycle touched preserved user data.'

    & (Join-Path $packageA 'Install-GazeCut.ps1') `
        -PackageRoot $packageA `
        -ApplicationsRoot $applicationsRoot `
        -StartMenuDirectory $startMenu `
        -DesktopDirectory $desktop `
        -WhatIf
    Assert-True `
        -Condition (-not (Test-Path -LiteralPath $installA)) `
        -Message 'Installer -WhatIf unexpectedly created application files.'

    $shell = New-Object -ComObject WScript.Shell
    $unmanaged = $shell.CreateShortcut($startMenuShortcut)
    $unmanaged.TargetPath = Join-Path $env:SystemRoot 'System32\notepad.exe'
    $unmanaged.Description = 'Personal shortcut'
    $unmanaged.Save()
    Invoke-ExpectedFailure `
        -Pattern 'different shortcut' `
        -Action {
            & (Join-Path $packageA 'Install-GazeCut.ps1') `
                -PackageRoot $packageA `
                -ApplicationsRoot $applicationsRoot `
                -StartMenuDirectory $startMenu `
                -DesktopDirectory $desktop `
                -Confirm:$false
        }
    Assert-True `
        -Condition (-not (Test-Path -LiteralPath $installA)) `
        -Message 'A shortcut conflict left a partial application install.'

    Write-Host 'Windows package install, upgrade, rollback, uninstall, and preservation passed.'

    if (-not [string]::IsNullOrWhiteSpace($PackagedRoot)) {
        $exactApplicationsRoot = Join-Path $temporaryRoot 'Exact Programs\GazeCut'
        $exactStartMenu = Join-Path $temporaryRoot 'Exact Start Menu'
        $exactDesktop = Join-Path $temporaryRoot 'Exact Desktop'
        New-Item -ItemType Directory -Path $exactStartMenu, $exactDesktop | Out-Null
        $exactInstaller = Join-Path $PackagedRoot 'Install-GazeCut.ps1'
        $exactInstall = & $exactInstaller `
            -PackageRoot $PackagedRoot `
            -ApplicationsRoot $exactApplicationsRoot `
            -StartMenuDirectory $exactStartMenu `
            -DesktopDirectory $exactDesktop `
            -Confirm:$false `
            -PassThru
        Assert-True `
            -Condition $exactInstall.Applied `
            -Message 'The exact packaged build did not install.'

        if (-not $SkipPackagedSmoke) {
            $previousQtPlatform = $env:QT_QPA_PLATFORM
            try {
                $env:QT_QPA_PLATFORM = 'offscreen'
                $smoke = Start-Process `
                    -FilePath $exactInstall.ExecutablePath `
                    -ArgumentList '--smoke-test' `
                    -WindowStyle Hidden `
                    -Wait `
                    -PassThru
            }
            finally {
                $env:QT_QPA_PLATFORM = $previousQtPlatform
            }
            Assert-True `
                -Condition ($smoke.ExitCode -eq 0) `
                -Message (
                    'The installed packaged desktop smoke failed with exit code ' +
                    "$($smoke.ExitCode)."
                )
        }

        $exactUninstall = & (Join-Path $exactInstall.InstallDirectory 'Uninstall-GazeCut.ps1') `
            -InstallDirectory $exactInstall.InstallDirectory `
            -ApplicationsRoot $exactApplicationsRoot `
            -StartMenuDirectory $exactStartMenu `
            -DesktopDirectory $exactDesktop `
            -Confirm:$false `
            -PassThru
        Assert-True `
            -Condition (
                $exactUninstall.Applied -and
                -not (Test-Path -LiteralPath $exactInstall.InstallDirectory) -and
                -not (Test-Path -LiteralPath (Join-Path $exactStartMenu 'GazeCut.lnk')) -and
                -not (Test-Path -LiteralPath (Join-Path $exactDesktop 'GazeCut.lnk')) -and
                (Test-Path -LiteralPath $sentinel -PathType Leaf)
            ) `
            -Message 'The exact packaged uninstall/preservation contract failed.'
        if ($SkipPackagedSmoke) {
            Write-Host 'Exact packaged install and uninstall passed; desktop smoke was skipped.'
        }
        else {
            Write-Host 'Exact packaged install, installed desktop smoke, and uninstall passed.'
        }
    }
}
finally {
    if (Test-Path -LiteralPath $temporaryRoot) {
        $resolvedTemp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\', '/')
        $resolvedTarget = [IO.Path]::GetFullPath($temporaryRoot).TrimEnd('\', '/')
        $safePrefix = $resolvedTemp + [IO.Path]::DirectorySeparatorChar
        if (
            -not $resolvedTarget.StartsWith($safePrefix, [StringComparison]::OrdinalIgnoreCase) -or
            -not (Split-Path -Leaf $resolvedTarget).StartsWith(
                'gazecut-package-lifecycle-test-',
                [StringComparison]::Ordinal
            )
        ) {
            throw 'Refusing to remove an unexpected package-lifecycle test directory.'
        }
        Remove-Item -LiteralPath $temporaryRoot -Recurse -Force
    }
}
