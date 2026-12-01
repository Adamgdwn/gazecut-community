from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from gazecut.media.devices import (
    DeviceModeCatalog,
    MediaDevice,
    MediaInput,
    PhysicalInputSelection,
)
from gazecut.media.ffmpeg import CommandRunner, DoctorReport, FfmpegExecutables, run_command


class MediaBackendUnavailableError(RuntimeError):
    """Raised when GazeCut has no reviewed media backend for the platform."""


class CaptureInputPurpose(StrEnum):
    DEVICE_CHECK = "device_check"
    SYNCHRONIZATION = "synchronization"
    CAPACITY_CHECK = "capacity_check"
    RECORDING = "recording"


class RecordingTimestampDomain(StrEnum):
    """Clock domain used by host inputs in the timestamp-preserving recorder."""

    WALLCLOCK = "wallclock"
    MONOTONIC = "monotonic"


@dataclass(frozen=True)
class MediaBackendDiagnostic:
    backend_name: str
    ffmpeg: DoctorReport
    devices: tuple[MediaDevice, ...] = ()
    backend_errors: tuple[str, ...] = ()
    backend_warnings: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.ffmpeg.synthetic_ready and not self.backend_errors

    @property
    def problems(self) -> tuple[str, ...]:
        return self.ffmpeg.synthetic_problems + self.backend_errors

    @property
    def warnings(self) -> tuple[str, ...]:
        return self.ffmpeg.warnings + self.backend_warnings

    @property
    def selected_h264_encoder(self) -> str | None:
        return self.ffmpeg.capabilities.selected_h264_encoder

    @property
    def ffmpeg_version(self) -> str:
        return self.ffmpeg.ffmpeg_version

    def to_dict(self) -> dict[str, object]:
        counts = Counter(device.kind for device in self.devices)
        return {
            "ready": self.ready,
            "backend": self.backend_name,
            "executables": {
                "ffmpeg": str(self.ffmpeg.executables.ffmpeg),
                "ffprobe": str(self.ffmpeg.executables.ffprobe),
                "source": self.ffmpeg.executables.source,
            },
            "versions": {
                "ffmpeg": self.ffmpeg.ffmpeg_version,
                "ffprobe": self.ffmpeg.ffprobe_version,
            },
            "capabilities": {
                **asdict(self.ffmpeg.capabilities),
                "ready": self.ready,
            },
            "device_counts": {
                "video": counts["video"],
                "audio": counts["audio"],
            },
            "problems": list(self.problems),
            "warnings": list(self.warnings),
        }


@runtime_checkable
class PlatformMediaBackend(Protocol):
    name: str
    recording_timestamp_domain: RecordingTimestampDomain

    def capability_diagnostic(
        self,
        executables: FfmpegExecutables,
        *,
        include_devices: bool = False,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> MediaBackendDiagnostic: ...

    def enumerate_devices(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 20.0,
    ) -> tuple[MediaDevice, ...]: ...

    def probe_modes(
        self,
        ffmpeg: Path,
        device: MediaDevice,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 15.0,
    ) -> DeviceModeCatalog: ...

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]: ...

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str: ...

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None: ...


@runtime_checkable
class CaptureInputProvider(Protocol):
    """Per-input dispatch contract every registered capture provider implements."""

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]: ...

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str: ...

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None: ...


@runtime_checkable
class TimestampDomainAwareCaptureInputProvider(Protocol):
    """Provider whose recording arguments depend on the host capture clock."""

    def input_arguments_for_timestamp_domain(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
        timestamp_domain: RecordingTimestampDomain,
    ) -> tuple[str, ...]: ...


@runtime_checkable
class CaptureInputResolver(CaptureInputProvider, Protocol):
    """Selection-wide routing contract consumed by the capture command builders.

    `grid_backend_name` names the host capture/composition policy for the whole
    grid; it does not claim every routed input uses that backend.
    """

    grid_backend_name: str

    def validate_selection(self, selection: PhysicalInputSelection) -> None: ...


class MediaInputRouter:
    """Dispatch each selected input to exactly one owned capture provider.

    The router owns the host platform backend, which defines grid composition
    and keeps the microphone, plus a bounded map of additional providers keyed
    by backend name. One router instance must survive the whole checked
    workflow so a transient provider cannot lose its session between the
    device check, synchronization, calibration, and recording phases.
    """

    def __init__(
        self,
        host_backend: PlatformMediaBackend,
        additional_providers: Mapping[str, CaptureInputProvider] | None = None,
    ) -> None:
        providers: dict[str, CaptureInputProvider] = {host_backend.name: host_backend}
        for name, provider in (additional_providers or {}).items():
            if not name.strip():
                raise MediaBackendUnavailableError(
                    "A capture provider requires a non-empty backend name."
                )
            if name in providers:
                raise MediaBackendUnavailableError(
                    f"Capture provider '{name}' is already registered."
                )
            providers[name] = provider
        self._host_backend = host_backend
        self._providers = providers

    @property
    def host_backend(self) -> PlatformMediaBackend:
        return self._host_backend

    @property
    def grid_backend_name(self) -> str:
        return self._host_backend.name

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(self._providers)

    def validate_selection(self, selection: PhysicalInputSelection) -> None:
        microphone_backend = selection.microphone.device.backend_name
        if microphone_backend != self._host_backend.name:
            raise MediaBackendUnavailableError(
                "The selected microphone must stay on the "
                f"'{self._host_backend.name}' platform backend, "
                f"not '{microphone_backend}'."
            )
        for camera in selection.cameras:
            self._provider_for(camera.device.backend_name)

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]:
        provider = self._provider_for(source.device.backend_name)
        if isinstance(provider, TimestampDomainAwareCaptureInputProvider):
            try:
                timestamp_domain = self._host_backend.recording_timestamp_domain
            except AttributeError as exc:
                raise MediaBackendUnavailableError(
                    "The host capture backend does not declare its recording timestamp domain."
                ) from exc
            return provider.input_arguments_for_timestamp_domain(
                source,
                purpose=purpose,
                timestamp_domain=timestamp_domain,
            )
        return provider.input_arguments(source, purpose=purpose)

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str:
        for provider in self._selection_providers(selection):
            value = provider.redact_diagnostic(value, selection)
        return value

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None:
        for provider in self._selection_providers(selection):
            message = provider.failure_message(diagnostic, selection)
            if message is not None:
                return message
        return None

    def begin_recording_capture(
        self,
        selection: PhysicalInputSelection,
        ffmpeg: Path,
    ) -> None:
        """Start every selected provider's optional recording-capture helper.

        A provider that owns its own connection process (the phone camera
        relay) starts it here, before the recording process spawns. If any
        helper fails to start, helpers that already started are stopped so a
        failed recording start never leaks a listener that could capture the
        next take's phone connection.
        """
        started: list[CaptureInputProvider] = []
        for provider in self._selection_providers(selection):
            begin = getattr(provider, "begin_recording_capture", None)
            if begin is None:
                continue
            try:
                begin(ffmpeg)
            except Exception:
                for active in started:
                    end = getattr(active, "end_recording_capture", None)
                    if end is not None:
                        end()
                raise
            started.append(provider)

    def end_recording_capture(self, selection: PhysicalInputSelection) -> None:
        """Stop every selected provider's recording-capture helper."""
        for provider in self._selection_providers(selection):
            end = getattr(provider, "end_recording_capture", None)
            if end is not None:
                end()

    def _selection_providers(
        self, selection: PhysicalInputSelection
    ) -> tuple[CaptureInputProvider, ...]:
        selected_names = {
            selection.microphone.device.backend_name,
            *(camera.device.backend_name for camera in selection.cameras),
        }
        return tuple(
            provider for name, provider in self._providers.items() if name in selected_names
        )

    def _provider_for(self, backend_name: str) -> CaptureInputProvider:
        provider = self._providers.get(backend_name)
        if provider is None:
            raise MediaBackendUnavailableError(
                f"No registered capture provider handles the '{backend_name}' backend."
            )
        return provider


def media_backend_for_platform(platform_name: str | None = None) -> PlatformMediaBackend:
    selected = (platform_name or sys.platform).casefold()
    if selected in {"win32", "windows", "nt"}:
        from gazecut.media.windows_media import WindowsMediaBackend

        return WindowsMediaBackend()
    if selected.startswith("linux"):
        from gazecut.media.linux_media import LinuxMediaBackend

        return LinuxMediaBackend()
    if selected == "darwin":
        from gazecut.media.macos_media import MacMediaBackend

        return MacMediaBackend()
    raise MediaBackendUnavailableError(
        f"GazeCut does not yet have a reviewed media backend for platform '{selected}'."
    )


def media_backend_for_selection(selection: PhysicalInputSelection) -> PlatformMediaBackend:
    backend_names = {
        selection.microphone.device.backend_name,
        *(camera.device.backend_name for camera in selection.cameras),
    }
    if backend_names == {"directshow"}:
        from gazecut.media.windows_media import WindowsMediaBackend

        return WindowsMediaBackend()
    if backend_names == {"v4l2-pulse"}:
        from gazecut.media.linux_media import LinuxMediaBackend

        return LinuxMediaBackend()
    if backend_names == {"avfoundation"}:
        from gazecut.media.macos_media import MacMediaBackend

        return MacMediaBackend()
    names = ", ".join(sorted(backend_names))
    raise MediaBackendUnavailableError(
        f"The selected inputs use an unsupported media backend: {names}."
    )


def media_input_router_for_selection(selection: PhysicalInputSelection) -> MediaInputRouter:
    """Build the all-local router for one homogeneous platform selection.

    This is the documented compatibility route behind every capture command
    builder: `media_backend_for_selection` stays the single derivation from an
    all-local selection to its host platform backend. Callers that already own
    a router must pass that instance instead of relying on this fallback.
    """
    return MediaInputRouter(media_backend_for_selection(selection))
