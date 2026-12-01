[CmdletBinding()]
param(
    [string]$PackageRoot,
    [switch]$CandidateBuild,
    [switch]$RepositoryChecksPassed,
    [switch]$DevelopmentSelfTestPassed,
    [switch]$SkipDesktopSmoke,
    [switch]$RequireTrustedSignatures,
    [string]$SigningCatalog
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
$distPath = Join-Path $repositoryRoot 'dist'
if ([string]::IsNullOrWhiteSpace($PackageRoot)) {
    $PackageRoot = Join-Path $distPath 'GazeCut'
}
$resolvedPackageRoot = (Resolve-Path -LiteralPath $PackageRoot -ErrorAction Stop).Path
$expectedPackageRoot = [IO.Path]::GetFullPath((Join-Path $distPath 'GazeCut'))
if (-not $resolvedPackageRoot.Equals($expectedPackageRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Windows package finalization is limited to the repository dist\GazeCut directory.'
}
$packageItem = Get-Item -LiteralPath $resolvedPackageRoot -Force
if (-not $packageItem.PSIsContainer -or $packageItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'The Windows package root must be a regular directory, not a filesystem link.'
}
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'Run .\scripts\bootstrap.ps1 -PythonVersion 3.12 before packaging.'
}
if ($RequireTrustedSignatures -and -not $CandidateBuild) {
    throw 'Trusted package finalization requires a clean candidate build.'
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
if ($CandidateBuild -and $trackedChanges.Count -gt 0) {
    throw 'A Windows candidate build requires a clean tracked checkout.'
}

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

$pythonVersion = (& $pythonPath -c 'import platform; print(platform.python_version())').Trim()
if (-not $pythonVersion.StartsWith('3.12.')) {
    throw "The reviewed package runtime is Python 3.12.x; found $pythonVersion."
}
$applicationVersion = (& $pythonPath -c 'import gazecut; print(gazecut.__version__)').Trim()
$runtimeContractHash = (
    & $pythonPath -c (
        'from gazecut.runtime_contract import runtime_contract_sha256; ' +
        'print(runtime_contract_sha256())'
    )
).Trim()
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

$executablePath = Join-Path $resolvedPackageRoot 'GazeCut.exe'
$packageInstallerPath = Join-Path $resolvedPackageRoot 'Install-GazeCut.ps1'
$packageUninstallerPath = Join-Path $resolvedPackageRoot 'Uninstall-GazeCut.ps1'
$openH264LicensePath = Join-Path $resolvedPackageRoot 'licenses\OpenH264-LICENSE.txt'
$packageSpecContractPath = Join-Path `
    $resolvedPackageRoot `
    'packaging\package-spec-contract.json'
foreach ($requiredPath in @(
    $executablePath,
    $packageInstallerPath,
    $packageUninstallerPath,
    $openH264LicensePath,
    (Join-Path $resolvedPackageRoot 'licenses\GPL-3.0.txt'),
    (Join-Path $resolvedPackageRoot 'licenses\LGPL-2.1.txt'),
    (Join-Path $resolvedPackageRoot 'licenses\LGPL-3.0.txt'),
    $packageSpecContractPath
)) {
    if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
        throw "The prepared Windows package is missing a required file: $requiredPath"
    }
}

$signatureReportPath = Join-Path $resolvedPackageRoot 'WINDOWS_SIGNATURES.json'
if (Test-Path -LiteralPath $signatureReportPath) {
    Remove-Item -LiteralPath $signatureReportPath -Force
}
$signatureResult = $null
if ($RequireTrustedSignatures) {
    if ([string]::IsNullOrWhiteSpace($SigningCatalog)) {
        throw 'Trusted package finalization requires the exact signing catalog.'
    }
    $signatureResult = & (
        Join-Path $repositoryRoot 'scripts\verify-windows-package-signatures.ps1'
    ) `
        -PackageRoot $resolvedPackageRoot `
        -SigningCatalog $SigningCatalog `
        -ReportPath $signatureReportPath `
        -PassThru
    if ($null -eq $signatureResult) {
        throw 'Trusted Authenticode verification did not return evidence.'
    }
}

$packagedSelfTest = Join-Path $resolvedPackageRoot 'PACKAGED_SELF_TEST.json'
if (Test-Path -LiteralPath $packagedSelfTest) {
    Remove-Item -LiteralPath $packagedSelfTest -Force
}
$selfTestProcess = Start-Process `
    -FilePath $executablePath `
    -ArgumentList @('--self-test', '--self-test-report', "`"$packagedSelfTest`"") `
    -WindowStyle Hidden `
    -Wait `
    -PassThru
if ($selfTestProcess.ExitCode -ne 0) {
    $problem = 'The packaged self-test did not write a readable diagnostic report.'
    if (Test-Path -LiteralPath $packagedSelfTest -PathType Leaf) {
        try {
            $failedSelfTest = Get-Content -LiteralPath $packagedSelfTest -Raw | ConvertFrom-Json
            $reportedProblems = @(
                $failedSelfTest.problems |
                    Where-Object { $_ -is [string] -and -not [string]::IsNullOrWhiteSpace($_) }
            )
            if ($reportedProblems.Count -gt 0) {
                $problem = ($reportedProblems -join ' ').Trim()
                if ($problem.Length -gt 2048) {
                    $problem = $problem.Substring(0, 2048) + '...'
                }
            }
        }
        catch {
            $problem = 'The packaged self-test wrote an unreadable diagnostic report.'
        }
    }
    throw (
        "Packaged self-test failed with exit code $($selfTestProcess.ExitCode). " +
        $problem
    )
}
$packagedSelfTestResult = Get-Content -LiteralPath $packagedSelfTest -Raw | ConvertFrom-Json
if (-not $packagedSelfTestResult.ready) {
    throw 'Packaged self-test did not report ready.'
}
if (-not $packagedSelfTestResult.vision_runtime_ready) {
    throw 'Packaged self-test did not validate the bundled local vision runtime.'
}
if (-not $packagedSelfTestResult.transcription_runtime_ready) {
    throw 'Packaged self-test did not validate the bundled local transcription runtime.'
}
if (-not $packagedSelfTestResult.transcription_inference_ready) {
    throw 'Packaged self-test did not complete a local transcription inference.'
}
if ($packagedSelfTestResult.runtime_contract_sha256 -ne $runtimeContractHash) {
    throw 'The packaged runtime contract does not match the build checkout.'
}

$desktopSmokePassed = $false
if (-not $SkipDesktopSmoke) {
    $baselineFfmpegIds = @(
        Get-Process -Name 'ffmpeg' -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Id
    )
    $previousQtPlatform = $env:QT_QPA_PLATFORM
    try {
        $env:QT_QPA_PLATFORM = 'offscreen'
        $smokeProcess = Start-Process `
            -FilePath $executablePath `
            -ArgumentList '--smoke-test' `
            -WindowStyle Hidden `
            -Wait `
            -PassThru
        if ($smokeProcess.ExitCode -ne 0) {
            throw "Packaged desktop smoke test failed with exit code $($smokeProcess.ExitCode)."
        }
    }
    finally {
        $env:QT_QPA_PLATFORM = $previousQtPlatform
    }
    Start-Sleep -Milliseconds 500
    $newFfmpegIds = @(
        Get-Process -Name 'ffmpeg' -ErrorAction SilentlyContinue |
            Where-Object { $_.Id -notin $baselineFfmpegIds } |
            Select-Object -ExpandProperty Id
    )
    if ($newFfmpegIds.Count -gt 0) {
        throw "Packaged desktop smoke left FFmpeg process IDs: $($newFfmpegIds -join ', ')."
    }
    $desktopSmokePassed = $true
}

$forbiddenMedia = @(
    Get-ChildItem -LiteralPath $resolvedPackageRoot -Recurse -File |
        Where-Object { $_.Extension -in @('.mkv', '.mp4', '.partial') }
)
if ($forbiddenMedia.Count -gt 0) {
    throw 'The package unexpectedly contains retained user media.'
}

$buildTimestamp = (Get-Date).ToUniversalTime().ToString('o')
$buildManifestPath = Join-Path $resolvedPackageRoot 'BUILD_MANIFEST.json'
$assets = [ordered]@{
    gazecut_exe_sha256 = (
        Get-FileHash -LiteralPath $executablePath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    ffmpeg_sha256 = (
        Get-FileHash -LiteralPath (Join-Path $resolvedPackageRoot 'bin\ffmpeg.exe') `
            -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    ffprobe_sha256 = (
        Get-FileHash -LiteralPath (Join-Path $resolvedPackageRoot 'bin\ffprobe.exe') `
            -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    face_landmarker_sha256 = (
        Get-FileHash `
            -LiteralPath (Join-Path $resolvedPackageRoot 'assets\models\face_landmarker.task') `
            -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    whisper_base_model_sha256 = (
        Get-FileHash `
            -LiteralPath (Join-Path $resolvedPackageRoot 'assets\models\whisper-base.pt') `
            -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    openh264_license_sha256 = (
        Get-FileHash -LiteralPath $openH264LicensePath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    windows_installer_sha256 = (
        Get-FileHash -LiteralPath $packageInstallerPath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    windows_uninstaller_sha256 = (
        Get-FileHash -LiteralPath $packageUninstallerPath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
    package_spec_contract_sha256 = (
        Get-FileHash -LiteralPath $packageSpecContractPath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
}
if ($RequireTrustedSignatures) {
    $assets.windows_signature_report_sha256 = (
        Get-FileHash -LiteralPath $signatureReportPath -Algorithm SHA256
    ).Hash.ToLowerInvariant()
}

$validation = [ordered]@{
    repository_checks = [bool]$RepositoryChecksPassed
    development_self_test = [bool]$DevelopmentSelfTestPassed
    packaged_self_test = [bool]$packagedSelfTestResult.ready
    packaged_vision_runtime = [bool]$packagedSelfTestResult.vision_runtime_ready
    packaged_transcription_runtime = [bool]$packagedSelfTestResult.transcription_runtime_ready
    packaged_transcription_inference = [bool]$packagedSelfTestResult.transcription_inference_ready
    packaged_sampled_shots = $packagedSelfTestResult.sampled_shots
    packaged_desktop_smoke = $desktopSmokePassed
    packaged_lifecycle = $false
    packaged_runtime_contract = $true
    retained_user_media_scan = 'pass'
}
if ($RequireTrustedSignatures) {
    $validation.windows_authenticode_trust = 'passed-public-trust'
    $validation.windows_authenticode_files = [int]$signatureResult.FileCount
}

$buildManifest = [ordered]@{
    schema_version = 2
    application = [ordered]@{
        name = 'GazeCut'
        version = $applicationVersion
        platform = 'windows-x64'
        package_format = 'PyInstaller one-folder'
        distribution_status = if ($CandidateBuild) {
            'internal release candidate; clean-machine and human approval held'
        }
        else {
            'local development package; release held'
        }
        source_commit = $sourceCommit
        entrypoint = 'gazecut.__main__'
        runtime_contract_sha256 = $runtimeContractHash
    }
    build = [ordered]@{
        timestamp_utc = $buildTimestamp
        python_version = $pythonVersion
        pyinstaller_version = $pyInstallerVersion
    }
    transcription = [ordered]@{
        engine = $packagedSelfTestResult.transcription_engine
        engine_version = $packagedSelfTestResult.transcription_engine_version
        model = $packagedSelfTestResult.transcription_model
        backend = $packagedSelfTestResult.transcription_backend
        backend_version = $packagedSelfTestResult.transcription_backend_version
        inference_verified = [bool]$packagedSelfTestResult.transcription_inference_ready
    }
    assets = $assets
    provenance = [ordered]@{
        ffmpeg_manifest = 'third_party/ffmpeg/windows-x64.json'
        mediapipe_manifest = 'third_party/mediapipe/windows-x64.json'
        face_model_manifest = 'third_party/mediapipe/face-landmarker.json'
        whisper_model_manifest = 'third_party/openai-whisper/base-model.json'
        pyinstaller_manifest = 'third_party/pyinstaller/windows-x64.json'
        notices = 'licenses/THIRD_PARTY_NOTICES.md'
        openh264_license = 'licenses/OpenH264-LICENSE.txt'
        gpl_3_license = 'licenses/GPL-3.0.txt'
        lgpl_2_1_license = 'licenses/LGPL-2.1.txt'
        lgpl_3_license = 'licenses/LGPL-3.0.txt'
    }
    validation = $validation
}
$buildManifest |
    ConvertTo-Json -Depth 8 |
    Set-Content -LiteralPath $buildManifestPath -Encoding utf8

& (Join-Path $repositoryRoot 'scripts\test-windows-package-lifecycle.ps1') `
    -PackagedRoot $resolvedPackageRoot `
    -SkipPackagedSmoke:$SkipDesktopSmoke
$buildManifest.validation.packaged_lifecycle = $true
$buildManifest |
    ConvertTo-Json -Depth 8 |
    Set-Content -LiteralPath $buildManifestPath -Encoding utf8

$packageInventoryPath = Join-Path $resolvedPackageRoot 'PACKAGE_INVENTORY.json'
& $pythonPath -m gazecut.package_inventory $resolvedPackageRoot $packageSpecContractPath
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
$packageInventory = Get-Content -LiteralPath $packageInventoryPath -Raw | ConvertFrom-Json
Write-Host (
    'Package payload audit: {0:N1} MiB across {1} files (limit {2:N1} MiB).' -f
    ($packageInventory.measurement.unpacked_size_bytes / 1MB),
    $packageInventory.measurement.file_count,
    ($packageInventory.measurement.maximum_unpacked_size_bytes / 1MB)
)
foreach ($component in @($packageInventory.largest_components | Select-Object -First 10)) {
    Write-Host (
        '  {0}: {1:N1} MiB across {2} files' -f
        $component.name,
        ($component.size_bytes / 1MB),
        $component.file_count
    )
}
Write-Host (
    'Duplicate-content review: {0:N1} MiB across {1} groups; paths may be runtime-required.' -f
    ($packageInventory.duplicate_content.additional_bytes / 1MB),
    $packageInventory.duplicate_content.group_count
)
foreach ($group in @($packageInventory.duplicate_content.largest_groups | Select-Object -First 5)) {
    Write-Host (
        '  {0:N1} MiB additional: {1}' -f
        ($group.additional_bytes / 1MB),
        ($group.paths -join ' | ')
    )
}

$archiveName = if ($CandidateBuild) {
    "GazeCut-$artifactVersion-windows-x64.zip"
}
else {
    "GazeCut-$artifactVersion-windows-x64-LOCAL-UNSIGNED.zip"
}
$archivePath = Join-Path $distPath $archiveName
$checksumPath = "$archivePath.sha256"
Remove-ProjectOwnedPath -Path $archivePath
Remove-ProjectOwnedPath -Path $checksumPath
Compress-Archive -Path (Join-Path $resolvedPackageRoot '*') -DestinationPath $archivePath
$archiveItem = Get-Item -LiteralPath $archivePath
if ($archiveItem.Length -gt $packageInventory.measurement.maximum_archive_size_bytes) {
    Remove-ProjectOwnedPath -Path $archivePath
    throw (
        'Windows package exceeds its reviewed archive-size budget: ' +
        "$($archiveItem.Length) bytes > " +
        "$($packageInventory.measurement.maximum_archive_size_bytes) bytes."
    )
}
$archiveHash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
"$archiveHash  $archiveName" |
    Set-Content -LiteralPath $checksumPath -Encoding ascii

Write-Host "GazeCut package created: $resolvedPackageRoot"
Write-Host "Archive: $archivePath"
Write-Host ('Archive size: {0:N1} MiB across {1} bytes.' -f ($archiveItem.Length / 1MB), $archiveItem.Length)
Write-Host "SHA-256: $archiveHash"
if (-not $CandidateBuild) {
    Write-Host 'Trust status: local unsigned build; do not distribute.'
}
