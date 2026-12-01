from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from physical_command_golden import GOLDEN_COMMANDS

from gazecut.media.backend import CaptureInputPurpose, MediaInputRouter
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.linux_media import LinuxMediaBackend
from gazecut.media.physical import (
    build_physical_capacity_check_command,
    build_physical_preview_command,
    build_physical_recording_command,
)
from gazecut.media.windows_media import DirectShowDevice, WindowsMediaBackend
from gazecut.phone_camera import (
    CAMERA_LINK_PROTOCOL_VERSION,
    DISCONNECT_FAILURE_MESSAGE,
    LISTENER_FAILURE_MESSAGE,
    PHONE_CAMERA_BACKEND_NAME,
    PHONE_CAMERA_PROFILES,
    RELIABLE_720P30,
    STREAM_FAILURE_MESSAGE,
    PhoneCameraError,
    PhoneCameraProofSnapshot,
    PhoneCameraProofState,
    PhoneCameraProvider,
    PhoneCameraRecordingRelay,
    PhoneCameraSession,
    PhoneCameraState,
)
from gazecut.physical_setup import PhysicalRecordingSetup

EXPECTED_PHONE_INPUT = (
    "-thread_queue_size",
    "512",
    "-probesize",
    "500000",
    "-analyzeduration",
    "500000",
    "-fflags",
    "+nobuffer",
    "-flags",
    "low_delay",
    "-listen",
    "1",
    "-i",
    "rtmp://127.0.0.1:41931/live/gazecut",
)
EXPECTED_PHONE_RECORDING_PREFIX = (
    "-thread_queue_size",
    "512",
    "-f",
    "nut",
    "-itsoffset",
)
EXPECTED_PHONE_RECORDING_SUFFIX = (
    "-listen",
    "1",
    "-i",
    "tcp://127.0.0.1:41932",
)
EXPECTED_PHONE_WALLCLOCK_RECORDING_INPUT = (
    "-thread_queue_size",
    "512",
    "-f",
    "nut",
    "-listen",
    "1",
    "-i",
    "tcp://127.0.0.1:41932",
)
ENDPOINT_FRAGMENTS = ("rtmp://", "tcp://", "127.0.0.1", "41931", "41932", "live/gazecut")


def _assert_phone_recording_input(arguments: tuple[str, ...]) -> None:
    """The recording input is the relay's loopback NUT bridge in the webcam clock domain."""
    prefix_length = len(EXPECTED_PHONE_RECORDING_PREFIX)
    assert arguments[:prefix_length] == EXPECTED_PHONE_RECORDING_PREFIX
    assert arguments[prefix_length + 1 :] == EXPECTED_PHONE_RECORDING_SUFFIX
    domain_shift = float(arguments[prefix_length])
    assert abs(domain_shift - (time.monotonic() - time.time())) < 5.0


def _dshow_camera(index: int) -> CameraInput:
    return CameraInput(
        DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", index - 1),
        VideoMode(1920, 1080, 30, codec="mjpeg"),
    )


def _dshow_microphone() -> MicrophoneInput:
    return MicrophoneInput(
        DirectShowDevice("audio", "Desk Microphone", "@mic", 0),
        AudioMode(2, 16, 48000),
    )


def _provider(calibration_identity: str | None = None) -> PhoneCameraProvider:
    return PhoneCameraProvider(
        PhoneCameraSession(),
        calibration_identity=calibration_identity,
    )


def _mixed_selection(
    provider: PhoneCameraProvider,
    *,
    local_camera_count: int = 1,
) -> PhysicalInputSelection:
    cameras = (
        *(_dshow_camera(index) for index in range(1, local_camera_count + 1)),
        provider.camera_input(),
    )
    return PhysicalInputSelection(cameras, _dshow_microphone())


def _mixed_router(provider: PhoneCameraProvider) -> MediaInputRouter:
    return MediaInputRouter(
        WindowsMediaBackend(),
        {PHONE_CAMERA_BACKEND_NAME: provider},
    )


def _contiguous_occurrences(command: tuple[str, ...], segment: tuple[str, ...]) -> int:
    return sum(
        command[index : index + len(segment)] == segment
        for index in range(len(command) - len(segment) + 1)
    )


def _filter_graph(command: tuple[str, ...]) -> str:
    assert command.count("-filter_complex") == 1
    return command[command.index("-filter_complex") + 1]


def test_unknown_protocol_version_fails_closed_with_actionable_message() -> None:
    with pytest.raises(PhoneCameraError) as error:
        PhoneCameraSession(protocol_version=CAMERA_LINK_PROTOCOL_VERSION + 1)

    message = str(error.value)
    assert f"protocol version {CAMERA_LINK_PROTOCOL_VERSION + 1}" in message
    assert "Update GazeCut and GazeCut Camera together" in message


def test_unavailable_profile_fails_closed_and_1080p_is_still_held() -> None:
    assert set(PHONE_CAMERA_PROFILES) == {RELIABLE_720P30.profile_id}
    with pytest.raises(PhoneCameraError, match="'quality-1080p30' is not available"):
        PhoneCameraSession(profile_id="quality-1080p30")


def test_session_lifecycle_transitions_are_validated() -> None:
    session = PhoneCameraSession()
    assert session.state is PhoneCameraState.READY

    session.mark_streaming()
    assert session.state is PhoneCameraState.STREAMING
    with pytest.raises(PhoneCameraError, match="cannot start streaming"):
        session.mark_streaming()

    session.close()
    session.close()
    assert session.state is PhoneCameraState.CLOSED
    with pytest.raises(PhoneCameraError, match="cannot start streaming"):
        session.mark_streaming()


def test_each_session_gets_a_fresh_camera_link_pseudonym() -> None:
    first = PhoneCameraSession()
    second = PhoneCameraSession()

    assert first.session_pseudonym.startswith(f"{PHONE_CAMERA_BACKEND_NAME}:")
    assert first.session_pseudonym != second.session_pseudonym


def test_session_and_camera_input_render_without_endpoint_identity() -> None:
    provider = _provider()

    rendered = f"{provider.session!r} {provider.camera_input()!r}"

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in rendered
    assert "endpoint=camera-link-loopback" in repr(provider.session)
    assert RELIABLE_720P30.profile_id in repr(provider.session)


def test_camera_input_is_a_transient_pseudonymous_720p30_h264_device() -> None:
    provider = _provider()

    camera = provider.camera_input()

    assert camera.device.kind == "video"
    assert camera.device.display_label == "GazeCut Camera"
    assert camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME
    assert camera.device.stable_id == provider.session.session_pseudonym
    assert camera.device.input_reference is None
    assert camera.mode == VideoMode(1280, 720, 30, codec="h264")


def _proof_snapshot(
    *,
    width: int,
    height: int,
    codec: str = "h264",
    frame_rate: float = 30.0,
    has_audio: bool = False,
    frames: int = 15,
) -> PhoneCameraProofSnapshot:
    return PhoneCameraProofSnapshot(
        state=PhoneCameraProofState.RECEIVING,
        frames_received=frames,
        input_codec=codec,
        input_width=width,
        input_height=height,
        input_frame_rate=frame_rate,
        input_has_audio=has_audio,
        first_frame_seconds=0.5,
    )


def test_proves_profile_accepts_landscape_and_portrait_dims() -> None:
    profile = RELIABLE_720P30
    landscape = _proof_snapshot(width=1280, height=720)
    portrait = _proof_snapshot(width=720, height=1280)
    wrong_res = _proof_snapshot(width=1920, height=1080)
    too_few = _proof_snapshot(width=1280, height=720, frames=5)

    assert landscape.proves_profile(profile)
    assert portrait.proves_profile(profile)
    assert not wrong_res.proves_profile(profile)
    assert not too_few.proves_profile(profile)


def test_mismatch_reason_does_not_flag_portrait_frame() -> None:
    profile = RELIABLE_720P30
    portrait = _proof_snapshot(width=720, height=1280)
    wrong_res = _proof_snapshot(width=640, height=480)
    has_audio = _proof_snapshot(width=1280, height=720, has_audio=True)
    wrong_codec = _proof_snapshot(width=1280, height=720, codec="hevc")

    assert portrait.mismatch_reason(profile) is None
    assert wrong_res.mismatch_reason(profile) is not None
    assert "portrait" in (wrong_res.mismatch_reason(profile) or "")
    assert has_audio.mismatch_reason(profile) is not None
    assert wrong_codec.mismatch_reason(profile) is not None


def test_provider_portrait_dims_flow_into_camera_input() -> None:
    session = PhoneCameraSession()
    provider = PhoneCameraProvider(session, proven_width=720, proven_height=1280)
    camera = provider.camera_input()
    assert camera.mode == VideoMode(720, 1280, 30, codec="h264")


def test_provider_defaults_to_profile_dims_when_no_proven_dims() -> None:
    provider = _provider()
    camera = provider.camera_input()
    assert camera.mode == VideoMode(1280, 720, 30, codec="h264")


def test_fresh_phone_sessions_share_only_an_installation_scoped_calibration_identity() -> None:
    installation_identity = "a" * 64
    first = _provider(installation_identity)
    second = _provider(installation_identity)
    other_installation = _provider("b" * 64)
    first_setup = PhysicalRecordingSetup.from_selection(_mixed_selection(first))
    second_setup = PhysicalRecordingSetup.from_selection(_mixed_selection(second))
    other_setup = PhysicalRecordingSetup.from_selection(_mixed_selection(other_installation))

    assert first.session.session_pseudonym != second.session.session_pseudonym
    assert first.camera_input().device.stable_id != second.camera_input().device.stable_id
    assert first_setup.setup_key != second_setup.setup_key
    assert first_setup.calibration_compatibility_key == (second_setup.calibration_compatibility_key)
    assert first_setup.calibration_compatibility_key != (other_setup.calibration_compatibility_key)
    assert installation_identity not in repr(first.camera_input())
    assert installation_identity not in json.dumps(
        {
            "cameras": first_setup.manifest_cameras(),
            "audio": first_setup.manifest_audio(),
            "setup_key": first_setup.setup_key,
            "calibration_key": first_setup.calibration_compatibility_key,
        }
    )


def test_input_arguments_are_the_w3_listener_shape_for_every_purpose() -> None:
    provider = _provider()
    camera = provider.camera_input()

    for purpose in CaptureInputPurpose:
        arguments = provider.input_arguments(camera, purpose=purpose)
        if purpose is CaptureInputPurpose.RECORDING:
            _assert_phone_recording_input(arguments)
        else:
            assert arguments == EXPECTED_PHONE_INPUT


def test_linux_router_keeps_phone_recording_packets_in_the_host_wallclock_domain() -> None:
    provider = _provider()
    router = MediaInputRouter(
        LinuxMediaBackend(),
        {PHONE_CAMERA_BACKEND_NAME: provider},
    )

    arguments = router.input_arguments(
        provider.camera_input(),
        purpose=CaptureInputPurpose.RECORDING,
    )

    assert arguments == EXPECTED_PHONE_WALLCLOCK_RECORDING_INPUT
    assert "-itsoffset" not in arguments


def test_linux_mixed_recording_does_not_shift_phone_wallclock_twice() -> None:
    provider = _provider()
    router = MediaInputRouter(
        LinuxMediaBackend(),
        {PHONE_CAMERA_BACKEND_NAME: provider},
    )
    selection = PhysicalInputSelection(
        (
            CameraInput(
                MediaDevice(
                    "video",
                    "Linux Camera",
                    "v4l2-pulse",
                    "/dev/video-test",
                    "linux-camera",
                ),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
            provider.camera_input(),
        ),
        MicrophoneInput(
            MediaDevice(
                "audio",
                "Linux Microphone",
                "v4l2-pulse",
                "pulse-test",
                "linux-microphone",
            ),
            AudioMode(1, 16, 48000),
        ),
    )

    command = build_physical_recording_command(
        Path("ffmpeg"),
        PhysicalRecordingSetup.from_selection(selection),
        Path("source_grid.mkv"),
        "libx264",
        router=router,
    )

    assert _contiguous_occurrences(command, EXPECTED_PHONE_WALLCLOCK_RECORDING_INPUT) == 1
    assert "-itsoffset" not in command
    assert command.count("-isync") == 2


def test_provider_rejects_audio_foreign_and_second_phone_inputs() -> None:
    provider = _provider()
    second_phone_camera = CameraInput(
        MediaDevice("video", "GazeCut Camera", PHONE_CAMERA_BACKEND_NAME, "camera-link:other"),
        VideoMode(1280, 720, 30, codec="h264"),
    )

    with pytest.raises(PhoneCameraError, match="never supplies audio"):
        provider.input_arguments(_dshow_microphone(), purpose=CaptureInputPurpose.DEVICE_CHECK)
    with pytest.raises(PhoneCameraError, match="another backend"):
        provider.input_arguments(_dshow_camera(1), purpose=CaptureInputPurpose.DEVICE_CHECK)
    with pytest.raises(PhoneCameraError, match="Only one phone camera"):
        provider.input_arguments(second_phone_camera, purpose=CaptureInputPurpose.DEVICE_CHECK)


def test_an_ended_session_refuses_argument_generation() -> None:
    provider = _provider()
    camera = provider.camera_input()
    provider.session.close()

    with pytest.raises(PhoneCameraError, match="fresh phone connection"):
        provider.input_arguments(camera, purpose=CaptureInputPurpose.RECORDING)


def test_router_validates_mixed_selection_and_keeps_microphone_on_host() -> None:
    provider = _provider()
    router = _mixed_router(provider)

    router.validate_selection(_mixed_selection(provider))

    assert router.provider_names == ("directshow", PHONE_CAMERA_BACKEND_NAME)
    assert router.grid_backend_name == "directshow"


def test_router_redaction_removes_phone_endpoint_and_local_identities() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider)

    redacted = router.redact_diagnostic(
        "rtmp://127.0.0.1:41931/live/gazecut: I/O error after video=Camera 1 opened",
        selection,
    )

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in redacted
    assert "Camera 1" not in redacted
    assert "[phone camera link]" in redacted
    assert "[local endpoint]" in redacted


def test_router_redaction_removes_a_bare_loopback_address() -> None:
    provider = _provider()
    router = _mixed_router(provider)

    redacted = router.redact_diagnostic(
        "Connection to 127.0.0.1 failed", _mixed_selection(provider)
    )

    assert "127.0.0.1" not in redacted


def test_failure_attribution_classifies_phone_diagnostics_identity_safely() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider)
    all_local = PhysicalInputSelection((_dshow_camera(1),), _dshow_microphone())

    disconnect = router.failure_message(
        "rtmp://127.0.0.1:41931/live/gazecut: Connection reset by peer", selection
    )
    listener = router.failure_message(
        "rtmp://127.0.0.1:41931/live/gazecut: Address already in use", selection
    )
    stream = router.failure_message("[flv @ 0x1] invalid stream header", selection)
    local_camera = router.failure_message("video=Camera 1: Error opening input", selection)

    assert disconnect == DISCONNECT_FAILURE_MESSAGE
    assert listener == LISTENER_FAILURE_MESSAGE
    assert stream == STREAM_FAILURE_MESSAGE
    assert local_camera is not None and "Camera 1" in local_camera
    assert router.failure_message("no attribution possible", selection) is None
    assert provider.failure_message("rtmp connection reset", all_local) is None
    for message in (disconnect, listener, stream):
        assert message is not None
        for fragment in ENDPOINT_FRAGMENTS:
            assert fragment not in message


def test_mixed_commands_keep_the_accepted_windows_canvas_and_one_process() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider)
    setup = PhysicalRecordingSetup.from_selection(selection)

    commands = {
        "preview_device_check": build_physical_preview_command(
            Path("ffmpeg"), selection, router=router
        ),
        "preview_synchronization": build_physical_preview_command(
            Path("ffmpeg"),
            selection,
            router=router,
            purpose=CaptureInputPurpose.SYNCHRONIZATION,
        ),
        "capacity_check": build_physical_capacity_check_command(
            Path("ffmpeg"), selection, "libx264", router=router
        ),
        "recording": build_physical_recording_command(
            Path("ffmpeg"), setup, Path("source_grid.mkv"), "libx264", router=router
        ),
    }

    for label, command in commands.items():
        if label == "recording":
            assert _contiguous_occurrences(command, EXPECTED_PHONE_RECORDING_PREFIX) == 1, label
            start = next(
                index
                for index in range(len(command))
                if command[index : index + len(EXPECTED_PHONE_RECORDING_PREFIX)]
                == EXPECTED_PHONE_RECORDING_PREFIX
            )
            _assert_phone_recording_input(
                command[start : start + len(EXPECTED_PHONE_RECORDING_PREFIX) + 5]
            )
        else:
            assert _contiguous_occurrences(command, EXPECTED_PHONE_INPUT) == 1, label
        assert "-i" in command and "video=Camera 1" in command, label
        graph = _filter_graph(command)
        assert "grid_canvas" in graph, label
        assert "xstack" not in graph, label
        if label == "capacity_check":
            assert "format=bgr24,realtime[preview]" in graph
            graph = graph.replace(
                "format=bgr24,realtime[preview]",
                "format=bgr24[preview]",
            )
        if label == "recording":
            from gazecut.media.physical import _MICROPHONE_PEAK_FILTER

            assert f",{_MICROPHONE_PEAK_FILTER}[audio]" in graph
            graph = graph.replace(f",{_MICROPHONE_PEAK_FILTER}[audio]", "[audio]")
        if "Peak_level" in graph:
            assert "Peak_level:direct=1:file=" in graph
            graph = graph.replace("Peak_level:direct=1:file=", "Peak_level:file=")
        if label in ("preview_device_check", "capacity_check"):
            assert "asettb=1/sr,ashowinfo@raw_audio,aresample=" in graph, label
            graph = graph.replace("asettb=1/sr,ashowinfo@raw_audio,", "")
        assert graph == _filter_graph(GOLDEN_COMMANDS[f"windows/2/{label}"]), label


def test_phone_plus_three_local_cameras_fits_the_four_camera_model() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider, local_camera_count=3)

    router.validate_selection(selection)
    for camera in selection.cameras:
        assert router.input_arguments(camera, purpose=CaptureInputPurpose.RECORDING)

    with pytest.raises(ValueError, match="between one and four cameras"):
        _mixed_selection(provider, local_camera_count=4)


def test_recording_setup_and_manifests_carry_no_phone_endpoint() -> None:
    provider = _provider()
    setup = PhysicalRecordingSetup.from_selection(_mixed_selection(provider))

    rendered = json.dumps(
        {
            "cameras": setup.manifest_cameras(),
            "audio": setup.manifest_audio(),
            "setup_key": setup.setup_key,
            "calibration_key": setup.calibration_compatibility_key,
        }
    )

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in rendered


def test_router_redaction_removes_relay_bridge_identities() -> None:
    provider = _provider()
    router = _mixed_router(provider)

    redacted = router.redact_diagnostic(
        "tcp://127.0.0.1:41932: Connection refused while opening the bridge",
        _mixed_selection(provider),
    )

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in redacted
    assert "[phone camera link]" in redacted


def test_failure_attribution_covers_the_relay_bridge_input() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider)

    disconnect = router.failure_message(
        "tcp://127.0.0.1:41932: Connection reset by peer", selection
    )

    assert disconnect == DISCONNECT_FAILURE_MESSAGE


def test_recording_relay_fails_closed_without_a_launchable_binary(tmp_path: Path) -> None:
    provider = _provider()

    with pytest.raises(PhoneCameraError) as error:
        provider.begin_recording_capture(tmp_path / "missing-ffmpeg.exe")

    assert str(error.value) == LISTENER_FAILURE_MESSAGE
    provider.end_recording_capture()  # never raises after a failed start


def test_recording_relay_refuses_an_ended_session(tmp_path: Path) -> None:
    provider = _provider()
    provider.session.close()

    with pytest.raises(PhoneCameraError, match="fresh phone connection"):
        provider.begin_recording_capture(tmp_path / "ffmpeg.exe")


def test_recording_relay_uses_connect_timeout_only_for_bridge_handshake(monkeypatch) -> None:
    events: list[tuple[str, object]] = []

    class FakeBridgeSocket:
        def settimeout(self, value: float | None) -> None:
            events.append(("settimeout", value))

        def sendall(self, data: bytes) -> None:
            events.append(("sendall", data))

        def close(self) -> None:
            events.append(("close", None))

    bridge = FakeBridgeSocket()

    def connect(address: tuple[str, int], *, timeout: float) -> FakeBridgeSocket:
        events.append(("connect", (address, timeout)))
        return bridge

    monkeypatch.setattr("gazecut.phone_camera.socket.create_connection", connect)
    relay = PhoneCameraRecordingRelay(Path("ffmpeg"), PhoneCameraSession())
    with relay._buffer_state:
        relay._buffer.extend(b"complete-nut-packet")
        relay._relay_ended = True

    relay._pump_sender()

    assert events == [
        ("connect", (("127.0.0.1", 41932), 0.25)),
        ("settimeout", None),
        ("sendall", b"complete-nut-packet"),
        ("close", None),
    ]


def test_router_forwards_recording_capture_lifecycle_and_rolls_back() -> None:
    provider = _provider()
    router = _mixed_router(provider)
    selection = _mixed_selection(provider)
    calls: list[str] = []
    provider.begin_recording_capture = lambda ffmpeg: calls.append(f"begin:{ffmpeg}")
    provider.end_recording_capture = lambda: calls.append("end")

    router.begin_recording_capture(selection, Path("ffmpeg"))
    router.end_recording_capture(selection)

    assert calls == ["begin:ffmpeg", "end"]
    calls.clear()

    host = router.host_backend
    host.begin_recording_capture = lambda ffmpeg: calls.append(f"host-begin:{ffmpeg}")
    host.end_recording_capture = lambda: calls.append("host-end")

    def failing_begin(ffmpeg: Path) -> None:
        calls.append(f"phone-begin:{ffmpeg}")
        raise PhoneCameraError("listener failed")

    provider.begin_recording_capture = failing_begin
    with pytest.raises(PhoneCameraError, match="listener failed"):
        router.begin_recording_capture(selection, Path("ffmpeg"))

    assert calls == ["host-begin:ffmpeg", "phone-begin:ffmpeg", "host-end"]
