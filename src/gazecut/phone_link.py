"""USB development link preparation for the phone camera on Linux.

On Linux, GazeCut prepares the ADB reverse port mapping when the operator
opens the phone camera connection dialog. On Windows the mapping is
maintained by scripts/prepare-phone-camera-link.ps1 or the background
watcher (watch-phone-camera-link.ps1).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

_PORT = 41_931
_CAMERA_REQUEST_ACTION = "com.gazecut.camera.REQUEST_STREAM"
_CAMERA_COMPONENT = "com.gazecut.camera.internal/com.gazecut.camera.MainActivity"
_CAMERA_PROFILE_EXTRA = "gazecut_profile_id"
_CAMERA_DEFAULT_PROFILE = "reliable-720p30"


class PhoneLinkState(StrEnum):
    READY = "ready"
    ADB_MISSING = "adb_missing"
    NO_DEVICE = "no_device"
    UNAUTHORIZED = "unauthorized"
    FAILED = "failed"


@dataclass(frozen=True)
class PhoneLinkResult:
    state: PhoneLinkState
    message: str


PhoneLinkPreparer = Callable[[str | None], PhoneLinkResult]

_READY_RESULT = PhoneLinkResult(PhoneLinkState.READY, "")

_ADB_MISSING_MESSAGE = (
    "The phone camera requires the Android Debug Bridge. Install it with: sudo apt install adb"
)
_NO_DEVICE_MESSAGE = (
    "No authorized Android phone found. Connect the phone with its USB cable, "
    "enable USB debugging in Settings > Developer Options, and accept any "
    "'Allow USB debugging?' dialog on the phone. Then choose Try again."
)
_UNAUTHORIZED_MESSAGE = (
    "The phone has not authorized this computer for USB debugging. "
    "Unlock the phone and accept the 'Allow USB debugging?' dialog, "
    "then choose Try again."
)
_FAILED_MESSAGE = (
    "The USB phone camera connection could not be prepared. "
    "Check that the cable is seated and choose Try again."
)


def _find_adb() -> Path | None:
    for sdk_dir in filter(
        None,
        [
            os.environ.get("ANDROID_SDK_ROOT"),
            os.environ.get("ANDROID_HOME"),
            str(Path.home() / "Android" / "Sdk"),
            str(Path.home() / ".android" / "sdk"),
        ],
    ):
        candidate = Path(sdk_dir) / "platform-tools" / "adb"
        if candidate.is_file():
            return candidate
    found = shutil.which("adb")
    return Path(found) if found else None


def prepare_phone_link(profile_id: str | None = None) -> PhoneLinkResult:
    """Prepare the ADB reverse port mapping and signal the phone camera app.

    Finds adb, starts the user-level daemon, checks device authorization,
    and applies the reverse mapping. On success, sends a best-effort intent
    to open the phone camera app with a connection-request dialog; a failed
    launch is silently ignored so the user can still open the app manually.
    Returns a result describing the outcome; the message is empty on success.
    """
    adb = _find_adb()
    if adb is None:
        return PhoneLinkResult(PhoneLinkState.ADB_MISSING, _ADB_MISSING_MESSAGE)

    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        subprocess.run(
            [str(adb), "start-server"],
            check=False,
            capture_output=True,
            timeout=10,
        )

    try:
        outcome = subprocess.run(
            [str(adb), "get-state"],
            capture_output=True,
            timeout=3,
        )
        state_text = (outcome.stdout + outcome.stderr).decode("utf-8", errors="replace").lower()
    except (subprocess.TimeoutExpired, OSError):
        return PhoneLinkResult(PhoneLinkState.FAILED, _FAILED_MESSAGE)

    if "unauthorized" in state_text:
        return PhoneLinkResult(PhoneLinkState.UNAUTHORIZED, _UNAUTHORIZED_MESSAGE)
    if outcome.returncode != 0 or state_text.strip() != "device":
        return PhoneLinkResult(PhoneLinkState.NO_DEVICE, _NO_DEVICE_MESSAGE)

    try:
        reverse = subprocess.run(
            [str(adb), "reverse", f"tcp:{_PORT}", f"tcp:{_PORT}"],
            check=False,
            capture_output=True,
            timeout=3,
        )
    except (subprocess.TimeoutExpired, OSError):
        return PhoneLinkResult(PhoneLinkState.FAILED, _FAILED_MESSAGE)

    if reverse.returncode != 0:
        return PhoneLinkResult(PhoneLinkState.FAILED, _FAILED_MESSAGE)

    # Best-effort: signal the phone app to show a connection-request dialog.
    # A failed launch is silently ignored - the user can still open the app manually.
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        subprocess.run(
            [
                str(adb),
                "shell",
                "am",
                "start",
                "-a",
                _CAMERA_REQUEST_ACTION,
                "-n",
                _CAMERA_COMPONENT,
                "--es",
                _CAMERA_PROFILE_EXTRA,
                profile_id or _CAMERA_DEFAULT_PROFILE,
            ],
            check=False,
            capture_output=True,
            timeout=5,
        )

    return _READY_RESULT
