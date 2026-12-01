[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$prepareScript = Join-Path $repositoryRoot 'scripts\prepare-windows-signing.ps1'
$verifyScript = Join-Path $repositoryRoot 'scripts\verify-windows-package-signatures.ps1'
$fixtureRoot = Join-Path ([IO.Path]::GetTempPath()) ("gazecut-signing-" + [Guid]::NewGuid())
$packageRoot = Join-Path $fixtureRoot 'GazeCut'
$catalogPath = Join-Path $fixtureRoot 'signing-files.txt'
$verificationCatalogPath = Join-Path $fixtureRoot 'verification-files.txt'
$reportPath = Join-Path $packageRoot 'WINDOWS_SIGNATURES.json'

function Get-ChainEvidence {
    param(
        [Parameter(Mandatory)]
        [Security.Cryptography.X509Certificates.X509Certificate2]$Certificate
    )

    $chain = [Security.Cryptography.X509Certificates.X509Chain]::new()
    try {
        $chain.ChainPolicy.RevocationMode =
            [Security.Cryptography.X509Certificates.X509RevocationMode]::Online
        $chain.ChainPolicy.RevocationFlag =
            [Security.Cryptography.X509Certificates.X509RevocationFlag]::ExcludeRoot
        $chain.ChainPolicy.UrlRetrievalTimeout = [TimeSpan]::FromSeconds(20)
        if (-not $chain.Build($Certificate)) {
            throw 'The signed Windows fixture certificate chain is not valid.'
        }
        $rootIndex = $chain.ChainElements.Count - 1
        if ($rootIndex -lt 2) {
            throw 'The signed Windows fixture needs a timestamp CA and root.'
        }
        return [pscustomobject]@{
            RootThumbprint = $chain.ChainElements[$rootIndex].Certificate.Thumbprint
            IntermediateThumbprint =
                $chain.ChainElements[$rootIndex - 1].Certificate.Thumbprint
        }
    }
    finally {
        $chain.Dispose()
    }
}

try {
    New-Item -ItemType Directory -Path $packageRoot | Out-Null
    $signedSource = (Get-Process -Id $PID).Path
    $signedFixturePath = Join-Path $packageRoot 'GazeCut.exe'
    Copy-Item -LiteralPath $signedSource -Destination $signedFixturePath
    $sourceSignature = Get-AuthenticodeSignature -LiteralPath $signedFixturePath
    if (
        $sourceSignature.Status -ne [System.Management.Automation.SignatureStatus]::Valid -or
        $null -eq $sourceSignature.TimeStamperCertificate
    ) {
        throw 'The local PowerShell executable is not a usable signed Windows fixture.'
    }

    $unsignedScriptPath = Join-Path $packageRoot 'Install-GazeCut.ps1'
    Set-Content -LiteralPath $unsignedScriptPath -Value "Write-Output 'fixture'" -Encoding utf8
    $invalidPePath = Join-Path $packageRoot 'broken.dll'
    Set-Content -LiteralPath $invalidPePath -Value 'not a PE file' -Encoding ascii

    $invalidRejected = $false
    $invalidFailure = 'no error was raised'
    try {
        & $prepareScript -PackageRoot $packageRoot -CatalogPath $catalogPath
    }
    catch {
        $invalidFailure = $_.Exception.Message
        $invalidRejected = $invalidFailure -match 'not a Portable Executable'
    }
    if (-not $invalidRejected -or (Test-Path -LiteralPath $catalogPath)) {
        throw (
            'Signing preparation did not reject an extension-spoofed binary safely. ' +
            "Observed: $invalidFailure"
        )
    }
    Remove-Item -LiteralPath $invalidPePath -Force

    $preparation = & $prepareScript `
        -PackageRoot $packageRoot `
        -CatalogPath $catalogPath `
        -PassThru
    $catalogEntries = @(Get-Content -LiteralPath $catalogPath)
    if (
        $preparation.CandidateCount -ne 2 -or
        $preparation.AlreadyTrustedCount -ne 1 -or
        $preparation.SigningRequestCount -ne 1 -or
        $catalogEntries.Count -ne 1 -or
        $catalogEntries[0] -notmatch 'Install-GazeCut\.ps1$'
    ) {
        throw 'Signing preparation did not isolate the exact unsigned file.'
    }

    Remove-Item -LiteralPath $unsignedScriptPath -Force
    $verificationEntry = $signedFixturePath.Substring($fixtureRoot.TrimEnd('\').Length + 1).Replace('\', '/')
    [IO.File]::WriteAllLines(
        $verificationCatalogPath,
        [string[]]@($verificationEntry),
        [Text.UTF8Encoding]::new($false)
    )
    $signingChain = Get-ChainEvidence -Certificate $sourceSignature.SignerCertificate
    $timestampChain = Get-ChainEvidence -Certificate $sourceSignature.TimeStamperCertificate
    $verification = & $verifyScript `
        -PackageRoot $packageRoot `
        -SigningCatalog $verificationCatalogPath `
        -ReportPath $reportPath `
        -ExpectedArtifactSigningRootThumbprint $signingChain.RootThumbprint `
        -ExpectedTimestampRootThumbprint $timestampChain.RootThumbprint `
        -ExpectedTimestampIntermediateThumbprint $timestampChain.IntermediateThumbprint `
        -PassThru
    $report = Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
    if (
        $verification.FileCount -ne 1 -or
        $verification.ArtifactSignedFileCount -ne 1 -or
        -not $report.all_files_valid -or
        -not $report.all_files_rsa -or
        -not $report.all_files_timestamped -or
        $report.files.Count -ne 1
    ) {
        throw 'Signature verification did not write complete bounded evidence.'
    }

    $wrongTimestampCaRejected = $false
    try {
        & $verifyScript `
            -PackageRoot $packageRoot `
            -SigningCatalog $verificationCatalogPath `
            -ExpectedArtifactSigningRootThumbprint $signingChain.RootThumbprint `
            -ExpectedTimestampRootThumbprint $timestampChain.RootThumbprint `
            -ExpectedTimestampIntermediateThumbprint ('0' * 40)
    }
    catch {
        $wrongTimestampCaRejected = $_.Exception.Message -match 'reviewed Microsoft public CA'
    }
    if (-not $wrongTimestampCaRejected) {
        throw 'Signature verification accepted an unreviewed timestamp CA.'
    }

    $unreviewedRootRejected = $false
    try {
        & $verifyScript `
            -PackageRoot $packageRoot `
            -SigningCatalog $verificationCatalogPath
    }
    catch {
        $unreviewedRootRejected = $_.Exception.Message -match 'reviewed Microsoft public root'
    }
    if (-not $unreviewedRootRejected) {
        throw 'Signature verification accepted a signer outside the Artifact Signing public root.'
    }

    Write-Host 'Windows signing preparation and public-root verification fixtures passed.'
}
finally {
    $resolvedTemporaryRoot = [IO.Path]::GetFullPath($fixtureRoot)
    $systemTemporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (
        $resolvedTemporaryRoot.StartsWith($systemTemporaryRoot, [StringComparison]::OrdinalIgnoreCase) -and
        (Split-Path -Leaf $resolvedTemporaryRoot).StartsWith('gazecut-signing-') -and
        (Test-Path -LiteralPath $resolvedTemporaryRoot)
    ) {
        Remove-Item -LiteralPath $resolvedTemporaryRoot -Recurse -Force
    }
}
