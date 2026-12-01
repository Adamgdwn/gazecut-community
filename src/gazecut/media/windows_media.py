from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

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
    MediaKind,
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

_DIRECTSHOW_DEVICE_PATTERN = re.compile(
    r'^\s*\[[^\]]+@[^\]]+\]\s+"(?P<name>.*)" \((?P<kind>video|audio)\)\s*$'
)
_DIRECTSHOW_ALTERNATIVE_PATTERN = re.compile(
    r'^\s*\[[^\]]+@[^\]]+\]\s+Alternative name "(?P<name>.*)"\s*$'
)
_VIDEO_MODE_PATTERN = re.compile(
    r"(?P<option>vcodec|pixel_format)=(?P<format>\S+)\s+"
    r"min s=(?P<min_width>\d+)x(?P<min_height>\d+)\s+fps=(?P<min_fps>\d+(?:\.\d+)?)\s+"
    r"max s=(?P<max_width>\d+)x(?P<max_height>\d+)\s+fps=(?P<max_fps>\d+(?:\.\d+)?)"
)
_AUDIO_MODE_PATTERN = re.compile(
    r"ch=\s*(?P<channels>\d+),\s*"
    r"bits=\s*(?P<bits>\d+),\s*"
    r"rate=\s*(?P<sample_rate>\d+)"
)

DirectShowModeError = MediaModeError


@dataclass(frozen=True, init=False)
class DirectShowDevice(MediaDevice):
    """Compatibility constructor for existing Windows fixtures."""

    def __init__(
        self,
        kind: MediaKind,
        friendly_name: str,
        alternative_name: str | None,
        duplicate_index: int,
    ) -> None:
        super().__init__(
            kind=kind,
            display_label=friendly_name,
            backend_name="directshow",
            backend_identifier=alternative_name,
            input_reference=friendly_name,
            duplicate_index=duplicate_index,
        )


class WindowsMediaBackend:
    """Own DirectShow discovery, modes, identities, diagnostics, and FFmpeg inputs."""

    name = "directshow"
    recording_timestamp_domain = RecordingTimestampDomain.MONOTONIC

    def capability_diagnostic(
        self,
        executables: FfmpegExecutables,
        *,
        include_devices: bool = False,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> MediaBackendDiagnostic:
        report = probe_ffmpeg(
            executables,
            runner=runner,
            timeout_seconds=timeout_seconds,
        )
        backend_errors: list[str] = []
        backend_warnings: list[str] = []
        devices: tuple[MediaDevice, ...] = ()
        if not report.capabilities.dshow_available:
            backend_errors.append("FFmpeg does not expose the DirectShow (dshow) input.")
        elif include_devices:
            try:
                devices = self.enumerate_devices(
                    executables.ffmpeg,
                    runner=runner,
                    timeout_seconds=timeout_seconds,
                )
            except MediaModeError as exc:
                backend_errors.append(str(exc))
            if not devices and not backend_errors:
                backend_warnings.append("DirectShow reported no video or audio devices.")
        return MediaBackendDiagnostic(
            backend_name=self.name,
            ffmpeg=report,
            devices=devices,
            backend_errors=tuple(backend_errors),
            backend_warnings=tuple(backend_warnings),
        )

    def enumerate_devices(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> tuple[MediaDevice, ...]:
        if timeout_seconds <= 0:
            raise ValueError("Device-enumeration timeout must be positive.")
        arguments = (
            str(ffmpeg),
            "-hide_banner",
            "-list_devices",
            "true",
            "-f",
            "dshow",
            "-i",
            "dummy",
        )
        try:
            result = runner(arguments, timeout_seconds)
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaModeError("FFmpeg could not enumerate DirectShow devices.") from exc
        devices = parse_directshow_devices(result.combined_output)
        if result.returncode not in (0, 1) and not devices:
            raise MediaModeError(
                f"FFmpeg could not enumerate DirectShow devices (exit code {result.returncode})."
            )
        return devices

    def probe_modes(
        self,
        ffmpeg: Path,
        device: MediaDevice,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 15.0,
    ) -> DeviceModeCatalog:
        return probe_directshow_modes(
            ffmpeg,
            device,
            runner=runner,
            timeout_seconds=timeout_seconds,
        )

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]:
        device = source.device
        if device.backend_name != self.name:
            raise ValueError("The DirectShow backend received an input from another backend.")
        if isinstance(source, CameraInput):
            # Readiness must use the recording clock. Some device clocks drift
            # enough to stall the combined graph and make healthy audio stale.
            timestamp_arguments = (
                ("-use_video_device_timestamps", "false")
                if purpose
                in {
                    CaptureInputPurpose.DEVICE_CHECK,
                    CaptureInputPurpose.CAPACITY_CHECK,
                    CaptureInputPurpose.RECORDING,
                }
                else ()
            )
            return (
                "-thread_queue_size",
                "512",
                "-rtbufsize",
                "256M",
                "-f",
                "dshow",
                "-video_size",
                f"{source.mode.width}x{source.mode.height}",
                "-framerate",
                _format_rate(source.mode.fps),
                *_directshow_video_format_arguments(source.mode),
                *timestamp_arguments,
                *directshow_input_arguments(device),
            )
        if not isinstance(source, MicrophoneInput):
            raise TypeError("DirectShow input arguments require a camera or microphone input.")
        realtime_buffer = (
            () if purpose is CaptureInputPurpose.DEVICE_CHECK else ("-rtbufsize", "64M")
        )
        return (
            "-thread_queue_size",
            "512",
            *realtime_buffer,
            "-f",
            "dshow",
            "-channels",
            str(source.mode.channels),
            "-sample_rate",
            str(source.mode.sample_rate_hz),
            "-sample_size",
            str(source.mode.bits_per_sample),
            *directshow_input_arguments(device),
        )

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str:
        sensitive_values = {
            selection.microphone.device.display_label,
            selection.microphone.device.backend_identifier,
            selection.microphone.device.input_reference,
            *(
                sensitive
                for camera in selection.cameras
                for sensitive in (
                    camera.device.display_label,
                    camera.device.backend_identifier,
                    camera.device.input_reference,
                )
            ),
        }
        ordered = tuple(
            sorted(
                (sensitive for sensitive in sensitive_values if sensitive),
                key=len,
                reverse=True,
            )
        )
        for sensitive in ordered:
            value = value.replace(sensitive, "[local endpoint]")
        return value

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None:
        # Input numbers survive endpoint redaction. Match failure lines only:
        # a successfully opened camera can also appear in FFmpeg's diagnostics.
        failed_input = re.search(
            r"\[in#(?P<index>\d+)[^\]]*\]\s*(?:Error opening input|Could not open)",
            diagnostic,
            re.IGNORECASE,
        )
        input_index = int(failed_input.group("index")) if failed_input else None
        mode_rejected = "could not set video options" in diagnostic.lower()
        for index, camera in enumerate(selection.cameras, start=1):
            device = camera.device
            if device.backend_name != self.name:
                continue
            raw_failure = (
                re.search(
                    rf"Error opening input file video={re.escape(device.selector)}\.?\r?$",
                    diagnostic,
                    re.MULTILINE,
                )
                is not None
                or f"video={device.selector}: Error opening input" in diagnostic
            )
            if (
                input_index == index - 1
                or (input_index is None and raw_failure)
                or (input_index is None and mode_rejected and len(selection.cameras) == 1)
            ):
                if mode_rejected:
                    return (
                        f"Camera {index} rejected {camera.mode.label}. "
                        "Its driver advertised this mode but could not apply it. "
                        "Choose another resolution, frame rate or format in camera setup "
                        "(try 1080p at 30 fps with MJPEG if listed), then check again."
                    )
                if re.search(r"permission denied|access (?:is )?denied", diagnostic, re.IGNORECASE):
                    return (
                        f"Camera {index} could not open because access was denied. "
                        "Allow GazeCut to use the camera in system settings, then check again."
                    )
                if re.search(
                    r"device or resource busy|device is busy|already in use",
                    diagnostic,
                    re.IGNORECASE,
                ):
                    return (
                        f"Camera {index} is already in use. Close the other app using "
                        "that camera, then check again."
                    )
                if re.search(r"bandwidth|not enough resources", diagnostic, re.IGNORECASE):
                    return (
                        f"Camera {index} could not start with the other selected inputs: "
                        "the driver reported insufficient USB bandwidth or device resources. "
                        "Choose a lower resolution or frame rate, use fewer cameras, or "
                        "move a camera to a separate USB controller, then check again."
                    )
                duplicate = f" ({device.duplicate_index + 1})" if device.duplicate_index else ""
                return (
                    f"Camera {index}, {device.display_label}{duplicate}, could not open. "
                    "The driver could not start this input; it may be in use or disconnected. "
                    "Close any app using that camera, check its connection, then restart the check."
                )
        microphone = selection.microphone.device
        if input_index == len(selection.cameras) or (
            input_index is None
            and f"Error opening input file audio={microphone.selector}" in diagnostic
        ):
            if "could not set audio options" in diagnostic.lower():
                return (
                    "The microphone driver rejected the selected audio mode. "
                    "Choose another microphone mode in Advanced capture settings, then check again."
                )
            duplicate = f" ({microphone.duplicate_index + 1})" if microphone.duplicate_index else ""
            return (
                f"Microphone {microphone.display_label}{duplicate} could not open. "
                "Close any app using that microphone, then restart the check."
            )
        return None


def parse_directshow_devices(output: str) -> tuple[MediaDevice, ...]:
    """Parse every DirectShow endpoint without applying a device-count cap."""
    pending: list[tuple[Literal["video", "audio"], str, str | None, int]] = []
    name_counts: dict[tuple[str, str], int] = {}
    for line in output.splitlines():
        device_match = _DIRECTSHOW_DEVICE_PATTERN.match(line)
        if device_match:
            kind = cast(Literal["video", "audio"], device_match.group("kind"))
            friendly_name = device_match.group("name")
            key = (kind, friendly_name)
            duplicate_index = name_counts.get(key, 0)
            name_counts[key] = duplicate_index + 1
            pending.append((kind, friendly_name, None, duplicate_index))
            continue
        alternative_match = _DIRECTSHOW_ALTERNATIVE_PATTERN.match(line)
        if alternative_match and pending:
            kind, friendly_name, _alternative_name, duplicate_index = pending[-1]
            pending[-1] = (
                kind,
                friendly_name,
                alternative_match.group("name"),
                duplicate_index,
            )
    return tuple(DirectShowDevice(*device) for device in pending)


def parse_video_modes(output: str) -> tuple[VideoMode, ...]:
    modes: list[VideoMode] = []
    seen: set[VideoMode] = set()
    for match in _VIDEO_MODE_PATTERN.finditer(output):
        option = match.group("option")
        mode = VideoMode(
            width=int(match.group("max_width")),
            height=int(match.group("max_height")),
            fps=float(match.group("max_fps")),
            codec=match.group("format") if option == "vcodec" else None,
            pixel_format=match.group("format") if option == "pixel_format" else None,
        )
        if mode not in seen:
            seen.add(mode)
            modes.append(mode)
    return tuple(modes)


def parse_audio_modes(output: str) -> tuple[AudioMode, ...]:
    modes: list[AudioMode] = []
    seen: set[AudioMode] = set()
    for match in _AUDIO_MODE_PATTERN.finditer(output):
        mode = AudioMode(
            channels=int(match.group("channels")),
            bits_per_sample=int(match.group("bits")),
            sample_rate_hz=int(match.group("sample_rate")),
        )
        if mode not in seen:
            seen.add(mode)
            modes.append(mode)
    return tuple(modes)


def probe_directshow_modes(
    ffmpeg: Path,
    device: MediaDevice,
    *,
    runner: CommandRunner = run_command,
    timeout_seconds: float = 15.0,
) -> DeviceModeCatalog:
    if timeout_seconds <= 0:
        raise ValueError("Mode-probe timeout must be positive.")
    if device.backend_name != "directshow":
        raise ValueError("DirectShow mode probing requires a DirectShow device.")
    number_option = "-video_device_number" if device.kind == "video" else "-audio_device_number"
    arguments = (
        str(ffmpeg),
        "-hide_banner",
        "-f",
        "dshow",
        number_option,
        str(device.duplicate_index),
        "-list_options",
        "true",
        "-i",
        f"{device.kind}={device.selector}",
    )
    try:
        result = runner(arguments, timeout_seconds)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaModeError(f"FFmpeg could not query the selected {device.kind} device.") from exc
    output = result.combined_output
    if device.kind == "video":
        video_modes = parse_video_modes(output)
        if not video_modes:
            raise MediaModeError("The selected camera reported no usable video modes.")
        return DeviceModeCatalog(
            device=_with_modes_available(device),
            video_modes=video_modes,
        )
    audio_modes = parse_audio_modes(output)
    if not audio_modes:
        raise MediaModeError("The selected microphone reported no usable audio modes.")
    return DeviceModeCatalog(
        device=_with_modes_available(device),
        audio_modes=audio_modes,
    )


def directshow_input_arguments(device: MediaDevice) -> tuple[str, ...]:
    number_option = "-video_device_number" if device.kind == "video" else "-audio_device_number"
    return (
        number_option,
        str(device.duplicate_index),
        "-i",
        f"{device.kind}={device.selector}",
    )


def _directshow_video_format_arguments(mode: VideoMode) -> tuple[str, str]:
    if mode.codec is not None:
        return ("-vcodec", mode.codec)
    assert mode.pixel_format is not None
    return ("-pixel_format", mode.pixel_format)


def _with_modes_available(device: MediaDevice) -> MediaDevice:
    return MediaDevice(
        kind=device.kind,
        display_label=device.display_label,
        backend_name=device.backend_name,
        backend_identifier=device.backend_identifier,
        input_reference=device.input_reference,
        duplicate_index=device.duplicate_index,
        capability_state=DeviceCapabilityState.MODES_AVAILABLE,
        calibration_identity=device.calibration_identity,
    )


def _format_rate(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")
