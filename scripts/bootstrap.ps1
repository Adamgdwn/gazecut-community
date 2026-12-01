[CmdletBinding()]
param(
    [ValidateSet('3.11', '3.12')]
    [string]$PythonVersion = '3.12'
)

$ErrorActionPreference = 'Stop'

# $ErrorActionPreference does not cover native executables: pip, ruff and pytest
# can exit non-zero and the script will carry on regardless. That is how a Windows
# gate reported "Bootstrap checks passed." over ten failing tests. Every native
# call below goes through this so a failure stops the run.
function Invoke-Checked {
    param(
        [Parameter(Mandatory)][scriptblock]$Command,
        [Parameter(Mandatory)][string]$Description
    )
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE."
    }
}
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$virtualEnvironment = Join-Path $repositoryRoot '.venv'
$pythonPath = Join-Path $virtualEnvironment 'Scripts\python.exe'

if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'GazeCut requires 64-bit Windows.'
}

if ($PythonVersion -eq '3.11') {
    Write-Warning 'Python 3.11 remains supported for source checks; package builds require 3.12.'
}

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    & py "-$PythonVersion" -m venv $virtualEnvironment
    if ($LASTEXITCODE -ne 0) {
        throw "Python $PythonVersion x64 is required. Install it from python.org and retry."
    }
}

$environmentVersion = (
    & $pythonPath -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'
).Trim()
if ($environmentVersion -ne $PythonVersion) {
    throw (
        "The existing .venv uses Python $environmentVersion but Python $PythonVersion was " +
        'requested. Recreate the project-owned .venv with the reviewed version.'
    )
}
$environmentBits = (& $pythonPath -c 'import struct; print(struct.calcsize("P") * 8)').Trim()
if ($environmentBits -ne '64') {
    throw "GazeCut requires 64-bit Python; the existing .venv uses $environmentBits-bit Python."
}

Invoke-Checked { & $pythonPath -m pip install --upgrade pip } 'pip upgrade'
Invoke-Checked {
    & $pythonPath -m pip install --requirement (Join-Path $repositoryRoot 'requirements-lock.txt')
} 'Locked dependency install'
Invoke-Checked {
    & $pythonPath -m pip install `
        --no-build-isolation `
        --no-deps `
        --require-hashes `
        --requirement (Join-Path $repositoryRoot 'requirements-whisper-lock.txt')
} 'Locked local transcription install'
Invoke-Checked {
    & $pythonPath -m pip install --no-deps --editable $repositoryRoot
} 'Editable install'
# A PowerShell script, not a native executable, so $ErrorActionPreference covers it.
& (Join-Path $repositoryRoot 'scripts\install-mediapipe-model.ps1')
Invoke-Checked {
    & $pythonPath (Join-Path $repositoryRoot 'scripts\install-whisper-model.py')
} 'Pinned local transcription model install'

Invoke-Checked { & $pythonPath -m ruff check $repositoryRoot } 'Ruff lint'
Invoke-Checked {
    & $pythonPath -m ruff format --check `
        (Join-Path $repositoryRoot 'src') (Join-Path $repositoryRoot 'tests')
} 'Ruff format check'
Invoke-Checked { & $pythonPath -m pytest $repositoryRoot } 'pytest'

$scanFiles = @(
    git -C $repositoryRoot ls-files --cached --others --exclude-standard |
        Where-Object { $_ -notmatch '(^|[\\/])\.secrets\.baseline$' }
)
& (Join-Path $virtualEnvironment 'Scripts\detect-secrets-hook.exe') `
    --baseline (Join-Path $repositoryRoot '.secrets.baseline') `
    @scanFiles
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Host 'Bootstrap checks passed.'
Write-Host 'Install the pinned FFmpeg pair, then run .\run.ps1 to open GazeCut.'
Write-Host 'Use .\run.ps1 doctor --devices for read-only hardware diagnostics.'
