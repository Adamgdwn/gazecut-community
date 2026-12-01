[CmdletBinding()]
param(
    [string]$Destination,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$manifestPath = Join-Path $repositoryRoot 'third_party\mediapipe\face-landmarker.json'
$manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json

if (-not $Destination) {
    $Destination = Join-Path $repositoryRoot $manifest.install_path
}

$destinationPath = [IO.Path]::GetFullPath($Destination)
if (Test-Path -LiteralPath $destinationPath -PathType Leaf) {
    $existingHash = (
        Get-FileHash -Algorithm SHA256 -LiteralPath $destinationPath
    ).Hash.ToLowerInvariant()
    if ($existingHash -eq $manifest.sha256.ToLowerInvariant()) {
        Write-Host "Verified existing Face Landmarker model: $destinationPath"
        return
    }
    if (-not $Force) {
        throw "A different model already exists at $destinationPath. Re-run with -Force to replace it."
    }
}

$temporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$workingDirectory = Join-Path $temporaryRoot "gazecut-model-$([Guid]::NewGuid().ToString('N'))"
$downloadPath = Join-Path $workingDirectory $manifest.filename
New-Item -ItemType Directory -Path $workingDirectory | Out-Null

try {
    Write-Host "Downloading pinned MediaPipe Face Landmarker model..."
    Invoke-WebRequest -Uri $manifest.download_url -OutFile $downloadPath

    $downloaded = Get-Item -LiteralPath $downloadPath
    if ($downloaded.Length -ne $manifest.size_bytes) {
        throw "Model size mismatch. Expected $($manifest.size_bytes), got $($downloaded.Length)."
    }
    $actualHash = (
        Get-FileHash -Algorithm SHA256 -LiteralPath $downloadPath
    ).Hash.ToLowerInvariant()
    if ($actualHash -ne $manifest.sha256.ToLowerInvariant()) {
        throw "Model checksum mismatch. Expected $($manifest.sha256), got $actualHash."
    }

    $destinationDirectory = Split-Path -Parent $destinationPath
    New-Item -ItemType Directory -Path $destinationDirectory -Force | Out-Null
    $partialPath = "$destinationPath.partial"
    Copy-Item -LiteralPath $downloadPath -Destination $partialPath -Force
    Move-Item -LiteralPath $partialPath -Destination $destinationPath -Force

    $installedHash = (
        Get-FileHash -Algorithm SHA256 -LiteralPath $destinationPath
    ).Hash.ToLowerInvariant()
    if ($installedHash -ne $manifest.sha256.ToLowerInvariant()) {
        throw 'Installed model checksum does not match the pinned manifest.'
    }
    Write-Host "Installed Face Landmarker model: $destinationPath"
    Write-Host "SHA-256: $installedHash"
}
finally {
    $resolvedWorkingDirectory = [IO.Path]::GetFullPath($workingDirectory)
    $safeTemporaryPrefix = $temporaryRoot.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $isTaskTemporaryDirectory = (
        Split-Path -Leaf $resolvedWorkingDirectory
    ) -like 'gazecut-model-*'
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
