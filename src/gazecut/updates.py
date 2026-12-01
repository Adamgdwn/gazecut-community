"""Read-only, customer-initiated release lookup. Never downloads or executes code."""

from __future__ import annotations

import json
import platform
import re
import sys
import time
from dataclasses import dataclass
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from gazecut import __version__

UPDATE_FEED_URL = "https://gazecut.com/updates.json"
MAX_FEED_BYTES = 8192
_VERSION = re.compile(
    r"(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})(?:(a|b|rc)([0-9]{1,4}))?"
)
_TARGETS = {"windows-x64", "linux-x86_64", "macos-arm64"}


class UpdateCheckError(RuntimeError):
    """A customer-safe update failure with no raw network or remote content."""


@dataclass(frozen=True)
class UpdateStatus:
    state: str
    latest_version: str
    message: str


def _version_key(version: str) -> tuple[int, ...]:
    match = _VERSION.fullmatch(version)
    if match is None:
        raise ValueError("Unsupported release version")
    major, minor, patch, stage, number = match.groups()
    return (
        int(major),
        int(minor),
        int(patch),
        {"a": 0, "b": 1, "rc": 2, None: 3}[stage],
        int(number or 0),
    )


def platform_target() -> str | None:
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in {"amd64", "x86_64"}:
        return "windows-x64"
    if sys.platform.startswith("linux") and machine in {"amd64", "x86_64"}:
        return "linux-x86_64"
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "macos-arm64"
    return None


def interpret_update_feed(
    payload: bytes,
    *,
    current_version: str = __version__,
    target: str | None,
    source_build: bool = False,
) -> UpdateStatus:
    try:
        if len(payload) > MAX_FEED_BYTES:
            raise ValueError("Oversized metadata")
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1
            or not isinstance(data.get("application_version"), str)
            or not isinstance(data.get("platforms"), list)
            or not data["platforms"]
            or any(not isinstance(item, str) or item not in _TARGETS for item in data["platforms"])
        ):
            raise ValueError("Invalid release metadata")
        latest = data["application_version"]
        latest_key, current_key = _version_key(latest), _version_key(current_version)
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise UpdateCheckError(
            "GazeCut could not verify the update information. Use the official update guide "
            "or try the check later. Your installed app and saved work have not changed."
        ) from exc
    if target is None or target not in data["platforms"]:
        return UpdateStatus(
            "unsupported",
            latest,
            "No customer update is listed for this computer. "
            "Check the setup guide before installing.",
        )
    if source_build:
        return UpdateStatus(
            "source",
            latest,
            f"Latest customer release: {latest}. You are running a source build "
            f"({current_version}); its changes may not be in that download.",
        )
    if latest_key > current_key:
        return UpdateStatus(
            "available",
            latest,
            f"GazeCut {latest} is available. You have {current_version}. Open the update "
            "guide to install the official package from your private order page.",
        )
    if latest_key == current_key:
        return UpdateStatus(
            "current",
            latest,
            f"You have the latest published customer release ({latest}). "
            "If setup still fails, review a diagnostic report for support.",
        )
    return UpdateStatus(
        "ahead",
        latest,
        f"This build ({current_version}) is newer than the published release ({latest}). "
        "No downgrade is recommended.",
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_for_updates() -> UpdateStatus:
    target = platform_target()
    if target is None:
        return UpdateStatus(
            "unsupported",
            "",
            "No customer update is listed for this computer. "
            "Check the setup guide before installing.",
        )
    request = Request(
        UPDATE_FEED_URL,
        headers={"Accept": "application/json", "User-Agent": "GazeCut-update-check"},
    )
    try:
        deadline = time.monotonic() + 5
        with build_opener(_NoRedirect()).open(request, timeout=5) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ValueError("Unexpected update response")
            payload = bytearray()
            while len(payload) <= MAX_FEED_BYTES:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Update response took too long")
                # read1 returns available bytes rather than waiting to fill the
                # entire buffer. A trickling server cannot extend this indefinitely.
                chunk = response.read1(MAX_FEED_BYTES + 1 - len(payload))
                if not chunk:
                    break
                payload.extend(chunk)
    except (OSError, URLError, ValueError) as exc:
        raise UpdateCheckError(
            "GazeCut could not reach verified update information. Check your internet connection "
            "or use the official update guide. You can keep using this version; "
            "nothing was changed."
        ) from exc
    return interpret_update_feed(
        payload, target=target, source_build=not getattr(sys, "frozen", False)
    )
