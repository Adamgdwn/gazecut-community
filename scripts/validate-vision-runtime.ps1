[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
$workerPath = Join-Path $repositoryRoot 'scripts\vision-smoke.py'

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'Run scripts/bootstrap.ps1 before the vision runtime gate.'
}

$temporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$workingDirectory = Join-Path $temporaryRoot "gazecut-vision-smoke-$([Guid]::NewGuid().ToString('N'))"
$stdoutPath = Join-Path $workingDirectory 'stdout.txt'
$stderrPath = Join-Path $workingDirectory 'stderr.txt'
New-Item -ItemType Directory -Path $workingDirectory | Out-Null

try {
    $process = Start-Process `
        -FilePath $pythonPath `
        -ArgumentList @("""$workerPath""") `
        -WorkingDirectory $repositoryRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath `
        -PassThru
    # Windows PowerShell can lose ExitCode after redirected output completes
    # unless the process handle is materialized while the worker is alive.
    [void]$process.Handle
    $remoteConnections = [Collections.Generic.HashSet[string]]::new(
        [StringComparer]::OrdinalIgnoreCase
    )
    while (-not $process.HasExited) {
        $connections = @(
            Get-NetTCPConnection -OwningProcess $process.Id -ErrorAction SilentlyContinue
        )
        foreach ($connection in $connections) {
            if (
                $connection.RemoteAddress -and
                $connection.RemoteAddress -notin @('0.0.0.0', '::', '127.0.0.1', '::1')
            ) {
                $remoteConnections.Add(
                    "$($connection.RemoteAddress):$($connection.RemotePort)"
                ) | Out-Null
            }
        }
        Start-Sleep -Milliseconds 20
        $process.Refresh()
    }
    $process.WaitForExit()
    $process.Refresh()
    $stdout = Get-Content -Raw -LiteralPath $stdoutPath -ErrorAction SilentlyContinue
    $stderr = Get-Content -Raw -LiteralPath $stderrPath -ErrorAction SilentlyContinue
    if ($null -eq $process.ExitCode) {
        throw 'Vision smoke worker exited without exposing an exit code.'
    }
    if ($process.ExitCode -ne 0) {
        throw "Vision smoke worker failed with exit $($process.ExitCode).`n$stderr"
    }
    if ($remoteConnections.Count -gt 0) {
        throw "Vision runtime opened remote connection(s): $($remoteConnections -join ', ')"
    }
    Write-Host $stdout.Trim()
    Write-Host 'Vision runtime network gate passed: no remote TCP connection observed.'
}
finally {
    $resolvedWorkingDirectory = [IO.Path]::GetFullPath($workingDirectory)
    $safeTemporaryPrefix = $temporaryRoot.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $isTaskTemporaryDirectory = (
        Split-Path -Leaf $resolvedWorkingDirectory
    ) -like 'gazecut-vision-smoke-*'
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
