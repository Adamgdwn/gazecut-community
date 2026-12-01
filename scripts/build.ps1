[CmdletBinding()]
param(
    [switch]$Candidate,
    [switch]$SkipChecks,
    [switch]$SkipDesktopSmoke,
    [switch]$PrepareForSigning
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
$specPath = Join-Path $repositoryRoot 'packaging\GazeCut.spec'
$workPath = Join-Path $repositoryRoot 'build\pyinstaller'
$distPath = Join-Path $repositoryRoot 'dist'
$packageRoot = Join-Path $distPath 'GazeCut'
$developmentSelfTest = Join-Path $repositoryRoot 'build\development-self-test.json'

function Assert-ProjectOwnedPath {
    param([Parameter(Mandatory)][string]$Path)

    $root = [IO.Path]::GetFullPath($repositoryRoot).TrimEnd('\') + '\'
    $candidate = [IO.Path]::GetFullPath($Path)
    if (-not $candidate.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to modify a path outside the GazeCut repository: $candidate"
    }
}

function Remove-ProjectOwnedPath {
    param([Parameter(Mandatory)][string]$Path)

    Assert-ProjectOwnedPath -Path $Path
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force
    }
}

function Assert-FileHash {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Expected
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Required packaging asset is missing: $Path"
    }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Expected.ToLowerInvariant()) {
        throw "Packaging asset hash mismatch for $Path. Expected $Expected; found $actual."
    }
}

if (-not $IsWindows -or -not [Environment]::Is64BitOperatingSystem) {
    throw 'GazeCut Windows packages must be built on 64-bit Windows.'
}
if ($PrepareForSigning -and -not $Candidate) {
    throw 'Signing preparation requires -Candidate and a clean tracked checkout.'
}
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'Run .\scripts\bootstrap.ps1 -PythonVersion 3.12 before packaging.'
}

$sourceCommit = (& git -C $repositoryRoot rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $sourceCommit -notmatch '^[a-f0-9]{40}$') {
    throw 'Could not resolve the exact GazeCut source commit.'
}
$unstagedChanges = @(& git -C $repositoryRoot diff --name-only)
if ($LASTEXITCODE -ne 0) {
    throw 'Could not inspect unstaged GazeCut source changes.'
}
$stagedChanges = @(& git -C $repositoryRoot diff --cached --name-only)
if ($LASTEXITCODE -ne 0) {
    throw 'Could not inspect staged GazeCut source changes.'
}
$trackedChanges = @($unstagedChanges; $stagedChanges) |
    Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
    Sort-Object -Unique
if ($Candidate -and $trackedChanges.Count -gt 0) {
    throw 'A Windows candidate build requires a clean tracked checkout.'
}

$pythonVersion = (& $pythonPath -c 'import platform; print(platform.python_version())').Trim()
if (-not $pythonVersion.StartsWith('3.12.')) {
    throw "The reviewed package runtime is Python 3.12.x; found $pythonVersion."
}
$applicationVersion = (& $pythonPath -c 'import gazecut; print(gazecut.__version__)').Trim()
$artifactVersion = (
    & $pythonPath -c (
        'import sys; from gazecut.beta_release import ' +
        'artifact_label_for_application_version; ' +
        'print(artifact_label_for_application_version(sys.argv[1]))'
    ) $applicationVersion
).Trim()
$pyInstallerVersion = (
    & $pythonPath -c 'import importlib.metadata; print(importlib.metadata.version("pyinstaller"))'
).Trim()
if ($pyInstallerVersion -ne '6.21.0') {
    throw "PyInstaller 6.21.0 is required; found $pyInstallerVersion."
}

$ffmpegManifest = Get-Content `
    -LiteralPath (Join-Path $repositoryRoot 'third_party\ffmpeg\windows-x64.json') `
    -Raw | ConvertFrom-Json
$modelManifest = Get-Content `
    -LiteralPath (Join-Path $repositoryRoot 'third_party\mediapipe\face-landmarker.json') `
    -Raw | ConvertFrom-Json
$whisperModelManifest = Get-Content `
    -LiteralPath (Join-Path $repositoryRoot 'third_party\openai-whisper\base-model.json') `
    -Raw | ConvertFrom-Json
$ffmpegPath = Join-Path $repositoryRoot 'bin\ffmpeg.exe'
$ffprobePath = Join-Path $repositoryRoot 'bin\ffprobe.exe'
$modelPath = Join-Path $repositoryRoot 'assets\models\face_landmarker.task'
$whisperModelPath = Join-Path $repositoryRoot 'assets\models\whisper-base.pt'
Assert-FileHash -Path $ffmpegPath -Expected $ffmpegManifest.executable_sha256.'ffmpeg.exe'
Assert-FileHash -Path $ffprobePath -Expected $ffmpegManifest.executable_sha256.'ffprobe.exe'
Assert-FileHash -Path $modelPath -Expected $modelManifest.sha256
Assert-FileHash -Path $whisperModelPath -Expected $whisperModelManifest.sha256

if (-not $SkipChecks) {
    & (Join-Path $repositoryRoot 'scripts\check.ps1')
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
    & $pythonPath -m gazecut --self-test --self-test-report $developmentSelfTest
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

Remove-ProjectOwnedPath -Path $workPath
Remove-ProjectOwnedPath -Path $packageRoot
New-Item -ItemType Directory -Path $distPath -Force | Out-Null

& $pythonPath -m PyInstaller `
    --noconfirm `
    --clean `
    --distpath $distPath `
    --workpath $workPath `
    $specPath
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

$executablePath = Join-Path $packageRoot 'GazeCut.exe'
if (-not (Test-Path -LiteralPath $executablePath -PathType Leaf)) {
    throw 'PyInstaller did not create dist\GazeCut\GazeCut.exe.'
}

$packageInstallerPath = Join-Path $packageRoot 'Install-GazeCut.ps1'
$packageUninstallerPath = Join-Path $packageRoot 'Uninstall-GazeCut.ps1'
Copy-Item `
    -LiteralPath (Join-Path $repositoryRoot 'scripts\install-windows-package.ps1') `
    -Destination $packageInstallerPath
Copy-Item `
    -LiteralPath (Join-Path $repositoryRoot 'scripts\uninstall-windows-package.ps1') `
    -Destination $packageUninstallerPath

$licenseRoot = Join-Path $packageRoot 'licenses'
New-Item -ItemType Directory -Path $licenseRoot -Force | Out-Null
Copy-Item `
    -LiteralPath (Join-Path $repositoryRoot 'THIRD_PARTY_NOTICES.md') `
    -Destination (Join-Path $licenseRoot 'THIRD_PARTY_NOTICES.md')
$openH264LicensePath = Join-Path $licenseRoot 'OpenH264-LICENSE.txt'
Copy-Item `
    -LiteralPath (Join-Path $repositoryRoot 'third_party\licenses\openh264.txt') `
    -Destination $openH264LicensePath
foreach ($licenseName in @('GPL-3.0.txt', 'LGPL-2.1.txt', 'LGPL-3.0.txt')) {
    Copy-Item `
        -LiteralPath (Join-Path $repositoryRoot "third_party\licenses\$licenseName") `
        -Destination (Join-Path $licenseRoot $licenseName)
}
& (Join-Path $packageRoot 'bin\ffmpeg.exe') -hide_banner -L 2>&1 |
    Set-Content -LiteralPath (Join-Path $licenseRoot 'FFmpeg-LICENSE-NOTICE.txt') -Encoding utf8

& $pythonPath (Join-Path $repositoryRoot 'scripts\collect_package_notices.py') `
    --platform windows-x64 `
    --destination (Join-Path $licenseRoot 'python')
if ($LASTEXITCODE -ne 0) { throw 'Required package notice collection failed.' }

$repositoryChecksPassed = -not $SkipChecks
$developmentSelfTestPassed = -not $SkipChecks
if ($PrepareForSigning) {
    $signingCatalog = Join-Path $distPath 'windows-signing-files.txt'
    Remove-ProjectOwnedPath -Path $signingCatalog
    & (Join-Path $repositoryRoot 'scripts\prepare-windows-signing.ps1') `
        -PackageRoot $packageRoot `
        -CatalogPath $signingCatalog
    Write-Host "Prepared package: $packageRoot"
    Write-Host "Signing catalog: $signingCatalog"
    return
}

& (Join-Path $repositoryRoot 'scripts\finalize-windows-package.ps1') `
    -PackageRoot $packageRoot `
    -CandidateBuild:$Candidate `
    -RepositoryChecksPassed:$repositoryChecksPassed `
    -DevelopmentSelfTestPassed:$developmentSelfTestPassed `
    -SkipDesktopSmoke:$SkipDesktopSmoke
