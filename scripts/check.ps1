[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'Run .\scripts\bootstrap.ps1 before validation.'
}

& $pythonPath -m ruff check $repositoryRoot
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& $pythonPath -m ruff format --check `
    (Join-Path $repositoryRoot 'src') `
    (Join-Path $repositoryRoot 'tests')
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& $pythonPath -m pytest $repositoryRoot
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& (Join-Path $repositoryRoot 'scripts\validate-vision-runtime.ps1')
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& (Join-Path $repositoryRoot 'scripts\test-desktop-shortcut.ps1')
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& (Join-Path $repositoryRoot 'scripts\test-windows-package-lifecycle.ps1')
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& (Join-Path $repositoryRoot 'scripts\test-windows-signing.ps1')
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

$scanFiles = @(
    git -C $repositoryRoot ls-files --cached --others --exclude-standard |
        Where-Object { $_ -notmatch '(^|[\\/])\.secrets\.baseline$' }
)
& (Join-Path $repositoryRoot '.venv\Scripts\detect-secrets-hook.exe') `
    --baseline (Join-Path $repositoryRoot '.secrets.baseline') `
    @scanFiles
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

# Private operational governance is reviewed separately from this public source tree.
Write-Host 'Public source checks passed.'
exit 0
