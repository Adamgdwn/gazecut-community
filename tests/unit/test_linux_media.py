from __future__ import annotations

import errno
import json
import struct
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("Linux media tests require Linux", allow_module_level=True)

from gazecut.media.backend import CaptureInputPurpose, MediaInputRouter
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceCapabilityState,
    MediaDevice,
    MediaModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import REQUIRED_FILTERS, CommandResult, FfmpegExecutables
from gazecut.media.linux_media import (
    LinuxMediaBackend,
    enumerate_v4l2_devices,
    parse_pulse_sources,
    parse_v4l2_mode_payload,
)
from gazecut.media.physical import (
    build_physical_capacity_check_command,
    build_physical_preview_command,
    build_physical_recording_command,
    physical_failure_message,
)
from gazecut.media.preview import PreviewSnapshot
from gazecut.media.v4l2_probe import _enumerate_from_descriptor
from gazecut.physical_setup import PhysicalRecordingSetup

FILTERS_OUTPUT = "\n".join(
    f" .. {filter_name:<16} V->V       required test filter"
    for filter_name in sorted(REQUIRED_FILTERS)
)
DEVICES_OUTPUT = """
Devices:
 D  lavfi           synthetic input
 DE pulse           Pulse audio input and output
 DE video4linux2,v4l2 Video4Linux2 input and output
"""
ENCODERS_OUTPUT = """
Encoders:
 V..... libx264         H.264 / AVC
 A....D aac             AAC
"""


def _pulse_payload(*, microphone_count: int = 1) -> str:
    sources = [
        {
            "name": f"private-source-{index}",
            "description": f"Private Microphone {index}",
            "sample_specification": "s16le 2ch 48000Hz",
            "monitor_source": "",
            "properties": {"media.class": "Audio/Source", "device.class": "sound"},
        }
        for index in range(microphone_count)
    ]
    sources.append(
        {
            "name": "private-monitor",
            "description": "Private Monitor",
            "sample_specification": "s32le 2ch 48000Hz",
            "monitor_source": "private-sink",
            "properties": {"media.class": "Audio/Sink", "device.class": "monitor"},
        }
    )
    return json.dumps(sources)


def _create_video_fixture(tmp_path: Path, physical_count: int) -> tuple[Path, Path, Path]:
    video_root = tmp_path / "dev"
    stable_root = video_root / "v4l" / "by-id"
    sys_root = tmp_path / "sys" / "class" / "video4linux"
    stable_root.mkdir(parents=True)
    sys_root.mkdir(parents=True)
    for index in range(physical_count):
        for function_index in range(2):
            node_number = index * 2 + function_index
            node = video_root / f"video{node_number}"
            node.touch()
            link = stable_root / f"private-device-{index}-video-index{function_index}"
            link.symlink_to(node)
            label_root = sys_root / node.name
            label_root.mkdir()
            (label_root / "name").write_text("Repeated Camera\n", encoding="utf-8")
    return video_root, stable_root, sys_root


def _linux_selection(camera_count: int = 2) -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            MediaDevice(
                "video",
                f"Private Camera {index}",
                "v4l2-pulse",
                f"linux:v4l2:private-{index}",
                f"/dev/v4l/by-id/private-camera-{index}-video-index0",
            ),
            VideoMode(
                1920 if index % 2 else 1280,
                1080 if index % 2 else 720,
                30,
                codec="mjpeg" if index % 2 else None,
                pixel_format=None if index % 2 else "yuyv422",
            ),
        )
        for index in range(1, camera_count + 1)
    )
    microphone = MicrophoneInput(
        MediaDevice(
            "audio",
            "Private Microphone",
            "v4l2-pulse",
            "linux:pulse:private",
            "private-pulse-source",
        ),
        AudioMode(2, 32, 48000),
    )
    return PhysicalInputSelection(cameras, microphone)


def _failed_snapshot(*diagnostic: str) -> PreviewSnapshot:
    return PreviewSnapshot(
        running=False,
        process_id=None,
        published_frames=0,
        replaced_frames=0,
        slot_depth=0,
        reader_alive=False,
        stderr_reader_alive=False,
        frame_observer_alive=False,
        last_returncode=1,
        error="FFmpeg stopped during the device check.",
        stderr_tail=diagnostic,
    )


def _linux_runner(
    pulse_output: str,
    *,
    default_source: str = "private-source-0",
):
    def runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        assert timeout_seconds > 0
        command = tuple(arguments)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in command:
            return CommandResult(0, "Input:\n  file\nOutput:\n  file", "")
        if "lavfi" in command:
            return CommandResult(0, "", "")
        if command[-1] == "info":
            return CommandResult(0, "Server available", "")
        if command[-2:] == ("list", "sources"):
            return CommandResult(0, pulse_output, "")
        if command[-1] == "get-default-source":
            return CommandResult(0, default_source, "")
        raise AssertionError(f"Unexpected command: {command}")

    return runner


def test_v4l2_enumeration_prefers_stable_primary_links_and_is_uncapped(tmp_path: Path) -> None:
    video_root, stable_root, sys_root = _create_video_fixture(tmp_path, 6)

    devices = enumerate_v4l2_devices(
        video_root=video_root,
        stable_link_root=stable_root,
        sys_class_root=sys_root,
    )

    assert len(devices) == 6
    assert all(device.kind == "video" for device in devices)
    assert all(device.selector.endswith("video-index0") for device in devices)
    assert len({device.stable_id for device in devices}) == 6
    assert all(device.stable_id.startswith("linux:v4l2:") for device in devices)
    assert [device.duplicate_index for device in devices] == list(range(6))


def test_v4l2_enumeration_falls_back_to_uncapped_raw_nodes_and_handles_empty(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "dev"
    video_root.mkdir()
    for index in range(7):
        (video_root / f"video{index}").touch()

    devices = enumerate_v4l2_devices(
        video_root=video_root,
        stable_link_root=tmp_path / "missing-links",
        sys_class_root=tmp_path / "missing-sys",
    )

    assert len(devices) == 7
    assert (
        enumerate_v4l2_devices(
            video_root=tmp_path / "missing-dev",
            stable_link_root=tmp_path / "missing-links",
            sys_class_root=tmp_path / "missing-sys",
        )
        == ()
    )


def test_pulse_parser_filters_monitors_deduplicates_and_types_modes() -> None:
    payload = json.loads(_pulse_payload(microphone_count=2))
    payload.append(payload[0])
    payload.append(
        {
            "name": "older-pulse-source",
            "description": "Packed Microphone",
            "sample_specification": "s24-32le 1ch 44100Hz",
            "monitor_source": "4294967295",
            "properties": {"media.class": "Audio/Source", "device.class": "sound"},
        }
    )

    sources = parse_pulse_sources(json.dumps(payload))

    assert len(sources) == 3
    assert all(source.device.kind == "audio" for source in sources)
    assert all(source.device.stable_id.startswith("linux:pulse:") for source in sources)
    assert [source.mode.channels for source in sources] == [2, 2, 1]
    assert [source.mode.bits_per_sample for source in sources] == [16, 16, 32]
    assert [source.mode.sample_rate_hz for source in sources] == [48000, 48000, 44100]
    assert "private-source" not in repr([source.device.stable_id for source in sources])


def test_linux_backend_puts_system_default_microphone_first(tmp_path: Path) -> None:
    backend = LinuxMediaBackend(
        video_root=tmp_path / "dev",
        stable_link_root=tmp_path / "links",
        sys_class_root=tmp_path / "sys",
        pactl_path=Path("pactl"),
    )

    devices = backend.enumerate_devices(
        Path("ffmpeg"),
        runner=_linux_runner(
            _pulse_payload(microphone_count=3),
            default_source="private-source-2",
        ),
    )

    assert devices[0].selector == "private-source-2"
    assert devices[0].is_system_default
    assert not any(device.is_system_default for device in devices[1:])


@pytest.mark.parametrize(
    "payload",
    ["not-json", "{}", "[null]", '[{"name":"source"}]'],
)
def test_pulse_parser_rejects_malformed_metadata(payload: str) -> None:
    with pytest.raises(MediaModeError, match="malformed source metadata"):
        parse_pulse_sources(payload)


def test_linux_diagnostic_is_platform_ready_and_serializes_counts_without_identities(
    tmp_path: Path,
) -> None:
    video_root, stable_root, sys_root = _create_video_fixture(tmp_path, 6)
    pulse_output = _pulse_payload(microphone_count=5)
    backend = LinuxMediaBackend(
        video_root=video_root,
        stable_link_root=stable_root,
        sys_class_root=sys_root,
        pactl_path=Path("pactl"),
    )

    report = backend.capability_diagnostic(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        include_devices=True,
        runner=_linux_runner(pulse_output),
        timeout_seconds=9,
    )
    serialized = report.to_dict()

    assert report.ready
    assert serialized["device_counts"] == {"video": 6, "audio": 5}
    assert "private-device" not in repr(serialized)
    assert "private-source" not in repr(serialized)
    assert "Private Microphone" not in repr(serialized)


def test_linux_audio_mode_probe_uses_transient_enumeration_catalog(tmp_path: Path) -> None:
    backend = LinuxMediaBackend(
        video_root=tmp_path / "dev",
        stable_link_root=tmp_path / "links",
        sys_class_root=tmp_path / "sys",
        pactl_path=Path("pactl"),
    )
    devices = backend.enumerate_devices(
        Path("ffmpeg"),
        runner=_linux_runner(_pulse_payload()),
    )

    catalog = backend.probe_modes(Path("ffmpeg"), devices[0])

    assert catalog.device.capability_state is DeviceCapabilityState.MODES_AVAILABLE
    assert catalog.audio_modes[0].sample_rate_hz == 48000


@pytest.mark.parametrize(
    "purpose",
    [
        CaptureInputPurpose.DEVICE_CHECK,
        CaptureInputPurpose.SYNCHRONIZATION,
        CaptureInputPurpose.CAPACITY_CHECK,
        CaptureInputPurpose.RECORDING,
    ],
)
def test_linux_backend_builds_explicit_v4l2_and_pulse_inputs(
    purpose: CaptureInputPurpose,
) -> None:
    backend = LinuxMediaBackend(pactl_path=Path("pactl"))
    selection = _linux_selection()

    compressed = backend.input_arguments(selection.cameras[0], purpose=purpose)
    raw = backend.input_arguments(selection.cameras[1], purpose=purpose)
    microphone = backend.input_arguments(selection.microphone, purpose=purpose)

    expected_camera_timestamp = (
        ("-timestamps", "abs") if purpose is CaptureInputPurpose.RECORDING else ()
    )
    expected_audio_timestamp = (
        ("-wallclock", "1") if purpose is CaptureInputPurpose.RECORDING else ()
    )
    assert compressed == (
        "-thread_queue_size",
        "512",
        "-f",
        "v4l2",
        "-video_size",
        "1920x1080",
        "-framerate",
        "30",
        "-input_format",
        "mjpeg",
        *expected_camera_timestamp,
        "-i",
        "/dev/v4l/by-id/private-camera-1-video-index0",
    )
    assert raw[-(6 + len(expected_camera_timestamp)) :] == (
        "-framerate",
        "30",
        "-input_format",
        "yuyv422",
        *expected_camera_timestamp,
        "-i",
        "/dev/v4l/by-id/private-camera-2-video-index0",
    )
    assert microphone == (
        "-thread_queue_size",
        "512",
        "-f",
        "pulse",
        "-sample_rate",
        "48000",
        "-channels",
        "2",
        *expected_audio_timestamp,
        "-i",
        "private-pulse-source",
    )


def test_linux_preview_and_capacity_include_all_four_cameras_without_output_media() -> None:
    backend = LinuxMediaBackend(pactl_path=Path("pactl"))
    selection = _linux_selection(camera_count=4)

    router = MediaInputRouter(backend)
    preview = build_physical_preview_command(Path("ffmpeg"), selection, router=router)
    capacity = build_physical_capacity_check_command(
        Path("ffmpeg"),
        selection,
        "libx264",
        router=router,
    )

    for command in (preview, capacity):
        for camera in selection.cameras:
            assert command.count(camera.device.selector) == 1
        assert command.count(selection.microphone.device.selector) == 1
        assert not any(argument.endswith((".mkv", ".mp4", ".wav")) for argument in command)
        assert "xstack=inputs=4" in " ".join(command)
        assert "overlay=x=" not in " ".join(command)
    assert preview[-1] == "pipe:1"
    assert "-f" in capacity and "null" in capacity
    assert capacity[-1] == "pipe:1"


def test_linux_recording_includes_every_selected_camera_and_microphone(tmp_path: Path) -> None:
    backend = LinuxMediaBackend(pactl_path=Path("pactl"))
    selection = _linux_selection(camera_count=4)
    source_master = tmp_path / "source_grid.mkv"

    command = build_physical_recording_command(
        Path("ffmpeg"),
        PhysicalRecordingSetup.from_selection(selection),
        source_master,
        "libx264",
        router=MediaInputRouter(backend),
    )

    for camera in selection.cameras:
        assert command.count(camera.device.selector) == 1
    assert command.count(selection.microphone.device.selector) == 1
    assert str(source_master) in command
    assert command[-1] == "pipe:1"


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        (
            "Cannot open video device /dev/v4l/by-id/private-camera-2-video-index0: "
            "Device or resource busy",
            "Camera 2 is busy",
        ),
        (
            "Cannot open video device /dev/v4l/by-id/private-camera-1-video-index0: "
            "Permission denied",
            "Linux denied access to Camera 1",
        ),
        (
            "private-pulse-source: Input/output error; pa_context_connect() failed: "
            "Connection refused",
            "PipeWire/Pulse audio service is unavailable",
        ),
    ],
)
def test_linux_failures_are_attributed_without_exposing_endpoint_identity(
    diagnostic: str,
    expected: str,
) -> None:
    selection = _linux_selection()

    message = physical_failure_message(_failed_snapshot(diagnostic), selection)

    assert message is not None
    assert expected in message
    assert "Private Camera" not in message
    assert "private-camera" not in message
    assert "Private Microphone" not in message
    assert "private-pulse-source" not in message


def test_linux_diagnostic_redaction_preserves_only_safe_input_roles() -> None:
    selection = _linux_selection()
    backend = LinuxMediaBackend(pactl_path=Path("pactl"))

    redacted = backend.redact_diagnostic(
        "Private Camera 2 linux:v4l2:private-2 "
        "/dev/v4l/by-id/private-camera-2-video-index0 and "
        "Private Microphone linux:pulse:private private-pulse-source",
        selection,
    )

    assert "private" not in redacted.casefold()
    assert "[camera 2]" in redacted.casefold()
    assert "[selected microphone]" in redacted.casefold()


def test_v4l2_mode_payload_is_typed_deduplicated_and_strict() -> None:
    payload = json.dumps(
        [
            {"width": 1920, "height": 1080, "fps": 30.0, "codec": "mjpeg", "pixel_format": None},
            {"width": 1920, "height": 1080, "fps": 30.0, "codec": "mjpeg", "pixel_format": None},
            {"width": 1280, "height": 720, "fps": 60, "codec": None, "pixel_format": "yuyv422"},
        ]
    )

    modes = parse_v4l2_mode_payload(payload)

    assert len(modes) == 2
    assert modes[0].codec == "mjpeg"
    assert modes[1].pixel_format == "yuyv422"
    with pytest.raises(MediaModeError, match="malformed capability metadata"):
        parse_v4l2_mode_payload('[{"width":true}]')
    with pytest.raises(MediaModeError, match="malformed capability metadata"):
        parse_v4l2_mode_payload(
            '[{"width":1,"height":1,"fps":NaN,"codec":"mjpeg","pixel_format":null}]'
        )


def test_v4l2_mode_probe_is_bounded_and_maps_permission_failures() -> None:
    device = MediaDevice(
        "video",
        "Camera",
        "v4l2-pulse",
        "linux:v4l2:fixture",
        "/dev/video-fixture",
    )
    backend = LinuxMediaBackend(pactl_path=Path("pactl"))

    def successful_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        assert arguments[1:3] == ("-m", "gazecut.media.v4l2_probe")
        assert timeout_seconds == 7
        return CommandResult(
            0,
            '[{"width":1280,"height":720,"fps":30,"codec":"mjpeg","pixel_format":null}]',
            "",
        )

    catalog = backend.probe_modes(
        Path("ffmpeg"),
        device,
        runner=successful_runner,
        timeout_seconds=7,
    )
    assert catalog.video_modes[0].fps == 30

    def denied_runner(_arguments: Sequence[str], _timeout: float) -> CommandResult:
        return CommandResult(1, "", "Permission was denied")

    with pytest.raises(MediaModeError, match="Permission was denied"):
        backend.probe_modes(Path("ffmpeg"), device, runner=denied_runner)

    def timeout_runner(_arguments: Sequence[str], timeout: float) -> CommandResult:
        raise subprocess.TimeoutExpired("probe", timeout)

    with pytest.raises(MediaModeError, match="timed out"):
        backend.probe_modes(Path("ffmpeg"), device, runner=timeout_runner)


@pytest.mark.parametrize(
    ("runner", "message"),
    [
        (
            lambda _arguments, _timeout: CommandResult(1, "", "Connection refused"),
            "service is unavailable",
        ),
        (
            lambda _arguments, _timeout: CommandResult(1, "", "Permission denied"),
            "Permission was denied",
        ),
        (
            lambda _arguments, timeout: (_ for _ in ()).throw(
                subprocess.TimeoutExpired("pactl", timeout)
            ),
            "did not respond in time",
        ),
    ],
)
def test_pulse_enumeration_maps_service_permission_and_timeout_failures(
    tmp_path: Path,
    runner,
    message: str,
) -> None:
    backend = LinuxMediaBackend(
        video_root=tmp_path / "dev",
        stable_link_root=tmp_path / "links",
        sys_class_root=tmp_path / "sys",
        pactl_path=Path("pactl"),
    )

    with pytest.raises(MediaModeError, match=message):
        backend.enumerate_devices(Path("ffmpeg"), runner=runner, timeout_seconds=3)


def test_pulse_enumeration_reports_missing_utility(tmp_path: Path) -> None:
    backend = LinuxMediaBackend(
        video_root=tmp_path / "dev",
        stable_link_root=tmp_path / "links",
        sys_class_root=tmp_path / "sys",
        pactl_path=None,
    )

    with pytest.raises(MediaModeError, match="pactl utility is unavailable"):
        backend.enumerate_devices(Path("ffmpeg"))


def test_v4l2_ioctl_decoder_emits_exact_discrete_modes() -> None:
    def fake_ioctl(
        _descriptor: int,
        request: int,
        buffer: bytearray,
        _mutate: bool,
    ) -> None:
        index = struct.unpack_from("=I", buffer, 0)[0]
        if request == 0xC0405602:
            if index > 1:
                raise OSError(errno.EINVAL, "complete")
            fourcc = b"MJPG" if index == 0 else b"YUYV"
            struct.pack_into("=I", buffer, 8, 1 if index == 0 else 0)
            buffer[44:48] = fourcc
            return
        if request == 0xC02C564A:
            if index > 0:
                raise OSError(errno.EINVAL, "complete")
            struct.pack_into("=III", buffer, 8, 1, 1280, 720)
            return
        if request == 0xC034564B:
            if index > 0:
                raise OSError(errno.EINVAL, "complete")
            struct.pack_into("=III", buffer, 16, 1, 1, 30)
            return
        raise AssertionError(f"Unexpected ioctl request: {request}")

    modes = _enumerate_from_descriptor(7, ioctl=fake_ioctl)

    assert len(modes) == 2
    assert modes[0].codec == "mjpeg"
    assert modes[0].fps == 30
    assert modes[1].pixel_format == "yuyv422"
