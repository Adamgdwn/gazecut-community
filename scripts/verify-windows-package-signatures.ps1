[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PackageRoot,

    [Parameter(Mandatory)]
    [string]$SigningCatalog,

    [string]$ReportPath,

    [ValidatePattern('^[A-Fa-f0-9]{40}$')]
    [string]$ExpectedArtifactSigningRootThumbprint =
        'F40042E2E5F7E8EF8189FED15519AECE42C3BFA2', # pragma: allowlist secret

    [ValidatePattern('^[A-Fa-f0-9]{40}$')]
    [string]$ExpectedTimestampRootThumbprint =
        'F40042E2E5F7E8EF8189FED15519AECE42C3BFA2', # pragma: allowlist secret

    [ValidatePattern('^[A-Fa-f0-9]{40}$')]
    [string]$ExpectedTimestampIntermediateThumbprint =
        '27F0ABAC2877BA255F62B389B43FF539A0FB598E', # pragma: allowlist secret

    [switch]$PassThru
)

$ErrorActionPreference = 'Stop'
$script:AuthenticodeExtensions = @('.dll', '.exe', '.ps1', '.pyd')
$script:RsaPublicKeyOid = '1.2.840.113549.1.1.1'

function Resolve-BoundedPackageRoot {
    param([Parameter(Mandatory)][string]$Path)

    $resolved = (Resolve-Path -LiteralPath $Path -ErrorAction Stop).Path
    $item = Get-Item -LiteralPath $resolved -Force
    if (-not $item.PSIsContainer -or $item.Name -ne 'GazeCut') {
        throw 'The signature-verification package root must be an existing directory named GazeCut.'
    }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'The signature-verification package root must not be a filesystem link.'
    }
    return $resolved.TrimEnd('\')
}

function Get-ValidatedChainEvidence {
    param(
        [Parameter(Mandatory)]
        [Security.Cryptography.X509Certificates.X509Certificate2]$Certificate,
        [Parameter(Mandatory)]
        [string]$Kind
    )

    $chain = [Security.Cryptography.X509Certificates.X509Chain]::new()
    try {
        $chain.ChainPolicy.RevocationMode =
            [Security.Cryptography.X509Certificates.X509RevocationMode]::Online
        $chain.ChainPolicy.RevocationFlag =
            [Security.Cryptography.X509Certificates.X509RevocationFlag]::ExcludeRoot
        $chain.ChainPolicy.VerificationFlags =
            [Security.Cryptography.X509Certificates.X509VerificationFlags]::NoFlag
        $chain.ChainPolicy.UrlRetrievalTimeout = [TimeSpan]::FromSeconds(20)
        if (-not $chain.Build($Certificate)) {
            $problems = @($chain.ChainStatus | ForEach-Object Status) -join ', '
            throw "$Kind certificate chain validation failed: $problems"
        }
        if ($chain.ChainElements.Count -lt 2) {
            throw "$Kind certificate must chain beyond a self-signed leaf."
        }
        $rootIndex = $chain.ChainElements.Count - 1
        return [pscustomobject]@{
            RootThumbprint =
                $chain.ChainElements[$rootIndex].Certificate.Thumbprint.ToUpperInvariant()
            IntermediateThumbprint = if ($rootIndex -ge 2) {
                $chain.ChainElements[$rootIndex - 1].Certificate.Thumbprint.ToUpperInvariant()
            } else {
                $null
            }
        }
    }
    finally {
        $chain.Dispose()
    }
}

function Resolve-CatalogFiles {
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Catalog
    )

    $resolvedCatalog = (Resolve-Path -LiteralPath $Catalog -ErrorAction Stop).Path
    $catalogItem = Get-Item -LiteralPath $resolvedCatalog -Force
    if ($catalogItem.PSIsContainer -or $catalogItem.Length -gt 131072) {
        throw 'The signing catalog must be a bounded regular file.'
    }
    if ($catalogItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'The signing catalog must not be a filesystem link.'
    }
    $catalogDirectory = Split-Path -Parent $resolvedCatalog
    $entries = @(
        Get-Content -LiteralPath $resolvedCatalog |
            ForEach-Object { $_.Trim() } |
            Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    )
    if ($entries.Count -eq 0 -or $entries.Count -gt 512) {
        throw "Expected between 1 and 512 signing-catalog entries; found $($entries.Count)."
    }
    $seen = [Collections.Generic.HashSet[string]]::new(
        [StringComparer]::OrdinalIgnoreCase
    )
    $files = foreach ($entry in $entries) {
        if ([IO.Path]::IsPathRooted($entry) -or ($entry -split '[\\/]') -contains '..') {
            throw 'The signing catalog contains an unsafe path.'
        }
        $fullPath = [IO.Path]::GetFullPath((Join-Path $catalogDirectory $entry))
        $rootPrefix = $Root + '\'
        if (-not $fullPath.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'A signing-catalog entry resolves outside the package root.'
        }
        if (-not $seen.Add($fullPath)) {
            throw 'The signing catalog contains a duplicate path.'
        }
        $file = Get-Item -LiteralPath $fullPath -Force -ErrorAction Stop
        if ($file.PSIsContainer -or $file.Extension.ToLowerInvariant() -notin $script:AuthenticodeExtensions) {
            throw 'The signing catalog contains an unsupported file.'
        }
        if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'The signing catalog must not reference filesystem links.'
        }
        $file
    }
    return @($files)
}

$resolvedPackageRoot = Resolve-BoundedPackageRoot -Path $PackageRoot
$linkedDirectory = Get-ChildItem -LiteralPath $resolvedPackageRoot -Recurse -Directory -Force |
    Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint } |
    Select-Object -First 1
if ($null -ne $linkedDirectory) {
    throw 'The signature-verification package must not contain filesystem links.'
}
$catalogFiles = Resolve-CatalogFiles -Root $resolvedPackageRoot -Catalog $SigningCatalog
$catalogPaths = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
)
foreach ($file in $catalogFiles) {
    [void]$catalogPaths.Add($file.FullName)
}

$allFiles = @(
    Get-ChildItem -LiteralPath $resolvedPackageRoot -Recurse -File -Force |
        Where-Object { $_.Extension.ToLowerInvariant() -in $script:AuthenticodeExtensions } |
        Sort-Object FullName
)
if ($allFiles.Count -eq 0 -or $allFiles.Count -gt 512) {
    throw "Expected between 1 and 512 Authenticode files; found $($allFiles.Count)."
}

$artifactRoot = $ExpectedArtifactSigningRootThumbprint.ToUpperInvariant()
$timestampRoot = $ExpectedTimestampRootThumbprint.ToUpperInvariant()
$timestampIntermediate = $ExpectedTimestampIntermediateThumbprint.ToUpperInvariant()
$records = [Collections.Generic.List[object]]::new()
foreach ($file in $allFiles) {
    $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
    if ($signature.Status -ne [System.Management.Automation.SignatureStatus]::Valid) {
        throw "Authenticode verification failed for $($file.Name): $($signature.Status)"
    }
    if ($null -eq $signature.SignerCertificate -or $null -eq $signature.TimeStamperCertificate) {
        throw "Authenticode signature is incomplete or not timestamped: $($file.Name)"
    }
    if ($signature.SignerCertificate.PublicKey.Oid.Value -ne $script:RsaPublicKeyOid) {
        throw "Smart App Control requires an RSA Authenticode signer: $($file.Name)"
    }

    $signedByArtifactService = $catalogPaths.Contains($file.FullName)
    if ($signedByArtifactService) {
        $signingChain = Get-ValidatedChainEvidence `
            -Certificate $signature.SignerCertificate `
            -Kind 'Artifact signer'
        $timestampChain = Get-ValidatedChainEvidence `
            -Certificate $signature.TimeStamperCertificate `
            -Kind 'Timestamp'
        if ($signingChain.RootThumbprint -ne $artifactRoot) {
            throw "The artifact signer does not chain to the reviewed Microsoft public root: $($file.Name)"
        }
        if ($timestampChain.RootThumbprint -ne $timestampRoot) {
            throw "The timestamp does not chain to the reviewed Microsoft public root: $($file.Name)"
        }
        if ($timestampChain.IntermediateThumbprint -ne $timestampIntermediate) {
            throw "The timestamp does not chain through the reviewed Microsoft public CA: $($file.Name)"
        }
    }

    $records.Add([ordered]@{
        path = $file.FullName.Substring($resolvedPackageRoot.Length + 1).Replace('\', '/')
        sha256 = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        signer_sha1 = $signature.SignerCertificate.Thumbprint.ToLowerInvariant()
        timestamped = $true
        artifact_signed = $signedByArtifactService
    })
}

$report = [ordered]@{
    schema_version = 1
    policy = 'windows-public-trust-authenticode-v1'
    verified_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    file_count = $allFiles.Count
    artifact_signed_file_count = $catalogFiles.Count
    all_files_valid = $true
    all_files_rsa = $true
    all_files_timestamped = $true
    artifact_signing_root_sha1 = $artifactRoot.ToLowerInvariant()
    timestamp_root_sha1 = $timestampRoot.ToLowerInvariant()
    timestamp_intermediate_sha1 = $timestampIntermediate.ToLowerInvariant()
    files = @($records | ForEach-Object { $_ })
}

if (-not [string]::IsNullOrWhiteSpace($ReportPath)) {
    $reportFullPath = [IO.Path]::GetFullPath($ReportPath)
    $expectedReportPath = Join-Path $resolvedPackageRoot 'WINDOWS_SIGNATURES.json'
    if (-not $reportFullPath.Equals($expectedReportPath, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The signature report must be written as WINDOWS_SIGNATURES.json in the package root.'
    }
    $report |
        ConvertTo-Json -Depth 6 |
        Set-Content -LiteralPath $reportFullPath -Encoding utf8
}

$result = [pscustomobject]@{
    PackageRoot = $resolvedPackageRoot
    FileCount = $allFiles.Count
    ArtifactSignedFileCount = $catalogFiles.Count
    ReportPath = if ($ReportPath) { [IO.Path]::GetFullPath($ReportPath) } else { $null }
}
Write-Host (
    "Verified $($result.FileCount) timestamped RSA Authenticode files; " +
    "$($result.ArtifactSignedFileCount) chain to the reviewed public-trust roots."
)
if ($PassThru) {
    $result
}
