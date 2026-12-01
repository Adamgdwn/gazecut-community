[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PackageRoot,

    [Parameter(Mandatory)]
    [string]$CatalogPath,

    [switch]$PassThru
)

$ErrorActionPreference = 'Stop'
$script:AuthenticodeExtensions = @('.dll', '.exe', '.ps1', '.pyd')

function Resolve-BoundedPackageRoot {
    param([Parameter(Mandatory)][string]$Path)

    $resolved = (Resolve-Path -LiteralPath $Path -ErrorAction Stop).Path
    $item = Get-Item -LiteralPath $resolved -Force
    if (-not $item.PSIsContainer -or $item.Name -ne 'GazeCut') {
        throw 'The signing package root must be an existing directory named GazeCut.'
    }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'The signing package root must not be a filesystem link.'
    }
    return $resolved.TrimEnd('\')
}

function Assert-RegularPackageFile {
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][IO.FileInfo]$File
    )

    $rootPrefix = $Root + '\'
    if (-not $File.FullName.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'A signing candidate resolves outside the package root.'
    }
    if ($File.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to sign a filesystem link: $($File.Name)"
    }
    $relative = $File.FullName.Substring($rootPrefix.Length)
    $segments = $relative -split '[\\/]'
    $cursor = $Root
    if ($segments.Count -gt 1) {
        foreach ($segment in $segments[0..($segments.Count - 2)]) {
            $cursor = Join-Path $cursor $segment
            $parent = Get-Item -LiteralPath $cursor -Force
            if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'The signing package must not contain filesystem links.'
            }
        }
    }
}

function Assert-PortableExecutable {
    param([Parameter(Mandatory)][IO.FileInfo]$File)

    if ($File.Extension.ToLowerInvariant() -eq '.ps1') {
        return
    }
    if ($File.Length -lt 2) {
        throw "Authenticode candidate is not a Portable Executable: $($File.Name)"
    }
    $stream = $File.OpenRead()
    try {
        if ($stream.ReadByte() -ne 0x4d -or $stream.ReadByte() -ne 0x5a) {
            throw "Authenticode candidate is not a Portable Executable: $($File.Name)"
        }
    }
    finally {
        $stream.Dispose()
    }
}

$resolvedPackageRoot = Resolve-BoundedPackageRoot -Path $PackageRoot
$catalogFullPath = [IO.Path]::GetFullPath($CatalogPath)
if (Test-Path -LiteralPath $catalogFullPath) {
    throw 'The signing catalog already exists; refusing to overwrite it.'
}
$catalogDirectory = Split-Path -Parent $catalogFullPath
if (-not (Test-Path -LiteralPath $catalogDirectory -PathType Container)) {
    New-Item -ItemType Directory -Path $catalogDirectory -Force | Out-Null
}
$catalogDirectoryItem = Get-Item -LiteralPath $catalogDirectory -Force
if ($catalogDirectoryItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'The signing catalog directory must not be a filesystem link.'
}

$candidates = @(
    Get-ChildItem -LiteralPath $resolvedPackageRoot -Recurse -File -Force |
        Where-Object { $_.Extension.ToLowerInvariant() -in $script:AuthenticodeExtensions } |
        Sort-Object FullName
)
if ($candidates.Count -eq 0 -or $candidates.Count -gt 512) {
    throw "Expected between 1 and 512 Authenticode candidates; found $($candidates.Count)."
}

$unsigned = [Collections.Generic.List[IO.FileInfo]]::new()
foreach ($candidate in $candidates) {
    Assert-RegularPackageFile -Root $resolvedPackageRoot -File $candidate
    Assert-PortableExecutable -File $candidate
    $signature = Get-AuthenticodeSignature -LiteralPath $candidate.FullName
    if ($signature.Status -eq [System.Management.Automation.SignatureStatus]::NotSigned) {
        $unsigned.Add($candidate)
        continue
    }
    if ($signature.Status -ne [System.Management.Automation.SignatureStatus]::Valid) {
        throw (
            "Existing Authenticode signature is not valid for $($candidate.Name): " +
            $signature.Status
        )
    }
}
if ($unsigned.Count -eq 0) {
    throw 'The prepared package contains no unsigned files to submit for signing.'
}

$catalogRootPrefix = $catalogDirectory.TrimEnd('\') + '\'
$catalogEntries = @(
    $unsigned | ForEach-Object {
        if (
            -not $_.FullName.StartsWith(
                $catalogRootPrefix,
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            throw 'The signing catalog directory must contain the package root.'
        }
        $_.FullName.Substring($catalogRootPrefix.Length).Replace('\', '/')
    }
)
[IO.File]::WriteAllLines(
    $catalogFullPath,
    [string[]]$catalogEntries,
    [Text.UTF8Encoding]::new($false)
)

$result = [pscustomobject]@{
    PackageRoot = $resolvedPackageRoot
    CatalogPath = $catalogFullPath
    CandidateCount = $candidates.Count
    AlreadyTrustedCount = $candidates.Count - $unsigned.Count
    SigningRequestCount = $unsigned.Count
}
Write-Host (
    "Prepared $($result.SigningRequestCount) unsigned files for public-trust signing; " +
    "$($result.AlreadyTrustedCount) files already have valid Authenticode signatures."
)
if ($PassThru) {
    $result
}
