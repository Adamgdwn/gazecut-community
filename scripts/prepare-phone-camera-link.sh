#!/usr/bin/env bash
# Developer and diagnostic harness. On Linux, GazeCut prepares the ADB reverse mapping
# itself when the operator opens the phone camera dialog; use this script for manual
# control, debugging, or reconnection after a cable re-plug outside the app.

set -eo pipefail

DEVELOPMENT_PORT=41931
PACKAGE_NAME="com.gazecut.camera.internal"
ACTIVITY_NAME="com.gazecut.camera.MainActivity"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APK_PATH="${REPOSITORY_ROOT}/mobile/android-camera/app/build/outputs/apk/debug/app-debug.apk"

REMOVE=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --remove) REMOVE=true; shift ;;
        *) echo "Unknown argument: $1" >&2; exit 1 ;;
    esac
done

_find_adb() {
    local sdk_dir
    for sdk_dir in "${ANDROID_SDK_ROOT:-}" "${ANDROID_HOME:-}" \
                   "${HOME}/Android/Sdk" "${HOME}/.android/sdk"; do
        if [[ -n "$sdk_dir" && -x "${sdk_dir}/platform-tools/adb" ]]; then
            echo "${sdk_dir}/platform-tools/adb"
            return 0
        fi
    done
    if command -v adb >/dev/null 2>&1; then
        command -v adb
        return 0
    fi
    return 1
}

ADB="$(_find_adb)" || {
    echo "The Android Debug Bridge (adb) is not installed." >&2
    echo "Install it with:  sudo apt install adb" >&2
    echo "Then run this script again." >&2
    exit 1
}

if "$REMOVE"; then
    "$ADB" reverse --remove "tcp:${DEVELOPMENT_PORT}" >/dev/null 2>&1 || true
    echo "The private USB development link has been removed."
    exit 0
fi

"$ADB" start-server >/dev/null 2>&1 || true

DEVICE_STATE="$("$ADB" get-state 2>&1)" || DEVICE_STATE=""

if [[ "$DEVICE_STATE" == "device" ]]; then
    :
elif echo "$DEVICE_STATE" | grep -qi "unauthorized"; then
    echo "The phone has not authorized this computer for USB debugging." >&2
    echo "  1. Unlock the phone." >&2
    echo "  2. Accept the 'Allow USB debugging?' dialog on the phone." >&2
    echo "  3. Run this script again." >&2
    exit 1
else
    echo "No authorized Android phone found." >&2
    echo "  1. Connect the phone with its USB cable." >&2
    echo "  2. Enable USB debugging in Settings > Developer Options." >&2
    echo "  3. Accept any 'Allow USB debugging?' dialog that appears." >&2
    echo "  4. Run this script again." >&2
    exit 1
fi

if ! "$ADB" reverse "tcp:${DEVELOPMENT_PORT}" "tcp:${DEVELOPMENT_PORT}" >/dev/null 2>&1; then
    echo "The private USB development connection could not be prepared." >&2
    exit 1
fi

if [[ -f "$APK_PATH" ]]; then
    "$ADB" install -r "$APK_PATH" >/dev/null 2>&1 || true
    "$ADB" shell am start -n "${PACKAGE_NAME}/${ACTIVITY_NAME}" >/dev/null 2>&1 || true
fi

echo 'The phone is ready. Open GazeCut, choose "Change cameras or microphone",'
echo 'then "Connect phone camera". The link stays prepared until the cable is'
echo 'detached; run this script again to re-apply it after reconnecting.'
echo 'Run with --remove to take down the link early.'
