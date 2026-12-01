"""Explicit setup of pinned provider components, without running installer scripts."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import struct
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from gazecut.application_directories import (
    ensure_private_application_directory,
    resolve_application_directories,
    write_private_application_text,
)

MAX_DOWNLOAD_BYTES = 350_000_000
MAX_BINARY_BYTES = 500_000_000
SETUP_SECONDS = 300
_ALLOWED_HOSTS = {"downloads.claude.ai", "releases.openai.com"}


class SubscriptionError(RuntimeError):
    """Safe diagnostics without credentials, provider output or reviewed text."""


def component_target() -> str:
    machine = platform.machine().lower()
    if sys.platform in {"linux", "win32"} and machine in {"x86_64", "amd64"}:
        return "linux-x86_64" if sys.platform == "linux" else "windows-x64"
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "macos-arm64"
    raise SubscriptionError("Subscription setup is unavailable for this operating system or CPU.")


def component_release(preset: str) -> dict:
    metadata = json.loads(
        (Path(__file__).with_name("resources") / "subscription-components.json").read_text(
            encoding="utf-8"
        )
    )
    route = metadata["routes"][preset]
    target = component_target()
    return {**route, **route["platforms"][target], "target": target}


def component_directory(preset: str, *, root: Path | None = None) -> Path:
    release = component_release(preset)
    root = root or resolve_application_directories().state / "subscription-components"
    return root / release["name"] / f"{release['version']}-{release['target']}"


def _binary_name(release: dict) -> str:
    return release["name"] + (".exe" if release["target"] == "windows-x64" else "")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def native_component_matches(path: Path, target: str) -> bool:
    """Check file family and CPU before executing downloaded provider bytes."""
    try:
        with path.open("rb") as source:
            header = source.read(64)
            if target == "linux-x86_64":
                return (
                    len(header) == 64
                    and header[:6] == b"\x7fELF\x02\x01"
                    and struct.unpack_from("<H", header, 18)[0] == 62
                )
            if target == "windows-x64":
                if len(header) != 64 or header[:2] != b"MZ":
                    return False
                offset = struct.unpack_from("<I", header, 60)[0]
                if not 64 <= offset <= 1024 * 1024:
                    return False
                source.seek(offset)
                return source.read(6) == b"PE\x00\x00\x64\x86"
            return (
                target == "macos-arm64"
                and len(header) >= 8
                and header[:4] == b"\xcf\xfa\xed\xfe"
                and struct.unpack_from("<I", header, 4)[0] == 0x0100000C
            )
    except (OSError, struct.error):
        return False


def managed_subscription_helper(preset: str, *, root: Path | None = None) -> Path | None:
    release = component_release(preset)
    directory = component_directory(preset, root=root)
    binary = directory / _binary_name(release)
    receipt = directory / "integrity.json"
    if not binary.exists() and not receipt.exists():
        return None
    try:
        if directory.is_symlink() or binary.is_symlink() or receipt.is_symlink():
            raise ValueError
        if receipt.stat().st_size > 4096 or binary.stat().st_size > MAX_BINARY_BYTES:
            raise ValueError
        integrity = json.loads(receipt.read_text(encoding="utf-8"))
        if (
            integrity["archive_sha256"] != release["sha256"]
            or integrity["version"] != release["version"]
            or integrity["target"] != release["target"]
            or integrity["binary_sha256"] != _sha256(binary)
            or not native_component_matches(binary, release["target"])
            or (sys.platform != "win32" and not os.access(binary, os.X_OK))
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SubscriptionError(
            "The saved subscription component needs repair. Choose Set up sign-in and retry. "
            "GazeCut has not switched providers or billing."
        ) from exc
    return binary


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SubscriptionError("The provider download redirected unexpectedly. Setup stopped.")


def _check_attempt(cancel: threading.Event | None, deadline: float) -> None:
    if cancel is not None and cancel.is_set():
        raise SubscriptionError("Subscription setup cancelled. Your existing connection is kept.")
    if time.monotonic() >= deadline:
        raise SubscriptionError(
            "Subscription setup timed out. Retry when your connection is ready."
        )


def _download(
    release: dict,
    path: Path,
    *,
    cancel: threading.Event | None,
    deadline: float,
    progress: Callable[[str], None],
) -> None:
    parsed = urlsplit(release["url"])
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED_HOSTS
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise SubscriptionError("The subscription download address is not approved. Setup stopped.")
    _check_attempt(cancel, deadline)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(release["url"], headers={"User-Agent": "GazeCut-Setup/1"})
    digest = hashlib.sha256()
    count = 0
    last_progress = 0.0
    with opener.open(request, timeout=10) as response, path.open("wb") as output:
        if response.status != 200:
            raise SubscriptionError("The provider download was incomplete. Please retry setup.")
        length = response.headers.get("Content-Length")
        if length is not None and not 0 < int(length) <= MAX_DOWNLOAD_BYTES:
            raise SubscriptionError("The provider download exceeds the setup size limit.")
        while True:
            _check_attempt(cancel, deadline)
            # One socket read per iteration keeps deadline/cancellation checks
            # effective even when a server trickles bytes continuously.
            block = response.read1(64 * 1024)
            if not block:
                break
            count += len(block)
            if count > MAX_DOWNLOAD_BYTES:
                raise SubscriptionError("The provider download exceeds the setup size limit.")
            digest.update(block)
            output.write(block)
            now = time.monotonic()
            if now - last_progress >= 0.2:
                progress(
                    f"Downloading sign-in component: {count / 1_000_000:.1f} MB. Cancel to stop."
                )
                last_progress = now
    if (
        count == 0
        or (release["size"] is not None and count != release["size"])
        or digest.hexdigest() != release["sha256"]
    ):
        raise SubscriptionError(
            "The provider download failed its integrity check. Nothing activated."
        )


def _extract(
    release: dict,
    archive: Path,
    binary: Path,
    *,
    cancel: threading.Event | None,
    deadline: float,
) -> None:
    _check_attempt(cancel, deadline)
    if release["format"] == "binary":
        if archive.stat().st_size > MAX_BINARY_BYTES:
            raise SubscriptionError("The sign-in component exceeds the size limit.")
        shutil.copyfile(archive, binary)
        return
    if release["format"] != "tar.gz":
        raise SubscriptionError("Unsupported subscription download format.")
    # Never extract paths, links or unrelated files from provider archives.
    with tarfile.open(archive, "r:gz") as bundle:
        total_size = 0
        for index, member in enumerate(bundle):
            _check_attempt(cancel, deadline)
            total_size += member.size
            if index >= 32 or total_size > MAX_BINARY_BYTES:
                raise SubscriptionError("The provider archive has unexpected contents.")
            if member.name != release["member"]:
                continue
            if not member.isfile() or not 0 < member.size <= MAX_BINARY_BYTES:
                raise SubscriptionError("The provider archive contains an invalid component.")
            source = bundle.extractfile(member)
            if source is None:
                break
            with source, binary.open("wb") as output:
                remaining = member.size
                while remaining:
                    _check_attempt(cancel, deadline)
                    block = source.read(min(64 * 1024, remaining))
                    if not block:
                        raise SubscriptionError("The provider archive is incomplete.")
                    output.write(block)
                    remaining -= len(block)
            return
    raise SubscriptionError("The provider archive is missing the sign-in component.")


def install_subscription_component(
    preset: str,
    *,
    consent: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] = lambda message: None,
    root: Path | None = None,
) -> Path:
    """Download only after explicit permission; activate verified bytes atomically."""
    if not consent:
        raise SubscriptionError("Confirm the provider download before setting up sign-in.")
    release = component_release(preset)
    deadline = time.monotonic() + SETUP_SECONDS
    _check_attempt(cancel, deadline)
    directory = component_directory(preset, root=root)
    if directory.is_symlink():
        raise SubscriptionError("The subscription setup folder is not a regular private folder.")
    try:
        ensure_private_application_directory(directory)
        try:
            installed = managed_subscription_helper(preset, root=root)
        except SubscriptionError:
            installed = None  # Explicit setup can repair damaged managed bytes.
        if installed is not None:
            progress("The verified sign-in component is already ready. Connect your subscription.")
            return installed
        with tempfile.TemporaryDirectory(prefix=".setup-", dir=directory) as temporary:
            temporary = Path(temporary)
            archive = temporary / "download"
            binary = temporary / _binary_name(release)
            progress("Starting provider download. No transcript or account details are sent.")
            _download(release, archive, cancel=cancel, deadline=deadline, progress=progress)
            _check_attempt(cancel, deadline)
            progress("Verifying the sign-in component…")
            _extract(release, archive, binary, cancel=cancel, deadline=deadline)
            if not native_component_matches(binary, release["target"]):
                raise SubscriptionError("The download does not match this operating system or CPU.")
            binary.chmod(0o700)
            # Reuse the same isolated process runner as subscription auth. No tools
            # or sign-in are launched by this version-only probe.
            from gazecut.subscriptions import _run

            _check_attempt(cancel, deadline)
            code, output, _ = _run(
                [str(binary), "--version"],
                timeout=min(10, deadline - time.monotonic()),
                cancel=cancel,
            )
            expected = (
                f"{release['version']} (Claude Code)"
                if release["name"] == "claude"
                else f"codex-cli {release['version']}"
            )
            if code != 0 or output.strip() != expected:
                raise SubscriptionError("The sign-in component version could not be verified.")
            integrity = {
                "archive_sha256": release["sha256"],
                "binary_sha256": _sha256(binary),
                "version": release["version"],
                "target": release["target"],
            }
            _check_attempt(cancel, deadline)
            os.replace(binary, directory / binary.name)
            write_private_application_text(directory / "integrity.json", json.dumps(integrity))
        progress("Sign-in component ready. Choose Connect subscription to continue.")
        return directory / _binary_name(release)
    except SubscriptionError:
        raise
    except (OSError, ValueError, tarfile.TarError, urllib.error.URLError) as exc:
        raise SubscriptionError(
            "Could not finish the provider download or verification. Retry Set up sign-in. "
            "No API billing, local model or alternative provider was selected."
        ) from exc
