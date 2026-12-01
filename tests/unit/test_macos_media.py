from __future__ import annotations

import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from gazecut.device_setup import (
    DeviceDiscoveryError,
    MacHardwarePreviewDisabled,
    discover_device_inventory,
)
from gazecut.media.backend import (
    CaptureInputPurpose,
    MediaInputRouter,
    media_backend_for_platform,
    media_backend_for_selection,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceCapabilityState,
    MediaModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import REQUIRED_FILTERS, CommandResult, FfmpegExecutables
from gazecut.media.macos_media import (
    MacMediaBackend,
    parse_avfoundation_audio_mode,
    parse_avfoundation_devices,
    parse_avfoundation_video_modes,
)
from gazecut.media.physical import (
    build_physical_capacity_check_command,
    build_physical_preview_command,
    build_physical_recording_command,
)
from gazecut.physical_setup import PhysicalRecordingSetup


def _avfoundation_listing(camera_count: int = 6) -> str:
    cameras = "\n".join(
        f"[AVFoundation indev @ fixture] [{index}] Fixture Video {index + 1}"
        for index in range(camera_count)
    )
    return (
        "[AVFoundation indev @ fixture] AVFoundation video devices:\n"
        f"{cameras}\n"
        "[AVFoundation indev @ fixture] AVFoundation audio devices:\n"
        "[AVFoundation indev @ fixture] [0] Fixture Audio\n"
    )


def _video_mode_listing() -> str:
    return (
        "[AVFoundation indev @ fixture] Selected video size (1x1) is not supported.\n"
        "[AVFoundation indev @ fixture] Supported modes:\n"
        "[AVFoundation indev @ fixture]   1920x1080@[1.000000 30.000000]fps\n"
        "[AVFoundation indev @ fixture]   1280x720@[1.000000 60.000000]fps\n"
        "[AVFoundation indev @ fixture]   1280x720@[1.000000 30.000000]fps\n"
        "[AVFoundation indev @ fixture]   1280x720@[1.000000 30.000000]fps\n"
    )


def test_avfoundation_displays_are_never_treated_as_cameras() -> None:
    listing = _avfoundation_listing(2).replace(
        "[AVFoundation indev @ fixture] AVFoundation audio devices:",
        "[AVFoundation indev @ fixture] [2] Capture screen 0\n"
        "[AVFoundation indev @ fixture] [3] Capture screen 1\n"
        "[AVFoundation indev @ fixture] AVFoundation audio devices:",
    )
    devices = parse_avfoundation_devices(listing)
    assert [device.kind for device in devices] == ["video", "video", "audio"]
    assert [device.selector for device in devices] == [
        "Fixture Video 1",
        "Fixture Video 2",
        "Fixture Audio",
    ]


def _audio_mode_listing() -> str:
    return (
        "Input #0, avfoundation, from 'none:0':\n"
        "  Stream #0:0: Audio: pcm_f32le, 48000 Hz, stereo, flt, 3072 kb/s\n"
    )


def _selection(camera_count: int = 2) -> PhysicalInputSelection:
    devices = parse_avfoundation_devices(_avfoundation_listing(camera_count))
    mode = parse_avfoundation_video_modes(_video_mode_listing())[2]
    cameras = tuple(CameraInput(device, mode) for device in devices if device.kind == "video")
    microphone_device = next(device for device in devices if device.kind == "audio")
    microphone = MicrophoneInput(
        microphone_device,
        parse_avfoundation_audio_mode(_audio_mode_listing()),
    )
    return PhysicalInputSelection(cameras, microphone)


def _diagnostic_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
    assert timeout_seconds > 0
    command = tuple(arguments)
    if "-version" in command:
        executable = Path(command[0]).stem
        return CommandResult(0, f"{executable} version test", "")
    if "-devices" in command:
        return CommandResult(0, " DE avfoundation AVFoundation input\n D lavfi synthetic", "")
    if "-filters" in command:
        return CommandResult(
            0,
            "\n".join(
                f" .. {filter_name:<16} V->V required test filter"
                for filter_name in sorted(REQUIRED_FILTERS)
            ),
            "",
        )
    if "-encoders" in command:
        return CommandResult(0, " V..... libx264 H.264\n A....D aac AAC", "")
    if "-protocols" in command:
        return CommandResult(0, "Input:\n  file\nOutput:\n  file", "")
    if "lavfi" in command:
        return CommandResult(0, "", "")
    if "-list_devices" in command:
        assert command[-1] == ""
        return CommandResult(1, "", _avfoundation_listing())
    raise AssertionError(f"Unexpected command: {command}")


def _mode_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
    assert timeout_seconds == 7
    command = tuple(arguments)
    if "Fixture Video 1:none" in command:
        assert "-video_size" in command
        return CommandResult(1, "", _video_mode_listing())
    if "none:Fixture Audio" in command:
        return CommandResult(0, "", _audio_mode_listing())
    raise AssertionError(f"Unexpected command: {command}")


def test_avfoundation_fixture_parser_is_uncapped_and_hashes_compatibility_identity() -> None:
    devices = parse_avfoundation_devices(_avfoundation_listing())

    assert sum(device.kind == "video" for device in devices) == 6
    assert sum(device.kind == "audio" for device in devices) == 1
    assert all(device.backend_name == "avfoundation" for device in devices)
    assert all(device.stable_id.startswith("macos:avfoundation:") for device in devices)
    assert all("Fixture" not in device.stable_id for device in devices)
    assert [device.selector for device in devices[:6]] == [
        f"Fixture Video {index}" for index in range(1, 7)
    ]


def test_avfoundation_fixture_parser_separates_duplicate_names_and_rejects_bad_input() -> None:
    duplicate_names = _avfoundation_listing(2).replace("Fixture Video 2", "Fixture Video 1")

    devices = parse_avfoundation_devices(duplicate_names)

    assert devices[0].stable_id != devices[1].stable_id
    assert devices[0].duplicate_index == 0
    assert devices[1].duplicate_index == 1
    backend = MacMediaBackend(physical_operations_enabled=True)
    for device in devices[:2]:
        with pytest.raises(MediaModeError, match="cannot be selected reliably"):
            backend.probe_modes(Path("ffmpeg"), device)
    with pytest.raises(MediaModeError, match="repeated an index"):
        parse_avfoundation_devices(_avfoundation_listing(2) + _avfoundation_listing(1))
    with pytest.raises(MediaModeError, match="too large"):
        parse_avfoundation_devices("x" * (4 * 1024 * 1024 + 1))


def test_mac_selection_survives_camera_and_microphone_reordering() -> None:
    first = _avfoundation_listing(3) + "[AVFoundation indev @ fixture] [1] Other Microphone\n"
    reordered = (
        first.replace("[0] Fixture Video 1", "[2] Fixture Video 1")
        .replace("[2] Fixture Video 3", "[0] Fixture Video 3")
        .replace("[0] Fixture Audio", "[1] Fixture Audio")
        .replace("[1] Other Microphone", "[0] Other Microphone")
    )
    before = parse_avfoundation_devices(first)
    after = parse_avfoundation_devices(reordered)
    backend = MacMediaBackend(physical_operations_enabled=True)
    mode = VideoMode(1280, 720, 30, pixel_format="yuv420p")
    for camera in (device for device in before if device.kind == "video"):
        matching = next(device for device in after if device.stable_id == camera.stable_id)
        assert backend.input_arguments(
            CameraInput(camera, mode), purpose=CaptureInputPurpose.RECORDING
        ) == backend.input_arguments(
            CameraInput(matching, mode), purpose=CaptureInputPurpose.RECORDING
        )
    assert next(device.selector for device in before if device.kind == "audio") == "Fixture Audio"
    microphone = next(device for device in before if device.display_label == "Fixture Audio")
    moved_microphone = next(device for device in after if device.display_label == "Fixture Audio")
    mode = AudioMode(2, 16, 48000)
    assert backend.input_arguments(
        MicrophoneInput(microphone, mode), purpose=CaptureInputPurpose.RECORDING
    ) == backend.input_arguments(
        MicrophoneInput(moved_microphone, mode), purpose=CaptureInputPurpose.RECORDING
    )


@pytest.mark.parametrize(
    "name",
    [
        "123 Camera",
        "-1 camera",
        "none camera",
        "default camera",
        "camera:input",
        "Capture screen 1 camera",
    ],
)
def test_unrepresentable_mac_device_names_fail_closed(name) -> None:
    listing = _avfoundation_listing(1).replace("Fixture Video 1", name)
    device = parse_avfoundation_devices(listing)[0]
    backend = MacMediaBackend(physical_operations_enabled=True)
    with pytest.raises(MediaModeError, match="cannot be selected reliably"):
        backend.probe_modes(Path("ffmpeg"), device)


def test_prefix_collision_does_not_silently_select_another_camera() -> None:
    listing = (
        _avfoundation_listing(2)
        .replace("Fixture Video 1", "Studio")
        .replace("Fixture Video 2", "Studio Camera")
    )
    short, long = parse_avfoundation_devices(listing)[:2]
    backend = MacMediaBackend(physical_operations_enabled=True)
    mode = VideoMode(1280, 720, 30, pixel_format="yuv420p")
    with pytest.raises(MediaModeError, match="cannot be selected reliably"):
        backend.input_arguments(CameraInput(short, mode), purpose=CaptureInputPurpose.DEVICE_CHECK)
    assert (
        backend.input_arguments(CameraInput(long, mode), purpose=CaptureInputPurpose.DEVICE_CHECK)[
            -1
        ]
        == "Studio Camera:none"
    )


def test_avfoundation_mode_parsers_are_bounded_typed_and_deduplicated() -> None:
    video_modes = parse_avfoundation_video_modes(_video_mode_listing())
    audio_mode = parse_avfoundation_audio_mode(_audio_mode_listing())

    assert [(mode.width, mode.height, mode.fps) for mode in video_modes] == [
        (1920, 1080, 30),
        (1280, 720, 60),
        (1280, 720, 30),
    ]
    assert all(mode.pixel_format == "yuv420p" for mode in video_modes)
    assert audio_mode == AudioMode(2, 32, 48000)
    with pytest.raises(MediaModeError, match="too large"):
        parse_avfoundation_video_modes("x" * (4 * 1024 * 1024 + 1))
    with pytest.raises(MediaModeError, match="no usable video modes"):
        parse_avfoundation_video_modes("no supported modes")
    with pytest.raises(MediaModeError, match="no usable audio format"):
        parse_avfoundation_audio_mode("no audio stream")


def test_macos_synthetic_diagnostic_stays_ready_while_physical_default_fails_closed() -> None:
    backend = MacMediaBackend()
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture")

    synthetic = backend.capability_diagnostic(executables, runner=_diagnostic_runner)
    physical = backend.capability_diagnostic(
        executables,
        include_devices=True,
        runner=_diagnostic_runner,
    )

    assert synthetic.ready
    assert synthetic.devices == ()
    assert not physical.ready
    assert "explicitly enabled" in physical.problems[0]


def test_macos_opt_in_backend_enumerates_and_probes_fixture_devices() -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture")

    diagnostic = backend.capability_diagnostic(
        executables,
        include_devices=True,
        runner=_diagnostic_runner,
    )
    camera = next(device for device in diagnostic.devices if device.kind == "video")
    microphone = next(device for device in diagnostic.devices if device.kind == "audio")
    camera_catalog = backend.probe_modes(
        executables.ffmpeg,
        camera,
        runner=_mode_runner,
        timeout_seconds=7,
    )
    microphone_catalog = backend.probe_modes(
        executables.ffmpeg,
        microphone,
        runner=_mode_runner,
        timeout_seconds=7,
    )

    assert diagnostic.ready
    assert len(diagnostic.devices) == 7
    assert diagnostic.to_dict()["device_counts"] == {"video": 6, "audio": 1}
    assert "Fixture Video" not in str(diagnostic.to_dict())
    assert camera_catalog.device.capability_state is DeviceCapabilityState.MODES_AVAILABLE
    assert len(camera_catalog.video_modes) == 3
    assert microphone_catalog.device.capability_state is DeviceCapabilityState.MODES_AVAILABLE
    assert microphone_catalog.audio_modes == (AudioMode(2, 32, 48000),)


def test_macos_physical_operations_require_explicit_opt_in() -> None:
    backend = MacMediaBackend()
    selection = _selection()

    assert isinstance(media_backend_for_selection(selection), MacMediaBackend)
    with pytest.raises(MediaModeError, match="explicitly enabled"):
        backend.enumerate_devices(Path("ffmpeg"))
    with pytest.raises(MediaModeError, match="explicitly enabled"):
        backend.probe_modes(Path("ffmpeg"), selection.cameras[0].device)
    with pytest.raises(MediaModeError, match="explicitly enabled"):
        backend.input_arguments(
            selection.cameras[0],
            purpose=CaptureInputPurpose.DEVICE_CHECK,
        )

    with pytest.raises(MacHardwarePreviewDisabled):
        discover_device_inventory(
            FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
            backend=MacMediaBackend(physical_operations_enabled=False),
        )


def test_desktop_physical_preview_reaches_discovery_and_recording_dispatch(monkeypatch):
    from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

    monkeypatch.setenv(PHYSICAL_PREVIEW_ENVIRONMENT, "1")
    selection = _selection()
    backend = media_backend_for_platform("darwin")
    assert len(backend.enumerate_devices(Path("ffmpeg"), runner=_diagnostic_runner)) == 7
    arguments = media_backend_for_selection(selection).input_arguments(
        selection.cameras[0], purpose=CaptureInputPurpose.RECORDING
    )
    assert arguments[-1] == "Fixture Video 1:none"
    with pytest.raises(MediaModeError, match="explicitly enabled"):
        MacMediaBackend(physical_operations_enabled=False).enumerate_devices(Path("ffmpeg"))


def test_avfoundation_probes_map_permission_and_timeout_without_raw_identity() -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)
    camera = _selection().cameras[0].device

    def denied_runner(_arguments: Sequence[str], _timeout: float) -> CommandResult:
        return CommandResult(1, "", "Fixture Video 1: Operation not permitted")

    def timeout_runner(_arguments: Sequence[str], timeout: float) -> CommandResult:
        raise subprocess.TimeoutExpired("fixture probe", timeout)

    with pytest.raises(MediaModeError, match="macOS denied camera access") as denied:
        backend.probe_modes(Path("ffmpeg"), camera, runner=denied_runner)
    with pytest.raises(MediaModeError, match="camera capability query timed out"):
        backend.probe_modes(Path("ffmpeg"), camera, runner=timeout_runner)
    assert "Fixture" not in str(denied.value)


def test_avfoundation_enumeration_maps_timeout_without_running_unbounded() -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)

    def timeout_runner(_arguments: Sequence[str], timeout: float) -> CommandResult:
        assert timeout == 3
        raise subprocess.TimeoutExpired("fixture discovery", timeout)

    with pytest.raises(MediaModeError, match="device query timed out"):
        backend.enumerate_devices(Path("ffmpeg"), runner=timeout_runner, timeout_seconds=3)


def test_macos_inventory_surfaces_safe_permission_reason_when_every_camera_is_denied() -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture")

    class PermissionDeniedBackend:
        def capability_diagnostic(self, *_args, **_kwargs):
            return backend.capability_diagnostic(
                executables,
                include_devices=True,
                runner=_diagnostic_runner,
            )

        def probe_modes(self, _ffmpeg, device):
            if device.kind == "video":
                raise MediaModeError("macOS denied camera access.")
            return backend.probe_modes(
                executables.ffmpeg,
                device,
                runner=_mode_runner,
                timeout_seconds=7,
            )

    with pytest.raises(DeviceDiscoveryError, match="macOS denied camera access") as denied:
        discover_device_inventory(executables, backend=PermissionDeniedBackend())  # type: ignore[arg-type]

    assert "Fixture" not in str(denied.value)


@pytest.mark.parametrize(
    ("purpose", "queue_size", "drop_late_frames"),
    [
        (CaptureInputPurpose.DEVICE_CHECK, "256", "1"),
        (CaptureInputPurpose.SYNCHRONIZATION, "512", "1"),
        (CaptureInputPurpose.CAPACITY_CHECK, "512", "0"),
        (CaptureInputPurpose.RECORDING, "1024", "0"),
    ],
)
def test_macos_backend_builds_explicit_purpose_owned_inputs(
    purpose: CaptureInputPurpose,
    queue_size: str,
    drop_late_frames: str,
) -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)
    selection = _selection()

    camera = backend.input_arguments(selection.cameras[0], purpose=purpose)
    microphone = backend.input_arguments(selection.microphone, purpose=purpose)

    assert camera == (
        "-thread_queue_size",
        queue_size,
        "-f",
        "avfoundation",
        "-framerate",
        "30",
        "-video_size",
        "1280x720",
        "-pixel_format",
        "yuv420p",
        "-drop_late_frames",
        drop_late_frames,
        "-i",
        "Fixture Video 1:none",
    )
    assert microphone == (
        "-thread_queue_size",
        queue_size,
        "-f",
        "avfoundation",
        "-i",
        "none:Fixture Audio",
    )


def test_macos_commands_include_all_selected_inputs_and_only_recording_writes_media(
    tmp_path: Path,
) -> None:
    backend = MacMediaBackend(physical_operations_enabled=True)
    selection = _selection(camera_count=4)
    setup = PhysicalRecordingSetup.from_selection(selection)
    source_master = tmp_path / "source.mkv"

    router = MediaInputRouter(backend)
    preview = build_physical_preview_command(Path("ffmpeg"), selection, router=router)
    synchronization = build_physical_preview_command(
        Path("ffmpeg"),
        selection,
        router=router,
        purpose=CaptureInputPurpose.SYNCHRONIZATION,
    )
    capacity = build_physical_capacity_check_command(
        Path("ffmpeg"), selection, "libx264", router=router
    )
    recording = build_physical_recording_command(
        Path("ffmpeg"), setup, source_master, "libx264", router=router
    )

    for command in (preview, synchronization, capacity, recording):
        for index in range(4):
            assert command.count(f"Fixture Video {index + 1}:none") == 1
        assert command.count("none:Fixture Audio") == 1
    for command in (preview, synchronization, capacity):
        assert str(source_master) not in command
    assert str(source_master) in recording


def test_macos_setup_hashes_and_manifests_exclude_transient_endpoint_identity() -> None:
    selection = _selection(camera_count=4)
    setup = PhysicalRecordingSetup.from_selection(selection)
    persisted_values = (
        setup.setup_key,
        setup.calibration_compatibility_key,
        str(setup.manifest_cameras()),
        str(setup.manifest_audio()),
    )

    for value in persisted_values:
        assert "Fixture Video" not in value
        assert "Fixture Audio" not in value
        assert "macos:avfoundation:" not in value


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("Fixture Video 2:none: Device or resource busy", "Camera 2 is busy"),
        ("Fixture Video 1:none: Operation not permitted", "macOS denied access to Camera 1"),
        ("none:Fixture Audio: Device disconnected", "selected microphone was disconnected"),
        (
            "Fixture Video 2:none: Selected video size is not supported",
            "Camera 2 mode is unsupported",
        ),
        ("[camera 1] timed out", "Camera 1 did not respond in time"),
        ("Fixture Video 2:none: Input/output error", "Camera 2 could not open"),
        ("Operation not permitted", "macOS denied camera or microphone access"),
    ],
)
def test_macos_failures_are_safely_attributed(diagnostic: str, expected: str) -> None:
    message = MacMediaBackend().failure_message(diagnostic, _selection())

    assert message is not None
    assert expected in message
    assert "Fixture" not in message


@pytest.mark.parametrize("diagnostic", ["", "frame=61 fps=5.89", "Conversion failed!"])
def test_macos_unattributed_generic_diagnostic_preserves_check_failure(diagnostic: str) -> None:
    assert MacMediaBackend().failure_message(diagnostic, _selection()) is None


def test_macos_diagnostics_redact_transient_identity_without_destroying_mode_numbers() -> None:
    backend = MacMediaBackend()
    selection = _selection()
    raw = (
        "Fixture Video 2 failed for Fixture Video 2:none; "
        "Fixture Audio failed for none:Fixture Audio; "
        "mode 1280x720 at 30 fps"
    )

    redacted = backend.redact_diagnostic(raw, selection)

    assert "Fixture" not in redacted
    assert "[camera 2]" in redacted
    assert "[selected microphone]" in redacted
    assert "1280x720" in redacted
    assert "30 fps" in redacted


def test_macos_bundle_metadata_has_camera_and_microphone_usage_descriptions() -> None:
    metadata_path = Path(__file__).parents[2] / "packaging" / "macos" / "Info.plist"

    with metadata_path.open("rb") as handle:
        metadata = plistlib.load(handle)

    assert metadata["NSCameraUsageDescription"] == (
        "GazeCut uses your selected cameras to preview and record your local multi-camera video."
    )
    assert metadata["NSMicrophoneUsageDescription"] == (
        "GazeCut uses your selected microphone to monitor levels and record local audio."
    )
    assert metadata["CFBundleDisplayName"] == "GazeCut"
    assert metadata["LSApplicationCategoryType"] == "public.app-category.video"
    assert metadata["LSMinimumSystemVersion"] == "15.5"
    assert metadata["NSHighResolutionCapable"] is True


def test_frozen_mac_normal_launch_dispatches_physical_capture(monkeypatch):
    import sys

    from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

    monkeypatch.delenv(PHYSICAL_PREVIEW_ENVIRONMENT, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    backend = media_backend_for_platform("darwin")
    assert len(backend.enumerate_devices(Path("ffmpeg"), runner=_diagnostic_runner)) == 7
    arguments = media_backend_for_selection(_selection()).input_arguments(
        _selection().cameras[0], purpose=CaptureInputPurpose.RECORDING
    )
    assert arguments[-1] == "Fixture Video 1:none"
    with pytest.raises(MediaModeError, match="explicitly enabled"):
        MacMediaBackend(physical_operations_enabled=False).enumerate_devices(Path("ffmpeg"))
