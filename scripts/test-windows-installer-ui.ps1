[CmdletBinding()]
param()

# Native fixture test. Run with the machine's existing policy; never weaken it.
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') {
    throw 'This graphical installer test requires Windows.'
}
Add-Type -AssemblyName System.Windows.Forms
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$installer = Join-Path $PSScriptRoot 'install-windows-package.ps1'
$temporaryRoot = Join-Path ([IO.Path]::GetTempPath()) (
    'gazecut-installer-ui-test-' + [Guid]::NewGuid().ToString('N')
)

# Reuse the lifecycle test's synthetic package format without running that suite.
$tokens = $null
$parseErrors = $null
$lifecycleAst = [Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $PSScriptRoot 'test-windows-package-lifecycle.ps1'),
    [ref]$tokens,
    [ref]$parseErrors
)
$fixture = $lifecycleAst.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'New-TestPackage'
}, $false)
if ($parseErrors.Count -ne 0 -or $null -eq $fixture) {
    throw 'The existing lifecycle fixture could not be loaded.'
}
. ([ScriptBlock]::Create($fixture.Extent.Text))

function Find-Control {
    param($Parent, [string]$Text, [string]$AccessibleName)
    foreach ($control in $Parent.Controls) {
        if (
            ($Text -and $control.Text -eq $Text) -or
            ($AccessibleName -and $control.AccessibleName -eq $AccessibleName)
        ) { return $control }
        $found = Find-Control -Parent $control -Text $Text -AccessibleName $AccessibleName
        if ($null -ne $found) { return $found }
    }
    return $null
}

function Test-InstallerDialog {
    param([string]$Scenario, [string]$PackageRoot, [string]$ApplicationRoot)

    $startMenu = Join-Path $temporaryRoot "$Scenario Start Menu"
    $desktop = Join-Path $temporaryRoot "$Scenario Desktop"
    New-Item -ItemType Directory -Path $startMenu, $desktop | Out-Null
    $manifest = Join-Path $PackageRoot 'BUILD_MANIFEST.json'
    $savedManifest = [IO.File]::ReadAllBytes($manifest)
    if ($Scenario -eq 'retry') { Remove-Item -LiteralPath $manifest }
    $state = @{ Phase = 'review'; Error = $null; Done = $false }
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    $timer = New-Object Windows.Forms.Timer
    $timer.Interval = 100
    $timer.Add_Tick({
        $form = [Windows.Forms.Application]::OpenForms |
            Where-Object { $_.Text -eq 'Install GazeCut' } | Select-Object -First 1
        if ($null -eq $form) { return }
        try {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Installer UI fixture timed out.' }
            $status = Find-Control -Parent $form -AccessibleName 'Installation status and next step'
            switch ($state.Phase) {
                'review' {
                    if (Test-Path -LiteralPath $ApplicationRoot) {
                        throw 'Opening review unexpectedly wrote application files.'
                    }
                    if ($form.AcceptButton.Text -ne '&Cancel') {
                        throw 'Enter must dismiss review without installing.'
                    }
                    if ($Scenario -eq 'cancel') {
                        $state.Done = $true
                        $form.Close()
                        return
                    }
                    $desktopChoice = Find-Control -Parent $form -Text 'Also add a &Desktop shortcut'
                    $desktopChoice.Checked = $Scenario -ne 'no-desktop'
                    $install = Find-Control -Parent $form -Text '&Install'
                    $install.PerformClick()
                    if ($install.Enabled -or $form.CancelButton.Enabled) {
                        throw 'Pending installation did not guard duplicate/close actions.'
                    }
                    $form.Close()
                    if ($form.IsDisposed) { throw 'Closing interrupted pending installation.' }
                    $state.Phase = 'result'
                }
                'result' {
                    if ($status.Text.StartsWith('Installation did not finish.')) {
                        if ($Scenario -ne 'retry' -or $state.ContainsKey('Retried')) {
                            throw $status.Text
                        }
                        if ($status.Text -notmatch 'missing BUILD_MANIFEST.json') {
                            throw 'Missing-package failure was not explained.'
                        }
                        if (Test-Path -LiteralPath $ApplicationRoot) {
                            throw 'Failed package validation wrote application files.'
                        }
                        [IO.File]::WriteAllBytes($manifest, $savedManifest)
                        $state.Retried = $true
                        (Find-Control -Parent $form -Text '&Retry installation').PerformClick()
                        return
                    }
                    if ($status.Text.StartsWith('Installed GazeCut ')) {
                        $shortcut = Join-Path $startMenu 'GazeCut.lnk'
                        $shell = New-Object -ComObject WScript.Shell
                        $target = $shell.CreateShortcut($shortcut).TargetPath
                        if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {
                            throw 'Success did not create a usable managed shortcut target.'
                        }
                        $desktopExists = Test-Path -LiteralPath (Join-Path $desktop 'GazeCut.lnk')
                        if ($desktopExists -ne ($Scenario -ne 'no-desktop')) {
                            throw 'The Desktop choice was not respected.'
                        }
                        # Deliberately do not execute the fixture's text-only fake EXE.
                        # Launch dispatch and real application opening need the approved build.
                        if ($null -eq (Find-Control -Parent $form -Text '&Open GazeCut')) {
                            throw 'Successful installation did not offer Open GazeCut.'
                        }
                        $state.Done = $true
                        $form.Close()
                    }
                }
            }
        }
        catch {
            $state.Error = $_
            $timer.Stop()
            # Dispose only this fixture window on failure. Its finally block owns the worker.
            $form.Dispose()
        }
    })
    try {
        $timer.Start()
        & $installer -Interactive -PackageRoot $PackageRoot `
            -ApplicationsRoot $ApplicationRoot -StartMenuDirectory $startMenu `
            -DesktopDirectory $desktop
        if ($null -ne $state.Error) { throw $state.Error }
        if (-not $state.Done) { throw 'The dialog closed before its acceptance checks.' }
        Write-Host "$Scenario graphical installer fixture passed."
    }
    finally {
        $timer.Stop()
        $timer.Dispose()
        [IO.File]::WriteAllBytes($manifest, $savedManifest)
    }
}

New-Item -ItemType Directory -Path $temporaryRoot | Out-Null
try {
    # Construct Unicode at runtime so Windows PowerShell 5.1 needs no source BOM.
    $package = Join-Path $temporaryRoot ('Package caf' + [char]0x00E9 + ' with spaces')
    New-TestPackage -Root $package -Version '0.1.0.dev0' -CommitCharacter 'a' -Payload 'fixture'
    $sentinel = Join-Path $temporaryRoot 'Preserved recordings and settings.txt'
    [IO.File]::WriteAllText($sentinel, 'unchanged')
    foreach ($scenario in @('cancel', 'install', 'retry', 'no-desktop')) {
        $root = Join-Path $temporaryRoot "$scenario Programs\GazeCut"
        Test-InstallerDialog -Scenario $scenario -PackageRoot $package -ApplicationRoot $root
        if ([IO.File]::ReadAllText($sentinel) -ne 'unchanged') {
            throw 'The graphical installer touched preserved user data.'
        }
    }
    Write-Host 'Native fixture checks passed. Real package trust/launch remains separate.'
}
finally {
    # Only this uniquely created fixture directory is removed, never a user installation.
    Remove-Item -LiteralPath $temporaryRoot -Recurse -Force
}
