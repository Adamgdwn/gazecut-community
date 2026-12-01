[CmdletBinding()]
param(
    [string]$Destination,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$manifestPath = Join-Path $repositoryRoot 'third_party\ffmpeg\windows-x64.json'
$manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json

if (-not $Destination) {
    $Destination = Join-Path $repositoryRoot 'bin'
}

if (-not $IsWindows -and $PSVersionTable.PSEdition -eq 'Core') {
    throw 'This pinned FFmpeg asset is for Windows x64 only.'
}

if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'This pinned FFmpeg asset requires 64-bit Windows.'
}

$destinationPath = [IO.Path]::GetFullPath($Destination)
$ffmpegPath = Join-Path $destinationPath 'ffmpeg.exe'
$ffprobePath = Join-Path $destinationPath 'ffprobe.exe'

if ((Test-Path -LiteralPath $ffmpegPath) -or (Test-Path -LiteralPath $ffprobePath)) {
    if (-not $Force) {
        throw "FFmpeg files already exist in $destinationPath. Re-run with -Force to replace the paired tools."
    }
}

$temporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$workingDirectory = Join-Path $temporaryRoot "gazecut-ffmpeg-$([Guid]::NewGuid().ToString('N'))"
$archivePath = Join-Path $workingDirectory $manifest.archive_name
$expandedPath = Join-Path $workingDirectory 'expanded'

New-Item -ItemType Directory -Path $workingDirectory | Out-Null

try {
    Write-Host "Downloading pinned FFmpeg asset $($manifest.source_revision)..."
    Invoke-WebRequest -Uri $manifest.download_url -OutFile $archivePath

    $actualArchiveHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $archivePath).Hash.ToLowerInvariant()
    if ($actualArchiveHash -ne $manifest.archive_sha256.ToLowerInvariant()) {
        throw "FFmpeg archive checksum mismatch. Expected $($manifest.archive_sha256), got $actualArchiveHash."
    }

    Expand-Archive -LiteralPath $archivePath -DestinationPath $expandedPath
    $sourceFfmpeg = @(Get-ChildItem -LiteralPath $expandedPath -Recurse -File -Filter 'ffmpeg.exe')
    $sourceFfprobe = @(Get-ChildItem -LiteralPath $expandedPath -Recurse -File -Filter 'ffprobe.exe')
    if ($sourceFfmpeg.Count -ne 1 -or $sourceFfprobe.Count -ne 1) {
        throw 'The verified archive did not contain exactly one FFmpeg/FFprobe pair.'
    }

    $versionOutput = & $sourceFfmpeg[0].FullName -hide_banner -version 2>&1
    if ($LASTEXITCODE -ne 0 -or $versionOutput[0] -notmatch [Regex]::Escape($manifest.source_revision)) {
        throw "The extracted FFmpeg version did not match $($manifest.source_revision)."
    }

    $buildConfiguration = (& $sourceFfmpeg[0].FullName -hide_banner -buildconf 2>&1) -join "`n"
    if ($LASTEXITCODE -ne 0) {
        throw 'The extracted FFmpeg build configuration could not be inspected.'
    }

    foreach ($requiredOption in $manifest.required_build_configuration) {
        if ($buildConfiguration -notmatch [Regex]::Escape($requiredOption)) {
            throw "The extracted FFmpeg is missing required build option $requiredOption."
        }
    }
    foreach ($forbiddenOption in $manifest.forbidden_build_configuration) {
        if ($buildConfiguration -match [Regex]::Escape($forbiddenOption)) {
            throw "The extracted FFmpeg unexpectedly uses forbidden build option $forbiddenOption."
        }
    }

    $sourceFfmpegHash = (
        Get-FileHash -Algorithm SHA256 -LiteralPath $sourceFfmpeg[0].FullName
    ).Hash.ToLowerInvariant()
    $sourceFfprobeHash = (
        Get-FileHash -Algorithm SHA256 -LiteralPath $sourceFfprobe[0].FullName
    ).Hash.ToLowerInvariant()
    if ($sourceFfmpegHash -ne $manifest.executable_sha256.'ffmpeg.exe') {
        throw 'Extracted ffmpeg.exe checksum does not match the pinned manifest.'
    }
    if ($sourceFfprobeHash -ne $manifest.executable_sha256.'ffprobe.exe') {
        throw 'Extracted ffprobe.exe checksum does not match the pinned manifest.'
    }

    New-Item -ItemType Directory -Path $destinationPath -Force | Out-Null
    $ffmpegPartial = "$ffmpegPath.partial"
    $ffprobePartial = "$ffprobePath.partial"
    Copy-Item -LiteralPath $sourceFfmpeg[0].FullName -Destination $ffmpegPartial -Force
    Copy-Item -LiteralPath $sourceFfprobe[0].FullName -Destination $ffprobePartial -Force
    Move-Item -LiteralPath $ffmpegPartial -Destination $ffmpegPath -Force
    Move-Item -LiteralPath $ffprobePartial -Destination $ffprobePath -Force

    $installedFfmpegHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ffmpegPath).Hash.ToLowerInvariant()
    $installedFfprobeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ffprobePath).Hash.ToLowerInvariant()
    if ($installedFfmpegHash -ne $manifest.executable_sha256.'ffmpeg.exe') {
        throw 'Installed ffmpeg.exe checksum does not match the pinned manifest.'
    }
    if ($installedFfprobeHash -ne $manifest.executable_sha256.'ffprobe.exe') {
        throw 'Installed ffprobe.exe checksum does not match the pinned manifest.'
    }

    Write-Host "Installed: $($versionOutput[0])"
    Write-Host "Archive SHA-256: $actualArchiveHash"
    Write-Host "ffmpeg.exe SHA-256: $installedFfmpegHash"
    Write-Host "ffprobe.exe SHA-256: $installedFfprobeHash"
    Write-Host "Destination: $destinationPath"
}
finally {
    $resolvedWorkingDirectory = [IO.Path]::GetFullPath($workingDirectory)
    $safeTemporaryPrefix = $temporaryRoot.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $isTaskTemporaryDirectory = (Split-Path -Leaf $resolvedWorkingDirectory) -like 'gazecut-ffmpeg-*'
    if (
        $resolvedWorkingDirectory.StartsWith(
            $safeTemporaryPrefix,
            [StringComparison]::OrdinalIgnoreCase
        ) -and
        $isTaskTemporaryDirectory -and
        (Test-Path -LiteralPath $resolvedWorkingDirectory)
    ) {
        Remove-Item -LiteralPath $resolvedWorkingDirectory -Recurse -Force
    }
}
