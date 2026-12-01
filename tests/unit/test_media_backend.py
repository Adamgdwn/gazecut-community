from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from gazecut.device_setup import discover_device_inventory
from gazecut.media.backend import (
    CaptureInputPurpose,
    CaptureInputResolver,
    MediaBackendDiagnostic,
    MediaBackendUnavailableError,
    MediaInputRouter,
    PlatformMediaBackend,
    media_backend_for_platform,
    media_input_router_for_selection,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceModeCatalog,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import (
    REQUIRED_FILTERS,
    CapabilityReport,
    CommandResult,
    DoctorReport,
    FfmpegExecutables,
)
from gazecut.media.linux_media import LinuxMediaBackend
from gazecut.media.macos_media import MacMediaBackend
from gazecut.media.windows_media import WindowsMediaBackend


def _common_doctor() -> DoctorReport:
    return DoctorReport(
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        ffmpeg_version="ffmpeg version test",
        ffprobe_version="ffprobe version test",
        capabilities=CapabilityReport(
            dshow_available=True,
            available_filters=tuple(sorted(REQUIRED_FILTERS)),
            missing_filters=(),
            available_h264_encoders=("libx264",),
            tested_h264_encoders=("libx264",),
            h264_encoder_test_failures=(),
            selected_h264_encoder="libx264",
            aac_available=True,
        ),
        errors=(),
        warnings=(),
    )


class _InventoryBackend:
    name = "fixture"

    def __init__(self) -> None:
        self.devices = (
            *(
                MediaDevice(
                    "video",
                    f"Camera {index}",
                    self.name,
                    f"camera-{index}",
                    f"fixture:{index}",
                )
                for index in range(1, 7)
            ),
            MediaDevice("audio", "Microphone", self.name, "microphone", "fixture:audio"),
        )
        self.probed: list[str] = []

    def capability_diagnostic(
        self,
        executables: FfmpegExecutables,
        *,
        include_devices: bool = False,
        runner=None,
        timeout_seconds: float = 20.0,
    ) -> MediaBackendDiagnostic:
        del executables, runner, timeout_seconds
        return MediaBackendDiagnostic(
            self.name,
            _common_doctor(),
            self.devices if include_devices else (),
        )

    def probe_modes(self, ffmpeg: Path, device: MediaDevice, **_kwargs) -> DeviceModeCatalog:
        del ffmpeg
        self.probed.append(device.stable_id)
        if device.kind == "video":
            return DeviceModeCatalog(
                device,
                video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),),
            )
        from gazecut.media.devices import AudioMode

        return DeviceModeCatalog(device, audio_modes=(AudioMode(2, 16, 48000),))


def test_platform_factory_selects_reviewed_platform_backends() -> None:
    windows_backend = media_backend_for_platform("win32")
    linux_backend = media_backend_for_platform("linux")
    macos_backend = media_backend_for_platform("darwin")

    assert isinstance(windows_backend, WindowsMediaBackend)
    assert isinstance(windows_backend, PlatformMediaBackend)
    assert isinstance(linux_backend, LinuxMediaBackend)
    assert isinstance(linux_backend, PlatformMediaBackend)
    assert isinstance(macos_backend, MacMediaBackend)
    assert isinstance(macos_backend, PlatformMediaBackend)
    with pytest.raises(MediaBackendUnavailableError, match="platform 'plan9'"):
        media_backend_for_platform("plan9")


def test_windows_inventory_parser_does_not_cap_camera_count() -> None:
    output = "\n".join(
        f'[dshow @ fixture] "Camera {index}" (video)\n'
        f'[dshow @ fixture]   Alternative name "@camera-{index}"'
        for index in range(1, 7)
    ) + (
        '\n[dshow @ fixture] "Microphone" (audio)\n'
        '[dshow @ fixture]   Alternative name "@microphone"'
    )

    def runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        assert "-list_devices" in arguments
        assert timeout_seconds == 9
        return CommandResult(1, "", output)

    devices = WindowsMediaBackend().enumerate_devices(
        Path("ffmpeg.exe"),
        runner=runner,
        timeout_seconds=9,
    )

    assert sum(device.kind == "video" for device in devices) == 6
    assert sum(device.kind == "audio" for device in devices) == 1
    assert devices[5].stable_id == "@camera-6"


def test_inventory_orchestration_probes_every_discovered_camera_without_a_selection_cap() -> None:
    backend = _InventoryBackend()

    inventory = discover_device_inventory(_common_doctor().executables, backend=backend)

    assert len(inventory.video_catalogs) == 6
    assert len(inventory.audio_catalogs) == 1
    assert backend.probed == [device.stable_id for device in backend.devices]


class _HostProviderBackend:
    """Host-backend fixture exposing only the per-input provider surface."""

    def __init__(self, name: str = "fixture-host") -> None:
        self.name = name
        self.redactions: list[str] = []

    def input_arguments(self, source, *, purpose: CaptureInputPurpose) -> tuple[str, ...]:
        return ("-f", self.name, "-p", str(purpose), "-i", source.device.display_label)

    def redact_diagnostic(self, value: str, selection) -> str:
        self.redactions.append(value)
        return value.replace("host-secret", "[local endpoint]")

    def failure_message(self, diagnostic: str, selection) -> str | None:
        if "host-fault" in diagnostic:
            return "A selected local device could not open."
        return None


class _ExtraProvider:
    def __init__(self) -> None:
        self.arguments_calls: list[tuple[str, CaptureInputPurpose]] = []

    def input_arguments(self, source, *, purpose: CaptureInputPurpose) -> tuple[str, ...]:
        self.arguments_calls.append((source.device.display_label, purpose))
        return ("-f", "extra", "-i", source.device.display_label)

    def redact_diagnostic(self, value: str, selection) -> str:
        return value.replace("extra-secret", "[camera link]")

    def failure_message(self, diagnostic: str, selection) -> str | None:
        if "extra-fault" in diagnostic:
            return "The extra camera connection was lost."
        return None


def _camera(backend_name: str, label: str) -> CameraInput:
    return CameraInput(
        MediaDevice("video", label, backend_name, f"{backend_name}:{label}", label),
        VideoMode(1280, 720, 30, codec="mjpeg"),
    )


def _microphone(backend_name: str) -> MicrophoneInput:
    return MicrophoneInput(
        MediaDevice("audio", "Fixture Microphone", backend_name, f"{backend_name}:mic", "mic"),
        AudioMode(2, 16, 48000),
    )


def _host_selection(host: str = "fixture-host") -> PhysicalInputSelection:
    return PhysicalInputSelection(
        (_camera(host, "Camera A"), _camera(host, "Camera B")),
        _microphone(host),
    )


def test_router_owns_host_backend_and_names_grid_policy_after_it() -> None:
    host = _HostProviderBackend()
    router = MediaInputRouter(host)

    assert isinstance(router, CaptureInputResolver)
    assert router.host_backend is host
    assert router.grid_backend_name == "fixture-host"
    assert router.provider_names == ("fixture-host",)


def test_router_rejects_duplicate_and_unnamed_providers() -> None:
    host = _HostProviderBackend()

    with pytest.raises(MediaBackendUnavailableError, match="already registered"):
        MediaInputRouter(host, {"fixture-host": _ExtraProvider()})
    with pytest.raises(MediaBackendUnavailableError, match="non-empty backend name"):
        MediaInputRouter(host, {" ": _ExtraProvider()})


def test_router_rejects_unknown_provider_before_any_process_starts() -> None:
    router = MediaInputRouter(_HostProviderBackend())
    selection = PhysicalInputSelection(
        (_camera("fixture-host", "Camera A"), _camera("unknown-backend", "Mystery Camera")),
        _microphone("fixture-host"),
    )

    with pytest.raises(MediaBackendUnavailableError) as validation_error:
        router.validate_selection(selection)
    with pytest.raises(MediaBackendUnavailableError) as dispatch_error:
        router.input_arguments(selection.cameras[1], purpose=CaptureInputPurpose.RECORDING)

    for message in (str(validation_error.value), str(dispatch_error.value)):
        assert "'unknown-backend'" in message
        assert "Mystery Camera" not in message


def test_router_keeps_the_microphone_on_the_host_platform_backend() -> None:
    router = MediaInputRouter(_HostProviderBackend(), {"extra": _ExtraProvider()})
    selection = PhysicalInputSelection(
        (_camera("fixture-host", "Camera A"),),
        _microphone("extra"),
    )

    with pytest.raises(MediaBackendUnavailableError) as error:
        router.validate_selection(selection)

    message = str(error.value)
    assert "'fixture-host'" in message
    assert "Fixture Microphone" not in message


def test_router_dispatches_each_input_to_exactly_one_provider() -> None:
    host = _HostProviderBackend()
    extra = _ExtraProvider()
    router = MediaInputRouter(host, {"extra": extra})
    selection = PhysicalInputSelection(
        (_camera("fixture-host", "Camera A"), _camera("extra", "Extra Camera")),
        _microphone("fixture-host"),
    )

    router.validate_selection(selection)
    host_arguments = router.input_arguments(
        selection.cameras[0], purpose=CaptureInputPurpose.DEVICE_CHECK
    )
    extra_arguments = router.input_arguments(
        selection.cameras[1], purpose=CaptureInputPurpose.DEVICE_CHECK
    )
    microphone_arguments = router.input_arguments(
        selection.microphone, purpose=CaptureInputPurpose.DEVICE_CHECK
    )

    assert host_arguments[1] == "fixture-host"
    assert extra_arguments == ("-f", "extra", "-i", "Extra Camera")
    assert microphone_arguments[1] == "fixture-host"
    assert extra.arguments_calls == [("Extra Camera", CaptureInputPurpose.DEVICE_CHECK)]


def test_router_composes_redaction_and_attributes_failures_across_providers() -> None:
    router = MediaInputRouter(_HostProviderBackend(), {"extra": _ExtraProvider()})
    selection = PhysicalInputSelection(
        (_camera("fixture-host", "Camera A"), _camera("extra", "Extra Camera")),
        _microphone("fixture-host"),
    )

    redacted = router.redact_diagnostic("host-secret and extra-secret failed", selection)

    assert redacted == "[local endpoint] and [camera link] failed"
    assert router.failure_message("host-fault", selection) == (
        "A selected local device could not open."
    )
    assert router.failure_message("extra-fault", selection) == (
        "The extra camera connection was lost."
    )
    assert router.failure_message("no attribution", selection) is None


def test_selection_router_factory_reuses_the_single_backend_derivation() -> None:
    directshow_selection = PhysicalInputSelection(
        (_camera("directshow", "Camera A"),),
        _microphone("directshow"),
    )
    mixed_selection = PhysicalInputSelection(
        (_camera("directshow", "Camera A"), _camera("v4l2-pulse", "Camera B")),
        _microphone("directshow"),
    )

    router = media_input_router_for_selection(directshow_selection)

    assert router.grid_backend_name == "directshow"
    assert router.provider_names == ("directshow",)
    with pytest.raises(MediaBackendUnavailableError, match="unsupported media backend"):
        media_input_router_for_selection(mixed_selection)
