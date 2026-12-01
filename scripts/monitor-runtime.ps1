[CmdletBinding()]
param(
    [ValidateRange(1, 60)]
    [int]$IntervalSeconds = 2,

    [ValidateRange(0, 86400)]
    [int]$DurationSeconds = 0,

    [string]$OutputPath,

    [switch]$StopAfterApplicationExit
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$gazecutPythonPath = Join-Path $repositoryRoot '.venv\Scripts\pythonw.exe'
if (-not $OutputPath) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $OutputPath = Join-Path ([System.IO.Path]::GetTempPath()) "gazecut-runtime-$stamp.jsonl"
}
$resolvedOutput = [System.IO.Path]::GetFullPath($OutputPath)
$outputDirectory = Split-Path -Parent $resolvedOutput
if (-not (Test-Path -LiteralPath $outputDirectory -PathType Container)) {
    New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
}

function Get-GazeCutProcesses {
    $pythonProcesses = @(
        Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" `
            -ErrorAction SilentlyContinue
    )
    $ownedIds = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($process in $pythonProcesses) {
        if ($process.ExecutablePath -eq $gazecutPythonPath) {
            $ownedIds.Add([int]$process.ProcessId) | Out-Null
        }
    }
    do {
        $added = $false
        foreach ($process in $pythonProcesses) {
            if (
                $ownedIds.Contains([int]$process.ParentProcessId) -and
                -not $ownedIds.Contains([int]$process.ProcessId)
            ) {
                $ownedIds.Add([int]$process.ProcessId) | Out-Null
                $added = $true
            }
        }
    } while ($added)

    return @(
        $ownedIds | ForEach-Object {
            Get-Process -Id $_ -ErrorAction SilentlyContinue
        }
    )
}

function Get-TemperatureReading {
    try {
        $sensors = @(
            Get-CimInstance -Namespace 'root/LibreHardwareMonitor' -ClassName 'Sensor' `
                -ErrorAction Stop |
                Where-Object {
                    $_.SensorType -eq 'Temperature' -and
                    $_.Value -is [ValueType] -and
                    $_.Value -ge 0 -and
                    $_.Value -le 125
                }
        )
        if ($sensors.Count -gt 0) {
            $preferred = @(
                $sensors | Where-Object {
                    $_.Name -match 'CPU Package|Core Max|CPU'
                }
            )
            $selected = if ($preferred.Count -gt 0) { $preferred } else { $sensors }
            return [ordered]@{
                available = $true
                provider = 'LibreHardwareMonitor'
                maximum_celsius = [math]::Round(
                    ($selected | Measure-Object -Property Value -Maximum).Maximum,
                    1
                )
            }
        }
    }
    catch {
        # The optional reviewed provider is not installed or not running.
    }

    try {
        $zones = @(
            Get-CimInstance -Namespace 'root/wmi' `
                -ClassName 'MSAcpi_ThermalZoneTemperature' -ErrorAction Stop |
                Where-Object { $_.CurrentTemperature -gt 0 }
        )
        $values = @(
            $zones | ForEach-Object {
                [math]::Round(($_.CurrentTemperature / 10.0) - 273.15, 1)
            } | Where-Object { $_ -ge 0 -and $_ -le 125 }
        )
        if ($values.Count -gt 0) {
            return [ordered]@{
                available = $true
                provider = 'Windows ACPI thermal zone'
                maximum_celsius = ($values | Measure-Object -Maximum).Maximum
            }
        }
    }
    catch {
        # Many Windows systems do not expose an ACPI thermal-zone temperature.
    }

    return [ordered]@{
        available = $false
        provider = $null
        maximum_celsius = $null
    }
}

function Get-ProcessTotals {
    param([System.Diagnostics.Process[]]$Processes)

    $cpuSeconds = 0.0
    $workingSetBytes = 0L
    $ids = @()
    foreach ($process in $Processes) {
        try {
            $process.Refresh()
            $cpuSeconds += $process.TotalProcessorTime.TotalSeconds
            $workingSetBytes += $process.WorkingSet64
            $ids += $process.Id
        }
        catch {
            continue
        }
    }
    return [ordered]@{
        ids = $ids
        cpu_seconds = $cpuSeconds
        working_set_bytes = $workingSetBytes
    }
}

$logicalProcessors = [Environment]::ProcessorCount
$startedAt = Get-Date
$deadline = if ($DurationSeconds -gt 0) {
    $startedAt.AddSeconds($DurationSeconds)
}
else {
    [datetime]::MaxValue
}
$previousAt = $null
$previousGazeCutCpu = 0.0
$previousFfmpegCpu = 0.0
$applicationSeen = $false
$samples = 0

Write-Host "GazeCut runtime monitor: $resolvedOutput"
Write-Host 'Temperature is reported only when a trusted local sensor provider is available.'

try {
    while ((Get-Date) -lt $deadline) {
        $sampledAt = Get-Date
        $gazecutProcesses = @(Get-GazeCutProcesses)
        $ffmpegProcesses = @(Get-Process -Name 'ffmpeg' -ErrorAction SilentlyContinue)
        if ($gazecutProcesses.Count -gt 0) {
            $applicationSeen = $true
        }
        elseif ($StopAfterApplicationExit -and $applicationSeen -and $ffmpegProcesses.Count -eq 0) {
            break
        }

        $gazecutTotals = Get-ProcessTotals -Processes $gazecutProcesses
        $ffmpegTotals = Get-ProcessTotals -Processes $ffmpegProcesses
        $elapsedSeconds = if ($null -eq $previousAt) {
            $null
        }
        else {
            ($sampledAt - $previousAt).TotalSeconds
        }
        $gazecutCpuPercent = $null
        $ffmpegCpuPercent = $null
        if ($null -ne $elapsedSeconds -and $elapsedSeconds -gt 0) {
            $gazecutCpuPercent = [math]::Round(
                [math]::Max(
                    0,
                    (($gazecutTotals.cpu_seconds - $previousGazeCutCpu) /
                        $elapsedSeconds / $logicalProcessors) * 100
                ),
                1
            )
            $ffmpegCpuPercent = [math]::Round(
                [math]::Max(
                    0,
                    (($ffmpegTotals.cpu_seconds - $previousFfmpegCpu) /
                        $elapsedSeconds / $logicalProcessors) * 100
                ),
                1
            )
        }

        $systemCpuPercent = $null
        try {
            $counter = Get-Counter `
                '\Processor(_Total)\% Processor Time' `
                -MaxSamples 1 -ErrorAction Stop
            $systemCpuPercent = [math]::Round(
                [math]::Min(
                    100,
                    [math]::Max(0, $counter.CounterSamples[0].CookedValue)
                ),
                1
            )
        }
        catch {
            # Resource telemetry remains useful even when this counter is unavailable.
        }

        $temperature = Get-TemperatureReading
        $record = [ordered]@{
            sampled_at = $sampledAt.ToUniversalTime().ToString('o')
            system_cpu_percent = $systemCpuPercent
            gazecut_cpu_percent = $gazecutCpuPercent
            gazecut_working_set_mb = [math]::Round(
                $gazecutTotals.working_set_bytes / 1MB,
                1
            )
            ffmpeg_cpu_percent = $ffmpegCpuPercent
            ffmpeg_working_set_mb = [math]::Round(
                $ffmpegTotals.working_set_bytes / 1MB,
                1
            )
            temperature = $temperature
        }
        Add-Content -LiteralPath $resolvedOutput `
            -Value ($record | ConvertTo-Json -Compress -Depth 4) `
            -Encoding utf8

        $samples += 1
        $previousAt = $sampledAt
        $previousGazeCutCpu = $gazecutTotals.cpu_seconds
        $previousFfmpegCpu = $ffmpegTotals.cpu_seconds
        Start-Sleep -Seconds $IntervalSeconds
    }
}
finally {
    Write-Host "Runtime samples captured: $samples"
    Write-Host "Runtime telemetry: $resolvedOutput"
}
