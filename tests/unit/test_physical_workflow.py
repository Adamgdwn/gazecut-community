from __future__ import annotations

import logging
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut.calibration_profiles import CalibrationProfileReference
from gazecut.director import RESPONSIVE_PRESET, CameraCalibration, DirectionSample
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewFrame, PreviewProcessError, PreviewSpec
from gazecut.media.probe import MediaInfo, MediaProbeError, VideoStreamInfo
from gazecut.media.screen_capture import ScreenCaptureSource
from gazecut.media.windows_media import DirectShowDevice
from gazecut.physical_setup import PhysicalCalibrationQuality, PhysicalRecordingSetup
from gazecut.presentation import LAYOUT_TOP_RIGHT, ProgramView, ProgramViewEvent
from gazecut.session import (
    PauseInterval,
    SessionState,
    load_manifest,
    load_timeline,
    load_timeline_journal,
)
from gazecut.workflow import PhysicalRecordingWorkflow, RecordingWorkflowError


@pytest.fixture(autouse=True)
def ample_free_space(monkeypatch) -> None:
    """Keep these tests off the host's real free space.

    The R-010 preflight blocks recording below 10 GB, so on a small CI runner every
    workflow test failed for want of disk rather than for anything it asserts. The
    preflight keeps its own coverage in test_physical_workflow_blocks_recording_below_ten_gib,
    which re-patches this and therefore still wins.
    """
    monkeypatch.setattr(
        "gazecut.workflow.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=512 * 1024**3),
    )


class FakeDirectionObserver:
    def __init__(self) -> None:
        self.reset_calls = 0
        self.close_calls = 0
        self.observed_at_ms: list[int] = []
        self.face_detected_by_camera = (True, True)
        self.direction_by_camera = ((0.0, 0.0, 1.0), (0.0, 0.0, 1.0))

    def observe_rgb_frame(self, _frame, at_ms: int) -> DirectionSample:
        self.observed_at_ms.append(at_ms)
        return DirectionSample(at_ms, True, (0.0, 0.0, 1.0))

    def observe_camera_rgb_frame(self, camera_index, _frame, at_ms: int) -> DirectionSample:
        detected = self.face_detected_by_camera[camera_index]
        return DirectionSample(
            at_ms,
            detected,
            self.direction_by_camera[camera_index] if detected else None,
        )

    def observe_camera_rgb_frames(self, rgb_frames, at_ms: int):
        self.observed_at_ms.append(at_ms)
        return tuple(
            self.observe_camera_rgb_frame(index, frame, at_ms)
            for index, frame in enumerate(rgb_frames)
        )

    def reset_smoothing(self, _camera_index=None) -> None:
        self.reset_calls += 1

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        self.smoothing_alpha = smoothing_alpha
        self.reset_smoothing()

    def begin_timeline(self) -> None:
        return

    def close(self) -> None:
        self.close_calls += 1


class FakePhysicalRecordingSession:
    def __init__(
        self,
        _executables,
        _setup,
        *,
        source_master,
        capture_log,
        encoder,
        router=None,
        preview_spec,
        source_spec,
        screen_capture_source=None,
        screen_capture_backend=None,
        screen_spec=None,
        frame_observer,
    ) -> None:
        del capture_log, encoder, preview_spec, source_spec
        self.router = router
        self.screen_capture_source = screen_capture_source
        self.screen_capture_backend = screen_capture_backend
        self.screen_spec = screen_spec
        self.source_master = source_master
        self.frame_observer = frame_observer
        self.is_running = False
        self.stop_calls = 0
        self.error_message = None
        self.published_frames = 0

    def start(self) -> None:
        self.source_master.write_bytes(b"recoverable-mkv")
        self.is_running = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.is_running = False

    def snapshot(self):
        return SimpleNamespace(published_frames=self.published_frames)


def _setup() -> PhysicalRecordingSetup:
    selection = PhysicalInputSelection(
        (
            CameraInput(
                DirectShowDevice("video", "Front Camera", "@front-id", 0),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
            CameraInput(
                DirectShowDevice("video", "Side Camera", "@side-id", 0),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
        ),
        MicrophoneInput(
            DirectShowDevice("audio", "Desk Microphone", "@mic-id", 0),
            AudioMode(2, 16, 48000),
        ),
    )
    return PhysicalRecordingSetup.from_selection(selection)


def _workflow(
    tmp_path,
    observer: FakeDirectionObserver,
    *,
    calibration_profile: CalibrationProfileReference | None = None,
    input_router=None,
) -> PhysicalRecordingWorkflow:
    workflow = PhysicalRecordingWorkflow(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        input_router=input_router,
        setup=_setup(),
        calibrations=(
            CameraCalibration("camera_1", (0.0, 0.0, 1.0), 14.0),
            CameraCalibration("camera_2", (0.5, 0.0, 0.866), 14.0),
        ),
        calibration_quality=(
            PhysicalCalibrationQuality("camera_1", 16, 16, 0.9),
            PhysicalCalibrationQuality("camera_2", 16, 16, 1.1),
        ),
        calibration_profile=calibration_profile,
        output_root=tmp_path,
        observer_factory=lambda: observer,
        audio_signal_probe=lambda _ffmpeg, _source: -12.0,
    )
    workflow.configure_output(tmp_path, "Test Video")
    return workflow


def test_physical_workflow_persists_safe_setup_and_closes_observer(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)

    session = workflow.start_recording()
    first_session_folder = workflow.session_folder
    original_setup = workflow.setup
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(1, 1.1, frame_bytes))
    workflow.manual_cut("camera_2")
    result = workflow.finish_source_recording()

    manifest = load_manifest(result.paths)
    persisted = result.paths.manifest.read_text(encoding="utf-8")
    assert session.stop_calls == 1
    assert observer.close_calls == 1
    assert manifest["state"] == SessionState.SOURCE_COMPLETE.value
    assert manifest["source_kind"] == "physical"
    assert len(manifest["setup_key"]) == 64
    assert manifest["calibration_profile"] is None
    assert manifest["calibration_quality"][0]["dispersion_degrees"] == 0.9
    assert "Front Camera" not in persisted
    assert "@front-id" not in persisted
    assert "Desk Microphone" not in persisted
    assert "direction_vector" not in persisted
    if sys.platform.startswith("linux"):
        assert stat.S_IMODE(result.paths.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(result.paths.source_master.stat().st_mode) == 0o600
        assert stat.S_IMODE(result.paths.capture_log.stat().st_mode) == 0o600
    assert [event.reason for event in load_timeline_journal(result.paths).events] == [
        "session_start",
        "manual",
    ]

    workflow.begin_new_session()
    workflow.configure_output(tmp_path, "Next Session Video")
    next_session = workflow.start_recording()

    assert workflow.setup == original_setup
    assert workflow.session_folder is not None
    assert workflow.session_folder != first_session_folder
    workflow.stop_recording()
    assert next_session.stop_calls == 1


@pytest.mark.parametrize("screen_size", [(1280, 720), (1920, 1080), (3840, 2160)])
def test_uhd_workflow_keeps_screen_capture_at_available_resolution(
    tmp_path,
    monkeypatch,
    screen_size,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    workflow.final_spec = PreviewSpec(3840, 2160, 30)
    workflow.source_spec = PreviewSpec(7680, 4320, 30)
    source = ScreenCaptureSource(1, 0, 0, *screen_size, True, "private-display-reference")
    workflow.configure_presentation(source, SimpleNamespace(close=lambda: None), LAYOUT_TOP_RIGHT)
    monkeypatch.setattr("gazecut.workflow.PhysicalRecordingSession", FakePhysicalRecordingSession)
    session = workflow.start_recording()
    try:
        manifest = load_manifest(workflow.current_paths)
        assert session.screen_spec == PreviewSpec(*screen_size, 30)
        assert manifest["screen_source_spec"] == {
            "width": screen_size[0],
            "height": screen_size[1],
            "fps": 30,
        }
        assert manifest["source_grid"] == {"width": 7680, "height": 4320, "fps": 30}
        assert manifest["final_video_spec"] == {"width": 3840, "height": 2160, "fps": 30}
    finally:
        workflow.stop_recording()
        workflow.close()


@pytest.mark.parametrize("start_view", [None, ProgramView.FULL_CAMERA])
def test_presentation_workflow_persists_only_layout_and_program_events(
    tmp_path,
    monkeypatch,
    start_view,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    source = ScreenCaptureSource(
        2,
        -1920,
        0,
        1920,
        1080,
        False,
        "private-display-reference",
    )
    screen_backend = SimpleNamespace(name="fixture-screen", close=lambda: None)
    workflow.configure_presentation(source, screen_backend, LAYOUT_TOP_RIGHT)
    if start_view is not None:
        workflow.set_presentation_start_view(start_view)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )

    session = workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    before_camera = workflow.director_status.current_camera_id
    opening_view = start_view or ProgramView.SCREEN_WITH_CAMERA
    assert workflow.current_program_view is opening_view
    next_view = ProgramView.FULL_CAMERA if start_view is None else ProgramView.SCREEN_WITH_CAMERA
    with pytest.raises(RecordingWorkflowError, match="Choose the opening view before starting"):
        workflow.set_presentation_start_view(next_view)
    event = workflow.set_program_view(next_view)
    after_camera = workflow.director_status.current_camera_id

    manifest = load_manifest(workflow.current_paths)
    persisted = workflow.current_paths.manifest.read_text(encoding="utf-8")
    assert session.screen_capture_source is source
    assert session.screen_capture_backend is screen_backend
    assert session.screen_spec == PreviewSpec(width=1920, height=1080, fps=30)
    assert manifest["presentation"]["position"] == "top-right"
    assert manifest["program_view_events"] == [
        {"at_ms": 0, "view": opening_view.value},
        {"at_ms": 0, "view": next_view.value},
    ]
    assert event.view is next_view
    assert before_camera == after_camera == "camera_1"
    assert "private-display-reference" not in persisted
    assert "monitor" not in persisted.casefold()
    assert "display" not in persisted.casefold()

    render_specs: list[PreviewSpec] = []

    def fake_render(*_args, final_spec, **_kwargs):
        render_specs.append(final_spec)
        return SimpleNamespace(output_path=workflow.current_paths.final_output)

    monkeypatch.setattr("gazecut.workflow.render_session", fake_render)
    workflow.last_source = SimpleNamespace(
        paths=workflow.current_paths,
        events=(),
        media_info=MediaInfo(
            path=workflow.current_paths.source_master,
            duration_seconds=3.0,
            size_bytes=1_000_000,
            video_codec="h264",
            video_width=workflow.source_spec.width,
            video_height=workflow.source_spec.height,
            audio_codec="aac",
            audio_sample_rate_hz=48_000,
            audio_channels=2,
        ),
        pause_intervals=(),
    )

    workflow.render_current()

    assert render_specs == [PreviewSpec(width=1920, height=1080, fps=30)]


def test_new_session_clears_previous_program_view_without_revoking_display(tmp_path) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    source = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    backend = SimpleNamespace(name="fixture-screen", close=lambda: None)
    workflow.configure_presentation(source, backend, LAYOUT_TOP_RIGHT)
    workflow.set_presentation_start_view(ProgramView.FULL_CAMERA)
    workflow._program_view_events = (ProgramViewEvent(2_000, ProgramView.SCREEN_WITH_CAMERA),)

    workflow.begin_new_session()

    assert workflow.presentation_enabled
    assert workflow.screen_capture_source is source
    assert workflow.presentation_start_view is ProgramView.FULL_CAMERA
    assert workflow.current_program_view is None


@pytest.mark.parametrize("container_duration", [1.3, 4.562])
def test_physical_workflow_aligns_directing_pause_and_program_timelines_to_source(
    tmp_path,
    monkeypatch,
    container_duration,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    workflow.configure_presentation(
        ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display"),
        SimpleNamespace(name="fixture-screen", close=lambda: None),
        LAYOUT_TOP_RIGHT,
    )
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=container_duration,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
        video_streams=(VideoStreamInfo(1280, 720, "h264", 0.0, 1.3),),
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)

    session = workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(1, 1.1, frame_bytes))
    workflow.manual_cut("camera_2")
    workflow.set_program_view(ProgramView.FULL_CAMERA)
    workflow.pause_recording()
    workflow._observe_recording_frame(PreviewFrame(2, 1.2, frame_bytes))
    workflow.resume_recording()
    session.published_frames = 10

    result = workflow.finish_source_recording()

    assert [(event.at_ms, event.camera_id) for event in result.events] == [
        (0, "camera_1"),
        (400, "camera_2"),
    ]
    assert load_timeline(result.paths) == list(result.events)
    assert result.pause_intervals == (PauseInterval(400, 500),)
    manifest = load_manifest(result.paths)
    assert manifest["pause_intervals"] == [{"start_ms": 400, "end_ms": 500}]
    assert manifest["program_view_events"] == [
        {"at_ms": 0, "view": "screen-with-camera"},
        {"at_ms": 400, "view": "full-camera"},
    ]


def test_unknown_camera_endpoint_does_not_guess_alignment_from_audio_tail(tmp_path) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    workflow._recording_preview_frame_count = 173
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=20.562,
        size_bytes=100_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )

    assert workflow._recording_timeline_alignment_ms(source_info) == 0


def test_workflow_close_revokes_an_approved_presentation_display(tmp_path) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    source = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    close_calls: list[None] = []
    backend = SimpleNamespace(
        name="fixture-screen",
        close=lambda: close_calls.append(None),
    )
    workflow.configure_presentation(source, backend, LAYOUT_TOP_RIGHT)

    workflow.close()

    assert close_calls == [None]
    assert not workflow.presentation_enabled
    assert workflow.screen_capture_source is None


def test_presentation_view_change_requires_active_unpaused_recording(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    source = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-display")
    workflow.configure_presentation(
        source,
        SimpleNamespace(name="fixture-screen", close=lambda: None),
        LAYOUT_TOP_RIGHT,
    )
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )

    with pytest.raises(RecordingWorkflowError, match="active presentation recording"):
        workflow.set_program_view(ProgramView.FULL_CAMERA)

    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow.pause_recording()

    with pytest.raises(RecordingWorkflowError, match="Resume recording"):
        workflow.set_program_view(ProgramView.FULL_CAMERA)


def test_physical_workflow_threads_one_input_router_into_each_recording_session(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    sentinel_router = object()
    workflow = _workflow(tmp_path, observer, input_router=sentinel_router)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )

    session = workflow.start_recording()

    assert workflow.input_router is sentinel_router
    assert session.router is sentinel_router
    workflow.stop_recording()


def test_physical_workflow_reuses_checked_setup_for_distinct_recordings(
    tmp_path,
    monkeypatch,
) -> None:
    observers = (FakeDirectionObserver(), FakeDirectionObserver())
    observer_iterator = iter(observers)
    workflow = _workflow(tmp_path, observers[0])
    workflow._observer_factory = observer_iterator.__next__
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)

    first_session = workflow.start_recording()
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, bytes(workflow.preview_spec.frame_size)))
    first_result = workflow.finish_source_recording()

    workflow.configure_output(tmp_path, "Second Video")
    second_session = workflow.start_recording()
    workflow._observe_recording_frame(PreviewFrame(0, 2.0, bytes(workflow.preview_spec.frame_size)))
    second_result = workflow.finish_source_recording()

    assert second_session is not first_session
    assert second_result.paths.root != first_result.paths.root
    assert second_result.paths.video_folder == first_result.paths.video_folder
    assert first_result.paths.final_output.parent == second_result.paths.final_output.parent
    assert first_result.paths.final_output.name == "Test Video.mp4"
    assert second_result.paths.final_output.name == "Second Video.mp4"
    assert [path.name for path in tmp_path.iterdir()] == [first_result.paths.video_folder.name]
    assert first_result.paths.source_master.is_file()
    assert second_result.paths.source_master.is_file()
    assert [observer.close_calls for observer in observers] == [1, 1]
    assert (
        load_manifest(first_result.paths)["setup_key"]
        == load_manifest(second_result.paths)["setup_key"]
    )


def test_physical_workflow_manifest_uses_only_safe_profile_provenance(tmp_path) -> None:
    reference = CalibrationProfileReference(
        "4f69fb07-6007-401e-b44e-e38f0aa763f5",
        "Adam's Home Office",
        3,
    )
    workflow = _workflow(
        tmp_path,
        FakeDirectionObserver(),
        calibration_profile=reference,
    )

    updates = workflow._manifest_updates()
    persisted = repr(updates)

    assert updates["calibration_profile"] == {
        "profile_id": reference.profile_id,
        "name": reference.name,
        "revision": 3,
    }
    assert "direction_vector" not in persisted
    assert "@front-id" not in persisted
    assert "@side-id" not in persisted


def test_physical_workflow_resets_observer_after_preview_gap(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    workflow.start_recording()
    resets_after_start = observer.reset_calls
    frame_bytes = bytes(workflow.preview_spec.frame_size)

    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(2, 1.2, frame_bytes))
    workflow.stop_recording()

    assert observer.reset_calls == resets_after_start
    assert observer.observed_at_ms == [200]
    assert observer.close_calls == 1


def test_physical_workflow_keeps_directing_across_replaced_preview_frames(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    observer.face_detected_by_camera = (False, True)
    workflow = _workflow(tmp_path, observer)
    workflow.set_director_preset(RESPONSIVE_PRESET)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)

    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    for sequence in range(2, 22, 2):
        workflow._observe_recording_frame(PreviewFrame(sequence, 1.0, frame_bytes))

    assert observer.observed_at_ms == list(range(200, 2200, 200))
    assert workflow.director_status is not None
    assert workflow.director_status.current_camera_id == "camera_2"
    assert [event.camera_id for event in load_timeline_journal(workflow.current_paths).events] == [
        "camera_1",
        "camera_2",
    ]
    workflow.stop_recording()


def test_physical_workflow_directs_from_each_camera_local_face_view(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    observer.face_detected_by_camera = (False, True)
    observer.direction_by_camera = ((0.0, 0.0, 1.0), (0.0, 0.0, 1.0))
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)

    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(1, 1.1, frame_bytes))

    assert workflow.director_status is not None
    assert workflow.director_status.face_detected
    assert workflow.director_status.accepted_camera_id == "camera_2"
    workflow.stop_recording()


def test_physical_workflow_logs_bounded_privacy_safe_director_status(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)

    with caplog.at_level(logging.INFO, logger="gazecut.workflow"):
        workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
        workflow._observe_recording_frame(PreviewFrame(1, 1.1, frame_bytes))
        workflow._observe_recording_frame(PreviewFrame(10, 2.0, frame_bytes))

    messages = [record.getMessage() for record in caplog.records]
    status_messages = [message for message in messages if message.startswith("Director status")]
    assert len(status_messages) == 2
    assert "at_ms=0 current=camera_1" in status_messages[0]
    assert "at_ms=1000 current=camera_1" in status_messages[1]
    assert "direction_vector" not in "\n".join(messages)
    assert "endpoint" not in "\n".join(messages)
    workflow.stop_recording()


def test_physical_workflow_adopts_a_late_first_frame_as_a_directing_gap(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    workflow.start_recording()
    resets_after_start = observer.reset_calls
    frame_bytes = bytes(workflow.preview_spec.frame_size)

    workflow._observe_recording_frame(PreviewFrame(3, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(4, 1.1, frame_bytes))
    workflow.stop_recording()

    assert observer.reset_calls == resets_after_start + 1
    assert observer.close_calls == 1


def test_physical_workflow_persists_pause_and_skips_direction_analysis_until_resume(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    for sequence in range(3):
        workflow._observe_recording_frame(PreviewFrame(sequence, 1.0, frame_bytes))

    started = workflow.pause_recording()
    for sequence in range(3, 7):
        workflow._observe_recording_frame(PreviewFrame(sequence, 1.0, frame_bytes))

    with pytest.raises(RecordingWorkflowError, match="Resume recording"):
        workflow.manual_cut("camera_2")
    completed = workflow.resume_recording()
    workflow._observe_recording_frame(PreviewFrame(7, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(8, 1.0, frame_bytes))
    result = workflow.finish_source_recording()

    assert started == PauseInterval(200)
    assert completed == PauseInterval(200, 600)
    assert result.pause_intervals == (PauseInterval(200, 600),)
    assert observer.observed_at_ms == [100, 200, 800]
    assert load_manifest(result.paths)["pause_intervals"] == [{"start_ms": 200, "end_ms": 600}]


def test_physical_workflow_persists_final_video_start_boundary(tmp_path, monkeypatch) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    for sequence in range(3):
        workflow._observe_recording_frame(PreviewFrame(sequence, 1.0, frame_bytes))

    boundary_ms = workflow.mark_final_video_start()
    result = workflow.finish_source_recording()
    manifest = load_manifest(result.paths)

    assert boundary_ms == 200
    assert workflow.final_video_start_ms == 200
    assert manifest["final_video_start_ms"] == 200
    assert any(event.at_ms == 200 and event.reason == "recording_start" for event in result.events)
    assert observer.reset_calls >= 1


def test_physical_workflow_closes_an_active_pause_when_recording_stops(
    tmp_path,
    monkeypatch,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.25,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    workflow.start_recording()
    frame_bytes = bytes(workflow.preview_spec.frame_size)
    workflow._observe_recording_frame(PreviewFrame(0, 1.0, frame_bytes))
    workflow._observe_recording_frame(PreviewFrame(1, 1.0, frame_bytes))
    workflow.pause_recording()

    result = workflow.finish_source_recording()

    assert result.pause_intervals == (PauseInterval(100, 1_250),)
    assert load_manifest(result.paths)["pause_intervals"] == [{"start_ms": 100, "end_ms": 1_250}]


def test_physical_workflow_applies_frame_corrections_and_response_before_recording(
    tmp_path,
    monkeypatch,
) -> None:
    observer = FakeDirectionObserver()
    workflow = _workflow(tmp_path, observer)
    workflow.set_director_preset(RESPONSIVE_PRESET)
    corrections = (("camera_1", -2), ("camera_2", 1))
    workflow.apply_frame_corrections(corrections)
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )

    workflow.start_recording()
    manifest = load_manifest(workflow.current_paths)

    assert workflow.director_preset is RESPONSIVE_PRESET
    assert observer.smoothing_alpha == RESPONSIVE_PRESET.smoothing_alpha
    assert workflow.setup.frame_corrections == corrections
    assert [camera.sync_delay_frames for camera in workflow.setup.cameras] == [0, 3]
    assert workflow.setup.audio_sync_delay_frames == 2
    assert manifest["directing_preset"] == "Responsive"
    assert manifest["automatic_cut_lead_ms"] == 650
    assert manifest["synchronization_method"] == "capture_timestamps"
    assert manifest["cameras"][1]["sync_correction_frames"] == 1
    assert manifest["cameras"][1]["sync_delay_frames"] == 3
    assert manifest["audio"]["sync_delay_frames"] == 2

    with pytest.raises(RecordingWorkflowError, match="cannot change"):
        workflow.set_director_preset(RESPONSIVE_PRESET)
    with pytest.raises(RecordingWorkflowError, match="cannot change"):
        workflow.apply_frame_corrections(corrections)

    workflow.stop_recording()

    workflow.apply_frame_corrections((("camera_1", 0), ("camera_2", 2)))
    assert workflow.setup.frame_corrections == (("camera_1", 0), ("camera_2", 2))


def test_physical_workflow_blocks_recording_below_ten_gib(
    tmp_path,
    monkeypatch,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    monkeypatch.setattr(
        "gazecut.workflow.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=9 * 1024**3),
    )

    with pytest.raises(RecordingWorkflowError, match="at least 10 GB"):
        workflow.start_recording()

    assert not tuple(tmp_path.iterdir())


def test_physical_capture_error_preserves_probe_readable_source_as_recoverable(
    tmp_path,
    monkeypatch,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    session = workflow.start_recording()
    session.error_message = "The physical recording stopped unexpectedly."

    with pytest.raises(RecordingWorkflowError, match="cleanup failed"):
        workflow.finish_source_recording()

    assert workflow.last_source is not None
    assert load_manifest(workflow.current_paths)["state"] == SessionState.RECOVERABLE.value


def test_physical_workflow_preserves_silent_source_as_recoverable(
    tmp_path,
    monkeypatch,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    workflow._audio_signal_probe = lambda _ffmpeg, _source: -91.0
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )
    source_info = MediaInfo(
        path=tmp_path / "unused.mkv",
        duration_seconds=1.0,
        size_bytes=15,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48000,
        audio_channels=2,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    workflow.start_recording()

    with pytest.raises(RecordingWorkflowError, match="effectively silent"):
        workflow.finish_source_recording()

    assert load_manifest(workflow.current_paths)["state"] == SessionState.RECOVERABLE.value
    assert workflow.current_paths.source_master.is_file()


def test_physical_unreadable_source_reports_failed_stop_first(
    tmp_path,
    monkeypatch,
) -> None:
    workflow = _workflow(tmp_path, FakeDirectionObserver())
    monkeypatch.setattr(
        "gazecut.workflow.PhysicalRecordingSession",
        FakePhysicalRecordingSession,
    )

    def unreadable_source(*_args):
        raise MediaProbeError("FFprobe returned invalid metadata: 'duration'")

    monkeypatch.setattr("gazecut.workflow.probe_media", unreadable_source)
    session = workflow.start_recording()
    stop_failure = PreviewProcessError(
        "FFmpeg did not finalize the recording cleanly (exit code 1)."
    )

    def failed_stop() -> None:
        raise stop_failure

    session.stop = failed_stop

    with pytest.raises(RecordingWorkflowError) as error:
        workflow.finish_source_recording()

    message = str(error.value)
    assert message.startswith("Recording cleanup failed: FFmpeg did not finalize")
    assert "Source check: FFprobe returned invalid metadata" in message
    assert error.value.__cause__ is stop_failure
    manifest = load_manifest(workflow.current_paths)
    assert manifest["state"] == SessionState.RECOVERABLE.value
    assert manifest["last_error"] == message
