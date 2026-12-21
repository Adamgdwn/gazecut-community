from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QInputDialog, QLabel, QMessageBox, QStyleFactory

from gazecut.calibration_profiles import (
    CalibrationProfileStore,
    accepted_calibration_from_status,
)
from gazecut.calibration_workflow import (
    CalibrationCoordinator,
    CalibrationPhase,
    CalibrationStatus,
    CalibrationTargetStatus,
    PhysicalCalibrationBundle,
)
from gazecut.capture_optimization import (
    CaptureOptimizationStore,
    CapturePreset,
    CaptureResourceSample,
    setup_fingerprint,
)
from gazecut.desktop import (
    APPLICATION_ICON_PATH,
    APPLICATION_STYLE,
    PRESENTATION_PREVIEW_FPS,
    PRESENTATION_PREVIEW_GRAB_FPS,
    PRESENTATION_PREVIEW_INTERVAL_MS,
    WINDOW_DEFAULT_SIZE,
    WINDOW_MINIMUM_SIZE,
    GazeCutWindow,
    PresentationPreviewCanvas,
    PreviewController,
    SourceGridCanvas,
    _aspect_fill_source_rect,
    _fifties_screen_path,
    _matching_qt_screen,
    application_icon,
    qimage_from_bgr24,
)
from gazecut.device_setup import DeviceInventory, MacHardwarePreviewDisabled, PhysicalSetupChoice
from gazecut.director import (
    RESPONSIVE_PRESET,
    STABLE_PRESET,
    CameraCalibration,
    DirectionSample,
    DirectorStatus,
)
from gazecut.media.audio_continuity import AudioContinuityAssessment
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceModeCatalog,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import (
    LatestFrameBuffer,
    PreviewFrame,
    PreviewSnapshot,
    PreviewSpec,
)
from gazecut.media.probe import MediaInfo
from gazecut.media.screen_capture import (
    LinuxScreenCaptureBackend,
    ScreenCaptureCapability,
    ScreenCaptureError,
    ScreenCapturePermission,
    ScreenCaptureSource,
)
from gazecut.media.windows_media import DirectShowDevice
from gazecut.phone_camera import PhoneCameraProvider, PhoneCameraSession
from gazecut.physical_setup import PhysicalRecordingSetup
from gazecut.presentation import (
    LAYOUT_BOTTOM_RIGHT,
    LAYOUT_TOP_LEFT,
    OverlayLayout,
    ProgramView,
)
from gazecut.recovery import (
    RecoveryCandidate,
    RecoveryIssue,
    RecoveryScanResult,
)
from gazecut.session import SessionPaths, SessionState
from gazecut.workflow import (
    PhysicalRecordingWorkflow,
    StorageAssessment,
    SyntheticDemoWorkflow,
)


@pytest.fixture(autouse=True)
def _isolate_desktop_settings(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(FakeWorkflow, "output_directory", tmp_path / "videos")
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def test_desktop_settings_are_isolated_from_the_operators_home(tmp_path) -> None:
    from gazecut.settings import default_settings_path

    assert default_settings_path().is_relative_to(tmp_path)


class FakePreviewSession:
    def __init__(self, *, start_error: Exception | None = None) -> None:
        self.spec = PreviewSpec()
        self.frames = LatestFrameBuffer()
        self.start_error = start_error
        self.is_running = False
        self.start_calls = 0
        self.stop_calls = 0
        self.error_message: str | None = None
        self.snapshot_published_frames: int | None = None
        self.microphone_peak_dbfs: float | None = -12.0
        self.microphone_level_dbfs: float | None = -12.0
        self.microphone_peak_resets = 0
        self.microphone_signal_confirmed = True
        self.microphone_check_calls = 0

    def begin_microphone_check(self) -> None:
        self.microphone_check_calls += 1

    def reset_microphone_peak(self) -> None:
        self.microphone_peak_resets += 1

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self.is_running = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.is_running = False

    def snapshot(self) -> PreviewSnapshot:
        return PreviewSnapshot(
            running=self.is_running,
            process_id=123 if self.is_running else None,
            published_frames=(
                self.frames.published_frames
                if self.snapshot_published_frames is None
                else self.snapshot_published_frames
            ),
            replaced_frames=self.frames.replaced_frames,
            slot_depth=self.frames.depth,
            reader_alive=self.is_running,
            stderr_reader_alive=self.is_running,
            frame_observer_alive=False,
            last_returncode=None if self.is_running else 0,
            error=self.error_message,
            stderr_tail=(),
        )


class FakeScreenCaptureBackend:
    name = "fake-screen"

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.close_calls = 0
        self.end_recording_input_calls = 0
        self.capability_calls = 0
        self.enumerate_calls = 0
        self.enumerate_observer = None
        self.sources = (
            ScreenCaptureSource(1, 0, 0, 1920, 1080, True, "private-primary"),
            ScreenCaptureSource(2, 1920, 0, 2560, 1440, False, "private-secondary"),
        )

    def capability(self, _ffmpeg, **_kwargs) -> ScreenCaptureCapability:
        self.capability_calls += 1
        return ScreenCaptureCapability(
            self.available,
            ScreenCapturePermission.NOT_REQUIRED,
            "Windows screen capture is ready."
            if self.available
            else "Screen capture is unavailable for this test.",
        )

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        self.enumerate_calls += 1
        if self.enumerate_observer is not None:
            self.enumerate_observer()
        return self.sources

    def input_arguments(self, source, *, fps):
        del source, fps
        return ("-f", "lavfi", "-i", "color=blue")

    def redact_diagnostic(self, value, source):
        return value.replace(source.platform_reference, source.label)

    def failure_message(self, diagnostic, source):
        del diagnostic, source
        return "Screen capture failed safely."

    def end_recording_input(self) -> None:
        self.end_recording_input_calls += 1

    def close(self) -> None:
        self.close_calls += 1


class FakeNativePreviewScreenCaptureBackend(FakeScreenCaptureBackend):
    name = "linux-wayland-portal"

    def __init__(self, image: QImage) -> None:
        super().__init__()
        self._image = image
        self.sources = (
            ScreenCaptureSource(1, 0, 0, image.width(), image.height(), False, "portal"),
        )

    def preview_image(self, _source: ScreenCaptureSource) -> QImage:
        return self._image


class FakeWorkflow:
    output_directory = Path("C:/Videos/GazeCut")

    def __init__(self, *, fail_first_render: bool = False) -> None:
        self.executables = FfmpegExecutables(
            ffmpeg=Path("ffmpeg.exe"),
            ffprobe=Path("ffprobe.exe"),
            source="test",
        )
        self.current_paths = SimpleNamespace(
            root=self.output_directory / "test-session",
            source_master=self.output_directory / "test-session/source_grid.mkv",
        )
        self.output_root = self.output_directory
        self.recording_name: str | None = None
        self.output_configurations: list[tuple[Path, str | None]] = []
        self.last_source = None
        self.recording_session: FakePreviewSession | None = None
        self.finish_gate = threading.Event()
        self.finish_gate.set()
        self.fail_first_render = fail_first_render
        self.render_calls = 0
        self.director_status: DirectorStatus | None = None
        self.manual_cuts: list[str] = []
        self.pause_calls = 0
        self.resume_calls = 0

    def configure_output(self, output_root: Path, recording_name: str | None) -> None:
        self.output_root = output_root
        self.recording_name = (
            recording_name.strip()[:-4]
            if (recording_name.strip().casefold().endswith(".mp4"))
            else (recording_name.strip() or None)
        )
        self.output_configurations.append((output_root, self.recording_name))

    def start_recording(self) -> FakePreviewSession:
        self.recording_session = FakePreviewSession()
        self.recording_session.start()
        self.director_status = DirectorStatus(
            at_ms=0,
            current_camera_id="camera_1",
            auto_enabled=True,
            face_detected=True,
            accepted_camera_id="camera_1",
            pending_camera_id=None,
            pending_progress=0.0,
            best_angle_degrees=0.0,
            second_best_angle_degrees=30.0,
            ambiguous=False,
            smoothing_reset_required=False,
        )
        return self.recording_session

    def manual_cut(self, camera_id: str) -> SimpleNamespace:
        assert self.director_status is not None
        self.manual_cuts.append(camera_id)
        self.director_status = replace(self.director_status, current_camera_id=camera_id)
        return SimpleNamespace(status=self.director_status, event=object())

    def set_director_auto(self, enabled: bool) -> DirectorStatus:
        assert self.director_status is not None
        self.director_status = replace(self.director_status, auto_enabled=enabled)
        return self.director_status

    def pause_recording(self) -> SimpleNamespace:
        self.pause_calls += 1
        return SimpleNamespace(start_ms=1_000, end_ms=None)

    def resume_recording(self) -> SimpleNamespace:
        self.resume_calls += 1
        return SimpleNamespace(start_ms=1_000, end_ms=2_500)

    def finish_and_render(self, *, cancel_event) -> SimpleNamespace:
        del cancel_event
        self.finish_gate.wait(timeout=3)
        self.last_source = SimpleNamespace(paths=self.current_paths)
        self.render_calls += 1
        if self.fail_first_render:
            self.fail_first_render = False
            raise RuntimeError("forced render failure")
        return self._result()

    def stop_recording(self) -> None:
        if self.recording_session is not None:
            self.recording_session.stop()

    def finish_source_recording(self) -> SimpleNamespace:
        self.stop_recording()
        self.last_source = SimpleNamespace(paths=self.current_paths)
        return self.last_source

    def render_current(self, *, cancel_event) -> SimpleNamespace:
        del cancel_event
        self.render_calls += 1
        return self._result().render

    def _result(self) -> SimpleNamespace:
        output = self.current_paths.root / "final_gazecut.mp4"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"simulated validated video")
        return SimpleNamespace(
            source=SimpleNamespace(paths=self.current_paths),
            render=SimpleNamespace(
                output_path=output,
                duration_seconds=3.0,
            ),
        )


class FakePhysicalWorkflow(FakeWorkflow, PhysicalRecordingWorkflow):
    @property
    def active_session(self) -> FakePreviewSession | None:
        session = self.recording_session
        return session if session is not None and session.is_running else None

    @property
    def director_status(self) -> DirectorStatus | None:
        return getattr(self, "_fake_director_status", None)

    @director_status.setter
    def director_status(self, value: DirectorStatus | None) -> None:
        self._fake_director_status = value

    def __init__(self, setup: PhysicalRecordingSetup) -> None:
        FakeWorkflow.__init__(self)
        self.setup = setup
        self.output_root = self.output_directory
        self.close_calls = 0
        self.recording_count = 0
        self.director_preset = STABLE_PRESET
        self.calibration_profile = None
        self.session_folder: Path | None = None
        self.new_session_calls = 0
        self._presentation_layout: OverlayLayout | None = None
        self._screen_capture_source: ScreenCaptureSource | None = None
        self._screen_capture_backend = None
        self._presentation_start_view = ProgramView.SCREEN_WITH_CAMERA
        self._program_view = ProgramView.SCREEN_WITH_CAMERA
        self.program_view_changes: list[ProgramView] = []
        self.final_video_start_calls = 0

    @property
    def presentation_enabled(self) -> bool:
        return self._presentation_layout is not None

    @property
    def screen_capture_source(self) -> ScreenCaptureSource | None:
        return self._screen_capture_source

    @property
    def current_program_view(self) -> ProgramView:
        return self._program_view

    def configure_presentation(self, source, backend, layout) -> None:
        self._screen_capture_source = source
        self._screen_capture_backend = backend
        self._presentation_layout = layout
        if layout is None:
            self._presentation_start_view = ProgramView.SCREEN_WITH_CAMERA

    def set_program_view(self, view: ProgramView) -> SimpleNamespace:
        self._program_view = ProgramView(view)
        self.program_view_changes.append(self._program_view)
        return SimpleNamespace(at_ms=1000, view=self._program_view)

    def mark_final_video_start(self) -> int:
        self.final_video_start_calls += 1
        return 3_000

    def start_recording(self) -> FakePreviewSession:
        self.recording_count += 1
        if self.presentation_enabled:
            self._program_view = self.presentation_start_view
        if self.session_folder is None:
            self.session_folder = self.output_root / "GazeCut_test-session"
        root = self.session_folder / ".gazecut" / f"session-{self.recording_count}"
        self.current_paths = SimpleNamespace(
            root=root,
            source_master=root / "source_grid.mkv",
        )
        return FakeWorkflow.start_recording(self)

    def storage_assessment(self) -> StorageAssessment:
        return StorageAssessment(free_bytes=80 * 1024**3)

    def _result(self) -> SimpleNamespace:
        assert self.session_folder is not None
        assert self.recording_name is not None
        output = self.session_folder / f"{self.recording_name}.mp4"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"simulated validated video")
        return SimpleNamespace(
            source=SimpleNamespace(paths=self.current_paths),
            render=SimpleNamespace(
                output_path=output,
                duration_seconds=3.0,
            ),
        )

    def close(self) -> None:
        self.close_calls += 1

    def begin_new_session(self) -> None:
        self.new_session_calls += 1
        self.session_folder = None
        self.recording_name = None
        self.current_paths = None
        self.last_source = None
        self._program_view = ProgramView.SCREEN_WITH_CAMERA

    def set_director_preset(self, preset) -> None:
        self.director_preset = preset

    def apply_sync_measurement(self, measurement) -> None:
        self.setup = self.setup.with_sync_plan(measurement.delay_plan)

    def apply_frame_corrections(self, corrections) -> None:
        self.setup = self.setup.with_frame_corrections(corrections)


class FakeCalibrationCoordinator:
    def __init__(self) -> None:
        self.start_calls = 0
        self.retry_calls = 0
        self.restart_calls = 0
        self.close_calls = 0
        self.release_calls = 0
        self.released_observer = FakeDirectionObserver()
        self.status_value = _calibration_status(CalibrationPhase.READY)

    def status(self) -> CalibrationStatus:
        return self.status_value

    def start_current_target(self) -> None:
        self.start_calls += 1
        self.status_value = _calibration_status(CalibrationPhase.PREPARING)

    def retry_current_target(self) -> None:
        self.retry_calls += 1
        self.status_value = _calibration_status(CalibrationPhase.PREPARING)

    def restart(self) -> None:
        self.restart_calls += 1
        self.status_value = _calibration_status(CalibrationPhase.READY)

    def close(self) -> None:
        self.close_calls += 1

    def release_observer(self):
        self.release_calls += 1
        return self.released_observer


class FakeDirectionObserver:
    def __init__(self) -> None:
        self.close_calls = 0
        self.smoothing_alpha = STABLE_PRESET.smoothing_alpha

    def observe_rgb_frame(self, _frame, at_ms: int) -> DirectionSample:
        return DirectionSample(at_ms, True, (0.0, 0.0, 1.0))

    def observe_camera_rgb_frame(self, camera_index, frame, at_ms: int) -> DirectionSample:
        directions = ((0.0, 0.0, 1.0), (0.5, 0.0, 0.866))
        return DirectionSample(at_ms, True, directions[camera_index])

    def observe_camera_rgb_frames(self, rgb_frames, at_ms: int):
        return tuple(
            self.observe_camera_rgb_frame(index, frame, at_ms)
            for index, frame in enumerate(rgb_frames)
        )

    def reset_smoothing(self, _camera_index=None) -> None:
        return

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        self.smoothing_alpha = smoothing_alpha

    def begin_timeline(self) -> None:
        return

    def close(self) -> None:
        self.close_calls += 1


def _physical_inventory_and_selection() -> tuple[DeviceInventory, PhysicalInputSelection]:
    camera_catalogs = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),),
        )
        for index in range(1, 3)
    )
    audio_catalog = DeviceModeCatalog(
        DirectShowDevice("audio", "Microphone", "@microphone", 0),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    inventory = DeviceInventory(
        camera_catalogs,
        (audio_catalog,),
        selected_h264_encoder="h264_qsv",
        ffmpeg_version="ffmpeg version test",
    )
    selection = PhysicalInputSelection(
        tuple(CameraInput(catalog.device, catalog.video_modes[0]) for catalog in camera_catalogs),
        MicrophoneInput(audio_catalog.device, audio_catalog.audio_modes[0]),
    )
    return inventory, selection


def _optimization_inventory_and_selection() -> tuple[
    DeviceInventory,
    PhysicalInputSelection,
]:
    camera_catalogs = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(
                VideoMode(1920, 1080, 30, codec="mjpeg"),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
        )
        for index in range(1, 3)
    )
    audio_catalog = DeviceModeCatalog(
        DirectShowDevice("audio", "Microphone", "@microphone", 0),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    inventory = DeviceInventory(
        camera_catalogs,
        (audio_catalog,),
        selected_h264_encoder="h264_qsv",
        ffmpeg_version="ffmpeg version test",
    )
    selection = PhysicalInputSelection(
        tuple(CameraInput(catalog.device, catalog.video_modes[0]) for catalog in camera_catalogs),
        MicrophoneInput(audio_catalog.device, audio_catalog.audio_modes[0]),
    )
    return inventory, selection


def _capture_resource_samples(*, constrained: bool = False):
    samples = iter(
        (
            CaptureResourceSample(
                0,
                8,
                100,
                40,
                1,
                1,
                200 * 1024**2,
                250 * 1024**2,
            ),
            CaptureResourceSample(
                10,
                8,
                180,
                42 if constrained else 80,
                20 if constrained else 2,
                40 if constrained else 4,
                210 * 1024**2,
                260 * 1024**2,
            ),
        )
    )
    return lambda _process_id: next(samples)


def _assert_vertical_stack_has_no_overlap(widgets) -> None:
    def window_geometry(widget):
        # Window coordinates avoid per-monitor global scaling drift on Windows.
        top_left = widget.mapTo(widget.window(), QPoint(0, 0))
        return QRect(top_left, widget.size())

    visible = sorted(
        ((widget, window_geometry(widget)) for widget in widgets if widget.isVisible()),
        key=lambda item: item[1].top(),
    )
    for (current, current_geometry), (following, following_geometry) in pairwise(visible):
        assert current_geometry.bottom() < following_geometry.top(), (
            current.objectName(),
            following.objectName(),
        )


def _calibration_status(
    phase: CalibrationPhase,
    *,
    error_message: str | None = None,
    face_detected: bool | None = None,
) -> CalibrationStatus:
    complete = phase is CalibrationPhase.COMPLETE
    return CalibrationStatus(
        phase=phase,
        current_camera_id="camera_2" if complete else "camera_1",
        current_index=1 if complete else 0,
        camera_count=2,
        progress=1.0 if complete else 0.25,
        remaining_ms=0 if complete else 750,
        face_detected=(
            phase is not CalibrationPhase.FAILED if face_detected is None else face_detected
        ),
        current_valid_samples=14 if complete else 3,
        targets=(
            CalibrationTargetStatus("camera_1", complete, 15 if complete else 0, 12, 1.2),
            CalibrationTargetStatus("camera_2", complete, 15 if complete else 0, 12, 1.4),
        ),
        calibrations=(
            (
                CameraCalibration("camera_1", (0.0, 0.0, 1.0), 14.0),
                CameraCalibration("camera_2", (0.5, 0.0, 0.866), 14.0),
            )
            if complete
            else ()
        ),
        director_ready=complete,
        error_message=error_message,
    )


def _pass_device_check(window, physical_session, qtbot) -> None:
    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    selection = window._pending_physical_selection
    assert selection is not None
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()
    assert window.last_device_check is not None
    assert window.last_device_check.passed


def test_application_icon_is_a_loadable_packaged_resource(qapp) -> None:
    del qapp
    icon = application_icon()
    sizes = {(size.width(), size.height()) for size in icon.availableSizes()}

    assert APPLICATION_ICON_PATH.is_file()
    assert not icon.isNull()
    if APPLICATION_ICON_PATH.suffix == ".ico":
        assert {(16, 16), (32, 32), (256, 256)} <= sizes
    else:
        assert max(width for width, _height in sizes) >= 256


def test_desktop_recovers_only_when_requested_and_does_not_scan_after_completion(
    tmp_path, qtbot
) -> None:
    session_root = tmp_path / "GazeCut_2026-07-29_10-00-00_abcdef12"
    session_root.mkdir()
    paths = SessionPaths(session_root)
    candidate = RecoveryCandidate(
        paths=paths,
        state=SessionState.RECOVERABLE,
        created_at_utc="2026-07-29T16:00:00Z",
        source_kind="physical",
        media_info=MediaInfo(
            path=paths.source_master,
            duration_seconds=24.0,
            size_bytes=24_000_000,
            video_width=1280,
            video_height=720,
            video_codec="h264",
            audio_codec="aac",
            audio_sample_rate_hz=48_000,
            audio_channels=2,
        ),
        events=(),
        truncated_journal_tail=False,
    )
    workflow = FakeWorkflow()
    opened: list[Path] = []
    recovered: list[RecoveryCandidate] = []
    scans: list[object] = []

    def scanner(*_args):
        scans.append(object())
        if len(scans) == 1:
            return RecoveryScanResult((candidate,), ())
        return RecoveryScanResult((), ())

    def renderer(active_workflow, selected, *, cancel_event):
        del cancel_event
        recovered.append(selected)
        active_workflow.last_source = SimpleNamespace(paths=paths)
        return active_workflow._result()

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        recovery_roots=(tmp_path,),
        recovery_scanner=scanner,
        recovery_renderer=renderer,
        folder_opener=lambda path: opened.append(path) is None,
        auto_start=False,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.wait(20)
    assert scans == []
    assert window.idle_welcome_panel.isVisible()
    assert not window.recovery_dialog.isVisible()
    window.recover_recording_action.trigger()
    qtbot.waitUntil(window.recovery_button.isEnabled)
    assert "24.0 seconds" in window.recovery_label.text()
    assert window.recovery_dialog.isVisible()
    window.recovery_folder_button.click()
    assert opened == [session_root]

    window.recovery_button.click()
    qtbot.waitUntil(lambda: window.record_button.text() == "Choose recording setup")

    assert recovered == [candidate]
    assert window.mode_badge.text() == "VIDEO SAVED"
    assert "Choose a recording setup" in window.device_summary_label.text()
    qtbot.wait(20)
    assert len(scans) == 1
    assert not window.recovery_dialog.isVisible()
    window.close()


def test_desktop_isolates_corrupt_recovery_item_without_enabling_render(
    tmp_path,
    qtbot,
) -> None:
    issue_root = tmp_path / "GazeCut_corrupt"
    issue = RecoveryIssue(issue_root, "manifest is corrupt")
    workflow = FakeWorkflow()

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        recovery_roots=(tmp_path,),
        recovery_scanner=lambda *_args: RecoveryScanResult((), (issue,)),
        auto_start=False,
    )
    qtbot.addWidget(window)
    window.show()
    window.recover_recording_action.trigger()
    qtbot.waitUntil(window.recovery_folder_button.isEnabled)

    assert not window.recovery_button.isEnabled()
    assert window.recovery_folder_button.isEnabled()
    assert window.recovery_close_button.isEnabled()
    assert window.recovery_dismiss_button.isEnabled()
    assert window.recovery_title.text() == "Recording details need attention"
    window.close()


def test_desktop_recovery_can_close_without_skipping_or_skip_a_take(
    tmp_path,
    qtbot,
) -> None:
    issue_root = (tmp_path / "GazeCut_interrupted").resolve()
    issue = RecoveryIssue(issue_root, "manifest is corrupt")
    result = RecoveryScanResult((), (issue,))
    workflow = FakeWorkflow()
    dismissed: list[Path] = []

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        recovery_roots=(tmp_path,),
        recovery_scanner=lambda *_args: result,
        recovery_dismisser=lambda path: dismissed.append(path),
        auto_start=False,
    )
    qtbot.addWidget(window)
    window.show()
    window.recover_recording_action.trigger()
    qtbot.waitUntil(window.recovery_dismiss_button.isEnabled)

    window.recovery_close_button.click()

    assert window.recovery_dialog.isHidden()
    assert dismissed == []
    window._start_recovery_scan()
    qtbot.waitUntil(window.recovery_dismiss_button.isEnabled)

    window.recovery_dismiss_button.click()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert window.recovery_title.text() == "No recordings need recovery"
    assert dismissed == [issue_root]
    window._start_recovery_scan()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert window.recovery_dialog.isVisible()
    assert not window.recovery_dismiss_button.isEnabled()
    window.close()


@pytest.mark.parametrize("failure", ["disk", "busy", "cancelled", "missing", "silent"])
def test_recovery_failure_keeps_visible_retry_for_same_recording(tmp_path, qtbot, failure):
    paths = SessionPaths(tmp_path / "GazeCut_interrupted")
    paths.root.mkdir()
    paths.source_master.write_bytes(b"retained source fixture")
    media = MediaInfo(paths.source_master, 3.0, 23, 1280, 720, "h264", "aac", 48000, 2)
    candidate = RecoveryCandidate(
        paths, SessionState.RECORDING, "2026-09-05T19:00:00Z", "physical", media, (), False
    )
    workflow = FakeWorkflow()
    # A failed source load must never offer the unrelated last source as its retry.
    unrelated = workflow.current_paths
    workflow.last_source = SimpleNamespace(paths=unrelated)
    attempts = []
    release = threading.Event()

    def renderer(active_workflow, selected, *, cancel_event):
        attempts.append(selected.paths)
        assert release.wait(3)
        if len(attempts) == 1:
            if failure == "silent":
                from gazecut.media.renderer import RecordingAudioError

                raise RecordingAudioError("No usable microphone sound. Make a speaking test.")
            if failure == "cancelled":
                assert cancel_event.is_set()
            raise OSError(f"controlled {failure} failure")
        active_workflow.current_paths = selected.paths
        return active_workflow._result()

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        auto_start=False,
        recovery_renderer=renderer,
    )
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window.show()
    window._recovery_scan_completed(RecoveryScanResult((candidate,), ()))
    try:
        window._open_recovery_review()
        window.recovery_button.click()
        qtbot.waitUntil(lambda: len(attempts) == 1)
        assert window._processing
        assert not window.recovery_dialog.isVisible()
        assert not window.recovery_check_button.isEnabled()
        window._start_recovery_render()
        assert len(attempts) == 1
        if failure == "cancelled":
            window.cancel_button.click()
        release.set()
        qtbot.waitUntil(lambda: not window._processing)
        assert window.recovery_dialog.isVisible()
        if failure == "silent":
            assert not window.recovery_button.isEnabled()
            assert window.recovery_folder_button.isEnabled()
            assert "speaking test" in window.recovery_label.text()
            assert paths.source_master.read_bytes() == b"retained source fixture"
            return
        assert window.recovery_button.isVisible() and window.recovery_button.isEnabled()
        assert window.recovery_dialog.isVisible()
        # Desktop focus also depends on the OS active window; check the
        # dialog's own focus target so other windows cannot steal the result.
        assert window.recovery_dialog.focusWidget() is window.recovery_close_button
        assert window.idle_welcome_panel.isVisible()
        assert "controlled" not in window.status_label.text()
        assert window.mode_badge.text() == "Ready to set up"
        assert window.recovery_details.isHidden()
        window.recovery_details_button.click()
        assert f"controlled {failure} failure" in window.recovery_details.toPlainText()
        assert not window.record_button.isVisible()
        assert not window._retry_available
        assert workflow.current_paths == unrelated
        assert window.recovery_title.text() == (
            "Video creation cancelled" if failure == "cancelled" else "Video not created"
        )
        window.recovery_button.click()
        qtbot.waitUntil(lambda: not window._processing)
        assert attempts == [paths, paths]
        assert paths.source_master.read_bytes() == b"retained source fixture"
        assert window.play_completed_video_button.isVisible()
        assert window._active_recovery_candidate is None
    finally:
        release.set()
        qtbot.waitUntil(lambda: not window._processing)
        window.close()


@pytest.mark.parametrize(
    "kind,title",
    [
        ("missing_source", "Recording file missing"),
        ("unusable_source", "Recording cannot be used"),
        ("unavailable", "Recording folder unavailable"),
        ("invalid_session", "Recording details need attention"),
    ],
)
def test_recovery_issue_recheck_and_reminder_failure_keep_files(tmp_path, qtbot, kind, title):
    folder = tmp_path / ("GazeCut_café_" + "recording_" * 12)
    folder.mkdir()
    retained = folder / "retained.txt"
    retained.write_bytes(b"original diagnostic fixture")
    workflow = FakeWorkflow()
    result = RecoveryScanResult((), (RecoveryIssue(folder, "diagnostic only", kind),))
    scans, dismissed = [], []

    def scanner(*_args):
        scans.append(True)
        return result

    def dismiss(path):
        dismissed.append(path)
        if len(dismissed) == 1:
            raise PermissionError("controlled settings failure")

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        auto_start=False,
        recovery_roots=(tmp_path,),
        recovery_scanner=scanner,
        recovery_dismisser=dismiss,
        folder_opener=lambda _: False,
    )
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window.show()
    window._start_recovery_scan()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert window.recovery_title.text() == title
    assert not window.recovery_button.isEnabled()
    assert "Your files are kept" in window.recovery_skip_help.text()
    assert window.recovery_label.textFormat() == Qt.TextFormat.PlainText
    window.recovery_folder_button.click()
    assert str(folder) in window.status_label.text()
    window.recovery_check_button.click()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert len(scans) == 2
    window.recovery_dismiss_button.click()
    assert window.recovery_dialog.isVisible()
    assert window.recovery_dismiss_button.isEnabled()
    assert folder not in window._dismissed_recovery_sessions
    assert "could not be saved" in window.recovery_label.text()
    window.recovery_dismiss_button.click()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert window.recovery_title.text() == "No recordings need recovery"
    assert folder in window._dismissed_recovery_sessions
    assert retained.read_bytes() == b"original diagnostic fixture"
    window.close()


def test_recovery_scan_failure_can_retry_without_restart(tmp_path, qtbot):
    workflow = FakeWorkflow()
    attempts = []

    def scanner(*_args):
        attempts.append(True)
        if len(attempts) == 1:
            raise PermissionError("controlled unavailable drive")
        return RecoveryScanResult((), ())

    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        auto_start=False,
        recovery_roots=(tmp_path,),
        recovery_scanner=scanner,
    )
    qtbot.addWidget(window)
    window.show()
    window._start_recovery_scan()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert window.recovery_check_button.isEnabled()
    assert not window.recovery_button.isEnabled()
    window.recovery_check_button.click()
    qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
    assert len(attempts) == 2
    assert window.recovery_dialog.isVisible()
    assert window.recovery_title.text() == "No recordings need recovery"
    window.close()


def test_qimage_conversion_copies_complete_bgr24_frame() -> None:
    spec = PreviewSpec(width=4, height=2, fps=10)
    frame = PreviewFrame(
        sequence=0,
        captured_at_monotonic=1.0,
        data=bytes([255, 0, 0] * 8),
    )

    image = qimage_from_bgr24(frame, spec)

    assert image.size() == QSize(4, 2)
    assert image.format() == image.Format.Format_BGR888
    assert image.sizeInBytes() == spec.frame_size


def test_single_camera_preview_fills_the_canvas(qtbot) -> None:
    canvas = SourceGridCanvas()
    qtbot.addWidget(canvas)
    canvas.resize(640, 360)
    canvas.set_camera_labels(("Camera 1", "Unused", "Unused", "Unused"))
    source = QImage(1280, 720, QImage.Format.Format_RGB32)
    source.fill(QColor("#05080d"))
    painter = QPainter(source)
    painter.fillRect(QRect(0, 0, 640, 360), QColor("#d33f49"))
    painter.end()
    canvas.set_image(source)
    rendered = QImage(canvas.size(), QImage.Format.Format_RGB32)
    rendered.fill(QColor("#05080d"))

    canvas.render(rendered)

    assert canvas.active_camera_count == 1
    assert rendered.pixelColor(rendered.width() // 2, rendered.height() // 2) == QColor("#d33f49")


def test_presentation_preview_composes_screen_and_fifties_camera_shape(qtbot) -> None:
    canvas = PresentationPreviewCanvas()
    qtbot.addWidget(canvas)
    canvas.resize(640, 360)
    screen = QImage(1920, 1080, QImage.Format.Format_RGB32)
    screen.fill(QColor("#2474d2"))
    grid = QImage(400, 200, QImage.Format.Format_RGB32)
    grid.fill(QColor("#101010"))
    painter = QPainter(grid)
    painter.fillRect(QRect(0, 0, 200, 100), QColor("#d33f49"))
    painter.end()
    canvas.set_screen_image(screen)
    canvas.set_grid_image(grid)
    canvas.set_layout(LAYOUT_BOTTOM_RIGHT)
    rendered = QImage(canvas.size(), QImage.Format.Format_RGB32)
    rendered.fill(QColor("#000000"))

    canvas.render(rendered)

    assert rendered.pixelColor(320, 180) == QColor("#2474d2")
    assert rendered.pixelColor(515, 300) == QColor("#2474d2")
    assert rendered.pixelColor(540, 292) == QColor("#d33f49")

    canvas.set_program_view(ProgramView.FULL_CAMERA)
    canvas.render(rendered)

    assert rendered.pixelColor(320, 180) == QColor("#d33f49")


def test_presentation_camera_center_crops_widescreen_source_for_four_three_frame() -> None:
    source = QRectF(0, 0, 1600, 900)

    cropped = _aspect_fill_source_rect(source, 4 / 3)

    assert cropped == QRectF(200, 0, 1200, 900)


def test_presentation_camera_center_crops_widescreen_source_for_square_frame() -> None:
    source = QRectF(0, 0, 1600, 900)

    assert _aspect_fill_source_rect(source, 1) == QRectF(350, 0, 900, 900)


def test_fifties_screen_curves_top_and_bottom_to_match_the_sides() -> None:
    rect = QRectF(0, 0, 512, 384)

    path = _fifties_screen_path(rect)
    bounds = path.boundingRect()

    assert bounds.left() == pytest.approx(rect.left(), abs=0.1)
    assert bounds.right() == pytest.approx(rect.right(), abs=0.1)
    assert bounds.top() == pytest.approx(rect.top(), abs=0.1)
    assert bounds.bottom() == pytest.approx(rect.bottom(), abs=0.1)
    assert path.contains(QPointF(rect.center().x(), rect.top() + 2))
    assert path.contains(QPointF(rect.center().x(), rect.bottom() - 2))
    assert not path.contains(QPointF(rect.left() + 40, rect.top() + 2))
    assert not path.contains(QPointF(rect.left() + 40, rect.bottom() - 2))


def test_ready_workspace_keeps_essential_choices_visible_at_minimum_size(qtbot) -> None:
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window.recording_setup_panel.show()
    window.recording_details_panel.show()
    window.presentation_camera_only_button.setChecked(True)
    window._show_camera_only_presentation_guidance()
    window.device_bar.hide()
    window.header_subtitle.hide()
    window.output_label.hide()
    window.show()

    qtbot.waitUntil(
        lambda: (
            window.recording_name_input.visibleRegion().boundingRect().height()
            == window.recording_name_input.height()
        )
    )

    _assert_vertical_stack_has_no_overlap(
        (
            window.header,
            window.recording_workspace,
            window.status_bar,
        )
    )
    panel_geometry = window.recording_setup_panel.geometry()
    preview_geometry = window.preview_canvas.geometry()
    assert panel_geometry.right() < preview_geometry.left()
    assert window.recording_setup_panel.height() == window.recording_workspace.height()
    assert not window.recording_details_scroll.verticalScrollBar().isVisible()
    assert not window.recording_details_scroll.horizontalScrollBar().isVisible()
    assert window.presentation_options_row.isHidden()
    assert window.presentation_status_label.isHidden()
    assert window.directing_preset_row.isHidden()
    assert not window.recording_folder_row.isVisible()
    assert not window.recording_technical_details.isVisible()
    for control in (
        window.recording_name_input,
        window.presentation_camera_only_button,
        window.presentation_picture_in_picture_button,
        window.presentation_picture_in_picture_help,
        window.advanced_recording_button,
    ):
        assert control.height() >= control.minimumSizeHint().height()
        assert control.visibleRegion().boundingRect().height() == control.height()
    for choice in (
        window.presentation_camera_only_button,
        window.presentation_picture_in_picture_button,
    ):
        assert choice.width() >= choice.minimumSizeHint().width()
        assert choice.visibleRegion().boundingRect().width() == choice.width()

    window.advanced_recording_button.click()
    assert window.directing_preset_row.isVisible()
    assert window.recording_folder_row.isVisible()
    assert window.recording_technical_details.isVisible()
    assert "save location is shown below" in window.recording_technical_details.text()
    assert window.advanced_recording_button.text() == "Hide advanced options"
    window.advanced_recording_button.click()
    assert window.directing_preset_row.isHidden()


def test_ready_workspace_keeps_picture_in_picture_controls_usable_at_minimum_size(
    qtbot,
) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    backend = FakeScreenCaptureBackend()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window._show_standard_workspace()
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()
    window.show()

    window.presentation_picture_in_picture_button.click()
    qtbot.waitUntil(lambda: window.presentation_options_row.isVisible())

    assert workflow.presentation_enabled
    assert not window.recording_details_scroll.horizontalScrollBar().isVisible()
    assert window.presentation_display_combo.isEnabled()
    assert window.presentation_corner_combo.isEnabled()
    assert window.presentation_start_view_combo.isEnabled()
    for control in (
        window.presentation_picture_in_picture_button,
        window.presentation_display_combo,
        window.presentation_corner_combo,
        window.presentation_start_view_combo,
        window.record_button,
    ):
        assert control.visibleRegion().boundingRect().width() == control.width()
        assert control.visibleRegion().boundingRect().height() == control.height()
    assert not window.recording_folder_row.isVisible()
    assert not window.recording_technical_details.isVisible()
    window.close()


def test_ready_workspace_uses_safe_default_name_and_keyboard_start(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    confirmations: list[str] = []
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_confirmation=lambda message: confirmations.append(message) or True,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window._show_standard_workspace()
    window.recording_setup_panel.show()
    window._set_recording_details_visible(True)
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()
    window.show()

    assert window.recording_name_input.text() == "Video 1"
    assert window.recording_name_preview.objectName() == "Subtitle"
    assert window.record_button.isEnabled()
    assert not window.recording_folder_row.isVisible()
    assert not window.recording_technical_details.isVisible()

    window.record_button.setFocus(Qt.FocusReason.OtherFocusReason)
    qtbot.keyClick(window.record_button, Qt.Key.Key_Space)

    assert workflow.recording_session is not None
    assert workflow.recording_session.is_running
    assert confirmations == []
    window._display_frame(PreviewFrame(0, 1.0, bytes(workflow.recording_session.spec.frame_size)))
    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    window.close()


def test_ready_workspace_ignores_second_mouse_activation_in_double_click(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_confirmation=lambda _message: True,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window._show_standard_workspace()
    window.recording_setup_panel.show()
    window._set_recording_details_visible(True)
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()
    window.show()

    qtbot.mouseClick(window.record_button, Qt.MouseButton.LeftButton)
    first_session = workflow.recording_session
    qtbot.mouseDClick(window.record_button, Qt.MouseButton.LeftButton)

    assert workflow.recording_count == 1
    assert workflow.recording_session is first_session
    assert first_session is not None and first_session.is_running
    assert not window._processing
    window._display_frame(PreviewFrame(0, 1.0, bytes(first_session.spec.frame_size)))
    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    window.close()


def test_calibration_workspace_keeps_controls_beside_preview_on_a_scaled_screen(qtbot) -> None:
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(1504, 782)
    window.recovery_dialog.show()
    window.microphone_meter_panel.show()
    window.calibration_instruction_label.setText(
        "Camera 3 needs another try. Camera 3 has 0 valid samples; at least 12 are "
        "required after the preparation period. Look directly into Camera 3 and retry."
    )
    window.calibration_face_label.setText("Camera 3 calibration view: face detected")
    window.calibration_targets_label.setText(
        "Camera 1: ready · 16 samples · 0.8° spread  |  Camera 2: ready · 16 "
        "samples · 4.1° spread  |  Camera 3: current · 0 samples"
    )
    window.calibration_start_button.hide()
    window.calibration_retry_button.show()
    window.calibration_details_button.setChecked(True)

    window._show_calibration_workspace()
    window.show()

    qtbot.waitUntil(lambda: window.recording_workspace.height() > 0)
    _assert_vertical_stack_has_no_overlap(
        (
            window.header,
            window.device_bar,
            window.recording_workspace,
            window.output_label,
            window.status_bar,
        )
    )
    assert window.recovery_dialog.isHidden()
    assert window.microphone_meter_panel.isHidden()
    assert window.back_button.isVisible()
    assert window.back_button.isEnabled()
    panel_geometry = window.calibration_panel.geometry()
    preview_geometry = window.preview_canvas.geometry()
    assert panel_geometry.right() < preview_geometry.left()
    assert window.calibration_panel.height() == window.recording_workspace.height()
    assert not window.calibration_scroll.horizontalScrollBar().isVisible()
    assert not window.calibration_scroll.verticalScrollBar().isVisible()
    for control in (
        window.calibration_instruction_label,
        window.calibration_targets_label,
        window.calibration_retry_button,
        window.calibration_restart_button,
    ):
        assert control.height() >= control.minimumSizeHint().height()
        assert control.visibleRegion().boundingRect().height() == control.height()
        assert control.visibleRegion().boundingRect().width() == control.width()
    assert (
        window.calibration_progress.visibleRegion().boundingRect().height()
        == window.calibration_progress.height()
    )
    assert (
        window.calibration_progress.visibleRegion().boundingRect().width()
        == window.calibration_progress.width()
    )


def test_desktop_default_ready_screen_exposes_picture_in_picture_choice(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    backend = FakeScreenCaptureBackend()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()

    assert window.presentation_camera_only_button.isChecked()
    assert window.presentation_camera_only_button.text() == "Camera only"
    assert window.presentation_picture_in_picture_button.isVisible()
    assert window.presentation_picture_in_picture_button.text() == "Screen + camera"
    assert "picture-in-picture" in window.presentation_picture_in_picture_help.text()
    assert window.presentation_options_row.isHidden()
    assert window.presentation_status_label.isHidden()
    assert not window.presentation_display_combo.isEnabled()
    assert not window.presentation_corner_combo.isEnabled()
    assert window.presentation_display_combo.currentText() == "Choose Screen + camera above"
    assert window.presentation_corner_combo.currentText() == "Choose Screen + camera above"
    assert not workflow.presentation_enabled
    assert backend.capability_calls == 0
    assert backend.enumerate_calls == 0
    assert window.record_button.text() == "Start recording"
    window.close()


@pytest.mark.parametrize("starts_full_camera", [False, True])
def test_desktop_presentation_choices_and_live_view_switch_are_visible(
    qtbot, starts_full_camera
) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    backend = FakeScreenCaptureBackend()
    confirmations: list[str] = []
    screen = QImage(1920, 1080, QImage.Format.Format_RGB32)
    screen.fill(QColor("#2474d2"))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        recording_confirmation=lambda message: confirmations.append(message) or True,
        screen_capture_backend=backend,
        screen_preview_provider=lambda _source: screen,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window.resize(1504, 782)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window.recording_details_panel.show()
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()
    window.recording_name_input.setText("Presentation Test")

    assert not window.presentation_start_view_combo.isVisible()
    window.presentation_picture_in_picture_button.click()

    assert workflow.presentation_enabled
    assert window.presentation_picture_in_picture_button.isChecked()
    assert not window.presentation_camera_only_button.isChecked()
    assert window.presentation_options_row.isVisible()
    assert window.presentation_status_label.isVisible()
    assert window.presentation_display_combo.isEnabled()
    assert window.presentation_corner_combo.isEnabled()
    assert window.presentation_display_combo.count() == 2
    assert window.presentation_display_combo.itemText(0) == "Display 1 · Primary"
    assert "private" not in window.presentation_display_combo.itemText(0)
    assert window.presentation_corner_combo.count() == 4
    assert window.presentation_canvas.isVisible()
    assert not window.preview_canvas.isVisible()
    assert window.record_button.text() == "Start recording"

    assert window.presentation_start_view_combo.currentText() == "Screen + camera"
    if starts_full_camera:
        window.presentation_start_view_combo.setCurrentText("Full camera")
    opening_scene = "Full camera" if starts_full_camera else "Screen + camera"
    opening_view = ProgramView.FULL_CAMERA if starts_full_camera else ProgramView.SCREEN_WITH_CAMERA
    window.presentation_display_combo.setCurrentIndex(1)
    window.presentation_corner_combo.setCurrentIndex(3)

    assert backend.enumerate_calls == 1
    assert workflow.screen_capture_source == backend.sources[1]
    assert workflow.presentation_start_view is opening_view
    assert workflow._presentation_layout == LAYOUT_TOP_LEFT
    assert window.presentation_canvas._layout == LAYOUT_TOP_LEFT
    assert window.presentation_canvas._program_view is opening_view

    window.record_button.click()

    assert "selected display" in confirmations[0]
    assert f"starts with {opening_scene}" in confirmations[0]
    assert "even during Full camera" in confirmations[0]
    session = workflow.recording_session
    window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    assert window.mode_badge.text() == "RECORDING"
    assert window.presentation_program_bar.isVisible()
    assert not window.header_llm_settings_button.isVisible()
    assert window.presentation_canvas.size() == window.recording_workspace.size()
    assert window._screen_preview_timer.interval() == PRESENTATION_PREVIEW_INTERVAL_MS == 200
    assert window.presentation_program_label.text() == f"LIVE SCENE · {opening_scene}"
    assert window.presentation_screen_button.text() == "Screen + camera"
    assert window.presentation_camera_button.text() == "Full camera"
    assert window.presentation_screen_button.isEnabled()
    assert window.presentation_camera_button.isEnabled()
    assert window.presentation_screen_button.isChecked() is not starts_full_camera
    assert window.presentation_camera_button.isChecked() is starts_full_camera
    for control in (
        window.presentation_program_label,
        window.presentation_screen_button,
        window.presentation_camera_button,
    ):
        assert control.width() >= control.minimumSizeHint().width()
        assert control.visibleRegion().boundingRect().width() == control.width()
    director_before = workflow.director_status

    scenes = (
        (window.presentation_camera_button, ProgramView.FULL_CAMERA),
        (window.presentation_screen_button, ProgramView.SCREEN_WITH_CAMERA),
    )
    if starts_full_camera:
        scenes = scenes[::-1]
    for button, view in scenes:
        button.click()
        assert window.presentation_program_label.text() == f"LIVE SCENE · {button.text()}"
        assert window.presentation_canvas._program_view is view
        assert button.isChecked()

    assert workflow.program_view_changes == [view for _, view in scenes]
    assert workflow.director_status == director_before

    assert workflow.recording_session is not None
    workflow.recording_session.frames.publish(
        PreviewFrame(
            sequence=0,
            captured_at_monotonic=1.0,
            data=bytes(workflow.recording_session.spec.frame_size),
        )
    )
    qtbot.waitUntil(window.pause_button.isEnabled)
    window.pause_button.click()
    window.pause_button.click()

    assert window.mode_badge.text() == "RESUMING FINAL VIDEO"
    window.resize(1895, 917)
    workflow.finish_gate.clear()
    window.record_button.click()
    try:
        qtbot.waitUntil(
            lambda: window.presentation_canvas.size() == window.recording_workspace.size()
        )
        assert window._processing
        assert not window.header_llm_settings_button.isVisible()
        assert not window.presentation_program_bar.isVisible()
        assert window.cancel_button.isVisible()
        assert window.presentation_canvas.height() > window.height() * 0.75
    finally:
        workflow.finish_gate.set()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    assert window.completion_controls.width() > window.width() * 0.85
    window.close()
    assert backend.close_calls == 1


def test_desktop_starts_physical_final_video_after_visible_readiness_countdown(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        recording_confirmation=lambda _message: True,
        recording_countdown_seconds=1,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_name_input.setText("Countdown Test")

    window.record_button.click()

    assert window.mode_badge.text() == "PREPARING CAMERAS"
    assert window.preview_canvas._recording_start_text == "PREPARING CAMERAS"
    assert not window.pause_button.isEnabled()
    assert workflow.recording_session is not None
    workflow.recording_session.frames.publish(
        PreviewFrame(
            sequence=0,
            captured_at_monotonic=1.0,
            data=bytes(workflow.recording_session.spec.frame_size),
        )
    )
    assert window._controller is not None
    window._controller.poll()

    assert window.mode_badge.text() == "REC STARTS IN 1"
    assert window.preview_canvas._recording_start_text == "1"
    assert not window.pause_button.isEnabled()
    qtbot.waitUntil(lambda: workflow.final_video_start_calls == 1, timeout=2_000)

    assert window.mode_badge.text() == "RECORDING"
    assert window.preview_canvas._recording_start_text is None
    assert window.pause_button.isEnabled()
    assert "Preparation and countdown are left out" in window.status_label.text()
    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    window.close()


def test_recording_rechecks_reopened_microphone_and_keeps_meter_live(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_countdown_seconds=1,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_name_input.setText("Microphone handoff")
    window._hold_microphone_meter_result("device-check", -12)
    assert window.microphone_meter.value() == 0
    assert window.microphone_meter.property("micState") == "waiting"
    assert "No longer listening" in window.microphone_meter_label.text()

    window._start_recording()
    session = workflow.recording_session
    assert session is not None
    session.microphone_signal_confirmed = False
    session.microphone_level_dbfs = -90
    frame = PreviewFrame(0, 1.0, bytes(session.spec.frame_size))
    window._display_frame(frame)
    window._update_microphone_meter(-90)
    assert session.microphone_check_calls == 1
    assert workflow.final_video_start_calls == 0
    assert not window._recording_countdown_timer.isActive()
    assert window.mode_badge.text() == "CHECKING MICROPHONE"
    assert "Say a few words" in window.status_label.text()
    assert window.microphone_meter_panel.isVisible()
    assert window.microphone_meter.property("micState") != "ready"

    session.microphone_signal_confirmed = True
    window._update_microphone_meter(-18)
    assert window._recording_countdown_timer.isActive()
    # A reading that is merely late is not a lost input while the check still holds.
    window._update_microphone_meter(None)
    assert window._recording_countdown_timer.isActive()
    # Losing the reopened input during countdown must block the final take.
    session.microphone_signal_confirmed = False
    window._update_microphone_meter(None)
    assert not window._recording_countdown_timer.isActive()
    window._advance_recording_countdown()
    assert window._recording_start_pending
    assert workflow.final_video_start_calls == 0
    assert window.mode_badge.text() == "CHECKING MICROPHONE"
    assert session.microphone_check_calls == 2
    session.microphone_signal_confirmed = True
    window._update_microphone_meter(-18)
    window._advance_recording_countdown()
    assert workflow.final_video_start_calls == 1
    assert window.record_button.text() == "Finish and create video"
    assert window.microphone_meter_panel.isVisible()
    window._update_microphone_meter(-90)
    assert window.microphone_meter.property("micState") != "ready"
    assert "quiet now" in window.microphone_meter_label.text()
    assert "pause" in window.microphone_meter_label.text()
    window._update_microphone_meter(None)
    assert window.microphone_meter.value() == 0
    assert "no current reading" in window.microphone_meter_label.text()
    assert session.is_running
    window.pause_button.click()
    assert window._recording_paused
    session.microphone_level_dbfs = -90
    window._controller.poll()
    assert window.microphone_meter.property("micState") != "ready"
    assert "quiet now" in window.microphone_meter_label.text()
    assert window.mode_badge.text() == "FINAL VIDEO PAUSED"
    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    window.close()


def test_paused_preview_monitors_source_microphone_and_errors_without_advancing_video(qtbot):
    session = FakePreviewSession()
    session.start()
    controller = PreviewController(session)
    levels = []
    frames = []
    states = []
    controller.microphone_level_changed.connect(levels.append)
    controller.frame_ready.connect(frames.append)
    controller.state_changed.connect(lambda state, message: states.append((state, message)))
    controller.monitor_started_session()
    controller.monitor_microphone_only()
    session.frames.publish(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    controller.poll()
    assert levels == [-12]
    assert frames == []
    controller.monitor_started_session()
    controller.poll()
    assert len(frames) == 1
    controller.monitor_microphone_only()
    session.error_message = "Input disconnected"
    controller.poll()
    assert states[-1] == ("error", "Preview stopped. Input disconnected")
    controller.pause_polling()
    session.stop()


def test_silent_recording_preparation_can_stop_without_rendering_or_deleting_source(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_countdown_seconds=0,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
    )
    qtbot.addWidget(window)
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_name_input.setText("Silent preparation")
    window.show()
    window._start_recording()
    session = workflow.recording_session
    assert session is not None
    session.microphone_signal_confirmed = False
    workflow.current_paths.root.mkdir(parents=True)
    source = workflow.current_paths.source_master
    source.write_bytes(b"recoverable source")
    window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    assert workflow.final_video_start_calls == 0
    window.record_button.click()
    assert not session.is_running
    assert not window._recording
    assert workflow.render_calls == 0
    assert source.read_bytes() == b"recoverable source"
    assert "before the final video began" in window.status_label.text()
    assert "check or change" in window.creation_failure_help.text().lower()
    assert window.device_button.isEnabled()
    window.close()


def test_go_back_from_a_stuck_microphone_check_returns_to_camera_setup(qtbot, caplog) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_countdown_seconds=0,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
    )
    qtbot.addWidget(window)
    window._workflow = workflow
    window._pending_physical_selection = selection
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_name_input.setText("Stuck check")
    window.show()
    window._start_recording()
    session = workflow.recording_session
    assert session is not None
    session.microphone_signal_confirmed = False
    workflow.current_paths.root.mkdir(parents=True)
    source = workflow.current_paths.source_master
    source.write_bytes(b"recoverable source")
    window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    assert window.mode_badge.text() == "CHECKING MICROPHONE"
    assert window.record_button.text() == "Go back"

    with caplog.at_level("INFO", logger="gazecut.desktop"):
        window.record_button.click()

    # Nothing is rendered or deleted, and the person is not shown a failure.
    assert not session.is_running
    assert not window._recording
    assert workflow.render_calls == 0
    assert source.read_bytes() == b"recoverable source"
    assert window.creation_failure_panel.isHidden()
    # They land where the setup Back button goes, with the same cameras and microphone.
    assert window._session_mode == "hardware_selected"
    assert window.mode_badge.text() == "CAMERAS SELECTED"
    assert window._pending_physical_selection is selection
    assert "Nothing was lost" in window.status_label.text()
    assert window.microphone_meter_panel.isHidden()
    assert window.pause_button.isHidden()
    assert window.device_button.isEnabled()
    assert "Recording microphone check left unconfirmed by Go back" in caplog.text
    window.close()


def test_desktop_explains_wayland_tile_selection_while_picker_is_open(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    backend = FakeScreenCaptureBackend()
    backend.name = "linux-wayland-portal"
    observed_status: list[tuple[str, str]] = []
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    backend.enumerate_observer = lambda: observed_status.append(
        (
            window.presentation_status_label.objectName(),
            window.presentation_status_label.text(),
        )
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)

    window.presentation_picture_in_picture_button.click()

    assert observed_status == [
        (
            "StatusWaiting",
            "Choose one display tile in the system sharing window, then choose Share. "
            "Cancel returns to camera-only recording.",
        )
    ]
    window.close()


def test_desktop_uses_native_wayland_preview_frames(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    screen = QImage(1280, 720, QImage.Format.Format_RGB32)
    screen.fill(QColor("#2474d2"))
    backend = FakeNativePreviewScreenCaptureBackend(screen)
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)

    window.presentation_picture_in_picture_button.click()

    assert not window.presentation_canvas._screen_image.isNull()
    assert window.presentation_canvas._screen_image.pixelColor(10, 10) == QColor("#2474d2")
    window.close()


def test_completed_presentation_reuses_live_display_in_new_session(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    screen = QImage(1280, 720, QImage.Format.Format_RGB32)
    screen.fill(QColor("#2474d2"))
    backend = FakeNativePreviewScreenCaptureBackend(screen)
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)

    window.presentation_picture_in_picture_button.click()
    window.presentation_start_view_combo.setCurrentText("Full camera")
    workflow._program_view = ProgramView.SCREEN_WITH_CAMERA
    window.presentation_canvas.set_program_view(ProgramView.SCREEN_WITH_CAMERA)
    window._show_completed_physical_project(reuse_setup=True)

    assert backend.enumerate_calls == 1
    assert backend.close_calls == 0
    assert "sharing remains live" in window.presentation_status_label.text()
    assert window.completed_videos_panel.isVisible()
    assert not window.recording_setup_panel.isVisible()
    assert window.record_button.text() == "Record another video"

    window.record_button.click()

    assert window.new_session_button.isVisible()
    assert window.recording_setup_panel.isVisible()
    assert window.presentation_canvas.isVisible()
    assert window.presentation_canvas._program_view is ProgramView.FULL_CAMERA

    window.new_session_button.click()

    assert workflow.presentation_enabled
    assert backend.enumerate_calls == 1
    assert backend.close_calls == 0
    assert window.presentation_canvas.isVisible()
    assert window.presentation_canvas._program_view is ProgramView.FULL_CAMERA
    assert window.presentation_canvas._screen_image.pixelColor(10, 10) == QColor("#2474d2")

    window.close()
    assert backend.close_calls == 1


@pytest.mark.parametrize("recording", [False, True])
def test_desktop_portal_loss_clears_frozen_preview_and_preserves_recording(
    qtbot, monkeypatch, recording
) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    screen = QImage(1280, 720, QImage.Format.Format_RGB32)
    screen.fill(QColor("blue"))
    backend = FakeNativePreviewScreenCaptureBackend(screen)
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window.presentation_picture_in_picture_button.click()
    assert not window.presentation_canvas._screen_image.isNull()

    def lost(_source):
        raise ScreenCaptureError("Screen sharing stopped. Choose Screen + camera again.")

    monkeypatch.setattr(backend, "preview_image", lost)
    processed = []
    monkeypatch.setattr(
        window, "_start_processing", lambda *, render_only: processed.append(render_only)
    )
    window._recording = recording
    window._refresh_screen_preview()

    assert window.presentation_canvas._screen_image.isNull()
    assert not window._screen_preview_timer.isActive()
    assert "Screen sharing stopped" in window.presentation_status_label.text()
    if recording:
        qtbot.waitUntil(lambda: processed == [False])
        assert "preserving the captured video" in window.status_label.text()
        assert not window.pause_button.isEnabled()
    else:
        assert not workflow.presentation_enabled
        assert backend.close_calls == 1
        assert window.presentation_camera_only_button.isChecked()
        assert processed == []
    window._recording = False
    window.close()


@pytest.mark.parametrize("ready,during_processing", [(False, False), (True, False), (True, True)])
def test_desktop_portal_loss_saves_video_and_requires_new_display(
    qtbot, monkeypatch, ready, during_processing
) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    screen = QImage(1280, 720, QImage.Format.Format_RGB32)
    screen.fill(QColor("blue"))
    backend = FakeNativePreviewScreenCaptureBackend(screen)
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
        recording_confirmation=lambda _message: True,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window.recording_name_input.setText("Capture loss")
    window.presentation_picture_in_picture_button.click()
    window.record_button.click()
    session = workflow.recording_session
    assert session is not None
    if ready:
        session.frames.publish(
            PreviewFrame(sequence=0, captured_at_monotonic=1.0, data=bytes(session.spec.frame_size))
        )
        qtbot.waitUntil(window.pause_button.isEnabled)

    def lost(_source):
        raise ScreenCaptureError("Screen sharing stopped. Choose Screen + camera again.")

    if not ready:
        monkeypatch.setattr(backend, "preview_image", lost)
        window._refresh_screen_preview()
        qtbot.waitUntil(lambda: not window._recording)
        assert workflow.final_video_start_calls == 0
        assert workflow.render_calls == 0
        assert session.stop_calls == 1
        assert not workflow.presentation_enabled
        assert window.completed_videos_combo.count() == 0
        assert "Screen sharing stopped" in window.creation_failure_help.text()
        window.close()
        return

    if during_processing:
        workflow.finish_gate.clear()
        window.record_button.click()
        assert window._processing
    monkeypatch.setattr(backend, "preview_image", lost)
    if during_processing:
        workflow.finish_gate.set()
    else:
        window._refresh_screen_preview()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")

    assert session.stop_calls == 1
    assert workflow.render_calls == 1
    assert not workflow.presentation_enabled
    assert not window._recording
    assert not window._processing
    assert "sharing remains live" not in window.presentation_status_label.text()
    assert "Screen sharing stopped" in window.presentation_status_label.text()
    assert window._completed_videos[0].read_bytes() == b"simulated validated video"
    window.close()


def test_linux_preview_fallback_uses_one_bounded_png_frame(qtbot) -> None:
    source = ScreenCaptureSource(
        1,
        2400,
        0,
        2400,
        1350,
        False,
        ":1+2400,0",
        "DVI-I-1",
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=LinuxScreenCaptureBackend(monitor_enumerator=lambda: ()),
    )
    qtbot.addWidget(window)

    arguments = window._screen_preview_arguments(source)

    assert arguments[:3] == ("-hide_banner", "-loglevel", "error")
    assert PRESENTATION_PREVIEW_FPS == 5
    assert arguments[arguments.index("-framerate") + 1] == str(PRESENTATION_PREVIEW_GRAB_FPS)
    assert arguments[arguments.index("-i") + 1] == ":1+2400,0"
    assert arguments[-10:] == (
        "-frames:v",
        "1",
        "-vf",
        "scale=1280:720:force_original_aspect_ratio=decrease",
        "-an",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "pipe:1",
    )
    window.close()


def test_qt_screen_matching_prefers_transient_monitor_name_over_ordinal() -> None:
    named_screen = SimpleNamespace(name=lambda: "DVI-I-1")
    wrong_ordinal_screen = SimpleNamespace(name=lambda: "DP-1")
    source = ScreenCaptureSource(
        1,
        2400,
        0,
        2400,
        1350,
        False,
        ":1+2400,0",
        "DVI-I-1",
    )

    selected = _matching_qt_screen((wrong_ordinal_screen, named_screen), source)

    assert selected is named_screen


def test_desktop_screen_capability_failure_falls_back_to_physical(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    backend = FakeScreenCaptureBackend(available=False)
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        screen_capture_backend=backend,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window._refresh_recording_setup_presentation()
    window.recording_name_input.setText("Physical Fallback")

    window.presentation_picture_in_picture_button.click()

    assert window.presentation_camera_only_button.isChecked()
    assert not window.presentation_picture_in_picture_button.isChecked()
    assert not workflow.presentation_enabled
    assert window.presentation_options_row.isHidden()
    assert not window.presentation_display_combo.isEnabled()
    assert not window.presentation_corner_combo.isEnabled()
    assert window.presentation_display_combo.currentText() == "Choose Screen + camera above"
    assert window.presentation_corner_combo.currentText() == "Choose Screen + camera above"
    assert window.record_button.text() == "Start recording"
    assert window.record_button.isEnabled()
    assert "Physical camera recording is still available" in window.presentation_status_label.text()
    window.close()


def test_desktop_shell_starts_and_displays_latest_frame(qtbot) -> None:
    session = FakePreviewSession()
    window = GazeCutWindow(
        session,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
    )
    assert WINDOW_MINIMUM_SIZE[0] <= window.size().width() <= WINDOW_DEFAULT_SIZE[0]
    assert WINDOW_MINIMUM_SIZE[1] <= window.size().height() <= WINDOW_DEFAULT_SIZE[1]
    qtbot.addWidget(window)
    window.show()

    qtbot.waitUntil(lambda: session.start_calls == 1)
    assert not window.status_bar.isVisible()
    session.frames.publish(
        PreviewFrame(
            sequence=0,
            captured_at_monotonic=1.0,
            data=bytes(session.spec.frame_size),
        )
    )
    qtbot.waitUntil(lambda: window.preview_canvas.has_frame)

    assert window.size().width() >= WINDOW_MINIMUM_SIZE[0]
    assert window.size().height() >= WINDOW_MINIMUM_SIZE[1]
    assert window.minimumSize() == QSize(*WINDOW_MINIMUM_SIZE)
    assert not window.status_bar.isVisible()
    assert window.mode_badge.text() == "Ready to set up"
    assert window.mode_badge.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert not window._recording
    assert window.idle_welcome_panel.isVisible()
    assert window.idle_welcome_heading.text() == "Your content studio,\nwithout the crew."
    assert window.idle_setup_cta_button.text() == "Test my setup"
    assert not window.idle_welcome_panel._background_image.isNull()
    assert window.idle_creator_journey.accessibleName().startswith("Three-step pathway")
    landing_copy = " ".join(
        label.text() for label in window.idle_welcome_panel.findChildren(QLabel)
    )
    assert "Choose your cameras and microphone." in landing_copy
    assert not window.preview_canvas.isVisible()
    assert not window.action_button.isVisible()
    assert not window.frame_stats_label.isVisible()
    assert not window.record_button.isVisible()
    assert not window.device_bar.isVisible()
    assert not window.step_strip.isVisible()
    assert not window.output_label.isVisible()
    assert not window.llm_settings_button.isVisible()
    assert not window.header_llm_settings_button.isVisible()
    assert window.header_llm_settings_button.text() == "Connect AI…"
    assert window.header_llm_settings_button.property("buttonRole") == "primary"
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.centralWidget().layout().activate()
    assert window.idle_welcome_heading.height() >= window.idle_welcome_heading.minimumHeight()
    assert (
        window.idle_welcome_heading.visibleRegion().boundingRect().height()
        == window.idle_welcome_heading.height()
    )
    assert window.focusWidget() is window.idle_setup_cta_button

    window.close()
    assert session.stop_calls == 1
    assert not session.is_running


@pytest.mark.parametrize("state", ["empty", "candidate", "issue", "scan_failure"])
@pytest.mark.parametrize("close_while_checking", [False, True])
def test_recovery_review_is_explicit_and_closed_results_stay_quiet(
    qtbot, tmp_path, state, close_while_checking
):
    workflow = FakeWorkflow()
    scans = []
    release = threading.Event()
    paths = SessionPaths(tmp_path / "GazeCut_saved", final_output_name="Camera test.mp4")
    media = MediaInfo(paths.source_master, 24.0, 1000, 3840, 2160, "h264", "aac", 48000, 2)
    candidate = RecoveryCandidate(
        paths, SessionState.RECORDING, "2026-09-05T19:00:00Z", "physical", media, (), False
    )

    def scanner(*_args):
        scans.append(True)
        assert release.wait(3)
        if state == "scan_failure":
            raise PermissionError("controlled scan failure")
        return RecoveryScanResult(
            (candidate,) if state == "candidate" else (),
            (RecoveryIssue(tmp_path, "controlled invalid metadata"),) if state == "issue" else (),
        )

    session = FakePreviewSession()
    window = GazeCutWindow(
        session,
        workflow=workflow,
        executables=workflow.executables,
        recovery_roots=(tmp_path,),
        recovery_scanner=scanner,
    )
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.show()
    window.idle_setup_cta_button.setFocus()
    try:
        qtbot.waitUntil(lambda: session.is_running)
        assert scans == []
        assert not window.recovery_dialog.isVisible()
        assert window.idle_setup_cta_button.hasFocus()
        assert not window.idle_welcome_panel._background_image.isNull()
        _assert_vertical_stack_has_no_overlap([window.header, window.idle_welcome_panel])
        for label in window.idle_welcome_panel.findChildren(QLabel):
            assert label.height() >= label.heightForWidth(label.width())
        window.recover_recording_action.trigger()
        qtbot.waitUntil(lambda: bool(scans))
        assert window.recovery_dialog.isVisible()
        assert window.recovery_title.text() == "Checking saved recordings…"
        assert not window.recovery_button.isEnabled()
        assert not window.recovery_check_button.isEnabled()
        window.recover_recording_action.trigger()
        assert len(scans) == 1
        if close_while_checking:
            qtbot.keyClick(window.recovery_close_button, Qt.Key.Key_Return)
            assert not window.recovery_dialog.isVisible()
        release.set()
        qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
        assert window.recovery_dialog.isVisible() is not close_while_checking
        if state == "candidate":
            assert window.recovery_title.text() == "Saved take available"
            assert "Camera test.mp4" in window.recovery_label.text()
            assert "2026-09-05" in window.recovery_label.text()
            assert "24.0 seconds" in window.recovery_label.text()
            assert window.recovery_label.textFormat() == Qt.TextFormat.PlainText
        if state == "empty":
            assert window.recovery_title.text() == "No recordings need recovery"
        if not close_while_checking:
            assert window.recovery_close_button.isDefault()
            qtbot.keyClick(window.recovery_close_button, Qt.Key.Key_Return)
        assert not window.recovery_dialog.isVisible()
        assert window.idle_setup_cta_button.isVisible()
        assert not window._processing
        assert not window._recording
    finally:
        release.set()
        qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
        window.close()


@pytest.mark.parametrize("mode", ["physical", "calibration", "project_complete", "idle"])
@pytest.mark.parametrize("busy", ["recording", "processing", "none"])
def test_recovery_menu_cannot_interrupt_active_work(qtbot, tmp_path, mode, busy):
    workflow = FakeWorkflow()
    scans = []
    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        auto_start=False,
        recovery_roots=(tmp_path,),
        recovery_scanner=lambda *_args: scans.append(True) or RecoveryScanResult((), ()),
    )
    qtbot.addWidget(window)
    window.show()
    window._session_mode = mode
    window._recording = busy == "recording"
    window._processing = busy == "processing"
    try:
        available = busy == "none" and mode in {"idle", "project_complete"}
        menu = window.menuBar().actions()[0].menu()
        menu.aboutToShow.emit()
        assert window.recover_recording_action.isEnabled() is available
        window.recover_recording_action.trigger()
        if not available:
            window._start_recovery_scan()
        qtbot.waitUntil(lambda: window._recovery_scan_thread is None)
        assert bool(scans) is available
        assert window.recovery_dialog.isVisible() is available
    finally:
        window._recording = window._processing = False
        window.close()


def test_header_ai_descriptions_opens_provider_settings(qtbot, monkeypatch) -> None:
    from gazecut.ui import llm_settings_dialog

    opened: list[object] = []

    class FakeLLMSettingsDialog:
        session_cleared = False
        session_settings = None

        def __init__(self, parent=None, *, session_settings=None) -> None:
            opened.append(parent)

        def exec(self) -> None:
            opened.append("exec")

    monkeypatch.setattr(llm_settings_dialog, "LLMSettingsDialog", FakeLLMSettingsDialog)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window.show()

    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    assert window.header_llm_settings_button.isVisible()
    qtbot.mouseClick(window.header_llm_settings_button, Qt.MouseButton.LeftButton)

    assert opened == [window, "exec"]
    window.close()


def test_ai_description_settings_use_creator_facing_language(qtbot) -> None:
    from gazecut.ui.llm_settings_dialog import LLMSettingsDialog

    dialog = LLMSettingsDialog()
    qtbot.addWidget(dialog)

    assert dialog.windowTitle() == "AI Description Settings"
    dialog_copy = " ".join(label.text() for label in dialog.findChildren(QLabel))
    assert "Use your Claude or ChatGPT subscription" in dialog_copy
    assert "API access is a last resort" in dialog_copy


def test_saving_ai_connection_updates_the_main_screen(qtbot, monkeypatch):
    from gazecut import subscriptions
    from gazecut.settings import ApplicationSettings

    saved = ApplicationSettings()
    monkeypatch.setattr("gazecut.desktop.load_settings", lambda: SimpleNamespace(settings=saved))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda _: True)

    class ConnectedSettingsDialog:
        session_cleared = False
        session_settings = None

        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            nonlocal saved
            saved = ApplicationSettings(llm_preset="chatgpt_subscription")
            return True

    monkeypatch.setattr("gazecut.ui.llm_settings_dialog.LLMSettingsDialog", ConnectedSettingsDialog)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: "not connected" in window.ai_connection_status_label.text())
    window._open_llm_settings()
    qtbot.waitUntil(lambda: window.header_llm_settings_button.text() == "ChatGPT connected…")
    assert "ChatGPT subscription connected" in window.ai_connection_status_label.text()
    window.close()


@pytest.mark.parametrize(
    "preset,service", [("chatgpt_subscription", "ChatGPT"), ("claude_subscription", "Claude")]
)
@pytest.mark.parametrize("outcome", ["connected", "expired", "unavailable"])
def test_saved_ai_login_status_is_visible_without_signin_or_generation(
    qtbot, monkeypatch, preset, service, outcome
):
    from gazecut import subscriptions
    from gazecut.settings import ApplicationSettings

    monkeypatch.setattr(
        "gazecut.desktop.load_settings",
        lambda: SimpleNamespace(settings=ApplicationSettings(llm_preset=preset)),
    )
    calls = []

    def status(selected):
        calls.append((selected, threading.current_thread()))
        if outcome == "unavailable":
            raise subscriptions.SubscriptionError("simulated unavailable helper or service")
        return outcome == "connected"

    def forbidden(*args, **kwargs):
        raise AssertionError("Showing status must not log in or generate text")

    monkeypatch.setattr(subscriptions, "subscription_connected", status)
    monkeypatch.setattr(subscriptions, "connect_subscription", forbidden)
    monkeypatch.setattr(subscriptions, "generate_subscription_text", forbidden)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: bool(calls))
    qtbot.waitUntil(lambda: "checking saved" not in window.ai_connection_status_label.text())
    summary = window.ai_connection_status_label.text()
    if outcome == "connected":
        assert f"{service} subscription connected" in summary
        assert "login checked" in summary
        assert window.header_llm_settings_button.text() == f"{service} connected…"
        assert (
            "Service availability is checked when you generate"
            in window.llm_settings_button.toolTip()
        )
    elif outcome == "expired":
        assert f"{service} subscription: sign-in needed" in summary
        assert window.header_llm_settings_button.text() == f"Sign in to {service}…"
    else:
        assert f"{service} connection could not be verified" in summary
        assert window.header_llm_settings_button.text() == "Check AI connection…"
    assert window.llm_settings_button.text() == window.header_llm_settings_button.text()
    assert all(call[0] == preset and call[1] is not threading.current_thread() for call in calls)
    window.close()


@pytest.mark.parametrize("preset", [None, "auto", "none", "ollama", "openai"])
def test_connection_status_checks_only_the_selected_subscription(qtbot, monkeypatch, preset):
    from gazecut import subscriptions
    from gazecut.settings import ApplicationSettings

    monkeypatch.setattr(
        "gazecut.desktop.load_settings",
        lambda: SimpleNamespace(settings=ApplicationSettings(llm_preset=preset)),
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("Do not discover subscriptions or resolve API keys for a status label")

    monkeypatch.setattr(subscriptions, "subscription_connected", forbidden)
    monkeypatch.setattr("gazecut.settings.resolve_llm_settings", forbidden)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: bool(window.ai_connection_status_label.text()))
    assert "connected…" not in window.header_llm_settings_button.text()
    assert window._ai_connection_thread is None
    window.close()


@pytest.mark.parametrize("close_window", [False, True])
def test_late_login_check_cannot_restore_old_connection(qtbot, monkeypatch, close_window):
    from gazecut import subscriptions
    from gazecut.settings import ApplicationSettings

    monkeypatch.setattr(
        "gazecut.desktop.load_settings",
        lambda: SimpleNamespace(settings=ApplicationSettings(llm_preset="chatgpt_subscription")),
    )
    release, started = threading.Event(), threading.Event()

    def status(preset):
        if preset == "chatgpt_subscription":
            started.set()
            assert release.wait(3)
            return True
        return False

    monkeypatch.setattr(subscriptions, "subscription_connected", status)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    qtbot.waitUntil(started.is_set)
    old_worker = window._ai_connection_thread
    try:
        if close_window:
            window.close()
        else:
            window._description_session_settings = ApplicationSettings(
                llm_preset="claude_subscription"
            )
            window._refresh_ai_connection_status()
            qtbot.waitUntil(
                lambda: (
                    "Claude subscription: sign-in needed"
                    in window.ai_connection_status_label.text()
                )
            )
        before = window.ai_connection_status_label.text()
    finally:
        release.set()
        old_worker.join(3)
    qtbot.wait(20)
    assert window.ai_connection_status_label.text() == before
    assert "ChatGPT connected" not in window.header_llm_settings_button.text()
    window.close()


def test_transcription_explains_local_work_and_keeps_connected_ai_visible(
    qtbot, monkeypatch, tmp_path
):
    from gazecut import describe, publishing_review, subscriptions
    from gazecut.settings import ApplicationSettings
    from gazecut.ui import describe_dialog, transcription_options_dialog

    selected = ApplicationSettings(llm_preset="chatgpt_subscription")
    monkeypatch.setattr("gazecut.desktop.load_settings", lambda: SimpleNamespace(settings=selected))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda _: True)
    monkeypatch.setattr(
        transcription_options_dialog,
        "choose_transcription_options",
        lambda *_: describe.TranscriptionOptions(),
    )
    monkeypatch.setattr(describe_dialog.DescribeDialog, "exec", lambda _: None)
    release, started = threading.Event(), threading.Event()

    def pipeline(path, *, progress, **_kwargs):
        progress("Transcribing locally…")
        started.set()
        assert release.wait(3)
        return describe.DescribeResult("transcript", "", "", None, video_path=path)

    def forbidden(*args, **kwargs):
        raise AssertionError("Local transcription must not send text to AI")

    monkeypatch.setattr(publishing_review, "open_review", pipeline)
    monkeypatch.setattr(subscriptions, "generate_subscription_text", forbidden)
    monkeypatch.setattr(subscriptions, "connect_subscription", forbidden)
    mp4 = tmp_path / "saved.mp4"
    mp4.write_bytes(b"simulated validated video")
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(1100, 700)
    window.show()
    window._remember_completed_video(
        SimpleNamespace(render=SimpleNamespace(output_path=mp4, duration_seconds=3.0))
    )
    window._session_mode = "project_complete"
    window._show_completed_workspace(reuse_setup=False)
    qtbot.waitUntil(
        lambda: "ChatGPT subscription connected" in window.ai_connection_status_label.text()
    )
    try:
        window._generate_description()
        qtbot.waitUntil(started.is_set)
        qtbot.waitUntil(lambda: window.describe_button.text() == "Converting speech to text…")
        qtbot.waitUntil(lambda: window.header_llm_settings_button.text() == "ChatGPT connected…")
        assert "separate from your AI subscription" in window.completion_extras_label.text()
        assert "No transcript text is being sent" in window.completion_extras_label.text()
        assert not window.describe_button.isEnabled()
        window.centralWidget().layout().activate()
        window.completion_controls.layout().activate()
        assert window.size() == QSize(1100, 700)
        assert (
            window.ai_connection_status_label.geometry().bottom()
            < window.completion_extras_label.geometry().top()
        )
        assert (
            window.completion_extras_label.geometry().bottom()
            < window.describe_button.geometry().top()
        )
        for control in (
            window.ai_connection_status_label,
            window.completion_extras_label,
            window.describe_button,
            window.llm_settings_button,
        ):
            assert control.isVisible()
            assert window.rect().contains(QRect(control.mapTo(window, QPoint()), control.size()))
            if isinstance(control, QLabel):
                assert control.height() >= control.heightForWidth(control.width())
            else:
                assert (
                    control.width() >= control.fontMetrics().horizontalAdvance(control.text()) + 20
                )
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window._describe_pending)
    assert "Transcript ready" in window.completion_extras_label.text()
    assert window.describe_button.isEnabled()
    assert mp4.read_bytes() == b"simulated validated video"
    window.close()


@pytest.mark.parametrize("proceed", [False, True])
def test_description_launch_reviews_locally_before_any_provider(
    qtbot, monkeypatch, tmp_path, proceed
):
    from gazecut import describe, publishing_review, settings
    from gazecut.ui import describe_dialog, transcription_options_dialog

    def unexpected(*args, **kwargs):
        raise AssertionError("Transcription readiness must not resolve credentials or send text")

    monkeypatch.setattr(settings, "resolve_llm_settings", unexpected)
    monkeypatch.setattr(describe, "generate_publishing_text", unexpected)
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    mp4 = tmp_path / "finished.mp4"
    mp4.write_bytes(b"simulated validated video")
    window.completed_videos_combo.addItem("finished", str(mp4))
    calls, reviews = [], []

    def confirm(path, parent):
        assert path == mp4
        assert not window.describe_button.isEnabled()
        window._generate_description()  # Duplicate action during readiness cannot queue a run.
        return describe.TranscriptionOptions("en", "Known name") if proceed else None

    def pipeline(path, **kwargs):
        assert kwargs["speech_options"] == describe.TranscriptionOptions("en", "Known name")
        calls.append(path)
        return describe.DescribeResult("local transcript", "", "", None, video_path=path)

    monkeypatch.setattr(transcription_options_dialog, "choose_transcription_options", confirm)
    monkeypatch.setattr(publishing_review, "open_review", pipeline)
    monkeypatch.setattr(
        describe_dialog.DescribeDialog, "exec", lambda self: reviews.append(self._result)
    )
    window._generate_description()
    qtbot.waitUntil(lambda: not window._describe_pending)
    assert len(calls) == len(reviews) == int(proceed)
    assert window.describe_button.isEnabled()
    window.close()


@pytest.mark.parametrize("failure_kind", ["blocked", "audio", "review", "unexpected"])
def test_transcript_failure_has_relevant_guidance_and_private_stage_logging(
    qtbot, monkeypatch, tmp_path, caplog, failure_kind
):
    from gazecut import describe, publishing_review
    from gazecut.ui import transcription_options_dialog

    if failure_kind == "blocked":
        monkeypatch.setattr(describe.sys, "platform", "win32")
        cause = OSError("private component path")
        cause.winerror = 577
        error = describe._transcription_failure(cause, "fallback")
    elif failure_kind == "audio":
        error = describe.TranscriptionAudioError(
            "The recording's audio is effectively silent. Your video is saved. "
            "Open the video to check its sound before recording a short test."
        )
    elif failure_kind == "review":
        error = describe.DescribeError(
            "Saved review does not match this video. Keep it for recovery."
        )
    else:
        error = RuntimeError("private speech and credential at C:/private/video.mp4")

    def pipeline(*args, progress, **kwargs):
        progress("Checking local transcription…")
        raise error from ImportError("private dependency path")

    monkeypatch.setattr(publishing_review, "open_review", pipeline)
    monkeypatch.setattr(
        transcription_options_dialog,
        "choose_transcription_options",
        lambda *_: describe.TranscriptionOptions(),
    )
    popups = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: popups.append(args[1:]))
    caplog.set_level("WARNING", logger="gazecut.desktop")
    video = tmp_path / "saved.mp4"
    video.write_bytes(b"saved video remains unchanged")
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(1100, 700)
    window.show()
    window._remember_completed_video(
        SimpleNamespace(render=SimpleNamespace(output_path=video, duration_seconds=3.0))
    )
    window._session_mode = "project_complete"
    window._show_completed_workspace(reuse_setup=False)
    window._generate_description()
    qtbot.waitUntil(lambda: bool(popups))
    assert not window._describe_pending
    assert window.describe_button.isEnabled()
    assert window.play_completed_video_button.isEnabled()
    assert popups[0][0] == "Transcript unavailable"
    guidance = popups[0][1]
    if failure_kind == "unexpected":
        assert "Help and diagnostic report" in guidance
    else:
        assert guidance == str(error)
    assert window.completion_extras_label.text() == guidance
    window.centralWidget().layout().activate()
    window.completion_controls.layout().activate()
    assert window.completion_extras_label.height() >= window.completion_extras_label.heightForWidth(
        window.completion_extras_label.width()
    )
    assert "stage=runtime_check" in caplog.text
    assert "cause=ImportError" in caplog.text
    assert "private" not in caplog.text + guidance
    assert "_publishing_review.json" not in guidance
    assert video.read_bytes() == b"saved video remains unchanged"
    window.close()


def test_desktop_shell_surfaces_preview_start_error(qtbot) -> None:
    session = FakePreviewSession(start_error=OSError("test failure"))
    window = GazeCutWindow(session)
    qtbot.addWidget(window)
    window.show()

    qtbot.waitUntil(lambda: "could not start" in window.status_label.text())

    assert "test failure" in window.status_label.text()
    assert window.status_bar.isVisible()
    window.close()


def test_preview_controller_reports_a_running_camera_grid_that_stalls(qtbot) -> None:
    session = FakePreviewSession()
    now = [100.0]
    controller = PreviewController(
        session,
        stall_timeout_seconds=5.0,
        clock=lambda: now[0],
    )
    states: list[tuple[str, str]] = []
    controller.state_changed.connect(lambda state, message: states.append((state, message)))

    controller.start()
    session.frames.publish(
        PreviewFrame(
            sequence=0,
            captured_at_monotonic=now[0],
            data=bytes(session.spec.frame_size),
        )
    )
    controller.poll()
    now[0] += 4.9
    controller.poll()

    assert states[-1] == ("live", "Synthetic preview is live")
    assert controller._timer.isActive()

    now[0] += 0.1
    controller.poll()

    assert states[-1][0] == "error"
    assert "every selected camera is still connected" in states[-1][1]
    assert not controller._timer.isActive()
    controller.stop()


def test_preview_controller_times_out_when_the_first_frame_never_arrives(qtbot) -> None:
    session = FakePreviewSession()
    now = [100.0]
    controller = PreviewController(
        session,
        stall_timeout_seconds=5.0,
        startup_timeout_seconds=10.0,
        clock=lambda: now[0],
    )
    states: list[tuple[str, str]] = []
    controller.state_changed.connect(lambda state, message: states.append((state, message)))

    controller.start()
    now[0] += 9.9
    controller.poll()

    assert states[-1][0] == "waiting"
    assert controller._timer.isActive()

    now[0] += 0.2
    controller.poll()

    assert states[-1][0] == "error"
    assert "did not start sending video" in states[-1][1]
    assert not controller._timer.isActive()
    controller.stop()


def test_desktop_recording_controls_guard_processing_and_report_success(qtbot) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    workflow.finish_gate.clear()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)

    window.record_button.click()

    assert workflow.recording_session is not None
    assert workflow.recording_session.is_running
    assert window.record_button.text() == "Finish and create video"
    assert not window.action_button.isEnabled()

    window.record_button.click()
    qtbot.waitUntil(lambda: window.cancel_button.isVisible())

    assert not window.record_button.isEnabled()
    assert window.progress_bar.isVisible()

    workflow.finish_gate.set()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")

    assert window.record_button.isEnabled()
    assert "Final video created" in window.status_label.text()
    assert "Source master retained" in window.output_label.text()
    assert workflow.render_calls == 1
    window.close()


@pytest.mark.parametrize("camera_count", [1, 4])
def test_recording_guidance_keeps_compact_actions_and_one_operation(
    qtbot, monkeypatch, camera_count
) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    selection = replace(
        selection,
        cameras=tuple(
            CameraInput(
                DirectShowDevice("video", f"Camera {i}", f"@fixture-{i}", 0),
                selection.cameras[0].mode,
            )
            for i in range(camera_count)
        ),
    )
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(FakePreviewSession(), auto_start=False, workflow=workflow)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_confirm_recording_close", lambda: True)
    monkeypatch.setattr(window, "_show_video_creation_close_notice", lambda: None)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window._validated_physical_selection = selection
    window._sync_skipped = True
    window._session_mode = "calibration_ready"
    window.recording_name_input.setText("Guidance fixture")
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.show()
    # Keyboard assertions need an active window, including in the full headless
    # suite where Qt may still be processing the preceding window's close.
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)

    def check_controls() -> None:
        qtbot.waitUntil(
            lambda: (
                window.status_label.height()
                >= window.status_label.heightForWidth(window.status_label.width())
            )
        )
        for control in (window.status_label, window.pause_button, window.record_button):
            assert control.isVisible()
            bounds = QRect(control.mapTo(window, QPoint(0, 0)), control.size())
            assert window.rect().contains(bounds)
            if isinstance(control, QLabel):
                assert control.height() >= control.heightForWidth(control.width())
            else:
                assert control.height() >= control.fontMetrics().height() + 12
        _assert_vertical_stack_has_no_overlap(
            [
                w
                for w in (
                    window.header,
                    window.preview_canvas,
                    window.director_bar,
                    window.status_bar,
                )
                if w.isVisible()
            ]
        )

    try:
        window.record_button.click()
        session = workflow.recording_session
        assert session is not None
        assert window.mode_badge.text() == "PREPARING CAMERAS"
        assert "Wait for the countdown" in window.status_label.text()
        assert window.record_button.accessibleName() == "Go back"
        window._start_recording()
        assert workflow.recording_count == 1
        assert len(workflow.output_configurations) == 1
        check_controls()

        frame = PreviewFrame(0, 1.0, bytes(session.spec.frame_size))
        window._display_frame(frame)
        assert window.mode_badge.text() == "REC STARTS IN 3"
        window._manual_cut("camera_1")
        window._toggle_recording_pause()
        assert workflow.manual_cuts == []
        assert workflow.pause_calls == 0
        for _ in range(3):
            window._advance_recording_countdown()
        assert workflow.final_video_start_calls == 1
        assert window.mode_badge.text() == "RECORDING"
        assert window.director_controls_button.isVisible() == (camera_count > 1)
        assert not window.director_bar.isVisible()
        if camera_count > 1:
            window.director_controls_button.click()
            assert window.director_bar.isVisible()
            window.camera_buttons["camera_4"].click()
            window.mode_button.click()
            assert "Camera locked · Camera 4 live" in window.director_label.text()
            assert window.mode_button.text() == "Resume automatic"
            window.mode_button.setFocus()
            qtbot.waitUntil(window.mode_button.hasFocus)
            qtbot.keyClick(window.mode_button, Qt.Key.Key_Tab)
            assert window.camera_buttons["camera_1"].hasFocus()
            window.mode_button.click()
            assert "Automatic camera changes" in window.director_label.text()
            for button in window.camera_buttons.values():
                assert button.isEnabled() and button.isVisible()
                assert "to switch now" in button.toolTip()
        check_controls()

        window.pause_button.click()
        assert window.mode_badge.text() == "FINAL VIDEO PAUSED"
        assert "Cameras and microphone keep recording" in window.status_label.text()
        assert session.is_running
        assert not window.mode_button.isEnabled()
        assert all(not shortcut.isEnabled() for shortcut in window._shortcuts)
        check_controls()
        window.pause_button.setFocus()
        qtbot.keyClick(window.pause_button, Qt.Key.Key_Space)
        assert workflow.resume_calls == 1
        window._display_frame(frame)
        assert window.mode_badge.text() == "RECORDING"
        assert window.pause_button.hasFocus()

        workflow.finish_gate.clear()
        window.record_button.click()
        window.record_button.click()
        window._handle_record_action()
        assert session.stop_calls == 1
        assert not session.is_running
        assert window.mode_badge.text() == "CREATING VIDEO"
        assert "Keep GazeCut open" in window.status_label.text()
        assert not window.record_button.isEnabled()
        workflow.finish_gate.set()
        qtbot.waitUntil(lambda: not window._processing)
        assert workflow.render_calls == 1
        window.close()
    finally:
        workflow.finish_gate.set()
        if window._recording:
            window._start_processing(render_only=False)
        qtbot.waitUntil(lambda: not window._processing)
        window.close()


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("preparing", [False, True])
def test_recording_close_prompt_preserves_state_by_default(
    qtbot, monkeypatch, paused, preparing
) -> None:
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window._recording_paused = paused
    window._recording_start_pending = preparing

    def inspect(dialog):
        assert dialog.defaultButton().text() == "Return to recording"
        assert {button.text() for button in dialog.buttons()} == {
            "Return to recording",
            "Stop and keep source" if preparing else "Finish and create video",
        }
        if preparing:
            assert "without creating a final video" in dialog.informativeText()
            assert "has not started" in dialog.text()
        else:
            assert "keeps the recovery source" in dialog.informativeText()
            assert ("final video is paused" in dialog.text()) == paused
        dialog.defaultButton().click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", inspect)
    assert not window._confirm_recording_close()
    window.close()


def test_desktop_close_during_recording_keeps_working_by_default(qtbot, monkeypatch) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)
    window.record_button.click()
    assert workflow.recording_session is not None

    prompts: list[str] = []
    monkeypatch.setattr(
        window,
        "_confirm_recording_close",
        lambda: prompts.append("recording") or False,
    )
    window.close()

    assert prompts == ["recording"]
    assert window.isVisible()
    assert window._recording
    assert workflow.recording_session.is_running
    assert workflow.recording_session.stop_calls == 0
    window._start_processing(render_only=False)
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


def test_desktop_close_can_stop_and_preserve_recording_without_closing(qtbot, monkeypatch) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    workflow.finish_gate.clear()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)
    window.record_button.click()
    assert workflow.recording_session is not None

    monkeypatch.setattr(window, "_confirm_recording_close", lambda: True)
    window.close()

    assert window.isVisible()
    assert window._processing
    assert not window._recording
    assert workflow.recording_session.stop_calls == 1
    assert not workflow.recording_session.is_running
    assert not window._cancel_render.is_set()

    workflow.finish_gate.set()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


def test_desktop_close_during_video_creation_keeps_creation_open(qtbot, monkeypatch) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    workflow.finish_gate.clear()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)
    window.record_button.click()
    window.record_button.click()
    qtbot.waitUntil(lambda: window._processing)

    notices: list[str] = []
    monkeypatch.setattr(
        window,
        "_show_video_creation_close_notice",
        lambda: notices.append("creating"),
    )
    window.close()

    assert notices == ["creating"]
    assert window.isVisible()
    assert window._processing
    assert not window._cancel_render.is_set()
    assert workflow.recording_session is not None
    assert workflow.recording_session.stop_calls == 1

    workflow.finish_gate.set()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


def test_desktop_repeated_close_after_stop_request_cannot_stop_or_cancel_twice(
    qtbot, monkeypatch
) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    workflow.finish_gate.clear()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)
    window.record_button.click()
    assert workflow.recording_session is not None

    confirmations: list[str] = []
    notices: list[str] = []
    monkeypatch.setattr(
        window,
        "_confirm_recording_close",
        lambda: confirmations.append("stop") or True,
    )
    monkeypatch.setattr(
        window,
        "_show_video_creation_close_notice",
        lambda: notices.append("creating"),
    )

    window.close()
    window.close()

    assert confirmations == ["stop"]
    assert notices == ["creating"]
    assert workflow.recording_session.stop_calls == 1
    assert not window._cancel_render.is_set()

    workflow.finish_gate.set()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


def test_desktop_director_controls_unlock_on_frame_and_support_manual_lock(qtbot) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)

    assert not window.mode_button.isEnabled()
    assert all(not button.isEnabled() for button in window.camera_buttons.values())
    assert not window.director_bar.isVisible()

    window.record_button.click()
    assert workflow.recording_session is not None
    assert window.director_controls_button.isVisible()
    assert not window.director_bar.isVisible()
    assert window.pause_button.isVisible()
    assert not window.pause_button.isEnabled()
    workflow.recording_session.frames.publish(
        PreviewFrame(
            sequence=0,
            captured_at_monotonic=1.0,
            data=bytes(workflow.recording_session.spec.frame_size),
        )
    )
    qtbot.waitUntil(lambda: window.mode_button.isEnabled())

    assert "Camera 1 live" in window.director_label.text()
    assert workflow.director_status is not None
    workflow.director_status = replace(
        workflow.director_status,
        accepted_camera_id=None,
        ambiguous=True,
    )
    window._refresh_director_controls()
    assert "No clear camera target" in window.director_label.text()
    workflow.director_status = replace(
        workflow.director_status,
        accepted_camera_id="camera_1",
        ambiguous=False,
    )

    qtbot.keyClick(window, Qt.Key.Key_2)
    qtbot.keyClick(window, Qt.Key.Key_Space)

    assert workflow.manual_cuts == ["camera_2"]
    assert "Camera locked" in window.director_label.text()
    assert "Camera 2 live" in window.director_label.text()
    assert window.mode_button.text() == "Resume automatic"
    assert not window.camera_buttons["camera_4"].isEnabled()
    window.director_controls_button.click()
    assert window.director_bar.isVisible()
    window.director_controls_button.click()
    assert not window.director_bar.isVisible()
    window.record_button.click()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


def test_desktop_pause_locks_directing_and_clearly_discloses_source_continuity(qtbot) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow()
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)

    window.record_button.click()
    assert workflow.recording_session is not None
    frame = PreviewFrame(
        sequence=0,
        captured_at_monotonic=1.0,
        data=bytes(workflow.recording_session.spec.frame_size),
    )
    workflow.recording_session.frames.publish(frame)
    qtbot.waitUntil(window.pause_button.isEnabled)

    window.pause_button.click()

    assert workflow.pause_calls == 1
    assert window._recording_paused
    assert window.pause_button.text() == "Resume final video"
    assert window.mode_badge.text() == "FINAL VIDEO PAUSED"
    assert "keep recording into the recovery source" in window.status_label.text()
    assert window._controller._timer.isActive()
    assert window._controller._microphone_only
    assert not window.mode_button.isEnabled()
    assert all(not button.isEnabled() for button in window.camera_buttons.values())

    window.pause_button.click()

    assert workflow.resume_calls == 1
    assert not window._recording_paused
    assert window.pause_button.text() == "Pause final video"
    assert window._controller._timer.isActive()
    assert "1.5 paused seconds will be removed" in window.status_label.text()
    window.record_button.click()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")
    window.close()


@pytest.mark.parametrize("accept_selection", [True, False])
def test_completed_video_can_return_to_hardware_setup(qtbot, tmp_path, accept_selection) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    choices = []

    def choose_hardware(found, parent):
        choices.append(found)
        assert physical_workflow.close_calls == 1
        return selection if accept_selection else None

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=lambda _: inventory,
        device_selection=choose_hardware,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = physical_workflow
    window._session_mode = "project_complete"
    saved_video = tmp_path / "Test video.mp4"
    saved_video.write_bytes(b"completed recording")
    window._remember_completed_video(
        SimpleNamespace(render=SimpleNamespace(output_path=saved_video, duration_seconds=3.0))
    )
    window._show_completed_workspace(reuse_setup=True)

    assert window.completed_hardware_button.isVisible()
    assert window.completed_hardware_button.isEnabled()
    window.completed_hardware_button.click()
    expected_mode = "hardware_selected" if accept_selection else "idle"
    qtbot.waitUntil(lambda: bool(choices) and window._session_mode == expected_mode)

    assert choices == [inventory]
    assert not window.completed_videos_panel.isVisible()
    assert (
        window.first_setup_panel.isVisible()
        if accept_selection
        else window.idle_welcome_panel.isVisible()
    )
    assert window._completed_videos == [saved_video]
    assert window.completed_videos_combo.count() == 1
    assert saved_video.read_bytes() == b"completed recording"
    window.close()


def test_desktop_completes_two_physical_projects_with_locked_setup(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    preview = FakePreviewSession()
    demo_workflow = FakeWorkflow()
    physical_workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    confirmations: list[str] = []
    opened_folders: list[Path] = []
    discovery_calls = 0

    def confirm(message: str) -> bool:
        confirmations.append(message)
        return False

    def discover_hardware(_executables):
        nonlocal discovery_calls
        discovery_calls += 1
        return _inventory

    window = GazeCutWindow(
        preview,
        auto_start=False,
        workflow=demo_workflow,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=discover_hardware,
        recording_confirmation=confirm,
        folder_opener=lambda path: opened_folders.append(path) is None,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = physical_workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.record_button.setEnabled(True)
    window.recording_name_input.setText("First Video")

    window.record_button.click()

    assert confirmations == []
    assert physical_workflow.recording_session is not None
    assert physical_workflow.recording_session.is_running
    first_recording_session = physical_workflow.recording_session
    first_recording_paths = physical_workflow.current_paths
    window._display_frame(PreviewFrame(0, 1.0, bytes(first_recording_session.spec.frame_size)))
    assert window._disk_check_timer.isActive()
    assert window.record_button.text() == "Finish and create video"
    assert window.mode_badge.text() == "RECORDING"
    assert not window.device_bar.isVisible()
    assert not window.recording_setup_panel.isVisible()
    assert not window.completed_videos_panel.isVisible()
    assert not window.output_label.isVisible()
    assert not window.preview_canvas.isVisible()
    assert window.presentation_canvas.isVisible()
    assert window.presentation_canvas._program_view is ProgramView.FULL_CAMERA
    assert not window.header_subtitle.isVisible()
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.centralWidget().layout().activate()
    window.recording_workspace.layout().activate()
    _assert_vertical_stack_has_no_overlap(
        (
            window.header,
            window.presentation_canvas,
            window.director_bar,
            window.status_bar,
        )
    )

    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")

    assert physical_workflow.render_calls == 1
    assert physical_workflow.close_calls == 0
    assert window._workflow is physical_workflow
    assert window._validated_physical_selection == selection
    assert not window._disk_check_timer.isActive()
    assert window.mode_badge.text() == "VIDEO SAVED"
    assert "Final video:" in window.output_label.text()
    assert "Source master retained:" in window.output_label.text()
    assert window.completed_videos_combo.count() == 1
    assert "1 video saved this session" in window.completed_videos_label.text()
    assert "same cameras, microphone, calibration, and automatic timing" in (
        window.device_summary_label.text()
    )
    assert window.recording_folder_input.text().endswith("GazeCut_test-session")
    assert not window.recording_folder_button.isEnabled()
    assert not window.device_bar.isVisible()
    assert not window.preview_canvas.isVisible()
    assert not window.recording_workspace.isVisible()
    assert not window.recording_setup_panel.isVisible()
    assert not window.idle_welcome_panel.isVisible()
    assert window.completed_videos_panel.isVisible()
    assert not window.completed_videos_panel._background_image.isNull()
    assert window.completion_eyebrow.text() == "SAVED ON THIS COMPUTER"
    assert window.completed_video_title.text() == "Your video is ready"
    assert "Nothing has been uploaded" in window.completion_promise.text()
    assert "before uploading" in window.completion_description.text()
    assert "Optional" in window.completion_extras_label.text()
    assert window.play_completed_video_button.isEnabled()
    assert window.llm_settings_button.isVisible()
    assert not window.header_llm_settings_button.isVisible()
    assert window.focusWidget() is window.play_completed_video_button
    assert not window.output_label.isVisible()
    assert not window.action_button.isVisible()
    assert not window.frame_stats_label.isVisible()
    window.centralWidget().layout().activate()
    _assert_vertical_stack_has_no_overlap(
        (
            window.header,
            window.completed_videos_panel,
            window.status_bar,
        )
    )
    assert window.record_button.isEnabled()
    assert window.record_button.text() == "Record another video"
    assert window.record_button.objectName() == "NextButton"
    assert not window.new_session_button.isVisible()

    window.record_button.click()

    assert window.recording_workspace.isVisible()
    assert window.recording_setup_panel.isVisible()
    assert window.recording_details_panel.isVisible()
    assert not window.recording_folder_row.isVisible()
    assert window.sync_button.isHidden()
    assert window.sync_skip_button.isHidden()
    assert window.sync_correction_panel.isHidden()
    assert "same camera positions and filming seat" in (window.sync_status_label.text())
    assert not window.completed_videos_panel.isVisible()
    assert window.new_session_button.isVisible()
    assert window.recording_name_input.text() == "Video 2"
    assert window.record_button.isEnabled()
    assert window.record_button.text() == "Start recording"
    assert window.record_button.objectName() == "RecordButton"

    window.recording_name_input.setText("Second Video")
    assert window.record_button.text() == "Start recording"
    window.record_button.click()
    qtbot.waitUntil(lambda: physical_workflow.recording_session is not first_recording_session)

    assert physical_workflow.recording_session is not None
    assert physical_workflow.recording_session.is_running
    assert physical_workflow.current_paths != first_recording_paths
    window._display_frame(
        PreviewFrame(0, 1.0, bytes(physical_workflow.recording_session.spec.frame_size))
    )
    assert discovery_calls == 0
    assert window._workflow is physical_workflow
    assert window._session_mode == "physical_recording"
    assert window.presentation_canvas.isVisible()
    assert not window.recording_setup_panel.isVisible()
    assert not window.completed_videos_panel.isVisible()

    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")

    assert physical_workflow.render_calls == 2
    assert physical_workflow.close_calls == 0
    assert confirmations == []
    assert window.completed_videos_combo.count() == 2
    assert "2 separate videos saved this session" in window.completed_videos_label.text()
    assert "2 separate videos saved this session" in window.output_label.text()
    assert "2 separate videos saved this session" in window._remember_completed_video(
        physical_workflow._result()
    )
    assert window.completed_videos_combo.count() == 2

    window.completed_videos_combo.setCurrentIndex(0)
    window.open_completed_video_button.click()
    window.completed_videos_combo.setCurrentIndex(1)
    window.open_completed_video_button.click()

    assert opened_folders == [
        physical_workflow.session_folder,
        physical_workflow.session_folder,
    ]

    window.record_button.click()
    assert window.recording_setup_panel.isVisible()
    window.recording_name_input.setText("Third Video")
    physical_workflow.storage_assessment = lambda: StorageAssessment(20 * 1024**3)  # type: ignore[method-assign]
    window.record_button.click()

    assert len(confirmations) == 1
    assert "Storage is running low with 20.0 GB free" in confirmations[0]
    assert "selected cameras and microphone" in confirmations[0]
    assert "Your screen will not be captured" in confirmations[0]
    assert "recoverable source copy stays on this computer" in confirmations[0]
    assert window.record_button.text() == "Start recording"
    assert window.mode_badge.text() == "READY TO FILM"
    assert "was not started" in window.status_label.text()
    assert discovery_calls == 0

    assert window.new_session_button.isVisible()
    assert window.new_session_button.isEnabled()
    window.new_session_button.click()

    assert physical_workflow.new_session_calls == 1
    assert physical_workflow.session_folder is None
    assert physical_workflow.current_paths is None
    assert window._workflow is physical_workflow
    assert window._session_mode == "calibration_ready"
    assert window.mode_badge.text() == "READY TO FILM"
    assert window.sync_stage_label.text() == "READY TO FILM"
    assert "Ready to film in a new session" in window.sync_status_label.text()
    assert window.completed_videos_combo.count() == 0
    assert not window.completed_videos_panel.isVisible()
    assert not window.new_session_button.isVisible()
    assert window.recording_setup_panel.isVisible()
    assert not window.recording_folder_row.isVisible()
    assert window.recording_name_input.text() == "Video 1"
    assert window.record_button.isEnabled()
    window.advanced_recording_button.click()
    assert window.recording_folder_row.isVisible()
    assert window.recording_folder_button.isEnabled()
    assert "previous videos remain safely saved" in window.status_label.text()
    assert discovery_calls == 0
    window.close()
    assert physical_workflow.close_calls == 1


def test_completed_video_primary_action_opens_selected_video(tmp_path, qtbot) -> None:
    video_path = tmp_path / "weekly-update.mp4"
    video_path.write_bytes(b"saved-video")
    opened: list[Path] = []
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        video_opener=lambda path: opened.append(path) is None,
    )
    qtbot.addWidget(window)
    window.show()
    window._remember_completed_video(
        SimpleNamespace(
            render=SimpleNamespace(output_path=video_path, duration_seconds=12.5),
        )
    )

    window.play_completed_video_button.click()

    assert opened == [video_path]
    assert "weekly-update.mp4" in window.completed_videos_combo.currentText()
    assert "12.5 s" in window.completed_videos_combo.currentText()
    window.close()


@pytest.mark.parametrize("unavailable", ["missing", "empty", "directory", "denied"])
def test_completed_video_unavailable_then_restored_keeps_actions_truthful(
    tmp_path, qtbot, monkeypatch, unavailable
) -> None:
    path = tmp_path / ("A finished video " * 8 + ".mp4")
    original = b"simulated validated video"
    path.write_bytes(original)
    opened, folders = [], []
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        video_opener=lambda value: opened.append(value) is None,
        folder_opener=lambda value: folders.append(value) is None,
    )
    qtbot.addWidget(window)
    window.show()
    window._remember_completed_video(
        SimpleNamespace(render=SimpleNamespace(output_path=path, duration_seconds=3.0))
    )
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(1100, 700)
    window.record_button.setText("Record another video")
    window._show_completed_workspace(reuse_setup=False)
    if unavailable == "missing":
        path.unlink()
    elif unavailable == "empty":
        path.write_bytes(b"")
    elif unavailable == "directory":
        path.unlink()
        path.mkdir()
    with monkeypatch.context() as denied:
        if unavailable == "denied":
            real_stat = Path.stat

            def stat(value, *args, **kwargs):
                if value == path:
                    raise PermissionError("simulated denial")
                return real_stat(value, *args, **kwargs)

            denied.setattr(Path, "stat", stat)
        window.play_completed_video_button.click()
        assert not opened
        assert window.completed_video_title.text() == "Video unavailable"
        assert window.mode_badge.text() == "VIDEO UNAVAILABLE"
        assert "Open folder" in window.completion_description.text()
        assert not window.describe_button.isEnabled()
        qtbot.waitUntil(
            lambda: (
                window.completion_description.height()
                >= window.completion_description.heightForWidth(
                    window.completion_description.width()
                )
            )
        )
        window.open_completed_video_button.click()
        assert folders == [tmp_path]
    if path.is_dir():
        path.rmdir()
    path.write_bytes(original)
    window.play_completed_video_button.click()
    assert opened == [path]
    assert window.completed_video_title.text() == "Your video is ready"
    assert window.describe_button.isEnabled()
    assert path.read_bytes() == original
    window.close()


def test_completion_with_long_name_keeps_compact_controls_and_open_failures(
    tmp_path, qtbot, monkeypatch
) -> None:
    from gazecut.desktop import _open_local_video

    path = tmp_path / ("Weekly café update " * 8 + ".mp4")
    path.write_bytes(b"simulated validated video")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        video_opener=lambda _: False,
        folder_opener=lambda _: False,
    )
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    qtbot.addWidget(window)
    window.resize(1100, 700)
    window.show()
    window._remember_completed_video(
        SimpleNamespace(render=SimpleNamespace(output_path=path, duration_seconds=3.0))
    )
    window._session_mode = "project_complete"
    window._show_completed_workspace(reuse_setup=False)
    qtbot.waitUntil(
        lambda: (
            window.completion_controls.height()
            >= window.completion_controls.minimumSizeHint().height()
        )
    )
    assert window.size() == QSize(1100, 700)
    assert window.focusWidget() is window.play_completed_video_button
    for control in (
        window.play_completed_video_button,
        window.open_completed_video_button,
        window.describe_button,
        window.llm_settings_button,
        window.completed_hardware_button,
    ):
        assert control.isVisible()
        assert control.width() >= control.fontMetrics().horizontalAdvance(control.text()) + 20
        assert window.rect().contains(QRect(control.mapTo(window, QPoint()), control.size()))
    window.play_completed_video_button.click()
    assert "compatible player" in window.status_label.text()
    window.open_completed_video_button.click()
    assert str(tmp_path) in window.status_label.text()
    assert window.status_label.wordWrap()
    assert path.read_bytes() == b"simulated validated video"
    urls = []
    monkeypatch.setattr(
        "gazecut.desktop.QDesktopServices.openUrl", lambda url: urls.append(url) or True
    )
    assert _open_local_video(path)
    assert urls[0].isLocalFile()
    assert Path(urls[0].toLocalFile()) == path.resolve()
    window.close()


@pytest.mark.parametrize("empty", [False, True])
def test_creation_cannot_report_success_after_output_disappears(tmp_path, qtbot, empty) -> None:
    workflow = FakeWorkflow()
    workflow.last_source = SimpleNamespace(paths=workflow.current_paths)
    path = tmp_path / "missing.mp4"
    if empty:
        path.touch()
    window = GazeCutWindow(FakePreviewSession(), workflow=workflow, auto_start=False)
    qtbot.addWidget(window)
    window.show()
    window._processing = True
    window._processing_completed(
        SimpleNamespace(render=SimpleNamespace(output_path=path, duration_seconds=3.0))
    )
    assert window.completed_videos_combo.count() == 0
    assert not window.completed_videos_panel.isVisible()
    assert window.mode_badge.text() == "VIDEO NOT CREATED"
    assert window.record_button.text() == "Retry video creation"
    assert "missing, empty or inaccessible" in window.status_label.text()
    assert not window._processing
    assert window.creation_failure_panel.isVisible()
    assert window.record_button.isVisible()
    assert window.focusWidget() is window.record_button
    window.close()


def test_repeated_presentation_take_requires_fresh_consent_and_preserves_setup(qtbot) -> None:
    inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    confirmations, selections = [], []
    allowed = True
    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        auto_start=False,
        executables=workflow.executables,
        screen_capture_backend=FakeScreenCaptureBackend(),
        recording_countdown_seconds=0,
        recording_confirmation=lambda message: confirmations.append(message) is None and allowed,
        device_discovery=lambda _: inventory,
        device_selection=lambda *_: selections.append("opened"),
    )
    qtbot.addWidget(window)
    window.show()
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window._validated_physical_selection = selection
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window.presentation_picture_in_picture_button.click()
    try:
        window.record_button.click()
        assert workflow.recording_count == 1
        session = workflow.recording_session
        window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
        window.record_button.click()
        qtbot.waitUntil(lambda: not window._processing)
        first_path = Path(window.completed_videos_combo.currentData())
        first_bytes = first_path.read_bytes()
        window.record_button.click()
        assert window.focusWidget() is window.record_button
        assert window.device_button.isVisible()
        allowed = False
        window.record_button.click()
        assert len(confirmations) == 2
        assert workflow.recording_count == 1
        assert window.mode_badge.text() == "READY TO FILM"
        allowed = True
        window.record_button.click()
        assert len(confirmations) == 3
        assert all("selected display" in message for message in confirmations)
        assert workflow.recording_count == 2
        session = workflow.recording_session
        window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
        window.record_button.click()
        qtbot.waitUntil(lambda: not window._processing)
        assert window.completed_videos_combo.count() == 2
        assert first_path.read_bytes() == first_bytes
        assert Path(window.completed_videos_combo.currentData()) != first_path
        window.record_button.click()
        window.device_button.click()
        qtbot.waitUntil(lambda: bool(selections))
        assert window._workflow is workflow
        assert window._validated_physical_selection == selection
        assert "cancelled" in window.status_label.text()
        assert first_path.read_bytes() == first_bytes
    finally:
        if window._recording:
            window._start_processing(render_only=False)
        qtbot.waitUntil(lambda: not window._processing)
        window.close()


def test_desktop_single_camera_recording_hides_irrelevant_director_controls(qtbot) -> None:
    _inventory, multi_camera_selection = _physical_inventory_and_selection()
    selection = PhysicalInputSelection(
        (multi_camera_selection.cameras[0],),
        multi_camera_selection.microphone,
    )
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        recording_confirmation=lambda _message: True,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.preview_canvas.set_camera_labels(("Camera 1", "Unused", "Unused", "Unused"))
    window.recording_name_input.setText("Single Camera")
    window.record_button.setEnabled(True)

    window.record_button.click()

    assert window.preview_canvas.active_camera_count == 1
    assert window.director_bar.isHidden()
    assert window.mode_button.isHidden()
    assert all(button.isHidden() for button in window.camera_buttons.values())
    session = workflow.recording_session
    window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    assert window.record_button.text() == "Finish and create video"

    window.record_button.click()
    qtbot.waitUntil(lambda: window.mode_badge.text() == "VIDEO SAVED")
    window.close()


def test_desktop_screen_revocation_at_record_start_fails_in_place(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))

    def fail_start() -> FakePreviewSession:
        raise ScreenCaptureError("The approved display is no longer available.")

    workflow.start_recording = fail_start  # type: ignore[method-assign]
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        recording_confirmation=lambda _message: True,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._validated_physical_selection = selection
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_name_input.setText("Revoked Screen")
    window.record_button.setEnabled(True)

    window.record_button.click()

    assert not window._recording
    assert "Recording could not start" in window.status_label.text()
    assert "approved display is no longer available" in window.status_label.text()
    window.close()


def test_desktop_names_physical_recording_and_chooses_parent_folder(qtbot, tmp_path) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    destination = tmp_path / "Client Recordings"
    destination.mkdir()
    physical_workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    confirmations: list[str] = []
    chooser_starts: list[Path] = []

    def choose_folder(current: Path) -> Path:
        chooser_starts.append(current)
        return destination

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        recording_confirmation=lambda message: confirmations.append(message) or True,
        recording_folder_chooser=choose_folder,
        recording_countdown_seconds=0,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = physical_workflow
    window._session_mode = "calibration_ready"
    window._sync_skipped = True
    window.recording_setup_panel.show()
    window._set_recording_output_controls_enabled(True)
    window.record_button.setEnabled(True)

    assert window.recording_name_input.text() == "Video 1"
    assert window.record_button.isEnabled()
    assert window.recording_name_preview.objectName() == "Subtitle"

    window.recording_name_input.clear()

    assert not window.record_button.isEnabled()
    assert "Enter a video name" in window.recording_name_preview.text()

    window.advanced_recording_button.click()
    qtbot.mouseClick(window.recording_folder_button, Qt.MouseButton.LeftButton)
    window.recording_name_input.setText("Weekly Update.mp4")

    assert chooser_starts == [FakeWorkflow.output_directory.resolve(strict=False)]
    assert window.recording_folder_input.text() == str(destination.resolve())
    assert "Weekly Update.mp4" in window.recording_name_preview.text()
    assert window.record_button.isEnabled()

    qtbot.mouseClick(window.record_button, Qt.MouseButton.LeftButton)

    assert physical_workflow.output_configurations == [(destination.resolve(), "Weekly Update")]
    assert confirmations == []
    assert not window.recording_name_input.isEnabled()
    assert not window.recording_folder_button.isEnabled()
    assert window.recording_folder_input.text().endswith("GazeCut_test-session")
    session = physical_workflow.recording_session
    window._display_frame(PreviewFrame(0, 1.0, bytes(session.spec.frame_size)))
    window.record_button.click()
    assert window._processing
    qtbot.waitUntil(lambda: not window._processing)
    window.close()


def test_desktop_blocks_unsafe_recording_name_before_camera_start(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    physical_workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = physical_workflow
    window._session_mode = "calibration_ready"
    window._set_recording_output_controls_enabled(True)
    window.record_button.setEnabled(True)

    window.recording_name_input.setText("CON")

    assert not window.record_button.isEnabled()
    assert "reserved device" in window.recording_name_preview.text()
    assert physical_workflow.recording_session is None
    window.close()


def test_desktop_uses_automatic_timestamp_sync_without_operator_timing_controls(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._show_standard_workspace()
    window.recording_setup_panel.show()
    window._refresh_camera_timing_controls()
    window._refresh_recording_setup_presentation()

    assert workflow.setup.sync_method == "capture_timestamps"
    assert window.sync_skip_button.isHidden()
    assert window.sync_correction_panel.isHidden()
    assert window.sync_button.isHidden()
    assert window.recording_details_panel.isVisible()
    window.recording_name_input.setText("Timestamp Interview")
    assert window.record_button.isEnabled()


def test_desktop_retains_internal_frame_correction_without_exposing_controls(qtbot) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    workflow = FakePhysicalWorkflow(PhysicalRecordingSetup.from_selection(selection))
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window.recording_setup_panel.show()
    window._refresh_camera_timing_controls()
    window._adjust_camera_timing("camera_2", -1)

    assert workflow.setup.frame_corrections == (("camera_1", 0), ("camera_2", -1))
    assert [camera.sync_delay_frames for camera in workflow.setup.cameras] == [1, 0]
    assert workflow.setup.audio_sync_delay_frames == 1
    assert window.sync_correction_panel.isHidden()
    assert window.sync_button.isHidden()
    assert window.sync_button.isEnabled()

    window._reset_camera_timing()

    assert workflow.setup.frame_corrections == (("camera_1", 0), ("camera_2", 0))
    assert not window.sync_button.isEnabled()


def test_desktop_persists_frame_corrections_with_a_saved_profile(qtbot, tmp_path) -> None:
    _inventory, selection = _physical_inventory_and_selection()
    setup = PhysicalRecordingSetup.from_selection(selection)
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    accepted = accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE))
    profile = store.create("Four cameras", setup.calibration_compatibility_key, accepted)
    workflow = FakePhysicalWorkflow(setup)
    workflow.calibration_profile = profile.reference
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()
    window._workflow = workflow
    window._session_mode = "calibration_ready"
    window._refresh_camera_timing_controls()
    window._adjust_camera_timing("camera_1", 1)

    persisted = store.load().profiles[0]
    assert persisted.sync_correction_frames == (("camera_1", 1), ("camera_2", 0))
    assert persisted.revision == 2
    assert workflow.calibration_profile == persisted.reference
    assert "saved with this profile" in window.status_label.text()


def test_desktop_defaults_to_responsive_directing_and_explains_timing(qtbot) -> None:
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
    )
    qtbot.addWidget(window)

    assert window._selected_director_preset() is RESPONSIVE_PRESET
    assert "1.8 s minimum shot" in window.directing_preset_combo.currentText()
    assert "0.5 s dwell" in window.directing_preset_combo.currentText()
    assert "3.0 s minimum shot" in window.directing_preset_combo.itemText(0)
    assert "0.8 s dwell" in window.directing_preset_combo.itemText(0)

    window.close()


def test_desktop_render_failure_exposes_retry_without_new_recording(qtbot) -> None:
    preview = FakePreviewSession()
    workflow = FakeWorkflow(fail_first_render=True)
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: preview.is_running)

    window.record_button.click()
    window.record_button.click()
    qtbot.waitUntil(lambda: window.record_button.text() == "Retry video creation")

    assert "recovery source is kept" in window.status_label.text()
    assert window.record_button.isVisible()
    assert window.creation_failure_panel.isVisible()
    assert not window.idle_welcome_panel.isVisible()

    window.record_button.click()
    qtbot.waitUntil(lambda: window.record_button.text() == "Record another take")

    assert workflow.render_calls == 2
    assert not window.creation_failure_panel.isVisible()
    assert "Final video created" in window.status_label.text()
    window.close()


def test_desktop_empty_capture_failure_does_not_claim_source_was_preserved(
    qtbot,
    tmp_path: Path,
) -> None:
    workflow = FakeWorkflow()
    source_master = tmp_path / "source_grid.mkv"
    source_master.touch()
    workflow.current_paths = SimpleNamespace(source_master=source_master)
    window = GazeCutWindow(FakePreviewSession(), workflow=workflow)
    qtbot.addWidget(window)
    window.show()

    window._processing = True
    window._processing_failed("FFprobe rejected source_grid.mkv.")

    status = window.status_label.text()
    assert "No usable source video was created" in status
    assert "source master is preserved" not in status.casefold()
    assert window.record_button.text() == "Start a new recording"
    window.close()


def test_silent_take_failure_offers_new_recording_without_ineffective_render_retry(qtbot, tmp_path):
    from gazecut.media.renderer import RecordingAudioError

    workflow = FakeWorkflow()
    source = tmp_path / "source_grid.mkv"
    source.write_bytes(b"preserved source")
    workflow.current_paths = SimpleNamespace(source_master=source)
    workflow.last_source = SimpleNamespace(paths=workflow.current_paths)
    window = GazeCutWindow(FakePreviewSession(), workflow=workflow, auto_start=False)
    qtbot.addWidget(window)
    window.show()
    message = "Check the microphone and play a short speaking test before recording again."
    window._processing = True
    window._workflow_signals.failed.emit(RecordingAudioError(message))

    assert not window._processing
    assert not window._retry_available
    assert window.record_button.text() == "Start a new recording"
    assert window.creation_failure_panel.isVisible()
    assert window.creation_failure_help.text() == message
    assert "storage" not in window.creation_failure_help.text()
    assert "preserved" in window.status_label.text()
    assert source.read_bytes() == b"preserved source"
    window.close()


def test_desktop_auto_opens_hardware_selection_before_profiles(qtbot, tmp_path) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    selection_opened = threading.Event()

    def choose_hardware(_inventory, _parent):
        selection_opened.set()
        return selection

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        auto_open_device_setup=True,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=choose_hardware,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "calibration-profiles.json"),
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.waitUntil(selection_opened.is_set)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    assert physical_session.start_calls == 0
    # No saved profiles for this hardware - wizard card replaces profile panel
    assert not window.profile_panel.isVisible()
    assert window.first_setup_panel.isVisible()
    assert window.first_setup_heading.text() == "Create once.\nShow up everywhere."
    assert window.first_setup_cta_button.text() == "Teach my camera views"
    first_setup_copy = " ".join(
        label.text() for label in window.first_setup_panel.findChildren(QLabel)
    )
    assert "No final-cut editing required" in first_setup_copy
    assert window.focusWidget() is window.first_setup_cta_button
    assert not window.device_bar.isVisible()
    assert not window.step_strip.isVisible()
    assert not window.preview_canvas.isVisible()
    assert not window.action_button.isVisible()
    assert not window.frame_stats_label.isVisible()
    assert not window.record_button.isVisible()
    assert not window.calibration_button.isVisible()
    assert not window.output_label.isVisible()
    assert not window.status_bar.isVisible()
    assert window.record_button.text() == "Continue above to reach screen controls"
    assert window.device_button.text() == "Change cameras or microphone"
    assert window.calibration_button.text() == "Calibrate new setup"
    window.close()


def test_desktop_cancelled_startup_hardware_selection_stays_idle(qtbot) -> None:
    inventory, _selection = _physical_inventory_and_selection()
    selection_opened = threading.Event()

    def cancel_hardware(_inventory, _parent):
        selection_opened.set()
        return None

    preview = FakePreviewSession()
    window = GazeCutWindow(
        preview,
        auto_start=False,
        auto_open_device_setup=True,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=cancel_hardware,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.waitUntil(selection_opened.is_set)
    qtbot.waitUntil(window.device_button.isEnabled)

    assert window._session_mode == "idle"
    assert window._pending_physical_selection is None
    assert not window.profile_panel.isVisible()
    assert "current setup is unchanged" in window.status_label.text()
    window.close()


def test_desktop_back_cancels_a_hung_hardware_scan_without_opening_selection(qtbot) -> None:
    inventory, _selection = _physical_inventory_and_selection()
    discovery_started = threading.Event()
    release_discovery = threading.Event()
    selection_opened = threading.Event()

    def delayed_discovery(_executables):
        discovery_started.set()
        release_discovery.wait(timeout=2.0)
        return inventory

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=delayed_discovery,
        device_selection=lambda _inventory, _parent: selection_opened.set() or None,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.idle_setup_cta_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(discovery_started.is_set)
    assert not window.idle_setup_cta_button.isEnabled()
    assert not window.device_button.isEnabled()
    first_worker = window._device_discovery_thread
    window._refresh_physical_devices()
    assert window._device_discovery_thread is first_worker
    assert window.back_button.isVisible()
    assert window.camera_working_overlay.isVisible()
    assert window.camera_working_overlay.geometry() == window.centralWidget().rect()
    assert window.camera_working_overlay.title.text() == "Finding your cameras"
    assert window.camera_working_overlay.spinner._animation_timer.isActive()
    assert not window.camera_working_overlay.spinner._icon_image.isNull()

    qtbot.mouseClick(window.back_button, Qt.MouseButton.LeftButton)

    assert window._session_mode == "idle"
    assert window.back_button.isHidden()
    assert "Cancelling the hardware scan" in window.status_label.text()

    release_discovery.set()
    qtbot.waitUntil(window.device_button.isEnabled)
    assert not selection_opened.is_set()
    assert window.camera_working_overlay.isHidden()
    assert "Hardware scan cancelled" in window.status_label.text()
    window.close()


def test_desktop_physical_check_discovers_off_thread_and_reports_pass(
    qtbot, caplog, tmp_path
) -> None:
    caplog.set_level("INFO", logger="gazecut.desktop")
    inventory, selection = _physical_inventory_and_selection()
    demo_session = FakePreviewSession()
    physical_session = FakePreviewSession()
    discovered = threading.Event()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")

    def discover(_executables):
        discovered.set()
        return inventory

    window = GazeCutWindow(
        demo_session,
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=executables,
        device_discovery=discover,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(discovered.is_set)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    assert physical_session.start_calls == 0
    # No saved profiles → wizard card replaces profile panel
    assert window.first_setup_panel.isVisible()
    assert not window.profile_panel.isVisible()
    assert window.calibration_button.text() == "Calibrate new setup"
    selection = window._pending_physical_selection
    assert selection is not None
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    assert not window.record_button.isEnabled()
    assert window.mode_badge.text() == "DEVICE CHECK"
    assert window.camera_working_overlay.isVisible()
    assert window.camera_working_overlay.title.text() == "Opening your camera views"
    assert window.preview_canvas.isVisible()

    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    assert window.camera_working_overlay.isHidden()
    assert window.preview_canvas.isVisible()
    assert window.preview_canvas.has_frame
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10

    window._finish_physical_check()

    assert window.last_device_check is not None
    assert window.last_device_check.passed
    assert window.last_device_check.published_frames == 101
    assert physical_session.stop_calls == 1
    assert not physical_session.is_running
    assert window.mode_badge.text() == "DEVICE CHECK PASSED"
    assert "Cameras and microphone confirmed" in window.status_label.text()
    assert "Physical device check inputs: camera_modes=" in caplog.text
    assert "Physical device check result: passed=True frames=101" in caplog.text
    assert "fps=10.10" in caplog.text
    for device in (*[camera.device for camera in selection.cameras], selection.microphone.device):
        assert device.display_label not in caplog.text
        assert device.selector not in caplog.text
    window.close()


def test_desktop_cancelled_device_check_stops_no_media_session(qtbot) -> None:
    inventory, selection = _physical_inventory_and_selection()
    workflow = FakeWorkflow()
    physical_session = FakePreviewSession()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.is_running)
    qtbot.mouseClick(window.action_button, Qt.MouseButton.LeftButton)

    assert physical_session.stop_calls >= 1
    assert not physical_session.is_running
    assert not window._device_check_pending
    assert workflow.recording_session is None
    assert "Device check cancelled" in window.status_label.text()
    window.close()


def test_desktop_close_during_device_check_stops_no_media_session(qtbot) -> None:
    inventory, selection = _physical_inventory_and_selection()
    workflow = FakeWorkflow()
    physical_session = FakePreviewSession()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.is_running)
    window.close()

    assert physical_session.stop_calls == 1
    assert not physical_session.is_running
    assert workflow.recording_session is None


def test_desktop_constrained_check_recommends_lower_preset_without_stepping_down(
    qtbot,
    tmp_path,
    caplog,
) -> None:
    caplog.set_level("INFO", logger="gazecut.desktop")
    inventory, selection = _optimization_inventory_and_selection()
    physical_session = FakePreviewSession()
    physical_session.selection = selection
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: PhysicalSetupChoice(
            selection,
            CapturePreset.BALANCED,
        ),
        physical_session_factory=lambda _executables, _selection: physical_session,
        capture_optimization_store=CaptureOptimizationStore(tmp_path / "capture-optimization.json"),
        capture_resource_sampler=_capture_resource_samples(constrained=True),
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_start_resources is not None)
    assert physical_session.microphone_peak_resets == 1
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10

    window._finish_physical_check()

    assert physical_session.start_calls == 1
    assert window._pending_automatic_preset is CapturePreset.BALANCED
    assert window.mode_badge.text() == "DEVICE CHECK FAILED"
    assert "Device check failed." in window.status_label.text()
    assert "does not lower quality automatically" in window.status_label.text()
    assert CapturePreset.RELIABLE.label in window.status_label.text()
    assert window.last_device_check is not None
    assert window.last_device_check.optimization_retry_recommended
    assert "Physical device check result: passed=False" in caplog.text
    assert "load=constrained" in caplog.text
    window.close()


def test_desktop_constrained_check_keeps_saved_profile_for_manual_retry(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _optimization_inventory_and_selection()
    physical_session = FakePreviewSession()
    physical_session.selection = selection
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    profile = store.create(
        "PBS 2 Camera",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: PhysicalSetupChoice(
            selection,
            CapturePreset.BALANCED,
        ),
        physical_session_factory=lambda _executables, _selection: physical_session,
        capture_optimization_store=CaptureOptimizationStore(tmp_path / "optimization.json"),
        capture_resource_sampler=_capture_resource_samples(constrained=True),
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    assert window.profile_combo.currentText() == profile.name
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_start_resources is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10

    window._finish_physical_check()

    assert physical_session.start_calls == 1
    assert window._pending_automatic_preset is CapturePreset.BALANCED
    assert window.mode_badge.text() == "DEVICE CHECK FAILED"
    assert "does not lower quality automatically" in window.status_label.text()
    assert window.profile_combo.currentText() == profile.name
    window.close()


def test_desktop_automatic_profile_variants_never_cross_camera_order(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _optimization_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    store.create(
        "PBS 2 Camera",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    reversed_selection = PhysicalInputSelection(
        tuple(reversed(selection.cameras)),
        selection.microphone,
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: PhysicalSetupChoice(
            reversed_selection,
            CapturePreset.BALANCED,
        ),
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    assert window.profile_combo.count() == 1
    assert window.profile_combo.isVisible()
    assert window.profile_combo.isEnabled()
    assert "couldn't match this profile" in window.profile_status_label.text()
    assert not window.profile_use_button.isEnabled()
    assert window.profile_status_label.isVisible()
    assert window.device_button.isVisible()
    assert not window.first_setup_panel.isVisible()
    assert window.focusWidget() is window.profile_combo
    assert len(store.load().profiles) == 1
    window.close()


def test_desktop_explains_why_the_only_saved_profile_does_not_match(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    store.create(
        "PBS 2 Camera",
        "a" * 64,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    message = window.profile_status_label.text()
    assert window.profile_combo.currentText() == "PBS 2 Camera"
    assert "cameras, order and capture modes" in message
    assert "Change cameras or microphone" in message
    assert not window.profile_use_button.isEnabled()
    assert window.profile_status_label.isVisible()
    assert window.device_button.isVisible()
    assert not window.first_setup_panel.isVisible()
    assert window.focusWidget() is window.profile_combo
    assert len(store.load().profiles) == 1
    window.close()


def test_desktop_identifies_saved_profile_camera_count_mismatch(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    store.create(
        "PBS 2 Camera",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    one_camera_selection = PhysicalInputSelection(
        (selection.cameras[0],),
        selection.microphone,
    )
    choices = iter((one_camera_selection, selection))
    saved_bytes = store.path.read_bytes()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: next(choices),
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    message = window.profile_status_label.text()
    assert window.profile_combo.currentText() == "PBS 2 Camera"
    assert "uses 2 cameras; you selected 1 camera" in message
    assert "Change cameras or microphone" in message
    assert not window.profile_use_button.isEnabled()
    assert window.profile_status_label.isVisible()
    assert window.device_button.isVisible()
    assert not window.first_setup_panel.isVisible()
    assert window.focusWidget() is window.profile_combo
    assert len(store.load().profiles) == 1
    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.profile_use_button.isEnabled())
    assert window.profile_use_button.isEnabled()
    assert window.profile_combo.currentText() == "PBS 2 Camera"
    assert window.focusWidget() is window.profile_use_button
    assert window._validated_physical_selection is None
    assert store.path.read_bytes() == saved_bytes
    window.close()


def test_desktop_remembers_verified_automatic_preset(qtbot, tmp_path) -> None:
    inventory, selection = _optimization_inventory_and_selection()
    physical_session = FakePreviewSession()
    store = CaptureOptimizationStore(tmp_path / "capture-optimization.json")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: PhysicalSetupChoice(
            selection,
            CapturePreset.BALANCED,
        ),
        physical_session_factory=lambda _executables, _selection: physical_session,
        capture_optimization_store=store,
        capture_resource_sampler=_capture_resource_samples(),
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_start_resources is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10

    window._finish_physical_check()

    assert window.last_device_check is not None
    assert window.last_device_check.passed
    assert window.last_device_check.capture_load is not None
    records = store.load().records
    assert len(records) == 1
    assert records[0].preset is CapturePreset.BALANCED
    assert records[0].setup_key == setup_fingerprint(selection)
    assert "preset remembered" in window.status_label.text()
    assert "Cameras and microphone confirmed" in window.status_label.text()
    window.close()


@pytest.mark.parametrize("failure", ("silent", "gapped", "missing", "stale"))
def test_desktop_physical_check_rejects_unready_microphone(qtbot, tmp_path, failure) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    physical_session.microphone_peak_dbfs = -91.0 if failure == "silent" else -12.0
    physical_session.audio_continuity = AudioContinuityAssessment(
        frames=0 if failure == "missing" else 300,
        sample_seconds=0 if failure == "missing" else 3.0,
        missing_seconds=0.1 if failure == "gapped" else 0,
        maximum_gap_seconds=0.1 if failure == "gapped" else 0,
        invalid_frames=0,
        stale=failure == "stale",
    )
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    profile = store.create(
        "Home",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    assert window.profile_combo.currentText() == profile.name
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()

    assert window.last_device_check is not None
    assert not window.last_device_check.passed
    message = "effectively silent" if failure == "silent" else "continuous audio"
    assert message in window.status_label.text()
    assert window._validated_physical_selection is None
    assert not window.record_button.isEnabled()
    assert window.profile_panel.isVisible()
    assert window.profile_combo.currentText() == profile.name
    assert window.profile_use_button.isEnabled()
    assert window.calibration_button.isEnabled()
    assert window.calibration_button.text() == "Calibrate new setup"
    assert window.setup_help_button.isVisible()
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.centralWidget().layout().activate()
    window.device_bar.layout().activate()
    assert window.device_summary_label.height() >= window.device_summary_label.heightForWidth(
        window.device_summary_label.width()
    )
    assert window.rect().contains(
        QRect(window.setup_help_button.mapTo(window, QPoint()), window.setup_help_button.size())
    )
    window.close()


def test_desktop_help_opens_review_without_starting_devices_or_network(qtbot, monkeypatch):
    from gazecut.ui.support_dialog import SupportDialog

    observed = []

    def review(dialog):
        observed.append(json.loads(dialog.report_view.toPlainText()))
        assert "No setup check has completed" in dialog.guidance_view.toPlainText()
        assert not dialog._pending

    monkeypatch.setattr(SupportDialog, "exec", review)
    preview = FakePreviewSession()
    window = GazeCutWindow(preview, auto_start=False)
    qtbot.addWidget(window)
    window.support_action.trigger()
    window.updates_action.trigger()
    assert len(observed) == 2
    assert all(report["setup_check"] == "not_run" for report in observed)
    assert preview.start_calls == 0
    window.close()


def test_desktop_physical_check_finishes_when_input_fails_before_first_frame(
    qtbot, tmp_path
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession(start_error=OSError("device is busy"))
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
    )
    qtbot.addWidget(window)
    window.show()
    window.preview_canvas.set_image(
        qimage_from_bgr24(
            PreviewFrame(120, time.monotonic(), bytes(window._session.spec.frame_size)),
            window._session.spec,
        )
    )
    window.frame_stats_label.setText("Frame 120 · 1280 x 720 BGR24 · 10 fps")

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.last_device_check is not None)

    assert window.last_device_check is not None
    assert not window.last_device_check.passed
    assert "no complete preview frames" in window.last_device_check.issues[0]
    assert physical_session.stop_calls == 1
    assert window.device_button.isEnabled()
    assert window.calibration_button.isEnabled()
    assert window.first_setup_panel.isVisible()
    assert not window.profile_panel.isVisible()
    assert not window.preview_canvas.has_frame
    assert window.frame_stats_label.text() == "Waiting for the first complete device frame"
    window.close()


@pytest.mark.parametrize("camera_count", [1, 2])
def test_device_check_shows_redacted_mode_rejection_and_blocks_filming(
    qtbot, tmp_path, caplog, camera_count
) -> None:
    import logging

    inventory, selection = _physical_inventory_and_selection()
    selection = replace(selection, cameras=selection.cameras[:camera_count])
    session = FakePreviewSession()
    session.selection = selection
    session.microphone_peak_dbfs = None
    session.error_message = "Physical preview process exited with I/O error"
    original_snapshot = session.snapshot
    session.snapshot = lambda: replace(
        original_snapshot(),
        stderr_tail=(
            f"[in#{camera_count - 1} @ redacted] Could not set video options",
            f"[in#{camera_count - 1} @ redacted] Error opening input: I/O error",
            "Error opening input file video=[local endpoint].",
        ),
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: session,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
    )
    qtbot.addWidget(window)
    caplog.set_level(logging.INFO, logger="gazecut.desktop")
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: window.last_device_check is not None)

    assert not window.last_device_check.passed
    assert f"Camera {camera_count} rejected" in window.status_label.text()
    assert "driver advertised this mode but could not apply it" in window.status_label.text()
    assert "no complete preview frames" not in window.status_label.text()
    assert "Physical device check failure reason:" in caplog.text
    assert window.status_label.wordWrap()
    assert "could not be checked" in window.microphone_meter_label.text()
    assert not window.record_button.isEnabled()
    assert window.device_button.isEnabled()
    assert not session.is_running
    window.close()


def test_desktop_guides_calibration_after_pass_and_enables_physical_recording(
    qtbot,
    tmp_path,
) -> None:
    inventory, default_selection = _physical_inventory_and_selection()
    selection = replace(default_selection, director_camera_index=1)
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    calibration.status_value = _calibration_status(
        CalibrationPhase.READY,
        face_detected=False,
    )
    preparation_threads: list[threading.Thread] = []
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )

    def prepare_calibration(_executables, _selection):
        preparation_threads.append(threading.current_thread())
        return PhysicalCalibrationBundle(calibration, calibration_session)

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=prepare_calibration,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "calibration-profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()

    qtbot.waitUntil(lambda: calibration_session.start_calls == 1)
    assert preparation_threads
    assert preparation_threads[0] is not threading.main_thread()
    assert window.camera_working_overlay.isVisible()
    assert window.camera_working_overlay.title.text() == "Opening your calibration views"
    calibration_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(calibration_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._calibration_first_frame_seen)
    assert window.camera_working_overlay.isHidden()
    assert "every camera supplies its own directing view" in window.device_summary_label.text()
    assert window.preview_canvas._camera_labels[:2] == (
        "Camera 1",
        "Camera 2",
    )
    assert "Camera 1 cannot see your face" in window.calibration_face_label.text()
    assert not window.calibration_start_button.isEnabled()
    assert "not a placeholder or connection screen" in (window.calibration_instruction_label.text())

    calibration.status_value = _calibration_status(
        CalibrationPhase.READY,
        face_detected=True,
    )
    window._refresh_calibration_status()
    assert window.calibration_start_button.isEnabled()
    assert (
        "other cameras do not need to see your full face"
        in (window.calibration_instruction_label.text()).lower()
    )

    qtbot.mouseClick(window.calibration_start_button, Qt.MouseButton.LeftButton)
    assert calibration.start_calls == 1
    assert window.calibration_panel.isVisible()
    assert not window.record_button.isEnabled()

    calibration.status_value = _calibration_status(
        CalibrationPhase.FAILED,
        error_message="Camera 1 has 3 valid samples; at least 12 are required.",
    )
    window._refresh_calibration_status()
    assert window.calibration_retry_button.isVisible()
    assert not window.calibration_retry_button.isEnabled()
    assert "another try" in window.calibration_instruction_label.text()

    calibration.status_value = _calibration_status(
        CalibrationPhase.FAILED,
        error_message="Camera 1 has 3 valid samples; at least 12 are required.",
        face_detected=True,
    )
    window._refresh_calibration_status()
    assert window.calibration_retry_button.isEnabled()
    qtbot.mouseClick(window.calibration_retry_button, Qt.MouseButton.LeftButton)
    assert calibration.retry_calls == 1

    calibration.status_value = _calibration_status(CalibrationPhase.COMPLETE)
    window._refresh_calibration_status()
    assert window.calibration_finish_button.isEnabled()
    qtbot.mouseClick(window.calibration_finish_button, Qt.MouseButton.LeftButton)

    assert calibration_session.stop_calls == 1
    assert calibration.release_calls == 1
    assert calibration.close_calls == 0
    assert window.mode_badge.text() == "READY TO FILM"
    assert "Ready to film" in window.status_label.text()
    assert window.recording_name_input.text() == "Video 1"
    assert window.record_button.isEnabled()
    assert window.record_button.isVisible()
    assert window.recording_details_panel.isVisible()
    assert window.sync_correction_panel.isHidden()
    assert window.sync_button.isHidden()
    assert window.sync_skip_button.isHidden()
    assert window.sync_stage_label.text() == "READY TO FILM"
    assert window.sync_status_label.text() == (
        "Ready to film. Use the safe name below or rename the video, then start recording."
    )
    window.recording_name_input.setText("Calibrated Interview")
    assert window.record_button.isEnabled()
    window.resize(*WINDOW_MINIMUM_SIZE)
    window.centralWidget().layout().activate()
    qtbot.waitUntil(
        lambda: window.recording_workspace.geometry().bottom() < window.status_bar.geometry().top()
    )
    _assert_vertical_stack_has_no_overlap(
        (
            window.header,
            window.recording_workspace,
            window.status_bar,
        )
    )
    assert window.record_button.text() == "Start recording"
    assert "2 cameras and microphone ready" in window.device_summary_label.text()
    assert window.calibration_button.text() == "Recalibrate"
    assert window.device_button.text() == "Change hardware"
    assert window.device_button.text() == "Change hardware"
    assert window.director_bar.isHidden()
    assert window.output_label.isHidden()
    window.close()
    assert calibration.released_observer.close_calls == 1


def test_desktop_aborts_calibration_when_selected_camera_grid_stalls(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=lambda _executables, _selection: PhysicalCalibrationBundle(
            calibration, calibration_session
        ),
        calibration_profile_store=CalibrationProfileStore(tmp_path / "calibration-profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)

    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: calibration_session.start_calls == 1)
    calibration_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(calibration_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._calibration_first_frame_seen)

    assert window._controller is not None
    window._controller._clock = lambda: 105.0
    window._controller._last_frame_at = 100.0
    window._controller._stall_timeout_seconds = 5.0
    window._controller.poll()

    qtbot.waitUntil(lambda: window._session_mode == "calibration_failed")
    assert calibration_session.stop_calls == 1
    assert calibration.close_calls == 1
    assert window.device_button.isEnabled()
    assert window.calibration_button.isEnabled()
    assert "every selected camera is still connected" in window.status_label.text()
    window.close()


@pytest.mark.parametrize("backend_name", ("windows-gdigrab", "linux-x11grab"))
def test_desktop_back_cancels_live_calibration_and_returns_to_profiles(
    qtbot,
    tmp_path,
    backend_name: str,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    screen_backend = FakeScreenCaptureBackend()
    screen_backend.name = backend_name
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=lambda _executables, _selection: PhysicalCalibrationBundle(
            calibration, calibration_session
        ),
        calibration_profile_store=CalibrationProfileStore(tmp_path / "calibration-profiles.json"),
        screen_capture_backend=screen_backend,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)

    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: calibration_session.start_calls == 1)
    assert window._session_mode == "calibration"
    assert window.back_button.isVisible()

    qtbot.mouseClick(window.back_button, Qt.MouseButton.LeftButton)

    assert window._session_mode == "hardware_selected"
    assert calibration_session.stop_calls == 1
    assert calibration.close_calls == 1
    assert window.first_setup_panel.isVisible()
    assert not window.profile_panel.isVisible()
    assert window.back_button.isVisible()
    assert "Setup cancelled" in window.status_label.text()
    window.close()


def test_desktop_saves_unique_profile_after_live_calibration(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    store.create(
        "Existing",
        "a" * 64,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=lambda _executables, _selection: PhysicalCalibrationBundle(
            calibration, calibration_session
        ),
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)

    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: calibration_session.start_calls == 1)
    calibration_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(calibration_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._calibration_first_frame_seen)
    calibration.status_value = _calibration_status(CalibrationPhase.COMPLETE)
    window._refresh_calibration_status()

    window.calibration_profile_name_input.setText(" existing ")
    assert not window.calibration_save_button.isEnabled()
    assert window.calibration_profile_error_label.isVisible()
    assert "already exists" in window.calibration_profile_error_label.text()
    qtbot.mouseClick(window.calibration_save_button, Qt.MouseButton.LeftButton)
    window._refresh_calibration_status()
    qtbot.wait(150)
    assert window._session_mode == "calibration"
    assert "needs attention" in window.calibration_instruction_label.text()
    assert "already exists" in window.calibration_profile_error_label.text()
    assert len(store.load().profiles) == 1

    window.calibration_profile_name_input.setText("Adam's Home Office")
    assert window.calibration_save_button.isEnabled()
    assert window.calibration_profile_error_label.isHidden()
    qtbot.mouseClick(window.calibration_save_button, Qt.MouseButton.LeftButton)

    saved = store.matching(
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key
    ).profiles
    assert [profile.name for profile in saved] == ["Adam's Home Office"]
    assert window._session_mode == "calibration_ready"
    assert isinstance(window._workflow, PhysicalRecordingWorkflow)
    assert window._workflow.calibration_profile == saved[0].reference
    assert window.back_button.isVisible()

    qtbot.mouseClick(window.back_button, Qt.MouseButton.LeftButton)

    assert window._session_mode == "hardware_selected"
    assert window.profile_panel.isVisible()
    assert window.back_button.isVisible()
    assert calibration.released_observer.close_calls == 1
    window.close()


def test_desktop_loads_only_matching_profile_off_thread(qtbot, tmp_path) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    accepted = accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE))
    matching = store.create(
        "Adam's Home Office",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted,
    )
    store.create("Other cameras", "b" * 64, accepted)
    physical_session = FakePreviewSession()
    observer = FakeDirectionObserver()
    preparation_threads: list[threading.Thread] = []

    def prepare_observer():
        preparation_threads.append(threading.current_thread())
        return observer

    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        profile_observer_factory=prepare_observer,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.resize(1600, 900)
    window.show()
    assert window.focusWidget() is window.idle_setup_cta_button
    qtbot.keyClick(window.idle_setup_cta_button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    assert window.profile_panel.isVisible()
    assert window.camera_setup_panel.isVisible()
    assert not window.camera_setup_panel._background_image.isNull()
    assert window.camera_setup_eyebrow.text() == "YOUR CAMERA ROOM  /  STEP 2 OF 3"
    assert window.camera_setup_title.text() == "Set once. Start faster."
    assert "saved profile" in window.camera_setup_description.text()
    assert window.camera_setup_panel.width() >= window.centralWidget().width() - 40
    assert window.profile_panel.height() >= window.profile_panel.minimumSizeHint().height()
    assert window.profile_panel.geometry().bottom() < window.profile_panel.parentWidget().height()
    assert window.profile_combo.objectName() == "CameraSetupProfileCombo"
    assert window.profile_use_button.objectName() == "CameraSetupPrimary"
    assert window.profile_combo.count() == 2
    assert window.profile_combo.currentText() == matching.name
    assert not window.header_llm_settings_button.isVisible()
    assert window.focusWidget() is window.profile_use_button
    assert "moved a camera" in window.profile_status_label.text()
    assert physical_session.start_calls == 0
    saved_bytes = store.path.read_bytes()
    window.profile_combo.setFocus()
    qtbot.keyClick(window.profile_combo, Qt.Key.Key_Down)
    assert window.profile_combo.currentText() == "Other cameras"
    assert not window.profile_use_button.isEnabled()
    assert "couldn't match" in window.profile_status_label.text()
    window._use_saved_profile()
    assert physical_session.start_calls == 0
    assert preparation_threads == []
    assert window.profile_combo.currentText() == "Other cameras"
    assert store.path.read_bytes() == saved_bytes
    qtbot.keyClick(window.profile_combo, Qt.Key.Key_Up)
    assert window.profile_combo.currentText() == matching.name
    assert window.profile_use_button.isEnabled()
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()
    qtbot.waitUntil(lambda: window._session_mode == "calibration_ready")

    assert preparation_threads
    assert preparation_threads[0] is not threading.main_thread()
    assert isinstance(window._workflow, PhysicalRecordingWorkflow)
    assert window._workflow.calibration_profile == matching.reference
    assert "Saved profile" in window.status_label.text()
    window.close()
    assert observer.close_calls == 1


@pytest.mark.parametrize("change", ["deleted", "different_cameras"])
def test_desktop_rechecks_a_visible_profile_before_opening_inputs(qtbot, tmp_path, change):
    _inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    profile = store.create(
        "Desk",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    physical_session = FakePreviewSession()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        calibration_profile_store=store,
        physical_session_factory=lambda *_: physical_session,
    )
    qtbot.addWidget(window)
    window.show()
    window._prepare_selected_hardware(selection)
    assert window.profile_use_button.isEnabled()

    if change == "deleted":
        store.delete(profile.profile_id)
    else:
        payload = json.loads(store.path.read_text(encoding="utf-8"))
        payload["profiles"][0]["camera_compatibility_key"] = "b" * 64
        store.path.write_text(json.dumps(payload), encoding="utf-8")
    saved_bytes = store.path.read_bytes()
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)

    assert physical_session.start_calls == 0
    assert not window.profile_use_button.isEnabled()
    assert window._session_mode == "hardware_selected"
    assert store.path.read_bytes() == saved_bytes
    if change == "different_cameras":
        assert window.profile_combo.currentText() == "Desk"
        assert "couldn't match" in window.profile_status_label.text()
    else:
        assert window.profile_combo.count() == 0
        assert window.first_setup_panel.isVisible()
    window.close()


def test_desktop_selects_each_profile_in_a_mixed_unmatched_registry(qtbot, tmp_path):
    _inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    accepted = accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE))
    store.create("A old setup", "a" * 64, accepted)
    store.create("B two cameras", "b" * 64, accepted)
    store.create(
        "C one camera",
        "c" * 64,
        replace(
            accepted,
            calibrations=accepted.calibrations[:1],
            quality=accepted.quality[:1],
            sync_correction_frames=accepted.sync_correction_frames[:1],
        ),
    )
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    payload["profiles"][0]["compatibility_version"] = 1
    store.path.write_text(json.dumps(payload), encoding="utf-8")
    saved_bytes = store.path.read_bytes()
    physical_session = FakePreviewSession()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        calibration_profile_store=store,
        physical_session_factory=lambda *_: physical_session,
    )
    qtbot.addWidget(window)
    window.show()
    window._prepare_selected_hardware(selection)
    assert window.profile_combo.count() == 3
    qtbot.waitUntil(window.profile_combo.hasFocus)
    assert not window.status_bar.isVisible()
    assert not window.output_label.isVisible()
    for index, explanation in enumerate(
        ("older calibration method", "couldn't match", "uses 1 camera; you selected 2 cameras")
    ):
        window.profile_combo.setCurrentIndex(index)
        assert window.profile_combo.isVisible() and window.profile_combo.isEnabled()
        assert explanation in window.profile_status_label.text()
        assert not window.profile_use_button.isEnabled()
        window._use_saved_profile()
        assert window.profile_combo.currentIndex() == index
        assert physical_session.start_calls == 0
        assert store.path.read_bytes() == saved_bytes
    window.close()


def test_desktop_lists_but_cannot_apply_legacy_single_view_phone_profiles(
    qtbot,
    tmp_path,
) -> None:
    inventory, local_selection = _physical_inventory_and_selection()
    installation_identity = "a" * 64

    def phone_provider() -> PhoneCameraProvider:
        session = PhoneCameraSession()
        session.mark_streaming()
        return PhoneCameraProvider(
            session,
            calibration_identity=installation_identity,
        )

    legacy_provider = phone_provider()
    other_legacy_provider = phone_provider()
    current_provider = phone_provider()

    def mixed_selection(provider: PhoneCameraProvider) -> PhysicalInputSelection:
        return PhysicalInputSelection(
            (local_selection.cameras[0], provider.camera_input()),
            local_selection.microphone,
        )

    current_selection = mixed_selection(current_provider)
    accepted = accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE))
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    chosen = store.create("Chosen phone setup", "a" * 64, accepted)
    untouched = store.create("Other phone setup", "b" * 64, accepted)
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    legacy_keys = (
        PhysicalRecordingSetup.from_selection(
            mixed_selection(legacy_provider)
        ).legacy_calibration_compatibility_key,
        PhysicalRecordingSetup.from_selection(
            mixed_selection(other_legacy_provider)
        ).legacy_calibration_compatibility_key,
    )
    for profile, compatibility_key in zip(payload["profiles"], legacy_keys, strict=True):
        profile["compatibility_version"] = 1
        profile["camera_compatibility_key"] = compatibility_key
    store.path.write_text(json.dumps(payload), encoding="utf-8")

    physical_session = FakePreviewSession()
    physical_session.selection = current_selection
    observer = FakeDirectionObserver()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=workflow,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: PhysicalSetupChoice(
            current_selection,
            None,
            current_provider,
        ),
        physical_session_factory=lambda _executables, _selection: physical_session,
        profile_observer_factory=lambda: observer,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")

    assert window.profile_combo.count() == 2
    assert window.profile_combo.isEnabled()
    assert not window.profile_use_button.isEnabled()
    assert window.profile_rename_button.isEnabled()
    assert window.profile_delete_button.isEnabled()
    assert "older calibration method" in window.profile_status_label.text()
    assert "Calibrate new setup" in window.profile_status_label.text()
    window._use_saved_profile()
    assert physical_session.start_calls == 0
    assert window._session_mode == "hardware_selected"
    profiles = {profile.profile_id: profile for profile in store.load().profiles}
    assert profiles[chosen.profile_id].compatibility_version == 1
    assert profiles[chosen.profile_id].revision == chosen.revision
    assert profiles[untouched.profile_id].compatibility_version == 1
    assert profiles[untouched.profile_id].revision == untouched.revision
    window.close()


def test_desktop_cannot_apply_a_current_phone_profile_from_another_installation(
    qtbot,
    tmp_path,
) -> None:
    _inventory, local_selection = _physical_inventory_and_selection()
    current_provider = PhoneCameraProvider(
        PhoneCameraSession(),
        calibration_identity="a" * 64,
    )
    other_provider = PhoneCameraProvider(
        PhoneCameraSession(),
        calibration_identity="b" * 64,
    )

    def mixed_selection(provider: PhoneCameraProvider) -> PhysicalInputSelection:
        return PhysicalInputSelection(
            (local_selection.cameras[0], provider.camera_input()),
            local_selection.microphone,
        )

    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    store.create(
        "Different installation",
        PhysicalRecordingSetup.from_selection(
            mixed_selection(other_provider)
        ).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()
    window._pending_physical_selection = mixed_selection(current_provider)

    window._refresh_compatible_profiles()

    assert window.profile_combo.count() == 1
    assert window.profile_combo.isEnabled()
    assert not window.profile_use_button.isEnabled()
    assert window.profile_combo.currentText() == "Different installation"
    assert "couldn't match" in window.profile_status_label.text()
    window.close()


def test_desktop_profile_rename_and_confirmed_delete_are_explicit(
    qtbot,
    tmp_path,
    monkeypatch,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    profile = store.create(
        "Home",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    physical_session = FakePreviewSession()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)

    monkeypatch.setattr(
        QInputDialog,
        "getText",
        lambda *_args, **_kwargs: ("Adam's Home Office", True),
    )
    qtbot.mouseClick(window.profile_rename_button, Qt.MouseButton.LeftButton)
    renamed = store.load().profiles[0]
    assert renamed.profile_id == profile.profile_id
    assert renamed.name == "Adam's Home Office"
    assert renamed.revision == 2

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    qtbot.mouseClick(window.profile_delete_button, Qt.MouseButton.LeftButton)
    assert store.load().profiles == ()
    assert window.profile_combo.count() == 0
    assert "No saved profile" in window.profile_status_label.text()
    window.close()


def test_desktop_profile_preparation_failure_keeps_recalibration_available(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    store.create(
        "Home",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    physical_session = FakePreviewSession()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")

    def fail_observer():
        raise RuntimeError("forced local model failure")

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        profile_observer_factory=fail_observer,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)

    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "physical_ready")

    assert "could not be prepared" in window.status_label.text()
    assert window.camera_working_overlay.isHidden()
    assert window.calibration_button.isEnabled()
    assert window.profile_use_button.isEnabled()
    window.close()


def test_desktop_close_while_saved_profile_loads_closes_observer(
    qtbot,
    tmp_path,
) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    store.create(
        "Home",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    physical_session = FakePreviewSession()
    observer = FakeDirectionObserver()
    preparation_started = threading.Event()
    preparation_gate = threading.Event()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")

    def prepare_observer():
        preparation_started.set()
        preparation_gate.wait(timeout=3)
        return observer

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        profile_observer_factory=prepare_observer,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical_session, qtbot)
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    assert preparation_started.wait(timeout=1)
    assert window.camera_working_overlay.isVisible()
    assert window.camera_working_overlay.title.text() == "Loading your saved camera setup"

    window.close()
    preparation_gate.set()
    qtbot.waitUntil(lambda: observer.close_calls == 1)

    assert window._session_mode == "profile_loading"


def test_desktop_close_during_calibration_stops_preview_and_observer(qtbot) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=lambda _executables, _selection: PhysicalCalibrationBundle(
            calibration, calibration_session
        ),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()
    qtbot.waitUntil(lambda: calibration_session.start_calls == 1)

    window.close()

    assert calibration_session.stop_calls == 1
    assert calibration.close_calls == 1


def test_desktop_close_while_model_loads_cancels_and_closes_observer(qtbot) -> None:
    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    calibration_session = FakePreviewSession()
    calibration = FakeCalibrationCoordinator()
    preparation_started = threading.Event()
    preparation_gate = threading.Event()
    executables = FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")

    def prepare_calibration(_executables, _selection):
        preparation_started.set()
        preparation_gate.wait(timeout=3)
        return PhysicalCalibrationBundle(calibration, calibration_session)

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical_session,
        calibration_factory=prepare_calibration,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    qtbot.mouseClick(window.calibration_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()
    assert preparation_started.wait(timeout=1)

    window.close()
    preparation_gate.set()
    qtbot.waitUntil(lambda: calibration.close_calls == 1)

    assert calibration_session.start_calls == 0


def test_desktop_physical_discovery_error_is_actionable(qtbot) -> None:
    def fail_discovery(_executables):
        raise RuntimeError("No microphone exposed an explicitly supported audio mode.")

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=fail_discovery,
    )
    qtbot.addWidget(window)
    window.show()

    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(window.device_button.isEnabled)

    assert "couldn't finish checking your cameras and microphone" in window.status_label.text()
    assert "No microphone exposed an explicitly supported audio mode" in window.status_label.text()
    assert "Choose Test my setup to retry" in window.status_label.text()
    assert window.status_bar.isVisible()
    assert window.focusWidget() is window.idle_setup_cta_button
    window.close()


@pytest.mark.parametrize("previous", [None, "0"])
def test_mac_disabled_setup_can_be_enabled_and_retried(qtbot, monkeypatch, previous) -> None:
    from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

    if previous is None:
        monkeypatch.delenv(PHYSICAL_PREVIEW_ENVIRONMENT, raising=False)
    else:
        monkeypatch.setenv(PHYSICAL_PREVIEW_ENVIRONMENT, previous)
    inventory, _selection = _physical_inventory_and_selection()
    attempts = []

    def discover(_executables):
        attempts.append(os.environ.get(PHYSICAL_PREVIEW_ENVIRONMENT))
        if attempts[-1] != "1":
            raise MacHardwarePreviewDisabled("disabled")
        return inventory

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=discover,
        device_selection=lambda _inventory, _parent: None,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.mouseClick(window.idle_setup_cta_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.idle_setup_cta_button.text() == "Enable camera setup and retry")
    assert attempts == [previous]
    assert "development session" in window.status_label.text()
    assert "saved setups are unchanged" in window.status_label.text()
    assert "system settings" not in window.status_label.text()
    assert "--macos-physical-preview" not in window.status_label.text()
    assert window.idle_setup_cta_button.accessibleName() == "Enable camera setup and retry"
    assert window.focusWidget() is window.idle_setup_cta_button

    qtbot.mouseClick(window.idle_setup_cta_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(attempts) == 2 and window.device_button.isEnabled())
    assert attempts == [previous, "1"]
    assert window.idle_setup_cta_button.text() == "Test my setup"
    assert window.idle_setup_cta_button.accessibleName().startswith("Test my setup:")
    window.close()
    assert os.environ.get(PHYSICAL_PREVIEW_ENVIRONMENT) == previous


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("No camera exposed an explicitly supported video mode."),
        RuntimeError("No microphone exposed an explicitly supported audio mode."),
        PermissionError("Camera permission denied"),
    ],
)
def test_setup_entry_failure_keeps_profiles_and_keyboard_retry(qtbot, tmp_path, failure) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    profile = store.create(
        "Desk",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    saved_bytes = store.path.read_bytes()
    attempts = []

    def discover(_executables):
        attempts.append(1)
        if len(attempts) == 1:
            raise failure
        return inventory

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=discover,
        device_selection=lambda _inventory, _parent: selection,
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()
    assert not attempts
    qtbot.keyClick(window.idle_setup_cta_button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: "to retry" in window.status_label.text())
    assert window.idle_welcome_panel.isVisible()
    assert window.idle_setup_cta_button.isEnabled()
    assert window.status_bar.isVisible()
    assert window.focusWidget() is window.idle_setup_cta_button
    assert "system settings" in window.status_label.text()
    assert "saved setups are unchanged" in window.status_label.text()
    assert not window.header_llm_settings_button.isVisible()
    assert not window.camera_working_overlay.isVisible()
    assert store.path.read_bytes() == saved_bytes
    qtbot.keyClick(window.idle_setup_cta_button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: window.profile_use_button.isVisible())
    assert window.profile_combo.currentData() == profile
    assert window._validated_physical_selection is None
    assert len(attempts) == 2
    window.close()


def test_saved_setup_unplugged_during_live_check_stays_unready(qtbot, tmp_path) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    profile = store.create(
        "Desk",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    saved_bytes = store.path.read_bytes()

    def unavailable(_executables, _selection):
        raise OSError("Camera disconnected. Reconnect it and retry.")

    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=unavailable,
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.mouseClick(window.idle_setup_cta_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.profile_use_button.isVisible())
    qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
    assert window._session_mode == "hardware_selected"
    assert window._validated_physical_selection is None
    assert not window.record_button.isEnabled()
    assert "disconnected" in window.status_label.text()
    assert window.device_button.isVisible() and window.device_button.isEnabled()
    assert window.profile_combo.currentData() == profile
    assert store.path.read_bytes() == saved_bytes
    window.close()


def test_unreadable_saved_setup_notice_stays_visible(qtbot, tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    store.path.write_text("invalid json", encoding="utf-8")
    _inventory, selection = _physical_inventory_and_selection()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        calibration_profile_store=store,
    )
    qtbot.addWidget(window)
    window.show()
    window._prepare_selected_hardware(selection)
    assert window.profile_status_label.isVisible()
    assert "backed up separately" in window.profile_status_label.text()
    assert window.profile_use_button.isHidden()
    assert window.calibration_button.isVisible() and window.calibration_button.isEnabled()
    assert window.device_button.isVisible()
    assert not window.first_setup_panel.isVisible()
    window.close()


@pytest.mark.parametrize("physical_busy", [False, True])
def test_equipment_identification_uses_same_inputs_and_respects_preview_owner(
    qtbot, monkeypatch, physical_busy
):
    from test_device_setup import _inventory

    from gazecut import desktop

    session = FakePreviewSession()
    workflow = FakeWorkflow()
    window = GazeCutWindow(session, executables=workflow.executables, auto_start=False)
    qtbot.addWidget(window)
    if physical_busy:
        window._session_mode = "physical"
        session.start()
    captured = {}
    monkeypatch.setattr(
        desktop, "choose_physical_inputs", lambda *args, **kwargs: captured.update(kwargs)
    )
    window._choose_physical_inputs_with_phone(_inventory(), window)
    if physical_busy:
        assert captured["preview_factory"] is None
        assert "use Back" in captured["preview_unavailable_reason"]
    else:
        selection = _physical_inventory_and_selection()[1]
        preview = captured["preview_factory"](selection, None)
        assert preview.selection is selection
        assert preview.spec == PreviewSpec(width=640, height=360, fps=10)
        assert not preview.is_running
    window.close()


def test_desktop_clears_live_meter_when_current_microphone_reading_stops(qtbot):
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    window.show()
    window._show_microphone_meter("Speak")
    window._update_microphone_meter(-20.0)
    assert window.microphone_meter.property("micState") == "ready"
    window._update_microphone_meter(None)
    assert window.microphone_meter.value() == 0
    assert window.microphone_meter.property("micState") == "waiting"
    assert "no current reading" in window.microphone_meter_label.text()
    assert window._microphone_meter_peak_dbfs == -20.0
    window.close()


class LessonDirectionObserver(FakeDirectionObserver):
    """Generated observations exercise the real coordinator, without a physical camera."""

    def __init__(self) -> None:
        super().__init__()
        self.sample_kind = "steady"

    def observe_camera_rgb_frame(self, camera_index, frame, at_ms: int) -> DirectionSample:
        if self.sample_kind == "no_face":
            return DirectionSample(at_ms, False, None)
        if self.sample_kind == "unsteady":
            direction = (0.707 if (at_ms // 100) % 2 else -0.707, 0.0, 0.707)
        else:
            direction = (0.0, 0.0, 1.0)
        return DirectionSample(at_ms, True, direction)


def _open_real_camera_lesson(qtbot, tmp_path):
    inventory, selection = _physical_inventory_and_selection()
    spec = PreviewSpec(width=4, height=2, fps=10)
    observer = LessonDirectionObserver()
    calibration = CalibrationCoordinator(camera_count=2, observer=observer, preview_spec=spec)
    session = FakePreviewSession()
    session.spec = spec
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test")
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=executables,
        workflow=SyntheticDemoWorkflow(
            executables, ffmpeg_version="test", encoder="libx264", output_root=tmp_path
        ),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: physical,
        calibration_factory=lambda _executables, _selection: PhysicalCalibrationBundle(
            calibration, session
        ),
        calibration_profile_store=CalibrationProfileStore(tmp_path / "lesson-profiles.json"),
        device_check_duration_ms=60_000,
    )
    physical = FakePreviewSession()
    qtbot.addWidget(window)
    window.show()
    _pass_device_check(window, physical, qtbot)
    window.calibration_button.click()
    qtbot.waitUntil(lambda: session.start_calls == 1)
    frame = PreviewFrame(0, time.monotonic(), bytes(spec.frame_size))
    calibration.observe_frame(frame)
    session.frames.publish(frame)
    qtbot.waitUntil(lambda: window._calibration_first_frame_seen)
    window._refresh_calibration_status()
    return window, calibration, session, observer


def _feed_camera_lesson(window, calibration, session, start_sequence, count):
    for sequence in range(start_sequence, start_sequence + count):
        frame = PreviewFrame(sequence, time.monotonic(), bytes(session.spec.frame_size))
        calibration.observe_frame(frame)
        session.frames.publish(frame)
        window._refresh_calibration_status()


@pytest.mark.parametrize("sample_kind", ["no_face", "unsteady"])
def test_camera_lesson_retries_only_weak_view_then_saves_real_result(
    qtbot, tmp_path, sample_kind
) -> None:
    window, calibration, session, observer = _open_real_camera_lesson(qtbot, tmp_path)
    assert window.calibration_camera_label.text() == "Camera 1 of 2"
    assert window.preview_canvas._selected_camera_id == "camera_1"
    assert window.calibration_details_panel.isHidden()
    assert window.calibration_start_button.hasFocus()
    qtbot.keyClick(window.calibration_start_button, Qt.Key.Key_Space)
    qtbot.mouseDClick(window.calibration_start_button, Qt.MouseButton.LeftButton)
    assert calibration.status().phase is CalibrationPhase.PREPARING
    assert not window.calibration_restart_button.isEnabled()
    _feed_camera_lesson(window, calibration, session, 1, 40)
    first_target = calibration.status().targets[0]
    assert first_target.complete
    assert calibration.status().current_index == 1
    assert window.calibration_camera_label.text() == "Camera 2 of 2"
    assert window.calibration_lesson_progress_label.text() == "1 of 2 camera views learned"
    assert window.preview_canvas._selected_camera_id == "camera_2"
    assert window.calibration_start_button.hasFocus()

    window.calibration_start_button.click()
    observer.sample_kind = sample_kind
    _feed_camera_lesson(window, calibration, session, 41, 85)
    failed = calibration.status()
    assert failed.phase is CalibrationPhase.FAILED
    assert not failed.director_ready
    assert failed.targets[0] == first_target
    assert not window.record_button.isEnabled()
    assert window.calibration_save_button.isHidden()
    assert "hold still" in window.calibration_instruction_label.text()
    assert "Previously learned views are kept" in window.calibration_instruction_label.text()
    assert failed.error_message not in window.calibration_instruction_label.text()
    assert window.calibration_retry_button.isEnabled() == (sample_kind != "no_face")
    window.calibration_details_button.click()
    assert window.calibration_diagnostics_label.isVisible()
    assert window.calibration_diagnostics_label.text() == failed.error_message
    window.calibration_details_button.setFocus()
    window._refresh_calibration_status()
    assert window.calibration_details_button.hasFocus()

    observer.sample_kind = "steady"
    _feed_camera_lesson(window, calibration, session, 126, 1)
    assert window.calibration_retry_button.isEnabled()
    window.calibration_retry_button.click()
    _feed_camera_lesson(window, calibration, session, 127, 40)
    completed = calibration.status()
    assert completed.phase is CalibrationPhase.COMPLETE
    assert completed.director_ready
    assert completed.targets[0] == first_target
    assert window.calibration_profile_name_input.hasFocus()
    assert window.calibration_face_label.isHidden()
    assert window.calibration_progress.isHidden()
    assert window.preview_canvas._selected_camera_id is None
    assert "cannot detect a moved camera" in window.calibration_reuse_label.text()
    assert not window.record_button.isEnabled()
    window.calibration_profile_name_input.setText("Desk lesson")
    window.calibration_save_button.click()
    assert window.mode_badge.text() == "READY TO FILM"
    assert window.record_button.isEnabled()
    assert session.stop_calls == 1
    profiles = window._calibration_profile_store.load().profiles
    assert len(profiles) == 1
    assert profiles[0].calibrations == completed.calibrations
    window.close()
    assert observer.close_calls == 1


def test_camera_lesson_restart_and_back_discard_only_unsaved_work(qtbot, tmp_path) -> None:
    window, calibration, session, observer = _open_real_camera_lesson(qtbot, tmp_path)
    window.calibration_start_button.click()
    _feed_camera_lesson(window, calibration, session, 1, 40)
    assert calibration.status().targets[0].complete
    window.calibration_details_button.click()
    window.calibration_restart_button.click()
    assert calibration.status().phase is CalibrationPhase.READY
    assert calibration.status().current_index == 0
    assert not any(target.complete for target in calibration.status().targets)
    assert window.calibration_lesson_progress_label.text() == "0 of 2 camera views learned"
    assert not window.calibration_start_button.isEnabled()
    _feed_camera_lesson(window, calibration, session, 41, 1)
    assert window.calibration_start_button.hasFocus()
    assert not window.record_button.isEnabled()
    window.back_button.click()
    assert window._session_mode == "hardware_selected"
    assert session.stop_calls == 1
    assert observer.close_calls == 1
    assert window._calibration_profile_store.load().profiles == ()
    window.close()


@pytest.mark.parametrize("moved", [False, True])
def test_saved_lesson_explains_movement_and_preserves_live_check(qtbot, tmp_path, moved) -> None:
    inventory, selection = _physical_inventory_and_selection()
    store = CalibrationProfileStore(tmp_path / "profiles.json")
    saved = store.create(
        "Desk",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        accepted_calibration_from_status(_calibration_status(CalibrationPhase.COMPLETE)),
    )
    session = FakePreviewSession()
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        executables=FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        device_discovery=lambda _executables: inventory,
        device_selection=lambda _inventory, _parent: selection,
        physical_session_factory=lambda _executables, _selection: session,
        calibration_profile_store=store,
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    window.device_button.click()
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    assert "camera or your seat" in window.profile_status_label.text()
    assert window.profile_combo.currentData().profile_id == saved.profile_id
    if moved:
        window.calibration_button.click()
    else:
        window.profile_use_button.click()
    qtbot.waitUntil(lambda: session.start_calls == 1)
    assert window._validated_physical_selection is None
    assert not window.record_button.isEnabled()
    assert window._device_check_continuation.profile_id == (None if moved else saved.profile_id)
    window.back_button.click()
    assert window._session_mode == "hardware_selected"
    assert store.load().profiles == (saved,)
    assert session.stop_calls == 1
    window.close()


def test_calibration_details_keep_focus_when_face_returns(qtbot, tmp_path) -> None:
    window, calibration, session, observer = _open_real_camera_lesson(qtbot, tmp_path)
    window.calibration_details_button.click()
    window.calibration_details_button.setFocus()
    observer.sample_kind = "no_face"
    _feed_camera_lesson(window, calibration, session, 1, 1)
    assert not window.calibration_start_button.isEnabled()
    observer.sample_kind = "steady"
    _feed_camera_lesson(window, calibration, session, 2, 1)
    assert window.calibration_start_button.isEnabled()
    assert window.calibration_details_button.hasFocus()
    window.close()
    assert observer.close_calls == 1


@pytest.mark.parametrize("camera_count", [1, 4])
def test_camera_lesson_compact_controls_and_details_are_reachable(qtbot, camera_count) -> None:
    window = GazeCutWindow(FakePreviewSession(), auto_start=False)
    qtbot.addWidget(window)
    style = QStyleFactory.create("Fusion")
    style.setParent(window)
    window.setStyle(style)
    window.setStyleSheet(APPLICATION_STYLE)
    window.resize(*WINDOW_MINIMUM_SIZE)
    coordinator = FakeCalibrationCoordinator()
    window._calibration = coordinator
    window._calibration_first_frame_seen = True
    window._session_mode = "calibration"
    window._first_setup_wizard_active = True
    window._show_calibration_workspace()
    window.show()
    for phase in (CalibrationPhase.READY, CalibrationPhase.FAILED, CalibrationPhase.COMPLETE):
        coordinator.status_value = replace(
            _calibration_status(phase, face_detected=True),
            camera_count=camera_count,
            current_index=camera_count - 1,
            current_camera_id=f"camera_{camera_count}",
            targets=tuple(
                CalibrationTargetStatus(f"camera_{i + 1}", True, 14, 12, 0.5)
                for i in range(camera_count)
            ),
        )
        window._refresh_calibration_status()
        qtbot.wait(1)
        primary = {
            CalibrationPhase.READY: window.calibration_start_button,
            CalibrationPhase.FAILED: window.calibration_retry_button,
            CalibrationPhase.COMPLETE: window.calibration_save_button,
        }[phase]
        window.calibration_scroll.ensureWidgetVisible(primary)
        qtbot.wait(1)
        assert primary.visibleRegion().boundingRect().size() == primary.size()
        assert window.back_button.isVisible()
        assert window.recording_workspace.geometry().bottom() < window.status_bar.geometry().top()
        assert window.calibration_scroll.horizontalScrollBar().maximum() == 0
    window.calibration_details_button.setChecked(True)
    qtbot.wait(1)
    window.calibration_scroll.ensureWidgetVisible(window.calibration_targets_label)
    qtbot.wait(1)
    details = window.calibration_targets_label
    assert details.visibleRegion().boundingRect().size() == details.size()
    window.close()


@pytest.mark.parametrize("has_issue", [True, False])
def test_recovery_result_during_recording_cannot_interrupt_capture(qtbot, tmp_path, has_issue):
    workflow = FakeWorkflow()
    window = GazeCutWindow(
        FakePreviewSession(), workflow=workflow, executables=workflow.executables, auto_start=False
    )
    qtbot.addWidget(window)
    window.show()
    window._recording = True
    window.idle_welcome_panel.hide()
    try:
        issues = (RecoveryIssue(tmp_path, "controlled late scan issue"),) if has_issue else ()
        window._recovery_scan_completed(RecoveryScanResult((), issues))
        assert window.idle_welcome_panel.isHidden()
        assert window.recovery_dialog.isHidden()
        assert not window.recovery_check_button.isEnabled()
        window._start_recovery_render()
        assert window._recording and not window._processing
        assert "Finish the current recording" in window.recovery_label.text()
        window._recovery_scan_failed("controlled late scan failure")
        assert window.recovery_dialog.isHidden()
    finally:
        window._recording = False
        window.close()


def test_discovered_recovery_notice_does_not_relabel_an_ordinary_final(qtbot, tmp_path):
    workflow = FakeWorkflow()
    paths = SessionPaths(tmp_path / "GazeCut_older")
    media = MediaInfo(paths.source_master, 3.0, 100, 1280, 720, "h264", "aac", 48000, 2)
    candidate = RecoveryCandidate(
        paths, SessionState.RECORDING, "2026-09-05T19:00:00Z", "physical", media, (), False
    )
    window = GazeCutWindow(
        FakePreviewSession(), workflow=workflow, executables=workflow.executables, auto_start=False
    )
    qtbot.addWidget(window)
    window.show()
    window._recovery_scan_completed(RecoveryScanResult((candidate,), ()))
    window._start_processing(render_only=False)
    qtbot.waitUntil(lambda: not window._processing)
    assert window._session_mode == "idle"
    assert not window._new_project_available
    assert window._active_recovery_candidate is None
    window.close()


@pytest.mark.parametrize("stale_at_cutoff", (False, True))
def test_device_check_judges_audio_freshness_before_encoder_cleanup(
    qtbot, tmp_path, stale_at_cutoff
) -> None:
    from dataclasses import replace

    inventory, selection = _physical_inventory_and_selection()
    physical_session = FakePreviewSession()
    measured = AudioContinuityAssessment(
        frames=1000,
        sample_seconds=10.0,
        missing_seconds=0,
        maximum_gap_seconds=0,
        invalid_frames=0,
        stale=stale_at_cutoff,
    )
    physical_session.audio_continuity = measured
    original_stop = physical_session.stop

    def finish_cleanup(**kwargs):
        original_stop(**kwargs)
        # Cleanup may make healthy audio old, or drain queued diagnostics from
        # a stream which was already stalled when the measurement ended.
        physical_session.audio_continuity = replace(measured, stale=not stale_at_cutoff)

    physical_session.stop = finish_cleanup
    window = GazeCutWindow(
        FakePreviewSession(),
        auto_start=False,
        workflow=FakeWorkflow(),
        executables=FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        device_discovery=lambda _: inventory,
        device_selection=lambda *_: selection,
        physical_session_factory=lambda *_: physical_session,
        calibration_profile_store=CalibrationProfileStore(tmp_path / "profiles.json"),
        device_check_duration_ms=60_000,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.mouseClick(window.device_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window._session_mode == "hardware_selected")
    window._start_physical_check(selection, None)
    qtbot.waitUntil(lambda: physical_session.start_calls == 1)
    physical_session.snapshot_published_frames = 101
    physical_session.frames.publish(
        PreviewFrame(0, time.monotonic(), bytes(physical_session.spec.frame_size))
    )
    qtbot.waitUntil(lambda: window._device_check_started_at is not None)
    physical_session.snapshot_published_frames = 201
    window._device_check_started_at = time.monotonic() - 10
    window._finish_physical_check()
    assert window.last_device_check is not None
    assert window.last_device_check.audio_continuity is measured
    assert window.last_device_check.passed is not stale_at_cutoff
    assert physical_session.stop_calls == 1
    assert not physical_session.is_running
    window.close()
