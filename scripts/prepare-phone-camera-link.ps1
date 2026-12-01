[CmdletBinding()]
param(
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'

# Development harness only. The GazeCut desktop and Android runtimes never call or own ADB.
# This script prepares the private USB development link once, then exits and leaves the
# mapping in place so the operator can connect the phone camera inside GazeCut itself.
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$projectRoot = Join-Path $repositoryRoot 'mobile\android-camera'
$apkPath = Join-Path $projectRoot 'app\build\outputs\apk\debug\app-debug.apk'
$developmentPort = 41931
$packageName = 'com.gazecut.camera.internal'
$activityName = 'com.gazecut.camera.MainActivity'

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
if (-not (Test-Path -LiteralPath $adbPath -PathType Leaf)) {
    throw 'The Android SDK platform tools are not installed.'
}

if ($Remove) {
    & $adbPath reverse --remove "tcp:$developmentPort" 2>$null | Out-Null
    Write-Host 'The private USB development link has been removed.'
    exit 0
}

if (-not (Test-Path -LiteralPath $apkPath -PathType Leaf)) {
    & (Join-Path $PSScriptRoot 'check-android-camera.ps1')
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $apkPath -PathType Leaf)) {
        throw 'The GazeCut Camera development build could not be created.'
    }
}

$deviceState = (& $adbPath get-state 2>$null | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $deviceState -ne 'device') {
    throw 'Connect one authorized Android development phone by USB, then try again.'
}

& $adbPath reverse "tcp:$developmentPort" "tcp:$developmentPort" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'The private USB development connection could not be prepared.'
}

& $adbPath install -r $apkPath 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'The GazeCut Camera development build could not be installed.'
}

& $adbPath shell am start -n "$packageName/$activityName" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'GazeCut Camera could not be opened on the connected phone.'
}

Write-Host 'The phone is ready. Open GazeCut, choose "Change cameras or microphone",'
Write-Host 'then "Connect phone camera". The link stays prepared until the cable is'
Write-Host 'detached; run this script with -Remove to take it down early.'
