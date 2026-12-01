[CmdletBinding()]
param(
    [ValidateRange(1, 86400)]
    [int]$DurationSeconds = 600
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
$reportPath = Join-Path $env:TEMP 'gazecut-preview-gate.xml'

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'Run .\scripts\bootstrap.ps1 before validating the preview.'
}

$previousDuration = $env:GAZECUT_LONG_PREVIEW_SECONDS
$env:GAZECUT_LONG_PREVIEW_SECONDS = $DurationSeconds.ToString(
    [System.Globalization.CultureInfo]::InvariantCulture
)

Push-Location $repositoryRoot
try {
    & $pythonPath -m pytest `
        'tests\integration\test_synthetic_preview.py' `
        -m long_preview `
        -o junit_family=legacy `
        "--junitxml=$reportPath"
    $previewExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
    $env:GAZECUT_LONG_PREVIEW_SECONDS = $previousDuration
}

Write-Host "Preview gate report: $reportPath"
exit $previewExitCode
