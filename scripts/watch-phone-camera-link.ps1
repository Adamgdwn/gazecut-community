[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

# Development harness only. The GazeCut desktop and Android runtimes never call or own ADB.
# This watcher keeps the private USB development link prepared without operator action:
# whenever an authorized phone is attached, it re-applies the fixed loopback reverse
# mapping, so the operator can plug in the phone and connect the camera inside GazeCut
# without running a script first. It owns nothing beyond that one fixed mapping.
$developmentPort = 41931
$taskName = 'GazeCut Phone Camera Link Watcher'

$sdkRoot = if ($env:ANDROID_SDK_ROOT) {
    $env:ANDROID_SDK_ROOT
}
elseif ($env:ANDROID_HOME) {
    $env:ANDROID_HOME
}
else {
    Join-Path $env:LOCALAPPDATA 'Android\Sdk'
}
$adbPath = Join-Path $sdkRoot 'platform-tools\adb.exe'

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host 'The phone camera link watcher no longer starts at logon.'
    exit 0
}

if ($Install) {
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
        '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $PSCommandPath
    )
    $logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    # Task Scheduler classifies some externally terminated PowerShell actions
    # as cancelled rather than failed, so RestartOnFailure alone is not enough.
    # This minute trigger is a watchdog: IgnoreNew makes it a no-op while the
    # long-running watcher is healthy and relaunches it after an unclean exit.
    $recoveryTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes 1)
    $triggers = @($logonTrigger, $recoveryTrigger)
    # A terminated watcher otherwise leaves the private link absent until the
    # next interactive logon. Keep recovery bounded and let a missed logon
    # start run as soon as Task Scheduler can service it.
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers `
        -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $taskName
    Write-Host 'The watcher now runs at logon. Plugging in the phone prepares the link'
    Write-Host 'automatically; run this script with -Uninstall to stop that.'
    exit 0
}

if (-not (Test-Path -LiteralPath $adbPath -PathType Leaf)) {
    throw 'The Android SDK platform tools are not installed.'
}

$mutex = New-Object System.Threading.Mutex($false, 'Local\GazeCutPhoneCameraLinkWatcher')
if (-not $mutex.WaitOne(0)) {
    exit 0
}

# Windows PowerShell 5.1 turns redirected native stderr into a terminating error
# under 'Stop', so adb's "no device" chatter would kill the watch loop on the
# first unplug. The loop must outlive disconnects; relax the preference here.
$ErrorActionPreference = 'Continue'

$applied = $false
while ($true) {
    $deviceState = (& $adbPath get-state 2>$null | Out-String).Trim()
    if ($LASTEXITCODE -eq 0 -and $deviceState -eq 'device') {
        if (-not $applied) {
            & $adbPath reverse "tcp:$developmentPort" "tcp:$developmentPort" 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) {
                $applied = $true
            }
        }
    }
    else {
        $applied = $false
    }
    Start-Sleep -Seconds 3
}
