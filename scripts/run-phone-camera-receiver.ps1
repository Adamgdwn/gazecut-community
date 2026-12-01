[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

# Development harness only. The GazeCut desktop and Android runtimes never call or own ADB.
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$projectRoot = Join-Path $repositoryRoot 'mobile\android-camera'
$apkPath = Join-Path $projectRoot 'app\build\outputs\apk\debug\app-debug.apk'
$venvPython = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
$python = if (Test-Path -LiteralPath $venvPython -PathType Leaf) { $venvPython } else { 'python' }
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

try {
    & $adbPath install -r $apkPath 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'The GazeCut Camera development build could not be installed.'
    }

    & $adbPath shell am start -n "$packageName/$activityName" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'GazeCut Camera could not be opened on the connected phone.'
    }

    Push-Location $repositoryRoot
    try {
        & $python -m gazecut.phone_camera_spike
        exit $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
}
finally {
    & $adbPath reverse --remove "tcp:$developmentPort" 2>$null | Out-Null
}
