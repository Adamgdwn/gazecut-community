"""Isolated, hardware-free product walkthrough using the production desktop.

Only the dedicated demo process imports this module. Sample camera frames and
scripted calibration stand in for devices; recording and rendering remain real.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox

from gazecut.application_directories import (
    ApplicationDirectories,
    require_demonstration_directories,
    temporary_demonstration_directories,
)
from gazecut.calibration_profiles import AcceptedCalibration, CalibrationProfileStore
from gazecut.calibration_workflow import (
    CalibrationPhase,
    CalibrationStatus,
    CalibrationTargetStatus,
    PhysicalCalibrationBundle,
)
from gazecut.desktop import APPLICATION_STYLE, GazeCutWindow, application_icon
from gazecut.device_setup import PhysicalSetupDialog
from gazecut.director import (
    CameraCalibration,
    DirectionSample,
    DirectorEngine,
    DirectorPreset,
    DirectorUpdate,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceInventory,
    DeviceModeCatalog,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import (
    FfmpegExecutables,
    locate_ffmpeg,
    parse_capabilities,
    probe_ffmpeg,
    run_command,
)
from gazecut.media.preview import (
    LatestFrameBuffer,
    PreviewFrame,
    PreviewProcessError,
    PreviewSnapshot,
    PreviewSpec,
)
from gazecut.media.probe import MediaInfo
from gazecut.media.recording import h264_encoder_arguments
from gazecut.media.screen_capture import ScreenCaptureCapability, ScreenCapturePermission
from gazecut.physical_setup import PhysicalCalibrationQuality, PhysicalRecordingSetup
from gazecut.recovery import RecoveryScanResult
from gazecut.session import SessionPaths
from gazecut.workflow import CompletedSession, PhysicalRecordingWorkflow, SyntheticDemoWorkflow

SAMPLE_SPEC = PreviewSpec(640, 360, 10)
_DIRECTIONS = ((0.0, 0.0, 1.0), (0.65, 0.0, 0.76), (-0.65, 0.0, 0.76))


def _sample_encoder(executables: FfmpegExecutables) -> str:
    """Prefer software; native Mac packages may ship only Apple's tested encoder."""
    try:
        result = run_command((str(executables.ffmpeg), "-hide_banner", "-encoders"), 10.0)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not inspect the demonstration's video encoders.") from exc
    if result.returncode:
        raise RuntimeError("Could not inspect the demonstration's video encoders.")
    available = parse_capabilities("", "", result.stdout).available_h264_encoders
    for encoder in ("libx264", "libopenh264"):
        if encoder in available:
            return encoder
    if "h264_videotoolbox" in available:
        report = probe_ffmpeg(executables)
        if (
            report.synthetic_ready
            and report.capabilities.selected_h264_encoder == "h264_videotoolbox"
        ):
            return "h264_videotoolbox"
    raise RuntimeError(
        "The demonstration needs an available software H.264 encoder or a validated Apple encoder."
    )


def sample_inventory(encoder: str) -> tuple[DeviceInventory, PhysicalInputSelection]:
    cameras = tuple(
        DeviceModeCatalog(
            MediaDevice("video", f"Camera {i} · Sample", "demonstration", f"sample-{i}"),
            video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),),
        )
        for i in range(1, 4)
    )
    audio = DeviceModeCatalog(
        MediaDevice("audio", "Microphone · Sample", "demonstration", "sample-mic"),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    return DeviceInventory(
        cameras, (audio,), selected_h264_encoder=encoder, ffmpeg_version="Sample cameras"
    ), PhysicalInputSelection(
        tuple(CameraInput(c.device, c.video_modes[0]) for c in cameras),
        MicrophoneInput(audio.device, audio.audio_modes[0]),
    )


def sample_calibration(count: int) -> AcceptedCalibration:
    return AcceptedCalibration(
        tuple(CameraCalibration(f"camera_{i + 1}", _DIRECTIONS[i], 14.0) for i in range(count)),
        tuple(PhysicalCalibrationQuality(f"camera_{i + 1}", 30, 28, 1.2) for i in range(count)),
    )


def sample_frames() -> tuple[bytes, ...]:
    """Show three distinct synthetic viewpoints from the camera-angle contact sheet."""
    picture = QImage(str(Path(__file__).with_name("resources") / "demo-camera-angles.png"))
    if picture.isNull():
        raise RuntimeError("The demonstration studio artwork is unavailable.")
    frames = []
    for step in range(20):
        grid = QImage(640, 360, QImage.Format.Format_BGR888)
        grid.fill(QColor("#06111b"))
        painter = QPainter(grid)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setFont(QFont("Sans Serif", 10))
        for camera in range(3):
            target = QRect((camera % 2) * 320, (camera // 2) * 180, 320, 180)
            tile_width, tile_height = picture.width() // 2, picture.height() // 2
            # A slight shared pan stays inside each independently generated view.
            width = int(tile_width * 0.96)
            height = int(width * 9 / 16)
            left = (camera % 2) * tile_width + min(step, tile_width - width)
            top = (camera // 2) * tile_height + (tile_height - height) // 2
            painter.drawImage(target, picture, QRect(left, top, width, height))
            painter.fillRect(target.x(), target.y() + 153, 320, 27, QColor(6, 17, 27, 210))
            painter.setPen(QColor("#ffffff"))
            painter.drawText(target.x() + 12, target.y() + 172, f"Camera {camera + 1} · Sample")
        painter.setPen(QColor("#56e4e5"))
        painter.drawText(
            QRect(330, 210, 300, 100),
            Qt.AlignmentFlag.AlignCenter,
            "YOUR CONTENT STUDIO\nSample camera views",
        )
        painter.end()
        frames.append(bytes(grid.constBits()))
    # Ping-pong animation avoids a visible jump when the sample loops.
    return tuple(frames + frames[-2:0:-1])


class SamplePreview:
    """Bounded frame producer. Only a recording owns an encoder process."""

    def __init__(
        self,
        frames: tuple[bytes, ...],
        *,
        observer: Callable[[PreviewFrame], None] | None = None,
        command: tuple[str, ...] | None = None,
    ) -> None:
        self.spec = SAMPLE_SPEC
        self.frames = LatestFrameBuffer()
        self.microphone_peak_dbfs = -12.0
        self.microphone_level_dbfs = -12.0
        self._samples = frames
        self._observer = observer
        self._command = command
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._error: str | None = None

    def reset_microphone_peak(self) -> None:
        """The synthetic sample has a constant signal and no device startup."""

    def begin_microphone_check(self) -> None:
        """The explicit demonstration simulates its microphone, without hardware."""

    @property
    def microphone_signal_confirmed(self) -> bool:
        return self.is_running

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def error_message(self) -> str | None:
        return self._error

    def start(self) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._error = None
        self.frames.reset()
        if self._command:
            self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self._thread = threading.Thread(target=self._produce, name="gazecut-demo-preview")
        self._thread.start()

    def _produce(self) -> None:
        started = time.monotonic()
        sequence = 0
        try:
            while not self._stop.is_set():
                frame = PreviewFrame(
                    sequence, time.monotonic(), self._samples[sequence % len(self._samples)]
                )
                if self._process is not None and self._process.stdin is not None:
                    self._process.stdin.write(frame.data)
                if self._observer is not None:
                    self._observer(frame)
                self.frames.publish(frame)
                sequence += 1
                self._stop.wait(max(0, started + sequence / self.spec.fps - time.monotonic()))
        except (OSError, RuntimeError, ValueError) as exc:
            self._error = f"Sample preview stopped: {exc}"
        finally:
            self._stop.set()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        process = self._process
        if process is not None:
            # Killing a stalled writer unblocks its pipe before joining it again.
            if self._thread is not None and self._thread.is_alive():
                process.kill()
                self._thread.join(timeout=3)
            if process.stdin is not None:
                # Encoder exit is checked below.
                with suppress(OSError):
                    process.stdin.close()
            try:
                result = process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
                self._process = None
                raise PreviewProcessError("The sample encoder did not finish in time.") from None
            self._process = None
            if result:
                raise PreviewProcessError(
                    "The sample video could not be saved. Reset the demonstration."
                )
        if self._thread is not None and self._thread.is_alive():
            raise PreviewProcessError("The sample preview did not stop.")
        self._thread = None
        if self._error:
            raise PreviewProcessError(self._error)

    def snapshot(self) -> PreviewSnapshot:
        return PreviewSnapshot(
            self.is_running,
            None,
            self.frames.published_frames,
            self.frames.replaced_frames,
            self.frames.depth,
            self.is_running,
            False,
            False,
            None,
            self._error,
            (),
        )


class SampleObserver:
    """No vision model or hardware is opened by profile reuse."""

    def set_smoothing_alpha(self, _alpha: float) -> None:
        pass

    def close(self) -> None:
        pass


class SampleCalibration:
    """Repeatable three-second teaching steps with explicitly simulated samples."""

    def __init__(self, count: int) -> None:
        self.accepted = sample_calibration(count)
        self.restart()

    def restart(self) -> None:
        self._index = 0
        self._started: float | None = None
        self._completed = 0

    def start_current_target(self) -> None:
        if self._completed < len(self.accepted.calibrations) and self._started is None:
            self._started = time.monotonic()

    def retry_current_target(self) -> None:
        self._started = time.monotonic()

    def status(self) -> CalibrationStatus:
        elapsed = time.monotonic() - self._started if self._started is not None else 0
        count = len(self.accepted.calibrations)
        if elapsed >= 3:
            self._completed += 1
            self._index = min(self._completed, count - 1)
            self._started = None
            elapsed = 0
        complete = self._completed == count
        phase = (
            CalibrationPhase.COMPLETE
            if complete
            else CalibrationPhase.PREPARING
            if self._started is not None and elapsed < 1
            else CalibrationPhase.COLLECTING
            if self._started is not None
            else CalibrationPhase.READY
        )
        return CalibrationStatus(
            phase,
            f"camera_{self._index + 1}",
            self._index,
            count,
            1 if complete else elapsed / 3,
            max(0, int((3 - elapsed) * 1000)),
            True,
            int(elapsed * 10),
            tuple(
                CalibrationTargetStatus(
                    f"camera_{i + 1}",
                    i < self._completed,
                    30 if i < self._completed else 0,
                    28 if i < self._completed else 0,
                    1.2 if i < self._completed else None,
                )
                for i in range(count)
            ),
            self.accepted.calibrations if complete else (),
            complete,
            None,
        )

    def release_observer(self) -> SampleObserver:
        return SampleObserver()

    def close(self) -> None:
        pass


class SampleWorkflow(PhysicalRecordingWorkflow):
    """Production recording controls and renderer fed only by sample pixels."""

    def __init__(
        self,
        base: SyntheticDemoWorkflow,
        selection: PhysicalInputSelection,
        accepted: AcceptedCalibration,
        observer: SampleObserver,
        preset: DirectorPreset,
        frames: tuple[bytes, ...],
    ) -> None:
        super().__init__(
            base.executables,
            ffmpeg_version="Demonstration",
            encoder=base.encoder,
            setup=PhysicalRecordingSetup.from_selection(selection),
            calibrations=accepted.calibrations,
            calibration_quality=accepted.quality,
            calibration_profile=accepted.profile_reference,
            output_root=base.output_root,
            source_spec=SAMPLE_SPEC,
            preview_spec=SAMPLE_SPEC,
            final_spec=SAMPLE_SPEC,
            director_preset=preset,
            prepared_observer=observer,
        )
        self._samples = frames
        self._allowed_output = base.output_root.resolve()

    def configure_output(self, output_root: Path, recording_name: str | None) -> None:
        if output_root.resolve() != self._allowed_output:
            raise ValueError("Demo videos stay in the temporary demonstration folder.")
        super().configure_output(output_root, recording_name)

    def _create_recording_session(self, paths: SessionPaths) -> SamplePreview:
        command = (
            str(self.executables.ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-f",
            "rawvideo",
            "-pixel_format",
            "bgr24",
            "-video_size",
            "640x360",
            "-framerate",
            "10",
            "-i",
            "pipe:0",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-map",
            "0:v",
            "-map",
            "1:a",
            *h264_encoder_arguments(self.encoder, bitrate="4M"),
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(paths.source_master),
        )
        return SamplePreview(self._samples, observer=self._observe_recording_frame, command=command)

    def _observe_director_frame(
        self,
        director: DirectorEngine,
        frame: PreviewFrame,
        at_ms: int,
    ) -> DirectorUpdate:
        index = (at_ms // 4000) % len(self.calibrations)
        return director.observe(
            DirectionSample(at_ms, True, self.calibrations[index].direction_vector)
        )

    def _validate_recorded_source(self, source_info: MediaInfo) -> None:
        # The explicit sample microphone is silent. Normal physical validation is unchanged.
        SyntheticDemoWorkflow._validate_recorded_source(self, source_info)

    def _manifest_updates(self) -> dict[str, object]:
        return {"source_kind": "synthetic", "demonstration": True}

    def _recording_timeline_alignment_ms(self, _source_info: MediaInfo) -> int:
        return 0


class DemoScreenBackend:
    name = "demonstration"

    def capability(self, _ffmpeg, **_kwargs) -> ScreenCaptureCapability:
        return ScreenCaptureCapability(
            False,
            ScreenCapturePermission.NOT_REQUIRED,
            "Use picture-in-picture in your recording window.",
        )

    def enumerate_sources(self) -> tuple:
        return ()

    def close(self) -> None:
        pass


class DemonstrationWindow(GazeCutWindow):
    """Keep external and credential actions outside the demonstration boundary."""

    def shutdown_demonstration(self) -> None:
        """Also release samples when the event loop exits without a window-close event."""
        self._cancel_render.set()
        worker = self._processing_thread
        if worker is not None:
            worker.join(timeout=30)
            if worker.is_alive():
                raise RuntimeError("The demonstration renderer is still stopping.")
        self._recording = False
        self._processing = False
        self.close()

    def _open_llm_settings(self) -> None:
        QMessageBox.information(
            self, "Demonstration", "AI settings belong in your recording window."
        )

    def _generate_description(self) -> None:
        QMessageBox.information(self, "Demonstration", "Sample videos have no spoken transcript.")

    def _open_publishing_files(self) -> None:
        QMessageBox.information(self, "Demonstration", "Publish from your recording window.")

    def _start_recovery_scan(self) -> None:
        return

    def _choose_recording_folder(self) -> None:
        return

    def _reset_camera_timing(self) -> None:
        return

    def _set_recording_output_controls_enabled(self, enabled: bool) -> None:
        super()._set_recording_output_controls_enabled(enabled)
        self.recording_folder_button.setEnabled(False)
        self.recording_folder_button.setToolTip("Demo videos use a temporary folder.")

    def _processing_completed(self, result: CompletedSession) -> None:
        super()._processing_completed(result)
        self.output_label.setText("Sample video created from the demonstration camera views.")
        self.describe_button.setEnabled(False)
        self.describe_button.setToolTip("Sample videos have no spoken transcript.")
        self.publishing_files_button.setEnabled(False)
        self._set_state(
            "live", f"Sample video created · {result.render.duration_seconds:.1f} seconds"
        )


def create_demonstration_window(
    directories: ApplicationDirectories, executables: FfmpegExecutables
) -> DemonstrationWindow:
    if require_demonstration_directories() is not directories:
        raise RuntimeError("Start the demonstration in its own isolated process.")
    encoder = _sample_encoder(executables)
    inventory, selection = sample_inventory(encoder)
    frames = sample_frames()
    store = CalibrationProfileStore(directories.calibration_profiles)
    store.create(
        "My studio · Sample",
        PhysicalRecordingSetup.from_selection(selection).calibration_compatibility_key,
        sample_calibration(3),
    )
    base = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="Demonstration",
        encoder=encoder,
        output_root=directories.recordings,
        preview_spec=SAMPLE_SPEC,
    )

    def choose(inputs, parent):
        dialog = PhysicalSetupDialog(
            inputs, parent, preview_factory=lambda *_: SamplePreview(frames)
        )
        return dialog.choice if dialog.exec() == QDialog.DialogCode.Accepted else None

    def calibration(_exe, selected):
        return PhysicalCalibrationBundle(
            SampleCalibration(len(selected.cameras)), SamplePreview(frames)
        )

    window = DemonstrationWindow(
        SamplePreview(frames),
        workflow=base,
        executables=executables,
        device_discovery=lambda _: inventory,
        device_selection=choose,
        physical_session_factory=lambda *_: SamplePreview(frames),
        physical_sync_session_factory=lambda *_: SamplePreview(frames),
        calibration_factory=calibration,
        profile_observer_factory=SampleObserver,
        physical_workflow_factory=lambda *args: SampleWorkflow(*args, frames),
        calibration_profile_store=store,
        screen_capture_backend=DemoScreenBackend(),
        recovery_scanner=lambda *_args, **_kwargs: RecoveryScanResult((), ()),
        recording_folder_chooser=lambda _: directories.recordings,
        device_check_duration_ms=2000,
    )
    window.setWindowTitle("GazeCut Demo · Sample cameras")
    window.header.findChild(QLabel, "Title").setText("GazeCut Demo")
    window.header_subtitle.setText("by Guided AI Labs · Demonstration with sample cameras")
    window.recover_recording_action.setVisible(False)
    window.demonstration_action.setVisible(False)
    window.header_llm_settings_button.setEnabled(False)
    window.llm_settings_button.setEnabled(False)
    window.recording_folder_button.setEnabled(False)
    window.sync_button.setEnabled(False)
    return window


def run_demonstration() -> int:
    if QApplication.instance() is not None:
        raise RuntimeError("The demonstration must run in a separate process.")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("GazeCut Demo")
    app.setOrganizationName("Guided AI Labs")
    app.setStyle("Fusion")
    app.setStyleSheet(APPLICATION_STYLE)
    app.setWindowIcon(application_icon())
    with temporary_demonstration_directories() as directories:
        try:
            window = create_demonstration_window(directories, locate_ffmpeg())
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.critical(None, "GazeCut Demo", f"The demonstration could not start. {exc}")
            return 2
        windows = [window]

        def install_reset(current: DemonstrationWindow) -> None:
            action = current.file_menu.addAction("Reset demonstration")
            current._demo_reset_action = action
            current.file_menu.aboutToShow.connect(
                lambda: action.setEnabled(not current._recording and not current._processing)
            )

            def reset() -> None:
                if current._recording or current._processing:
                    return
                # Only the registry in this process's disposable directory is reset.
                directories.calibration_profiles.unlink(missing_ok=True)
                try:
                    replacement = create_demonstration_window(directories, locate_ffmpeg())
                except (OSError, RuntimeError, ValueError) as exc:
                    QMessageBox.warning(current, "GazeCut Demo", f"Could not reset the demo. {exc}")
                    return
                install_reset(replacement)
                replacement.setGeometry(current.geometry())
                replacement.show()
                current.close()
                windows[:] = [replacement]
                current.deleteLater()

            action.triggered.connect(reset)

        install_reset(window)
        window.show()
        try:
            return app.exec()
        finally:
            windows[0].shutdown_demonstration()
