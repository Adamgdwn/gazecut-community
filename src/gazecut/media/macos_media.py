from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import sys
import unicodedata
from collections import defaultdict
from dataclasses import replace
from enum import StrEnum
from pathlib import Path

from gazecut.media.backend import (
    CaptureInputPurpose,
    MediaBackendDiagnostic,
    RecordingTimestampDomain,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceCapabilityState,
    DeviceModeCatalog,
    MediaDevice,
    MediaInput,
    MediaModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import (
    CommandRunner,
    FfmpegExecutables,
    probe_ffmpeg,
    run_command,
)

_BACKEND_NAME = "avfoundation"
PHYSICAL_PREVIEW_ENVIRONMENT = "GAZECUT_MACOS_PHYSICAL_PREVIEW"
_PHYSICAL_GATE_MESSAGE = (
    "Mac camera access must be explicitly enabled for hardware validation. "
    "Launch the development app with --macos-physical-preview to test your cameras and microphone."
)
_MAX_DEVICE_LISTING_LENGTH = 4 * 1024 * 1024
_MAX_CAPABILITY_OUTPUT_LENGTH = 4 * 1024 * 1024
_MAX_DEVICE_COUNT = 4096
_MAX_MODE_COUNT = 65536
_PROBED_PIXEL_FORMAT = "yuv420p"
_SECTION_PATTERN = re.compile(
    r"^\s*\[[^\]]+\]\s+AVFoundation (?P<kind>video|audio) devices:\s*$",
    re.IGNORECASE,
)
_DEVICE_PATTERN = re.compile(r"^\s*\[[^\]]+\]\s+\[(?P<index>\d+)\]\s+(?P<label>.+?)\s*$")
_VIDEO_MODE_PATTERN = re.compile(
    r"^\s*\[[^\]]+\]\s+(?P<width>\d{1,5})x(?P<height>\d{1,5})"
    r"@\[(?P<minimum>\d+(?:\.\d+)?)\s+(?P<maximum>\d+(?:\.\d+)?)\]fps\s*$",
    re.IGNORECASE,
)
_AUDIO_MODE_PATTERN = re.compile(
    r"\bAudio:\s+(?P<codec>[^,\s]+),\s*(?P<rate>\d+)\s+Hz,\s*"
    r"(?P<channels>mono|stereo|(?P<channel_count>\d+)\s+channels?)\b",
    re.IGNORECASE,
)
_SAMPLE_BITS_PATTERN = re.compile(r"(?:pcm_)?[suf](?P<bits>\d+)", re.IGNORECASE)
_PURPOSE_QUEUE_SIZES = {
    CaptureInputPurpose.DEVICE_CHECK: 256,
    CaptureInputPurpose.SYNCHRONIZATION: 512,
    CaptureInputPurpose.CAPACITY_CHECK: 512,
    CaptureInputPurpose.RECORDING: 1024,
}


class _MacFailureKind(StrEnum):
    PERMISSION = "permission"
    DISCONNECTED = "disconnected"
    BUSY = "busy"
    UNSUPPORTED = "unsupported"
    TIMEOUT = "timeout"
    GENERIC = "generic"


class MacMediaBackend:
    """Own privacy-bounded AVFoundation contracts for Mac capture."""

    name = _BACKEND_NAME
    recording_timestamp_domain = RecordingTimestampDomain.MONOTONIC

    def __init__(self, *, physical_operations_enabled: bool | None = None) -> None:
        self._physical_operations_enabled = (
            (getattr(sys, "frozen", False) or os.environ.get(PHYSICAL_PREVIEW_ENVIRONMENT) == "1")
            if physical_operations_enabled is None
            else physical_operations_enabled
        )

    @property
    def physical_operations_enabled(self) -> bool:
        """Report whether this process explicitly enabled Mac hardware access."""
        return self._physical_operations_enabled

    def capability_diagnostic(
        self,
        executables: FfmpegExecutables,
        *,
        include_devices: bool = False,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> MediaBackendDiagnostic:
        report = probe_ffmpeg(executables, runner=runner, timeout_seconds=timeout_seconds)
        errors: list[str] = []
        warnings: list[str] = []
        devices: tuple[MediaDevice, ...] = ()
        if _BACKEND_NAME not in report.capabilities.available_input_formats:
            errors.append("FFmpeg does not expose the AVFoundation input.")
        elif include_devices and not self._physical_operations_enabled:
            errors.append(_PHYSICAL_GATE_MESSAGE)
        elif include_devices:
            try:
                devices = self.enumerate_devices(
                    executables.ffmpeg,
                    runner=runner,
                    timeout_seconds=timeout_seconds,
                )
            except MediaModeError as exc:
                errors.append(str(exc))
            if not errors and not any(device.kind == "video" for device in devices):
                warnings.append("AVFoundation reported no camera endpoints.")
            if not errors and not any(device.kind == "audio" for device in devices):
                warnings.append("AVFoundation reported no microphone endpoints.")
        return MediaBackendDiagnostic(
            backend_name=self.name,
            ffmpeg=report,
            devices=devices,
            backend_errors=tuple(errors),
            backend_warnings=tuple(warnings),
        )

    def enumerate_devices(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> tuple[MediaDevice, ...]:
        self._require_physical_operations()
        if timeout_seconds <= 0:
            raise ValueError("Device-enumeration timeout must be positive.")
        arguments = (
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "info",
            "-f",
            _BACKEND_NAME,
            "-list_devices",
            "true",
            "-i",
            "",
        )
        try:
            result = runner(arguments, timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            raise MediaModeError("The AVFoundation device query timed out.") from exc
        except PermissionError as exc:
            raise MediaModeError("macOS denied camera or microphone discovery access.") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaModeError("FFmpeg could not enumerate AVFoundation devices.") from exc
        devices = parse_avfoundation_devices(result.combined_output)
        if result.returncode not in {0, 1} and not devices:
            raise MediaModeError(_operation_failure_message("media", result.combined_output))
        return devices

    def probe_modes(
        self,
        ffmpeg: Path,
        device: MediaDevice,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 15.0,
    ) -> DeviceModeCatalog:
        self._require_physical_operations()
        if timeout_seconds <= 0:
            raise ValueError("Mode-probe timeout must be positive.")
        _require_avfoundation_device(device)
        selector = _device_selector(device)
        if device.kind == "video":
            return _probe_video_modes(
                ffmpeg,
                device,
                selector,
                runner=runner,
                timeout_seconds=timeout_seconds,
            )
        return _probe_audio_mode(
            ffmpeg,
            device,
            selector,
            runner=runner,
            timeout_seconds=timeout_seconds,
        )

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]:
        self._require_physical_operations()
        _require_avfoundation_device(source.device)
        selector = _device_selector(source.device)
        try:
            queue_size = _PURPOSE_QUEUE_SIZES[purpose]
        except KeyError as exc:
            raise ValueError("The AVFoundation input purpose is unsupported.") from exc
        common = (
            "-thread_queue_size",
            str(queue_size),
            "-f",
            _BACKEND_NAME,
        )
        if isinstance(source, CameraInput):
            if source.mode.pixel_format is None:
                raise ValueError("AVFoundation camera inputs require a raw pixel format.")
            drop_late_frames = int(
                purpose
                in {
                    CaptureInputPurpose.DEVICE_CHECK,
                    CaptureInputPurpose.SYNCHRONIZATION,
                }
            )
            return (
                *common,
                "-framerate",
                _format_rate(source.mode.fps),
                "-video_size",
                f"{source.mode.width}x{source.mode.height}",
                "-pixel_format",
                source.mode.pixel_format,
                "-drop_late_frames",
                str(drop_late_frames),
                "-i",
                f"{selector}:none",
            )
        if not isinstance(source, MicrophoneInput):
            raise TypeError("AVFoundation inputs require a camera or microphone input.")
        return (*common, "-i", f"none:{selector}")

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str:
        replacements: dict[str, str] = {}
        label_roles: dict[str, set[str]] = defaultdict(set)
        inputs = (
            *(
                (camera.device, f"[camera {index}]")
                for index, camera in enumerate(selection.cameras, 1)
            ),
            (selection.microphone.device, "[selected microphone]"),
        )
        for device, role in inputs:
            if device.backend_identifier:
                replacements[device.backend_identifier] = role
            label_roles[device.display_label].add(role)
        for label, roles in label_roles.items():
            replacements[label] = next(iter(roles)) if len(roles) == 1 else "[local endpoint]"
        for sensitive, role in sorted(
            replacements.items(), key=lambda item: len(item[0]), reverse=True
        ):
            value = value.replace(sensitive, role)

        for index, camera in enumerate(selection.cameras, 1):
            value = _redact_selector_context(
                value,
                camera.device.selector,
                f"[camera {index}]",
                kind="video",
            )
        value = _redact_selector_context(
            value,
            selection.microphone.device.selector,
            "[selected microphone]",
            kind="audio",
        )
        return value

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None:
        safe_diagnostic = self.redact_diagnostic(diagnostic, selection)
        folded = safe_diagnostic.casefold()
        failure = _failure_kind(folded)

        for index, _camera in enumerate(selection.cameras, 1):
            role = f"[camera {index}]"
            if role not in folded:
                continue
            return _camera_failure_message(index, failure)
        if "[selected microphone]" in folded:
            return _microphone_failure_message(failure)
        if failure is _MacFailureKind.GENERIC:
            return None
        return _unattributed_failure_message(failure)

    def _require_physical_operations(self) -> None:
        if not self._physical_operations_enabled:
            raise MediaModeError(_PHYSICAL_GATE_MESSAGE)


def parse_avfoundation_devices(output: str) -> tuple[MediaDevice, ...]:
    """Parse bounded FFmpeg output without retaining names as stable identity."""
    if len(output) > _MAX_DEVICE_LISTING_LENGTH:
        raise MediaModeError("The AVFoundation device listing was too large.")
    active_kind: str | None = None
    devices: list[MediaDevice] = []
    listed_labels: dict[str, list[str]] = {"video": [], "audio": []}
    seen_indices: set[tuple[str, int]] = set()
    label_occurrences: dict[tuple[str, str], int] = defaultdict(int)
    for line in output.splitlines():
        section = _SECTION_PATTERN.match(line)
        if section is not None:
            active_kind = section.group("kind").casefold()
            continue
        match = _DEVICE_PATTERN.match(line)
        if match is None or active_kind not in {"video", "audio"}:
            continue
        index = int(match.group("index"))
        label = match.group("label").strip()
        listed_labels[active_kind].append(label)
        # AVFoundation lists displays alongside cameras. They require separate
        # screen consent and must never enter camera probing or calibration.
        if active_kind == "video" and re.fullmatch(r"Capture screen \d+", label):
            continue
        if not label or len(label) > 4096:
            raise MediaModeError("The AVFoundation device listing was malformed.")
        identity = (active_kind, index)
        if identity in seen_indices:
            raise MediaModeError("The AVFoundation device listing repeated an index.")
        seen_indices.add(identity)
        normalized_label = unicodedata.normalize("NFC", label)
        occurrence_key = (active_kind, normalized_label.casefold())
        occurrence = label_occurrences[occurrence_key]
        label_occurrences[occurrence_key] += 1
        stable_digest = hashlib.sha256(
            (
                f"macos\0avfoundation\0v1\0{active_kind}\0"
                f"{normalized_label.casefold()}\0{occurrence}"
            ).encode()
        ).hexdigest()
        devices.append(
            MediaDevice(
                kind=active_kind,
                display_label=label,
                backend_name=_BACKEND_NAME,
                backend_identifier=f"macos:avfoundation:{stable_digest}",
                input_reference=label,
                duplicate_index=occurrence,
            )
        )
        if len(devices) > _MAX_DEVICE_COUNT:
            raise MediaModeError("The AVFoundation device listing contained too many endpoints.")
    # FFmpeg's AVFoundation name selection uses prefix matching, treats leading
    # numbers as indexes, and splits input names on colons. Reject ambiguous or
    # unrepresentable names instead of silently opening a different device.
    return tuple(
        replace(device, input_reference=None)
        if not _safe_avfoundation_name(device.display_label, listed_labels[device.kind])
        else device
        for device in devices
    )


def parse_avfoundation_video_modes(output: str) -> tuple[VideoMode, ...]:
    """Parse AVFoundation's supported-mode diagnostic into exact maximum rates."""
    _require_bounded_capability_output(output)
    modes: list[VideoMode] = []
    seen: set[VideoMode] = set()
    for line in output.splitlines():
        match = _VIDEO_MODE_PATTERN.match(line)
        if match is None:
            continue
        width = int(match.group("width"))
        height = int(match.group("height"))
        minimum = float(match.group("minimum"))
        maximum = float(match.group("maximum"))
        if (
            not all(math.isfinite(value) for value in (minimum, maximum))
            or not 0 < width <= 32768
            or not 0 < height <= 32768
            or not 0 < minimum <= maximum <= 1000
        ):
            raise MediaModeError("The camera returned malformed AVFoundation mode metadata.")
        mode = VideoMode(width, height, maximum, pixel_format=_PROBED_PIXEL_FORMAT)
        if mode not in seen:
            seen.add(mode)
            modes.append(mode)
        if len(modes) > _MAX_MODE_COUNT:
            raise MediaModeError("The camera returned too many AVFoundation video modes.")
    if not modes:
        raise MediaModeError("The selected camera reported no usable video modes.")
    return tuple(modes)


def parse_avfoundation_audio_mode(output: str) -> AudioMode:
    """Parse the current ephemeral AVFoundation microphone stream format."""
    _require_bounded_capability_output(output)
    for line in output.splitlines():
        match = _AUDIO_MODE_PATTERN.search(line)
        if match is None:
            continue
        codec = match.group("codec")
        bits_match = _SAMPLE_BITS_PATTERN.search(codec)
        if bits_match is None:
            continue
        channels_label = match.group("channels").casefold()
        channels = {
            "mono": 1,
            "stereo": 2,
        }.get(channels_label)
        if channels is None:
            channels = int(match.group("channel_count"))
        bits = int(bits_match.group("bits"))
        rate = int(match.group("rate"))
        if channels > 64 or bits > 64 or rate > 768000:
            raise MediaModeError("The microphone returned malformed AVFoundation format metadata.")
        return AudioMode(channels, bits, rate)
    raise MediaModeError("The selected microphone reported no usable audio format.")


def _probe_video_modes(
    ffmpeg: Path,
    device: MediaDevice,
    selector: str,
    *,
    runner: CommandRunner,
    timeout_seconds: float,
) -> DeviceModeCatalog:
    arguments = (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-f",
        _BACKEND_NAME,
        "-video_size",
        "1x1",
        "-framerate",
        "1",
        "-pixel_format",
        _PROBED_PIXEL_FORMAT,
        "-i",
        f"{selector}:none",
        "-frames:v",
        "1",
        "-f",
        "null",
        os.devnull,
    )
    result = _run_mode_probe(
        arguments,
        runner=runner,
        timeout_seconds=timeout_seconds,
        label="camera",
    )
    try:
        modes = parse_avfoundation_video_modes(result.combined_output)
    except MediaModeError as exc:
        failure_message = _operation_failure_message("camera", result.combined_output)
        if _failure_kind(result.combined_output) is _MacFailureKind.GENERIC:
            raise exc
        raise MediaModeError(failure_message) from exc
    return DeviceModeCatalog(
        device=replace(device, capability_state=DeviceCapabilityState.MODES_AVAILABLE),
        video_modes=modes,
    )


def _probe_audio_mode(
    ffmpeg: Path,
    device: MediaDevice,
    selector: str,
    *,
    runner: CommandRunner,
    timeout_seconds: float,
) -> DeviceModeCatalog:
    arguments = (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-f",
        _BACKEND_NAME,
        "-i",
        f"none:{selector}",
        "-frames:a",
        "1",
        "-f",
        "null",
        os.devnull,
    )
    result = _run_mode_probe(
        arguments,
        runner=runner,
        timeout_seconds=timeout_seconds,
        label="microphone",
    )
    try:
        mode = parse_avfoundation_audio_mode(result.combined_output)
    except MediaModeError as exc:
        failure_message = _operation_failure_message("microphone", result.combined_output)
        if _failure_kind(result.combined_output) is _MacFailureKind.GENERIC:
            raise exc
        raise MediaModeError(failure_message) from exc
    return DeviceModeCatalog(
        device=replace(device, capability_state=DeviceCapabilityState.MODES_AVAILABLE),
        audio_modes=(mode,),
    )


def _run_mode_probe(
    arguments: tuple[str, ...],
    *,
    runner: CommandRunner,
    timeout_seconds: float,
    label: str,
):
    try:
        return runner(arguments, timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        raise MediaModeError(f"The {label} capability query timed out.") from exc
    except PermissionError as exc:
        raise MediaModeError(f"macOS denied {label} access.") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaModeError(f"The {label} capability query could not run.") from exc


def _require_avfoundation_device(device: MediaDevice) -> None:
    if device.backend_name != _BACKEND_NAME:
        raise ValueError("The AVFoundation backend received a device from another backend.")


def _safe_avfoundation_name(name: str, names: list[str]) -> bool:
    folded = name.casefold()
    if (
        not name
        or ":" in name
        or re.match(r"^\s*[+-]?\d", name)
        or re.match(r"^capture screen\s+[+-]?\d", folded)
        or folded.startswith(("none", "default"))
    ):
        return False
    return sum(other.casefold().startswith(folded) for other in names) == 1


def _device_selector(device: MediaDevice) -> str:
    selector = device.input_reference
    if (
        selector is None
        or selector != device.display_label
        or not _safe_avfoundation_name(selector, [selector])
    ):
        raise MediaModeError(
            "This Mac device cannot be selected reliably by name. Disconnect any other "
            "device with the same or similar name, then choose Test my setup to retry."
        )
    return selector


def _require_bounded_capability_output(output: str) -> None:
    if len(output) > _MAX_CAPABILITY_OUTPUT_LENGTH:
        raise MediaModeError("The AVFoundation capability response was too large.")


def _redact_selector_context(value: str, selector: str, role: str, *, kind: str) -> str:
    if kind == "video":
        value = value.replace(f"{selector}:none", role)
    else:
        value = value.replace(f"none:{selector}", role)
    patterns = (
        rf"(?i)(-{kind}_device_index(?:=|\s+)){re.escape(selector)}\b",
        rf"(?i)({kind}(?: device)? index\s+){re.escape(selector)}\b",
    )
    for pattern in patterns:
        value = re.sub(pattern, lambda match: f"{match.group(1)}{role}", value)
    return value


def _failure_kind(diagnostic: str) -> _MacFailureKind:
    folded = diagnostic.casefold()
    if any(
        term in folded
        for term in (
            "operation not permitted",
            "permission denied",
            "access denied",
            "not authorized",
            "authorization denied",
        )
    ):
        return _MacFailureKind.PERMISSION
    if "timed out" in folded or "timeout" in folded:
        return _MacFailureKind.TIMEOUT
    if any(
        term in folded
        for term in (
            "device or resource busy",
            "device busy",
            "device is in use",
            "could not lock device for configuration",
        )
    ):
        return _MacFailureKind.BUSY
    if any(
        term in folded
        for term in (
            "selected video size",
            "selected framerate",
            "selected pixel format",
            "not supported by the device",
            "not supported by the input device",
            "supported modes",
        )
    ):
        return _MacFailureKind.UNSUPPORTED
    if any(
        term in folded
        for term in (
            "device disconnected",
            "device not found",
            "no such device",
            "could not find video device",
            "could not find audio device",
            "invalid device index",
            "device is not available",
            "device does not exist",
        )
    ):
        return _MacFailureKind.DISCONNECTED
    return _MacFailureKind.GENERIC


def _camera_failure_message(index: int, failure: _MacFailureKind) -> str:
    return {
        _MacFailureKind.PERMISSION: (
            f"macOS denied access to Camera {index}. Allow camera access for GazeCut in "
            "System Settings, then retry."
        ),
        _MacFailureKind.DISCONNECTED: (
            f"Camera {index} was disconnected. Reconnect it, refresh devices, and retry."
        ),
        _MacFailureKind.BUSY: (
            f"Camera {index} is busy. Close any app using it, then retry the device check."
        ),
        _MacFailureKind.UNSUPPORTED: (
            f"Camera {index} mode is unsupported. Refresh its modes and choose another option."
        ),
        _MacFailureKind.TIMEOUT: (
            f"Camera {index} did not respond in time. Reconnect it and retry the device check."
        ),
        _MacFailureKind.GENERIC: (
            f"Camera {index} could not open. Reconnect it, refresh devices, and retry."
        ),
    }[failure]


def _microphone_failure_message(failure: _MacFailureKind) -> str:
    return {
        _MacFailureKind.PERMISSION: (
            "macOS denied access to the selected microphone. Allow microphone access for "
            "GazeCut in System Settings, then retry."
        ),
        _MacFailureKind.DISCONNECTED: (
            "The selected microphone was disconnected. Reconnect it, refresh devices, and retry."
        ),
        _MacFailureKind.BUSY: (
            "The selected microphone is busy. Close any app using it, then retry."
        ),
        _MacFailureKind.UNSUPPORTED: (
            "The selected microphone format is unsupported. Refresh devices and retry."
        ),
        _MacFailureKind.TIMEOUT: (
            "The selected microphone did not respond in time. Reconnect it and retry."
        ),
        _MacFailureKind.GENERIC: (
            "The selected microphone could not open. Reconnect it, refresh devices, and retry."
        ),
    }[failure]


def _unattributed_failure_message(failure: _MacFailureKind) -> str:
    return {
        _MacFailureKind.PERMISSION: (
            "macOS denied camera or microphone access. Allow GazeCut access in System "
            "Settings, then retry."
        ),
        _MacFailureKind.DISCONNECTED: (
            "A selected Mac camera or microphone was disconnected. Reconnect it, refresh "
            "devices, and retry."
        ),
        _MacFailureKind.BUSY: (
            "A selected Mac camera or microphone is busy. Close other media apps and retry."
        ),
        _MacFailureKind.UNSUPPORTED: (
            "A selected Mac camera mode is unsupported. Refresh modes and choose another option."
        ),
        _MacFailureKind.TIMEOUT: (
            "A selected Mac camera or microphone did not respond in time. Reconnect it and retry."
        ),
        _MacFailureKind.GENERIC: (
            "A selected Mac camera or microphone could not open. Refresh devices and retry."
        ),
    }[failure]


def _operation_failure_message(label: str, diagnostic: str) -> str:
    failure = _failure_kind(diagnostic)
    return {
        _MacFailureKind.PERMISSION: f"macOS denied {label} access.",
        _MacFailureKind.DISCONNECTED: f"The selected {label} was disconnected.",
        _MacFailureKind.BUSY: f"The selected {label} is busy.",
        _MacFailureKind.UNSUPPORTED: f"The selected {label} mode is unsupported.",
        _MacFailureKind.TIMEOUT: f"The {label} capability query timed out.",
        _MacFailureKind.GENERIC: f"FFmpeg could not query the selected {label}.",
    }[failure]


def _format_rate(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")
