from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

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
    CommandResult,
    CommandRunner,
    FfmpegExecutables,
    probe_ffmpeg,
    run_command,
)

_VIDEO_NODE_PATTERN = re.compile(r"video(?P<index>\d+)$")
_STABLE_INDEX_PATTERN = re.compile(r"-video-index(?P<index>\d+)$")
_SAMPLE_SPEC_PATTERN = re.compile(
    r"^(?P<prefix>[A-Za-z]+)(?P<bits>\d+)(?:-(?P<container_bits>\d+))?"
    r"(?P<suffix>[A-Za-z]*)\s+"
    r"(?P<channels>\d+)ch\s+(?P<rate>\d+)Hz$"
)
_AUTO_PACTL = object()
_MAX_PULSE_SOURCES = 4096
_MAX_PACTL_JSON_LENGTH = 4 * 1024 * 1024
_MAX_V4L2_JSON_LENGTH = 16 * 1024 * 1024
_LINUX_BACKEND_NAME = "v4l2-pulse"


@dataclass(frozen=True)
class _VideoCandidate:
    selector: Path
    target: Path
    identity_material: str
    preferred_index: int


@dataclass(frozen=True)
class ParsedPulseSource:
    device: MediaDevice
    mode: AudioMode


def _format_rate(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _identity_safe_replacements(
    selection: PhysicalInputSelection,
) -> tuple[tuple[str, str], ...]:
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
        for sensitive in (device.input_reference, device.backend_identifier):
            if sensitive:
                replacements[sensitive] = role
        label_roles[device.display_label].add(role)
    for label, roles in label_roles.items():
        replacements[label] = next(iter(roles)) if len(roles) == 1 else "[local endpoint]"
    return tuple(sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True))


def _diagnostic_names_input(
    diagnostic: str,
    device: MediaDevice,
    safe_role: str,
) -> bool:
    return safe_role.casefold() in diagnostic.casefold() or any(
        sensitive in diagnostic
        for sensitive in (
            device.input_reference,
            device.backend_identifier,
            device.display_label,
        )
        if sensitive
    )


class LinuxMediaBackend:
    """Own privacy-bounded V4L2 and PipeWire/Pulse discovery on Linux."""

    name = _LINUX_BACKEND_NAME
    recording_timestamp_domain = RecordingTimestampDomain.WALLCLOCK

    def __init__(
        self,
        *,
        video_root: Path = Path("/dev"),
        stable_link_root: Path = Path("/dev/v4l/by-id"),
        sys_class_root: Path = Path("/sys/class/video4linux"),
        pactl_path: Path | None | object = _AUTO_PACTL,
        python_executable: Path | None = None,
    ) -> None:
        self._video_root = video_root
        self._stable_link_root = stable_link_root
        self._sys_class_root = sys_class_root
        if pactl_path is _AUTO_PACTL:
            located = shutil.which("pactl")
            self._pactl_path = Path(located) if located else None
        else:
            self._pactl_path = cast(Path | None, pactl_path)
        self._python_executable = python_executable or Path(sys.executable)
        self._audio_catalogs: dict[str, DeviceModeCatalog] = {}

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
        errors: list[str] = []
        warnings: list[str] = []
        formats = set(report.capabilities.available_input_formats)
        if not {"v4l2", "video4linux2"} & formats:
            errors.append("FFmpeg does not expose the Video4Linux2 (v4l2) input.")
        if "pulse" not in formats:
            errors.append("FFmpeg does not expose the Pulse audio input.")

        try:
            self._pactl(("info",), runner=runner, timeout_seconds=timeout_seconds)
        except MediaModeError as exc:
            errors.append(str(exc))

        devices: tuple[MediaDevice, ...] = ()
        if include_devices:
            discovered: list[MediaDevice] = []
            try:
                discovered.extend(
                    enumerate_v4l2_devices(
                        video_root=self._video_root,
                        stable_link_root=self._stable_link_root,
                        sys_class_root=self._sys_class_root,
                    )
                )
            except MediaModeError as exc:
                errors.append(str(exc))
            try:
                discovered.extend(
                    self._enumerate_pulse_sources(
                        runner=runner,
                        timeout_seconds=timeout_seconds,
                    )
                )
            except MediaModeError as exc:
                if str(exc) not in errors:
                    errors.append(str(exc))
            devices = tuple(discovered)
            if not any(device.kind == "video" for device in devices):
                warnings.append("V4L2 reported no camera endpoints.")
            if not any(device.kind == "audio" for device in devices):
                warnings.append("PipeWire/Pulse reported no microphone sources.")

        return MediaBackendDiagnostic(
            backend_name=self.name,
            ffmpeg=report,
            devices=devices,
            backend_errors=tuple(dict.fromkeys(errors)),
            backend_warnings=tuple(warnings),
        )

    def enumerate_devices(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> tuple[MediaDevice, ...]:
        del ffmpeg
        if timeout_seconds <= 0:
            raise ValueError("Device-enumeration timeout must be positive.")
        cameras = enumerate_v4l2_devices(
            video_root=self._video_root,
            stable_link_root=self._stable_link_root,
            sys_class_root=self._sys_class_root,
        )
        microphones = self._enumerate_pulse_sources(
            runner=runner,
            timeout_seconds=timeout_seconds,
        )
        return (*cameras, *microphones)

    def probe_modes(
        self,
        ffmpeg: Path,
        device: MediaDevice,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 15.0,
    ) -> DeviceModeCatalog:
        del ffmpeg
        if timeout_seconds <= 0:
            raise ValueError("Mode-probe timeout must be positive.")
        if device.backend_name != self.name:
            raise ValueError("The Linux backend received a device from another backend.")
        if device.kind == "audio":
            try:
                return self._audio_catalogs[device.stable_id]
            except KeyError as exc:
                raise MediaModeError(
                    "The microphone capability metadata is no longer available; refresh devices."
                ) from exc
        arguments = (
            str(self._python_executable),
            "-m",
            "gazecut.media.v4l2_probe",
            device.selector,
        )
        try:
            result = runner(arguments, timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            raise MediaModeError("The camera capability query timed out.") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaModeError("The camera capability query could not run.") from exc
        if result.returncode != 0:
            raise MediaModeError(_v4l2_failure_message(result))
        modes = parse_v4l2_mode_payload(result.stdout)
        return DeviceModeCatalog(
            device=replace(device, capability_state=DeviceCapabilityState.MODES_AVAILABLE),
            video_modes=modes,
        )

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]:
        if source.device.backend_name != self.name:
            raise ValueError("The Linux backend received an input from another backend.")
        if isinstance(source, CameraInput):
            timestamp_arguments = (
                ("-timestamps", "abs") if purpose is CaptureInputPurpose.RECORDING else ()
            )
            return (
                "-thread_queue_size",
                "512",
                "-f",
                "v4l2",
                "-video_size",
                f"{source.mode.width}x{source.mode.height}",
                "-framerate",
                _format_rate(source.mode.fps),
                "-input_format",
                source.mode.format_name,
                *timestamp_arguments,
                "-i",
                source.device.selector,
            )
        if not isinstance(source, MicrophoneInput):
            raise TypeError("Linux input arguments require a camera or microphone input.")
        timestamp_arguments = (
            ("-wallclock", "1") if purpose is CaptureInputPurpose.RECORDING else ()
        )
        return (
            "-thread_queue_size",
            "512",
            "-f",
            "pulse",
            "-sample_rate",
            str(source.mode.sample_rate_hz),
            "-channels",
            str(source.mode.channels),
            *timestamp_arguments,
            "-i",
            source.device.selector,
        )

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str:
        replacements = _identity_safe_replacements(selection)
        for sensitive, role in replacements:
            value = value.replace(sensitive, role)
        return value

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None:
        folded = diagnostic.casefold()
        permission_denied = any(
            term in folded
            for term in ("permission denied", "operation not permitted", "access denied")
        )
        busy = "device or resource busy" in folded or "device busy" in folded
        audio_service_unavailable = any(
            term in folded
            for term in (
                "pa_context_connect",
                "connection refused",
                "failed to connect",
                "server connection failure",
                "pulse audio server",
            )
        )

        for index, camera in enumerate(selection.cameras, start=1):
            if not _diagnostic_names_input(diagnostic, camera.device, f"[camera {index}]"):
                continue
            if permission_denied:
                return (
                    f"Linux denied access to Camera {index}. Check the camera permissions "
                    "for this user, then retry the device check."
                )
            if busy:
                return (
                    f"Camera {index} is busy. Close any app using that camera, then retry "
                    "the device check."
                )
            return (
                f"Camera {index} could not open. Reconnect it, confirm its selected mode, "
                "and retry the device check."
            )

        microphone = selection.microphone.device
        microphone_named = _diagnostic_names_input(
            diagnostic,
            microphone,
            "[selected microphone]",
        )
        if microphone_named and permission_denied:
            return (
                "Linux denied access to the selected microphone source. Check audio "
                "permissions for this user, then retry the device check."
            )
        if microphone_named and audio_service_unavailable:
            return (
                "The PipeWire/Pulse audio service is unavailable. Restore the audio "
                "service, then retry the selected microphone source."
            )
        if microphone_named and any(
            term in folded for term in ("not found", "no such entity", "does not exist")
        ):
            return (
                "The selected microphone source is unavailable. Choose the intended "
                "PipeWire source and check that it is not muted."
            )
        if microphone_named:
            return (
                "The selected microphone source could not open. Check that the intended "
                "PipeWire source is selected and not muted, then retry."
            )
        if audio_service_unavailable and ("pulse" in folded or "pa_context" in folded):
            return (
                "The PipeWire/Pulse audio service is unavailable. Restore the audio "
                "service, then retry the device check."
            )
        return None

    def _enumerate_pulse_sources(
        self,
        *,
        runner: CommandRunner,
        timeout_seconds: float,
    ) -> tuple[MediaDevice, ...]:
        result = self._pactl(
            ("-f", "json", "list", "sources"),
            runner=runner,
            timeout_seconds=timeout_seconds,
        )
        parsed = parse_pulse_sources(result.stdout)
        default_source: str | None = None
        try:
            default_result = self._pactl(
                ("get-default-source",),
                runner=runner,
                timeout_seconds=timeout_seconds,
            )
        except MediaModeError:
            pass
        else:
            candidate = default_result.stdout.strip()
            if candidate and "\n" not in candidate and len(candidate) <= 4096:
                default_source = candidate
        if default_source is not None:
            parsed = tuple(
                sorted(
                    (
                        replace(
                            item,
                            device=replace(
                                item.device,
                                is_system_default=item.device.input_reference == default_source,
                            ),
                        )
                        for item in parsed
                    ),
                    key=lambda item: not item.device.is_system_default,
                )
            )
        self._audio_catalogs = {
            item.device.stable_id: DeviceModeCatalog(
                device=replace(
                    item.device,
                    capability_state=DeviceCapabilityState.MODES_AVAILABLE,
                ),
                audio_modes=(item.mode,),
            )
            for item in parsed
        }
        return tuple(item.device for item in parsed)

    def _pactl(
        self,
        arguments: tuple[str, ...],
        *,
        runner: CommandRunner,
        timeout_seconds: float,
    ) -> CommandResult:
        if self._pactl_path is None:
            raise MediaModeError("The pactl utility is unavailable.")
        try:
            result = runner((str(self._pactl_path), *arguments), timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            raise MediaModeError(
                "The PipeWire/Pulse audio service did not respond in time."
            ) from exc
        except PermissionError as exc:
            raise MediaModeError(
                "Permission was denied while contacting the PipeWire/Pulse audio service."
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaModeError("The PipeWire/Pulse audio service is unavailable.") from exc
        if result.returncode != 0:
            diagnostic = result.combined_output.casefold()
            if any(term in diagnostic for term in ("access denied", "permission denied")):
                raise MediaModeError(
                    "Permission was denied while contacting the PipeWire/Pulse audio service."
                )
            raise MediaModeError("The PipeWire/Pulse audio service is unavailable.")
        return result


def enumerate_v4l2_devices(
    *,
    video_root: Path,
    stable_link_root: Path,
    sys_class_root: Path,
) -> tuple[MediaDevice, ...]:
    """Enumerate every camera candidate, preferring one stable primary link per device."""
    video_entries = _directory_entries(video_root, "V4L2 device directory")
    raw_nodes: dict[Path, Path] = {}
    for entry in video_entries:
        if not _VIDEO_NODE_PATTERN.fullmatch(entry.name):
            continue
        target = _safe_resolve(entry)
        if target is not None:
            raw_nodes[target] = entry
    stable_entries = _directory_entries(stable_link_root, "V4L2 stable-link directory")
    stable_groups: dict[str, list[_VideoCandidate]] = defaultdict(list)
    stable_targets: set[Path] = set()
    for link in stable_entries:
        match = _STABLE_INDEX_PATTERN.search(link.name)
        if match is None:
            continue
        target = _safe_resolve(link)
        if target is None:
            continue
        if target not in raw_nodes:
            continue
        group = _STABLE_INDEX_PATTERN.sub("", link.name)
        stable_targets.add(target)
        stable_groups[group].append(
            _VideoCandidate(
                selector=link,
                target=target,
                identity_material=f"stable:{group}",
                preferred_index=int(match.group("index")),
            )
        )

    candidates: list[_VideoCandidate] = []
    selected_targets: set[Path] = set()
    for group in sorted(stable_groups):
        candidate = min(
            stable_groups[group],
            key=lambda item: (item.preferred_index, item.selector.name),
        )
        if candidate.target not in selected_targets:
            candidates.append(candidate)
            selected_targets.add(candidate.target)

    for target, raw_node in sorted(raw_nodes.items(), key=lambda item: _video_node_rank(item[1])):
        if target in stable_targets or target in selected_targets:
            continue
        sys_device = _safe_resolve(sys_class_root / raw_node.name / "device") or raw_node
        candidates.append(
            _VideoCandidate(
                selector=raw_node,
                target=target,
                identity_material=f"fallback:{sys_device}",
                preferred_index=_video_node_rank(raw_node),
            )
        )
        selected_targets.add(target)

    label_counts: dict[str, int] = defaultdict(int)
    devices: list[MediaDevice] = []
    for candidate in candidates:
        label = _camera_label(candidate.target, sys_class_root)
        duplicate_index = label_counts[label]
        label_counts[label] += 1
        devices.append(
            MediaDevice(
                kind="video",
                display_label=label,
                backend_name=_LINUX_BACKEND_NAME,
                backend_identifier=_opaque_identifier("v4l2", candidate.identity_material),
                input_reference=str(candidate.selector),
                duplicate_index=duplicate_index,
            )
        )
    return tuple(devices)


def parse_pulse_sources(output: str) -> tuple[ParsedPulseSource, ...]:
    if len(output) > _MAX_PACTL_JSON_LENGTH:
        raise MediaModeError("PipeWire/Pulse returned malformed source metadata.")
    try:
        payload = json.loads(output)
    except (json.JSONDecodeError, TypeError) as exc:
        raise MediaModeError("PipeWire/Pulse returned malformed source metadata.") from exc
    if not isinstance(payload, list) or len(payload) > _MAX_PULSE_SOURCES:
        raise MediaModeError("PipeWire/Pulse returned malformed source metadata.")

    parsed: list[tuple[str, str, AudioMode]] = []
    malformed_physical_source = False
    for item in payload:
        if not isinstance(item, dict):
            malformed_physical_source = True
            continue
        properties = item.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        if _is_monitor_source(item, properties):
            continue
        name = item.get("name")
        description = item.get("description")
        sample_specification = item.get("sample_specification")
        if not all(
            isinstance(value, str) and value.strip() for value in (name, sample_specification)
        ):
            malformed_physical_source = True
            continue
        if len(name) > 4096 or len(sample_specification) > 128:
            malformed_physical_source = True
            continue
        mode = _parse_sample_specification(sample_specification)
        if mode is None:
            malformed_physical_source = True
            continue
        display_label = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else "Microphone"
        )
        if len(display_label) > 1024:
            malformed_physical_source = True
            continue
        parsed.append((name, display_label, mode))
    if not parsed and malformed_physical_source:
        raise MediaModeError("PipeWire/Pulse returned malformed source metadata.")

    label_counts: dict[str, int] = defaultdict(int)
    seen_ids: set[str] = set()
    sources: list[ParsedPulseSource] = []
    for name, display_label, mode in parsed:
        stable_id = _opaque_identifier("pulse", name)
        if stable_id in seen_ids:
            continue
        seen_ids.add(stable_id)
        duplicate_index = label_counts[display_label]
        label_counts[display_label] += 1
        sources.append(
            ParsedPulseSource(
                MediaDevice(
                    kind="audio",
                    display_label=display_label,
                    backend_name=_LINUX_BACKEND_NAME,
                    backend_identifier=stable_id,
                    input_reference=name,
                    duplicate_index=duplicate_index,
                ),
                mode,
            )
        )
    return tuple(sources)


def parse_v4l2_mode_payload(output: str) -> tuple[VideoMode, ...]:
    if len(output) > _MAX_V4L2_JSON_LENGTH:
        raise MediaModeError("The camera returned malformed capability metadata.")
    try:
        payload = json.loads(output)
    except (json.JSONDecodeError, TypeError) as exc:
        raise MediaModeError("The camera returned malformed capability metadata.") from exc
    if not isinstance(payload, list) or not payload or len(payload) > 65536:
        raise MediaModeError("The camera reported no usable discrete video modes.")
    modes: list[VideoMode] = []
    seen: set[VideoMode] = set()
    try:
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError
            mode = VideoMode(
                width=_strict_int(item.get("width")),
                height=_strict_int(item.get("height")),
                fps=_strict_number(item.get("fps")),
                codec=_optional_text(item.get("codec")),
                pixel_format=_optional_text(item.get("pixel_format")),
            )
            if mode not in seen:
                seen.add(mode)
                modes.append(mode)
    except (TypeError, ValueError) as exc:
        raise MediaModeError("The camera returned malformed capability metadata.") from exc
    if not modes:
        raise MediaModeError("The camera reported no usable discrete video modes.")
    return tuple(modes)


def _directory_entries(path: Path, label: str) -> tuple[Path, ...]:
    try:
        return tuple(path.iterdir())
    except FileNotFoundError:
        return ()
    except PermissionError as exc:
        raise MediaModeError(f"Permission was denied while reading the {label}.") from exc
    except OSError as exc:
        raise MediaModeError(f"The {label} could not be read.") from exc


def _camera_label(target: Path, sys_class_root: Path) -> str:
    try:
        label = (sys_class_root / target.name / "name").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "Camera"
    return label or "Camera"


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _video_node_rank(path: Path) -> int:
    match = _VIDEO_NODE_PATTERN.fullmatch(path.name)
    return int(match.group("index")) if match else sys.maxsize


def _opaque_identifier(kind: str, identity_material: str) -> str:
    digest = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()
    return f"linux:{kind}:{digest}"


def _is_monitor_source(item: dict[object, object], properties: dict[object, object]) -> bool:
    monitor_source = item.get("monitor_source")
    return (
        monitor_source not in (None, "", 4294967295, "4294967295")
        or properties.get("device.class") == "monitor"
        or properties.get("media.class") == "Audio/Sink"
    )


def _parse_sample_specification(value: str) -> AudioMode | None:
    match = _SAMPLE_SPEC_PATTERN.fullmatch(value.strip())
    if match is None:
        return None
    try:
        bits_per_sample = int(match.group("container_bits") or match.group("bits"))
        return AudioMode(
            channels=int(match.group("channels")),
            bits_per_sample=bits_per_sample,
            sample_rate_hz=int(match.group("rate")),
        )
    except ValueError:
        return None


def _strict_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError
    return value


def _strict_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError
    return parsed


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise TypeError
    return value


def _v4l2_failure_message(result: CommandResult) -> str:
    diagnostic = result.combined_output.casefold()
    if "permission" in diagnostic or "access denied" in diagnostic:
        return "Permission was denied while reading camera capabilities."
    if "no discrete" in diagnostic:
        return "The camera reported no discrete size and frame-rate modes."
    return "The camera capability query failed."
