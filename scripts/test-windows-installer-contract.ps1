[CmdletBinding()]
param()

# This source contract runs on PowerShell for any OS. Native UI/lifecycle tests
# remain separate; a fake dialog here verifies routing without creating a window.
$ErrorActionPreference = 'Stop'
$installerPath = Join-Path $PSScriptRoot 'install-windows-package.ps1'
$tokens = $null
$parseErrors = $null
$installerAst = [Management.Automation.Language.Parser]::ParseFile(
    $installerPath, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count -ne 0) { throw ($parseErrors | Out-String) }
$route = $installerAst.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.IfStatementAst] -and
        $_.Extent.Text.StartsWith('if ($Interactive -or $PSBoundParameters.Count -eq 0)')
}
if (@($route).Count -ne 1) { throw 'Expected one graphical installer entry boundary.' }
$routeBlock = [ScriptBlock]::Create(@'
param([hashtable]$RouteArguments)
$PSBoundParameters = $RouteArguments
$PSCommandPath = 'Fixture installer with spaces.ps1'
'@ + "`n" + $route.Extent.Text)

function Test-Route {
    param([hashtable]$Arguments, [bool]$ExpectedDialog, [bool]$ExpectedFailure = $false)

    $Interactive = [bool]$Arguments.Interactive
    $PackageRoot = 'Fixture package with spaces'
    $ApplicationsRoot = 'Fixture Programs/GazeCut'
    $StartMenuDirectory = 'Fixture Start Menu'
    $DesktopDirectory = 'Fixture Desktop'
    $NoDesktopShortcut = $true
    $state = @{ Calls = 0; Failed = $false }
    function Show-GazeCutInstallDialog {
        param($InstallerPath, $InstallParameters)
        $state.Calls++
        if (
            $InstallerPath -ne 'Fixture installer with spaces.ps1' -or
            $InstallParameters.PackageRoot -ne $PackageRoot -or
            $InstallParameters.ApplicationsRoot -ne $ApplicationsRoot -or
            $InstallParameters.StartMenuDirectory -ne $StartMenuDirectory -or
            $InstallParameters.DesktopDirectory -ne $DesktopDirectory -or
            $InstallParameters.NoDesktopShortcut -ne $true -or
            $InstallParameters.Count -ne 5
        ) { throw 'The graphical boundary changed install destinations or options.' }
    }
    try { & $routeBlock $Arguments }
    catch {
        if (-not $ExpectedFailure -or $_.Exception.Message -notmatch 'cannot be combined') {
            throw
        }
        $state.Failed = $true
    }
    if ($state.Failed -ne $ExpectedFailure -or $state.Calls -ne [int]$ExpectedDialog) {
        throw 'The installer selected the wrong graphical/operator route.'
    }
}

Test-Route -Arguments @{} -ExpectedDialog $true
Test-Route -Arguments @{ Interactive = $true } -ExpectedDialog $true
Test-Route -Arguments @{ PackageRoot = 'fixture' } -ExpectedDialog $false
Test-Route -Arguments @{ WhatIf = $true } -ExpectedDialog $false
Test-Route -Arguments @{ PassThru = $true; Confirm = $false } -ExpectedDialog $false
foreach ($option in @('WhatIf', 'Confirm', 'PassThru', 'ReplaceShortcuts')) {
    $arguments = @{ Interactive = $true }
    $arguments[$option] = $false
    Test-Route -Arguments $arguments -ExpectedDialog $false -ExpectedFailure $true
}
Write-Host 'Nine installer route contracts passed. No GUI or installation was run.'
