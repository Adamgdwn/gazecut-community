import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from physical_command_golden import DEVNULL_TOKEN, GOLDEN_COMMANDS

from gazecut.capture_optimization import CaptureLoadAssessment, CaptureLoadLevel
from gazecut.media.backend import CaptureInputPurpose, MediaInputRouter
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.linux_media import LinuxMediaBackend
from gazecut.media.macos_media import MacMediaBackend
from gazecut.media.physical import (
    PHYSICAL_SOURCE_SPEC,
    PhysicalRecordingSession,
    _endpoint_redactor,
    _MicrophoneLevelTracker,
    assess_device_check,
    build_physical_capacity_check_command,
    build_physical_preview_command,
    build_physical_recording_command,
    physical_failure_message,
)
from gazecut.media.preview import (
    PreviewProcessError,
    PreviewSnapshot,
    PreviewSpec,
    SyntheticPreviewSession,
)
from gazecut.media.screen_capture import ScreenCaptureSource
from gazecut.media.windows_media import DirectShowDevice, WindowsMediaBackend
from gazecut.physical_setup import PhysicalRecordingSetup


def _selection() -> PhysicalInputSelection:
    cameras = (
        CameraInput(
            DirectShowDevice("video", "Front Camera", "@front", 0),
            VideoMode(1920, 1080, 30, codec="mjpeg"),
        ),
        CameraInput(
            DirectShowDevice("video", "Side Camera", "@side", 1),
            VideoMode(1280, 720, 30, pixel_format="yuyv422"),
        ),
    )
    microphone = MicrophoneInput(
        DirectShowDevice("audio", "Desk Microphone", "@mic", 2),
        AudioMode(2, 16, 48000),
    )
    return PhysicalInputSelection(cameras, microphone)


def _four_camera_selection() -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            MediaDevice(
                "video",
                f"Camera {index}",
                "fixture",
                f"camera-{index}",
                f"fixture:camera:{index}",
            ),
            VideoMode(1280, 720, 30, codec="mjpeg"),
        )
        for index in range(1, 5)
    )
    microphone = MicrophoneInput(
        MediaDevice(
            "audio",
            "Microphone",
            "fixture",
            "microphone",
            "fixture:microphone",
        ),
        AudioMode(2, 16, 48000),
    )
    return PhysicalInputSelection(cameras, microphone)


class _FixtureInputRouter:
    grid_backend_name = "fixture"

    def __init__(self) -> None:
        self.calls: list[tuple[str, CaptureInputPurpose]] = []
        self.validated_selections: list[PhysicalInputSelection] = []
        self.recording_lifecycle_events: list[str] = []

    def validate_selection(self, selection: PhysicalInputSelection) -> None:
        self.validated_selections.append(selection)

    def input_arguments(self, source, *, purpose: CaptureInputPurpose) -> tuple[str, ...]:
        self.calls.append((source.device.selector, purpose))
        return ("-f", "fixture", "-i", source.device.selector)

    def failure_message(self, diagnostic: str, selection: PhysicalInputSelection) -> str | None:
        return None

    def begin_recording_capture(
        self,
        selection: PhysicalInputSelection,
        ffmpeg: Path,
    ) -> None:
        assert selection
        assert ffmpeg
        self.recording_lifecycle_events.append("helpers-start")

    def end_recording_capture(self, selection: PhysicalInputSelection) -> None:
        assert selection
        self.recording_lifecycle_events.append("helpers-stop")


class _FixtureScreenBackend:
    name = "fixture-screen"

    def __init__(self) -> None:
        self.calls: list[tuple[ScreenCaptureSource, int]] = []
        self.ended_inputs = 0
        self.closed = 0
        self.failure_diagnostics: list[str] = []

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]:
        self.calls.append((source, fps))
        return ("-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30")

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        return value.replace(source.platform_reference, source.label)

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        del source
        self.failure_diagnostics.append(diagnostic)
        return "The selected display stopped safely."

    def end_recording_input(self) -> None:
        self.ended_inputs += 1

    def close(self) -> None:
        self.closed += 1


def _snapshot(
    *,
    published_frames: int,
    replaced_frames: int = 0,
    error: str | None = None,
    stderr_tail: tuple[str, ...] = (),
) -> PreviewSnapshot:
    return PreviewSnapshot(
        running=False,
        process_id=None,
        published_frames=published_frames,
        replaced_frames=replaced_frames,
        slot_depth=0,
        reader_alive=False,
        stderr_reader_alive=False,
        frame_observer_alive=False,
        last_returncode=0,
        error=error,
        stderr_tail=stderr_tail,
    )


def _recording_session(
    tmp_path: Path,
    router: _FixtureInputRouter,
) -> PhysicalRecordingSession:
    return PhysicalRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        PhysicalRecordingSetup.from_selection(_four_camera_selection()),
        source_master=tmp_path / "source.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
        router=router,
    )


def test_recording_session_wraps_process_in_provider_capture_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _FixtureInputRouter()

    def start_process(_session: SyntheticPreviewSession) -> None:
        router.recording_lifecycle_events.append("process-start")

    def stop_process(
        _session: SyntheticPreviewSession,
        *,
        graceful_timeout_seconds: float = 2.0,
        terminate_timeout_seconds: float = 1.0,
    ) -> None:
        assert graceful_timeout_seconds == 8.0
        assert terminate_timeout_seconds == 1.0
        router.recording_lifecycle_events.append("process-stop")

    monkeypatch.setattr(SyntheticPreviewSession, "start", start_process)
    monkeypatch.setattr(SyntheticPreviewSession, "stop", stop_process)
    session = _recording_session(tmp_path, router)

    session.start()
    session.stop()

    assert router.recording_lifecycle_events == [
        "helpers-start",
        "process-start",
        "process-stop",
        "helpers-stop",
    ]


def test_recording_session_stops_provider_capture_when_process_start_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _FixtureInputRouter()

    def fail_process_start(_session: SyntheticPreviewSession) -> None:
        router.recording_lifecycle_events.append("process-start")
        raise PreviewProcessError("process failed")

    monkeypatch.setattr(SyntheticPreviewSession, "start", fail_process_start)
    session = _recording_session(tmp_path, router)

    with pytest.raises(PreviewProcessError, match="process failed"):
        session.start()

    assert router.recording_lifecycle_events == [
        "helpers-start",
        "process-start",
        "helpers-stop",
    ]


def test_recording_session_attributes_screen_failure_without_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _FixtureInputRouter()
    backend = _FixtureScreenBackend()
    screen = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    session = PhysicalRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        PhysicalRecordingSetup.from_selection(_four_camera_selection()),
        source_master=tmp_path / "source.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
        router=router,
        screen_capture_source=screen,
        screen_capture_backend=backend,
    )
    monkeypatch.setattr(
        session,
        "snapshot",
        lambda: _snapshot(
            published_frames=0,
            error="capture failed",
            stderr_tail=("[gdigrab] private-display capture area changed",),
        ),
    )

    message = session.screen_failure_message()

    assert message == "The selected display stopped safely."
    assert backend.failure_diagnostics == ["[gdigrab] Display 1 capture area changed"]


def test_recording_session_stops_on_unusable_screen_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _FixtureInputRouter()
    backend = _FixtureScreenBackend()
    screen = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    session = PhysicalRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        PhysicalRecordingSetup.from_selection(_four_camera_selection()),
        source_master=tmp_path / "source.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
        router=router,
        screen_capture_source=screen,
        screen_capture_backend=backend,
    )

    assert session._stderr_observer is not None
    session._stderr_observer("53581271039 frame duplication too large, skipping")
    monkeypatch.setattr(
        session,
        "snapshot",
        lambda: _snapshot(
            published_frames=1,
            error=session.error_message,
            stderr_tail=(
                "[in#4/gdigrab] Display 1 capture",
                "53581271039 frame duplication too large, skipping",
            ),
        ),
    )

    assert "usable media timeline" in (session.error_message or "")
    assert "usable media timeline" in (session.screen_failure_message() or "")
    assert backend.failure_diagnostics == []


def test_recording_session_releases_screen_input_without_revoking_display_after_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _FixtureInputRouter()
    backend = _FixtureScreenBackend()
    screen = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    session = PhysicalRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        PhysicalRecordingSetup.from_selection(_four_camera_selection()),
        source_master=tmp_path / "source.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
        router=router,
        screen_capture_source=screen,
        screen_capture_backend=backend,
    )
    monkeypatch.setattr(SyntheticPreviewSession, "start", lambda _session: None)
    monkeypatch.setattr(SyntheticPreviewSession, "stop", lambda _session, **_kwargs: None)

    session.start()
    session.stop()

    assert backend.ended_inputs == 1
    assert backend.closed == 0


def test_physical_preview_command_opens_selected_devices_without_recording() -> None:
    command = build_physical_preview_command(Path("ffmpeg.exe"), _selection())
    joined = " ".join(command)

    assert command.count("-f") == 4
    assert "video=Front Camera" in command
    assert "video=Side Camera" in command
    assert "audio=Desk Microphone" in command
    assert "-video_device_number 1" in joined
    assert "-audio_device_number 2" in joined
    assert (
        "[2:a]asettb=1/sr,ashowinfo@raw_audio,aresample=48000:async=1:first_pts=0,"
        "astats=metadata=1:reset=1"
    ) in joined
    assert "lavfi.astats.Overall.Peak_level" in joined
    assert "xstack=inputs=4" not in joined
    assert "color=c=black:size=1280x720:rate=10" in joined
    assert joined.count("overlay=x=") == 2
    assert "shortest=1:eof_action=endall:repeatlast=0[grid]" in joined
    assert joined.count("fps=10,scale=640:360") == 2
    assert f"fps={PHYSICAL_SOURCE_SPEC.fps}," not in joined
    assert command[-1] == "pipe:1"
    assert not any(value.endswith((".mkv", ".mp4", ".wav")) for value in command)


@pytest.mark.parametrize("camera_count", (1, 2, 3, 4))
def test_windows_checks_use_the_recording_camera_clock(camera_count) -> None:
    selection = _golden_windows_selection(camera_count)
    commands = _golden_commands_for(selection, None)
    for label in ("preview_device_check", "capacity_check", "recording"):
        command = commands[label]
        assert command.count("-use_video_device_timestamps") == camera_count
        for index, value in enumerate(command):
            if value == "-use_video_device_timestamps":
                assert command[index + 1] == "false"
    assert "-use_video_device_timestamps" not in commands["preview_synchronization"]


def test_directshow_grid_uses_bounded_overlays_for_every_selected_camera() -> None:
    microphone = MicrophoneInput(
        DirectShowDevice("audio", "Microphone", "@microphone", 0),
        AudioMode(2, 16, 48000),
    )
    expected_positions = (
        "overlay=x=0:y=0",
        "overlay=x=640:y=0",
        "overlay=x=0:y=360",
        "overlay=x=640:y=360",
    )

    for camera_count in range(1, 5):
        cameras = tuple(
            CameraInput(
                DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
                VideoMode(640, 480, 30, pixel_format="yuyv422"),
            )
            for index in range(1, camera_count + 1)
        )
        command = build_physical_preview_command(
            Path("ffmpeg.exe"),
            PhysicalInputSelection(cameras, microphone),
        )
        graph = command[command.index("-filter_complex") + 1]

        assert "xstack=inputs=4" not in graph
        assert graph.count("overlay=x=") == camera_count
        assert graph.count("shortest=1:eof_action=endall:repeatlast=0") == camera_count
        for position in expected_positions[:camera_count]:
            assert position in graph


def test_microphone_level_tracker_keeps_current_and_peak_without_audio() -> None:
    tracker = _MicrophoneLevelTracker()

    tracker.observe("lavfi.astats.Overall.Peak_level=-inf")
    assert tracker.current_dbfs == -100.0
    assert tracker.peak_dbfs is None

    tracker.observe("lavfi.astats.Overall.Peak_level=-57.8")
    tracker.observe("lavfi.astats.Overall.Peak_level=-70.0")

    assert tracker.current_dbfs == -70.0
    assert tracker.peak_dbfs == -57.8


def test_stale_microphone_reading_expires_without_changing_assessment_peak(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.observe("lavfi.astats.Overall.Peak_level=-20.0")
    assert tracker.current_dbfs == -20.0
    now[0] += 1.0
    tracker.observe("an unrelated diagnostic is not a sound sample")
    assert tracker.current_dbfs is None
    assert tracker.peak_dbfs == -20.0
    tracker.observe("lavfi.astats.Overall.Peak_level=-inf")
    assert tracker.current_dbfs == -100.0
    assert tracker.peak_dbfs == -20.0


def test_device_startup_transient_does_not_establish_measurement_signal(monkeypatch) -> None:
    # Numeric levels and timestamps from the real silent Windows EMEET take.
    trace = json.loads(
        (
            Path(__file__).parents[1] / "fixtures/microphone-levels/directshow-emeet-startup.json"
        ).read_text(encoding="utf-8")
    )
    tracker = _MicrophoneLevelTracker()
    now = [0.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    measuring = False
    for at_seconds, peak in trace["levels"]:
        now[0] = at_seconds
        if not measuring and at_seconds >= trace["measurement_start_seconds"]:
            assert tracker.peak_dbfs > -60
            tracker.reset_peak()
            assert tracker.peak_dbfs is None
            measuring = True
        tracker.observe(f"lavfi.astats.Overall.Peak_level={peak}")
        assert not tracker.signal_confirmed
    assert measuring
    assert tracker.peak_dbfs < -80
    tracker.observe("lavfi.astats.Overall.Peak_level=-18.0")
    assert tracker.peak_dbfs == -18.0


def test_recording_check_summary_counts_readings_loudness_and_gaps(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    assert "not started" in tracker.gate_summary()

    tracker.begin_recording_check()
    tracker.observe("lavfi.astats.Overall.Peak_level=-20")
    now[0] += 0.5
    tracker.observe("lavfi.astats.Overall.Peak_level=-80")
    # A reading that arrives after a long silence in delivery is counted as a gap.
    now[0] += 2.5
    tracker.observe("lavfi.astats.Overall.Peak_level=-20")
    now[0] += 0.25
    summary = tracker.gate_summary()

    assert "waited=3.2s" in summary
    assert "readings=3 loud=2" in summary
    assert "gaps_over_1s=1" in summary
    assert "longest_gap=2.50s" in summary
    assert "last_reading_age=0.25s" in summary
    assert "confirmed=False" in summary
    # Nothing identifying a device or carrying audio belongs in the summary.
    assert "dshow" not in summary.casefold()

    tracker.begin_recording_check()
    assert "readings=0 loud=0" in tracker.gate_summary()


def test_recording_signal_requires_new_sustained_audio_after_first_video(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.observe("lavfi.astats.Overall.Peak_level=-20")
    now[0] += 0.6
    tracker.observe("lavfi.astats.Overall.Peak_level=-20")
    assert tracker.signal_confirmed

    tracker.begin_recording_check()
    assert tracker.current_dbfs is None
    assert not tracker.signal_confirmed
    tracker.observe("lavfi.astats.Overall.Peak_level=-51.5")
    now[0] += 0.1
    tracker.observe("lavfi.astats.Overall.Peak_level=-84.3")
    now[0] += 2
    tracker.observe("lavfi.astats.Overall.Peak_level=-84.3")
    assert not tracker.signal_confirmed

    tracker.observe("lavfi.astats.Overall.Peak_level=-18")
    now[0] += 0.3
    tracker.observe("lavfi.astats.Overall.Peak_level=-21")
    assert not tracker.signal_confirmed
    now[0] += 0.3
    tracker.observe("lavfi.astats.Overall.Peak_level=-19")
    assert tracker.signal_confirmed
    # Ordinary pauses remain valid audio arrivals and must not block the take.
    now[0] += 0.1
    tracker.observe("lavfi.astats.Overall.Peak_level=-90")
    assert tracker.signal_confirmed
    now[0] += 1
    assert not tracker.signal_confirmed
    tracker.observe("lavfi.astats.Overall.Peak_level=-90")
    assert not tracker.signal_confirmed


def _timed_reading(pts: float, peak: float | str) -> tuple[str, str]:
    """The two stderr lines FFmpeg prints for one microphone reading."""
    return (
        f"frame:0    pts:0      pts_time:{pts:.3f}",
        f"lavfi.astats.Overall.Peak_level={peak}",
    )


def _deliver(tracker, readings, now, at) -> None:
    now[0] = at
    for pts, peak in readings:
        for line in _timed_reading(pts, peak):
            tracker.observe(line)


def test_recording_check_accepts_late_bunched_readings_when_the_audio_is_continuous(
    monkeypatch,
) -> None:
    # The owner's stuck 2026-11-15 takes: readings every 0.5 s of audio reached the
    # application in clumps, so 70 of 283 arrived more than a second after the last.
    now = [50.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.begin_recording_check()
    clump = [(1.0 + step * 0.5, -20.0) for step in range(4)]
    _deliver(tracker, clump, now, at=50.0)
    assert tracker.signal_confirmed
    # The next clump arrives two seconds later: still the same continuous audio.
    _deliver(tracker, [(3.0 + step * 0.5, -22.0) for step in range(4)], now, at=52.0)
    assert tracker.signal_confirmed
    assert "audio_clock=True" in tracker.gate_summary()
    assert "audio_holes=0" in tracker.gate_summary()


def test_recording_check_never_accepts_silence_however_it_is_delivered(monkeypatch) -> None:
    trace = json.loads(
        (
            Path(__file__).parents[1] / "fixtures/microphone-levels/directshow-emeet-startup.json"
        ).read_text(encoding="utf-8")
    )
    now = [0.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.begin_recording_check()
    measuring_from = trace["measurement_start_seconds"]
    quiet = [(at, peak) for at, peak in trace["levels"] if at >= measuring_from]
    for index in range(0, len(quiet), 8):
        _deliver(tracker, quiet[index : index + 8], now, at=index * 0.25)
        assert not tracker.signal_confirmed


def test_recording_check_restarts_after_a_hole_in_the_audio(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.begin_recording_check()
    _deliver(tracker, [(1.0, -20.0)], now, at=10.0)
    assert not tracker.signal_confirmed
    # Three seconds of audio are missing: the earlier loud reading cannot count.
    _deliver(tracker, [(4.0, -20.0)], now, at=10.5)
    assert not tracker.signal_confirmed
    assert "audio_holes=1" in tracker.gate_summary()
    _deliver(tracker, [(4.5, -20.0)], now, at=11.0)
    assert tracker.signal_confirmed


def test_recording_check_ignores_a_brief_click_even_with_the_audio_clock(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.begin_recording_check()
    for step, peak in enumerate((-20.0, -80.0, -20.0, -80.0, -20.0)):
        _deliver(tracker, [(1.0 + step * 0.5, peak)], now, at=10.0 + step * 0.5)
        assert not tracker.signal_confirmed


def test_recording_check_expires_when_the_stream_stops_delivering(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr("gazecut.media.physical.time.monotonic", lambda: now[0])
    tracker = _MicrophoneLevelTracker()
    tracker.begin_recording_check()
    _deliver(tracker, [(1.0, -20.0), (1.5, -20.0)], now, at=10.0)
    assert tracker.signal_confirmed
    now[0] += 3.9
    assert tracker.signal_confirmed
    now[0] += 0.2
    assert not tracker.signal_confirmed
    # A reading after such a long silence starts the run again rather than continuing it.
    _deliver(tracker, [(6.0, -20.0)], now, at=now[0])
    assert not tracker.signal_confirmed
    _deliver(tracker, [(6.5, -20.0)], now, at=now[0] + 0.5)
    assert tracker.signal_confirmed


def test_recording_session_monitors_its_own_post_filter_audio(tmp_path) -> None:
    session = PhysicalRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        PhysicalRecordingSetup.from_selection(_selection()),
        source_master=tmp_path / "source.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
    )
    assert session.microphone_level_dbfs is None
    assert session._stderr_observer is not None
    session._stderr_observer("lavfi.astats.Overall.Peak_level=-20")
    assert session.microphone_level_dbfs == -20
    session.begin_microphone_check()
    assert session.microphone_level_dbfs is None
    assert not session.microphone_signal_confirmed


def test_every_selected_camera_reaches_preview_capacity_and_recording_backend(tmp_path) -> None:
    selection = _four_camera_selection()
    expected_inputs = [
        "fixture:camera:1",
        "fixture:camera:2",
        "fixture:camera:3",
        "fixture:camera:4",
        "fixture:microphone",
    ]
    builders = (
        (
            _FixtureInputRouter(),
            lambda router: build_physical_preview_command(Path("ffmpeg"), selection, router=router),
            CaptureInputPurpose.DEVICE_CHECK,
        ),
        (
            _FixtureInputRouter(),
            lambda router: build_physical_preview_command(
                Path("ffmpeg"),
                selection,
                router=router,
                purpose=CaptureInputPurpose.SYNCHRONIZATION,
            ),
            CaptureInputPurpose.SYNCHRONIZATION,
        ),
        (
            _FixtureInputRouter(),
            lambda router: build_physical_capacity_check_command(
                Path("ffmpeg"), selection, "libx264", router=router
            ),
            CaptureInputPurpose.CAPACITY_CHECK,
        ),
        (
            _FixtureInputRouter(),
            lambda router: build_physical_recording_command(
                Path("ffmpeg"),
                PhysicalRecordingSetup.from_selection(selection),
                tmp_path / "source.mkv",
                "libx264",
                router=router,
            ),
            CaptureInputPurpose.RECORDING,
        ),
    )

    for router, build, purpose in builders:
        command = build(router)

        assert router.validated_selections == [selection]
        assert [selector for selector, _purpose in router.calls] == expected_inputs
        assert all(call_purpose is purpose for _selector, call_purpose in router.calls)
        assert all(selector in command for selector in expected_inputs)
        assert "dshow" not in command


def test_physical_preview_prunes_each_camera_at_the_requested_cadence() -> None:
    command = build_physical_preview_command(
        Path("ffmpeg.exe"),
        _selection(),
        preview_spec=PreviewSpec(width=640, height=360, fps=20),
    )
    graph = command[command.index("-filter_complex") + 1]

    assert graph.count("fps=20,scale=320:180") == 2
    assert "fps=30,scale=320:180" not in graph
    assert "color=c=black:size=640x360:rate=20" in graph
    assert graph.count("overlay=x=") == 2


def test_capacity_check_exercises_recording_encoder_without_retaining_media() -> None:
    command = build_physical_capacity_check_command(
        Path("ffmpeg.exe"),
        _selection(),
        "h264_qsv",
    )
    joined = " ".join(command)

    assert "[grid]split=2[master][preview_source]" in joined
    assert (
        f"fps={PHYSICAL_SOURCE_SPEC.fps},"
        f"scale={PHYSICAL_SOURCE_SPEC.tile_width}:{PHYSICAL_SOURCE_SPEC.tile_height}"
    ) in joined
    assert "file=pipe\\\\:2[audio]" in joined
    assert "-c:v h264_qsv" in joined
    assert "-b:v 50M" in joined
    assert "-f null" in joined
    assert command[-1] == "pipe:1"
    assert not any(value.endswith((".mkv", ".mp4", ".wav")) for value in command)


def test_physical_recording_command_has_one_source_and_one_preview_branch(tmp_path) -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    source_master = tmp_path / "source_grid.mkv"

    command = build_physical_recording_command(
        Path("ffmpeg.exe"),
        setup,
        source_master,
        "h264_qsv",
    )
    joined = " ".join(command)

    assert "video=Front Camera" in command
    assert "video=Side Camera" in command
    assert "audio=Desk Microphone" in command
    assert "-copyts" in command
    assert "-start_at_zero" in command
    assert command.count("-isync") == 2
    assert command.count("-use_video_device_timestamps") == 2
    assert "[0:v]settb=AVTB,fps=30" in joined
    assert "[2:a]aresample=48000:async=1,anull,astats=" in joined
    assert "xstack=inputs=4" not in joined
    assert joined.count("overlay=x=") == 2
    assert "[grid]split=2[master][preview_source]" in joined
    assert (
        f"color=c=black:size={PHYSICAL_SOURCE_SPEC.width}x{PHYSICAL_SOURCE_SPEC.height}"
        f":rate={PHYSICAL_SOURCE_SPEC.fps}"
    ) in joined
    assert str(source_master) in command
    assert command[-1] == "pipe:1"
    assert command.count(str(source_master)) == 1


def test_presentation_recording_adds_one_normalized_screen_stream_after_camera_grid(
    tmp_path,
) -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    source_master = tmp_path / "source_grid.mkv"
    screen = ScreenCaptureSource(1, 0, 0, 2560, 1440, True, "private-display-reference")
    screen_backend = _FixtureScreenBackend()

    command = build_physical_recording_command(
        Path("ffmpeg.exe"),
        setup,
        source_master,
        "h264_qsv",
        screen_capture_source=screen,
        screen_capture_backend=screen_backend,
        screen_spec=PreviewSpec(width=1920, height=1080, fps=30),
    )
    graph = command[command.index("-filter_complex") + 1]
    map_values = [command[index + 1] for index, value in enumerate(command) if value == "-map"]

    assert screen_backend.calls == [(screen, 30)]
    assert command.count("-isync") == 2
    assert "testsrc2=size=1920x1080:rate=30" in command
    assert (
        "[3:v]setpts=PTS-STARTPTS,fps=30,"
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[screen]" in graph
    )
    assert map_values[:3] == ["[master]", "[screen]", "[audio]"]
    assert command[-1] == "pipe:1"
    assert "private-display-reference" not in repr(command)


def test_presentation_recording_requires_source_and_backend_together(tmp_path) -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    screen = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "display")

    with pytest.raises(ValueError, match="source and backend"):
        build_physical_recording_command(
            Path("ffmpeg.exe"),
            setup,
            tmp_path / "source_grid.mkv",
            "h264_qsv",
            screen_capture_source=screen,
        )


def test_presentation_capture_clock_screen_joins_linux_timestamp_domain(tmp_path) -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    screen = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "display")
    screen_backend = _FixtureScreenBackend()
    screen_backend.uses_capture_clock_timestamps = True

    command = build_physical_recording_command(
        Path("ffmpeg"),
        setup,
        tmp_path / "source_grid.mkv",
        "libx264",
        screen_capture_source=screen,
        screen_capture_backend=screen_backend,
    )
    graph = command[command.index("-filter_complex") + 1]

    assert command.count("-isync") == 3
    assert "[3:v]settb=AVTB,fps=30" in graph
    assert "[3:v]setpts=PTS-STARTPTS" not in graph


def test_physical_recording_command_applies_exact_frame_corrections_after_timestamps(
    tmp_path,
) -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection()).with_frame_corrections(
        (("camera_1", -2), ("camera_2", 1))
    )

    command = build_physical_recording_command(
        Path("ffmpeg.exe"),
        setup,
        tmp_path / "source_grid.mkv",
        "h264_qsv",
    )
    graph = command[command.index("-filter_complex") + 1]

    assert "setpts=PTS-STARTPTS" not in graph
    assert "first_pts=0" not in graph
    assert "[0:v]settb=AVTB,fps=30" in graph
    assert "format=yuv420p,tpad=start=3:start_mode=clone[cam1]" in graph
    assert "[2:a]aresample=48000:async=1,adelay=3200S:all=1,astats=" in graph
    second_tile_origin = f"overlay=x={PHYSICAL_SOURCE_SPEC.tile_width}:y=0"
    assert graph.index("tpad=start=3") < graph.index(second_tile_origin)


def test_physical_capture_log_redactor_removes_endpoint_identities() -> None:
    redact = _endpoint_redactor(PhysicalRecordingSetup.from_selection(_selection()))

    redacted = redact("Error opening video=Front Camera @front and audio=Desk Microphone @mic")

    assert "Front Camera" not in redacted
    assert "@front" not in redacted
    assert "Desk Microphone" not in redacted
    assert "@mic" not in redacted
    assert redacted.count("[local endpoint]") == 4


def test_device_check_assessment_accepts_cadence_and_cleanup() -> None:
    result = assess_device_check(
        _snapshot(published_frames=101, replaced_frames=20),
        elapsed_seconds=10,
        starting_published_frames=1,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-12.5,
    )

    assert result.passed
    assert result.published_frames == 100
    assert result.average_fps == 10
    assert result.replaced_frames == 20
    assert result.issues == ()


def test_device_check_assessment_accepts_faster_hardware_throughput() -> None:
    result = assess_device_check(
        _snapshot(published_frames=122),
        elapsed_seconds=9.749,
        starting_published_frames=1,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-23.4,
    )

    assert result.passed
    assert result.published_frames == 121
    assert result.average_fps == pytest.approx(12.41, abs=0.01)
    assert result.issues == ()


@pytest.mark.parametrize(
    ("published_frames", "passed"),
    ((80, True), (79, False)),
)
def test_device_check_assessment_enforces_minimum_hardware_throughput(
    published_frames: int,
    passed: bool,
) -> None:
    result = assess_device_check(
        _snapshot(published_frames=published_frames),
        elapsed_seconds=10,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-12.5,
    )

    assert result.passed is passed
    if passed:
        assert result.issues == ()
    else:
        assert result.issues == ("Preview cadence was 7.90 fps; minimum required is 8.00 fps.",)


def test_device_check_assessment_reports_cadence_fatal_error_and_cleanup() -> None:
    result = assess_device_check(
        _snapshot(
            published_frames=41,
            stderr_tail=("Error opening input: device unavailable",),
        ),
        elapsed_seconds=10,
        starting_published_frames=1,
        cleanup_confirmed=False,
        microphone_peak_dbfs=-12.5,
    )

    assert not result.passed
    assert len(result.issues) == 3
    assert "4.00 fps" in result.issues[0]
    assert "fatal device diagnostic" in result.issues[1]
    assert "did not clean up" in result.issues[2]


def test_device_check_assessment_rejects_effectively_silent_microphone() -> None:
    result = assess_device_check(
        _snapshot(published_frames=101),
        elapsed_seconds=10,
        starting_published_frames=1,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-91.0,
    )

    assert not result.passed
    assert result.microphone_peak_dbfs == -91.0
    assert result.issues == (
        "The microphone was effectively silent at -91.0 dBFS. Choose another "
        "microphone source, or check that the selected source is not muted and its "
        "input level is raised.",
    )


def test_device_check_recommends_automatic_retry_when_full_capture_is_constrained() -> None:
    result = assess_device_check(
        _snapshot(published_frames=101),
        elapsed_seconds=10,
        starting_published_frames=1,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-12.0,
        capture_load=CaptureLoadAssessment(
            CaptureLoadLevel.CONSTRAINED,
            system_cpu_percent=91.0,
            gazecut_and_ffmpeg_cpu_percent=72.0,
            gazecut_working_set_mb=210.0,
            ffmpeg_working_set_mb=260.0,
        ),
    )

    assert not result.passed
    assert result.optimization_retry_recommended
    assert "too little processor headroom" in result.issues[-1]


def test_physical_failure_message_names_only_the_selected_failed_endpoint() -> None:
    snapshot = _snapshot(
        published_frames=0,
        stderr_tail=(
            "Error opening input file video=Side Camera.",
            "Error opening input files: I/O error",
        ),
    )

    message = physical_failure_message(snapshot, _selection())

    assert message is not None
    assert "Camera 2, Side Camera (2), could not open" in message
    assert "close any app" in message.lower()


@pytest.mark.parametrize(
    "diagnostic",
    [
        "video=Side Camera: Error opening input",
        "Error opening input file video=Side Camera.",
        "Error opening input file video=Side Camera",
    ],
)
def test_windows_endpoint_failure_formats_keep_the_selected_camera_slot(diagnostic) -> None:
    message = WindowsMediaBackend().failure_message(
        f"Input #0 video=Front Camera opened\n{diagnostic}", _selection()
    )
    assert message is not None
    assert "Camera 2, Side Camera (2), could not open" in message
    assert "Camera 1" not in message


@pytest.mark.parametrize(
    "diagnostic",
    [
        "Input #0 video=Side Camera opened\nError opening input files: I/O error",
        "video=Side Camera extra: Error opening input",
        "video=Unselected Camera: Error opening input",
        "Error opening input file video=Side Camera extra.",
    ],
)
def test_windows_unattributed_failure_does_not_blame_an_open_or_other_camera(diagnostic) -> None:
    assert WindowsMediaBackend().failure_message(diagnostic, _selection()) is None


def test_recorded_c920_rejection_explains_mode_after_endpoint_redaction() -> None:
    evidence = json.loads(
        (Path(__file__).parents[1] / "fixtures/device-compatibility/windows-c920.json").read_text()
    )
    selection = _selection()
    camera = replace(selection.cameras[0], mode=VideoMode(2304, 1296, 2, pixel_format="yuyv422"))
    selection = replace(selection, cameras=(camera,))
    snapshot = _snapshot(published_frames=0, stderr_tail=tuple(evidence["rejected_stderr"]))

    message = physical_failure_message(snapshot, selection)

    assert "Camera 1 rejected 2304 x 1296" in message
    assert "2 fps" in message
    assert "YUYV422" in message
    assert "driver advertised this mode but could not apply it" in message
    assert "1080p at 30 fps with MJPEG" in message
    assert "no complete preview frames" not in message


def test_failed_second_input_keeps_its_camera_slot_after_redaction() -> None:
    selection = _selection()
    backend = WindowsMediaBackend()
    diagnostic = backend.redact_diagnostic(
        "Input #0 video=Front Camera opened\n"
        "[in#1 @ redacted] Could not set video options\n"
        "[in#1 @ redacted] Error opening input: I/O error\n"
        "Error opening input file video=Side Camera.",
        selection,
    )
    assert "Side Camera" not in diagnostic
    message = physical_failure_message(
        _snapshot(published_frames=0, stderr_tail=(diagnostic,)), selection
    )
    assert message.startswith("Camera 2 rejected 1280 x 720")
    assert "Camera 1" not in message


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("device is busy", "already in use"),
        ("Permission denied", "access was denied"),
        ("not enough bandwidth", "insufficient USB bandwidth"),
    ],
)
def test_windows_input_failures_explain_the_actual_reason(diagnostic, expected) -> None:
    message = physical_failure_message(
        _snapshot(
            published_frames=0,
            stderr_tail=(f"[in#1 @ redacted] Error opening input: {diagnostic}",),
        ),
        _selection(),
    )
    assert "Camera 2" in message
    assert expected in message
    assert "rejected" not in message


@pytest.mark.parametrize("backend", [WindowsMediaBackend(), LinuxMediaBackend(), MacMediaBackend()])
@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("Device or resource busy", "busy|already in use"),
        ("Permission denied", "denied"),
        ("not enough bandwidth", "selected camera combination"),
        ("Unknown encoder h264_unavailable", "could not encode"),
    ],
)
def test_setup_failures_distinguish_contention_resources_permissions_and_encoding(
    backend, diagnostic, expected
) -> None:
    selection = _selection()
    selection = replace(
        selection,
        cameras=tuple(
            replace(
                camera,
                device=MediaDevice("video", camera.device.display_label, backend.name),
            )
            for camera in selection.cameras
        ),
        microphone=replace(
            selection.microphone,
            device=MediaDevice("audio", "Microphone", backend.name),
        ),
    )
    message = physical_failure_message(
        _snapshot(published_frames=0, stderr_tail=(diagnostic,)),
        selection,
        router=MediaInputRouter(backend),
    )
    import re

    assert re.search(expected, message)
    assert "check again" in message or "retry" in message


def test_unknown_failure_does_not_invent_a_cause() -> None:
    message = physical_failure_message(
        _snapshot(
            published_frames=0,
            error="capture failed",
            stderr_tail=("Error opening input files: I/O error",),
        ),
        _selection(),
    )
    assert "did not identify a specific cause" in message
    assert "try each camera with Identify" in message


def test_redacted_microphone_mode_rejection_is_not_blanked_by_missing_video() -> None:
    message = physical_failure_message(
        _snapshot(
            published_frames=0,
            stderr_tail=(
                "Could not set audio options",
                "[in#2 @ redacted] Error opening input: I/O error",
                "Error opening input file audio=[local endpoint]",
            ),
        ),
        _selection(),
    )
    assert "microphone driver rejected" in message
    assert "Advanced capture settings" in message


def _golden_camera_mode(index: int) -> VideoMode:
    return VideoMode(
        1920 if index % 2 else 1280,
        1080 if index % 2 else 720,
        30,
        codec="mjpeg" if index % 2 else None,
        pixel_format=None if index % 2 else "yuyv422",
    )


def _golden_windows_selection(camera_count: int) -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", index - 1),
            _golden_camera_mode(index),
        )
        for index in range(1, camera_count + 1)
    )
    microphone = MicrophoneInput(
        DirectShowDevice("audio", "Desk Microphone", "@mic", 0),
        AudioMode(2, 16, 48000),
    )
    return PhysicalInputSelection(cameras, microphone)


def _golden_linux_selection(camera_count: int) -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            MediaDevice(
                "video",
                f"Private Camera {index}",
                "v4l2-pulse",
                f"linux:v4l2:private-{index}",
                f"/dev/v4l/by-id/private-camera-{index}-video-index0",
            ),
            _golden_camera_mode(index),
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


def _golden_mac_selection(camera_count: int) -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            MediaDevice(
                "video",
                f"Private Mac Camera {index}",
                "avfoundation",
                f"macos:avfoundation:golden-{index}",
                f"Private Mac Camera {index}",
            ),
            VideoMode(1280, 720, 30, pixel_format="uyvy422"),
        )
        for index in range(1, camera_count + 1)
    )
    microphone = MicrophoneInput(
        MediaDevice(
            "audio",
            "Private Mac Microphone",
            "avfoundation",
            "macos:avfoundation:golden-mic",
            "Private Mac Microphone",
        ),
        AudioMode(2, 16, 48000),
    )
    return PhysicalInputSelection(cameras, microphone)


def _golden_commands_for(
    selection: PhysicalInputSelection,
    router: MediaInputRouter | None,
) -> dict[str, tuple[str, ...]]:
    keyword = {} if router is None else {"router": router}
    setup = PhysicalRecordingSetup.from_selection(selection)
    source_master = Path("source_grid.mkv")
    commands = {
        "preview_device_check": build_physical_preview_command(
            Path("ffmpeg"), selection, **keyword
        ),
        "preview_synchronization": build_physical_preview_command(
            Path("ffmpeg"),
            selection,
            purpose=CaptureInputPurpose.SYNCHRONIZATION,
            **keyword,
        ),
        "capacity_check": build_physical_capacity_check_command(
            Path("ffmpeg"), selection, "libx264", **keyword
        ),
        "recording": build_physical_recording_command(
            Path("ffmpeg"), setup, source_master, "libx264", **keyword
        ),
    }
    if len(selection.cameras) == 2:
        corrected = setup.with_frame_corrections((("camera_1", -2), ("camera_2", 1)))
        commands["recording_frame_corrected"] = build_physical_recording_command(
            Path("ffmpeg"), corrected, source_master, "libx264", **keyword
        )
    return commands


@pytest.mark.parametrize("camera_count", (1, 2, 3, 4))
@pytest.mark.parametrize("platform", ("windows", "linux", "macos"))
def test_router_keeps_all_local_commands_at_approved_golden_contract(
    platform: str,
    camera_count: int,
) -> None:
    """Only explicit setup diagnostics and preview pacing differ from the baseline."""
    if platform == "windows":
        selection = _golden_windows_selection(camera_count)
        routers = (None, MediaInputRouter(WindowsMediaBackend()))
    elif platform == "linux":
        selection = _golden_linux_selection(camera_count)
        routers = (None, MediaInputRouter(LinuxMediaBackend()))
    else:
        selection = _golden_mac_selection(camera_count)
        routers = (MediaInputRouter(MacMediaBackend(physical_operations_enabled=True)),)

    for router in routers:
        for label, command in _golden_commands_for(selection, router).items():
            key = f"{platform}/{camera_count}/{label}"
            expected = tuple(
                os.devnull if value == DEVNULL_TOKEN else value for value in GOLDEN_COMMANDS[key]
            )
            if label.startswith("recording"):
                from gazecut.media.physical import _MICROPHONE_PEAK_FILTER

                graph_index = command.index("-filter_complex") + 1
                assert f",{_MICROPHONE_PEAK_FILTER}[audio]" in command[graph_index], key
                # Numeric monitoring only. Every timing, media and codec token
                # must still match the frozen cross-platform capture contract.
                command = tuple(
                    value.replace(f",{_MICROPHONE_PEAK_FILTER}[audio]", "[audio]")
                    for value in command
                )
            if platform == "windows" and label in ("preview_device_check", "capacity_check"):
                # Explicit clock parity repair. Every other frozen token stays checked.
                expected = tuple(
                    token
                    for value in expected
                    for token in (
                        ("-use_video_device_timestamps", "false", value)
                        if value == "-video_device_number"
                        else (value,)
                    )
                )
            if platform == "macos":
                # Name selection deliberately replaces unstable AVFoundation indexes.
                # Preserve the frozen golden contract for every other argument.
                normalized = list(command)
                for index, value in enumerate(normalized[:-1]):
                    if value != "-i":
                        continue
                    argument = normalized[index + 1]
                    if argument == "none:Private Mac Microphone":
                        normalized[index + 1] = "none:0"
                    else:
                        for camera_index in range(camera_count):
                            if argument == f"Private Mac Camera {camera_index + 1}:none":
                                normalized[index + 1] = f"{camera_index}:none"
                                break
                command = tuple(normalized)
            if label in ("preview_device_check", "capacity_check", "preview_synchronization"):
                graph = command[command.index("-filter_complex") + 1]
                assert "Peak_level:direct=1:file=" in graph, key
                command = tuple(
                    value.replace("Peak_level:direct=1:file=", "Peak_level:file=")
                    for value in command
                )
            if label in ("preview_device_check", "capacity_check"):
                graph_index = command.index("-filter_complex") + 1
                assert "asettb=1/sr,ashowinfo@raw_audio,aresample=" in command[graph_index], key
                assert command[command.index("-loglevel") + 1] == "info", key
                normalized = list(command)
                normalized[normalized.index("-loglevel") + 1] = "warning"
                normalized[graph_index] = normalized[graph_index].replace(
                    "asettb=1/sr,ashowinfo@raw_audio,", ""
                )
                command = tuple(normalized)
            if label == "capacity_check":
                graph_index = command.index("-filter_complex") + 1
                assert "format=bgr24,realtime[preview]" in command[graph_index], key
                command = tuple(
                    value.replace(
                        "format=bgr24,realtime[preview]",
                        "format=bgr24[preview]",
                    )
                    for value in command
                )
            assert command == expected, key


@pytest.mark.parametrize("platform", ("windows", "linux", "macos"))
def test_preview_session_uses_its_microphone_clock_on_creation_and_restart(monkeypatch, platform):
    from gazecut.media.audio_continuity import AudioTimestampMode
    from gazecut.media.physical import PhysicalPreviewSession

    selection = {
        "windows": _golden_windows_selection,
        "linux": _golden_linux_selection,
        "macos": _golden_mac_selection,
    }[platform](1)
    session = PhysicalPreviewSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"), selection
    )
    expected = (
        AudioTimestampMode.SAMPLE_CLOCK
        if platform == "macos"
        else AudioTimestampMode.FILTERED_WALLCLOCK
    )
    assert session._audio_continuity._timestamp_mode is expected
    previous = session._audio_continuity
    monkeypatch.setattr(SyntheticPreviewSession, "start", lambda self: None)
    session.start()
    assert session._audio_continuity is not previous
    assert session._audio_continuity._timestamp_mode is expected
