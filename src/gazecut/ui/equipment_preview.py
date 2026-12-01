from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from gazecut.media.physical import MINIMUM_MICROPHONE_PEAK_DBFS
from gazecut.media.preview import PreviewFrame
from gazecut.ui.preview import (
    DEVICE_FIRST_FRAME_TIMEOUT_MS,
    PreviewController,
    PreviewSession,
    qimage_from_bgr24,
)

logger = logging.getLogger("gazecut.equipment_preview")
IDENTIFY_DURATION_MS = 10_000
PREVIEW_UNAVAILABLE_MESSAGE = (
    "Couldn't preview this camera and microphone. Check connections and system "
    "camera/microphone permissions, and close other apps using them. "
    "Try again or go back to choose equipment."
)


class _PreviewSignals(QObject):
    started = Signal(object)
    finished = Signal(bool, bool)


class EquipmentPreviewDialog(QDialog):
    """Temporarily identify one selected view and mic through the existing preview pipe."""

    def __init__(
        self,
        session_factory: Callable[[], PreviewSession],
        camera_label: str,
        microphone_label: str,
        parent: QWidget | None = None,
        *,
        startup_timeout_ms: int = DEVICE_FIRST_FRAME_TIMEOUT_MS,
    ) -> None:
        super().__init__(parent)
        self._session_factory = session_factory
        self._startup_timeout_ms = startup_timeout_ms
        self._session: PreviewSession | None = None
        self._controller: PreviewController | None = None
        self._preview_thread: threading.Thread | None = None
        self._closing_result: int | None = None
        self._closed = False
        self._release_failed = False
        self._heard_sound = False
        self._failure_message: str | None = None
        self._preview_signals = _PreviewSignals(self)
        self._preview_signals.started.connect(self._started)
        self._preview_signals.finished.connect(self._released)
        self._stop_requested = threading.Event()
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._finish_preview)
        self.setWindowTitle(f"Identify {camera_label} and check sound")
        self.resize(600, 480)
        page = QVBoxLayout(self)
        title = QLabel(camera_label)
        title.setObjectName("SectionTitle")
        page.addWidget(title)
        instruction = QLabel(
            "Move in front of this camera and speak into your selected microphone. "
            "This preview lasts up to 10 seconds once video starts. Nothing is saved."
        )
        instruction.setWordWrap(True)
        page.addWidget(instruction)
        self.preview_label = QLabel("Opening camera…")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(320, 180)
        self.preview_label.setAccessibleName(f"Live view from {camera_label}")
        page.addWidget(self.preview_label, 1)
        mic = QLabel(f"Microphone: {microphone_label}")
        mic.setTextFormat(Qt.TextFormat.PlainText)
        mic.setWordWrap(True)
        page.addWidget(mic)
        self.microphone_status = QLabel("Waiting for microphone activity. Say a few words.")
        self.microphone_status.setWordWrap(True)
        self.microphone_status.setAccessibleName("Selected microphone feedback")
        page.addWidget(self.microphone_status)
        self.microphone_meter = QProgressBar()
        self.microphone_meter.setObjectName("MicrophoneMeter")
        self.microphone_meter.setAccessibleName("Live selected microphone activity")
        self.microphone_meter.setRange(0, 80)
        self.microphone_meter.setTextVisible(False)
        page.addWidget(self.microphone_meter)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        page.addWidget(self.status_label)
        actions = QHBoxLayout()
        self.retry_button = QPushButton("Try again")
        self.retry_button.clicked.connect(self._start)
        self.back_button = QPushButton("Back to equipment")
        self.back_button.setProperty("buttonRole", "primary")
        self.back_button.clicked.connect(self.reject)
        actions.addWidget(self.retry_button)
        actions.addWidget(self.back_button)
        page.addLayout(actions)
        self.retry_button.setEnabled(False)
        self.back_button.setFocus()
        QTimer.singleShot(0, self._start)

    def _start(self) -> None:
        if (
            self._closed
            or self._closing_result is not None
            or self._preview_thread is not None
            or self._release_failed
        ):
            return
        self.retry_button.setEnabled(False)
        self._heard_sound = False
        self._failure_message = None
        self.preview_label.clear()
        self.preview_label.setText("Opening camera…")
        self._microphone_level(None)
        self.status_label.setText("Opening the selected camera and microphone…")
        self._stop_requested.clear()

        def preview() -> None:
            session: PreviewSession | None = None
            start_failed = False
            cleanup_confirmed = True
            try:
                session = self._session_factory()
                session.start()
                self._preview_signals.started.emit(session)
                self._stop_requested.wait((self._startup_timeout_ms + IDENTIFY_DURATION_MS) / 1000)
            except (OSError, RuntimeError, ValueError):
                logger.warning("Equipment preview could not start")
                start_failed = True
            finally:
                if session is not None:
                    try:
                        session.stop()
                        session.frames.reset()
                    except (OSError, RuntimeError):
                        logger.warning("Equipment preview cleanup could not be confirmed")
                        cleanup_confirmed = False
                self._preview_signals.finished.emit(cleanup_confirmed, start_failed)

        # Native power inhibition is thread-owned on all three platforms.
        # One worker owns acquisition through release; Qt only polls the buffer.
        self._preview_thread = threading.Thread(
            target=preview, name="gazecut-equipment-preview", daemon=True
        )
        self._preview_thread.start()

    def _started(self, session: PreviewSession) -> None:
        self._session = session
        if self._closing_result is not None or self._stop_requested.is_set():
            self._stop_requested.set()
            return
        self._controller = PreviewController(
            session,
            self,
            startup_timeout_seconds=self._startup_timeout_ms / 1000,
        )
        self._controller.frame_ready.connect(self._frame_ready)
        self._controller.microphone_level_changed.connect(self._microphone_level)
        self._controller.state_changed.connect(self._preview_state)
        self._deadline.start(self._startup_timeout_ms + IDENTIFY_DURATION_MS)
        self._controller.monitor_started_session()

    def _frame_ready(self, frame: PreviewFrame) -> None:
        session = self._session
        if session is None or self._stop_requested.is_set():
            return
        try:
            image = qimage_from_bgr24(frame, session.spec)
        except ValueError:
            self._failed()
            return
        # Identification always routes one camera into the grid's first tile.
        view = image.copy(0, 0, session.spec.tile_width, session.spec.tile_height)
        self.preview_label.setPixmap(
            QPixmap.fromImage(view).scaled(
                self.preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _microphone_level(self, level: object) -> None:
        if isinstance(level, (int, float)) and math.isfinite(level):
            dbfs = float(level)
            self.microphone_meter.setValue(round(max(-80.0, min(0.0, dbfs)) + 80))
            receiving = dbfs >= MINIMUM_MICROPHONE_PEAK_DBFS
            self._heard_sound |= receiving
            state = "ready" if receiving else "quiet"
            message = (
                "Sound detected. Check that the meter responds when you speak."
                if receiving
                else "Too quiet. Speak closer, unmute, or choose another microphone."
            )
        else:
            self.microphone_meter.setValue(0)
            state = "waiting"
            message = "No microphone activity yet. Speak, unmute, or choose another microphone."
        self.microphone_status.setText(message)
        if self.microphone_meter.property("micState") != state:
            self.microphone_meter.setProperty("micState", state)
            self.microphone_meter.style().unpolish(self.microphone_meter)
            self.microphone_meter.style().polish(self.microphone_meter)

    def _preview_state(self, state: str, _message: str) -> None:
        if self._stop_requested.is_set():
            return
        if state == "error":
            self._failed()
        elif state == "live":
            self._deadline.start(IDENTIFY_DURATION_MS)
            self.status_label.setText(
                "Preview is live. Wrong view or microphone? Go back to change it."
            )

    def _failed(self) -> None:
        self._failure_message = PREVIEW_UNAVAILABLE_MESSAGE
        logger.warning("Equipment preview unavailable; no readiness was granted")
        self._finish_preview()

    def _finish_preview(self) -> None:
        self._deadline.stop()
        if self._release_failed:
            return
        if self._controller is not None:
            self._controller.pause_polling()
        self.preview_label.clear()
        self.preview_label.setText("Preview stopped")
        self._microphone_level(None)
        self.retry_button.setEnabled(False)
        self.status_label.setText("Releasing the camera and microphone…")
        self._stop_requested.set()
        if self._preview_thread is None:
            self._released(True, False)

    def _released(self, confirmed: bool, start_failed: bool) -> None:
        if self._preview_thread is not None:
            self._preview_thread.join()
            self._preview_thread = None
        self._deadline.stop()
        if self._controller is not None:
            self._controller.pause_polling()
        self.preview_label.clear()
        self.preview_label.setText("Preview stopped")
        self._microphone_level(None)
        if start_failed:
            self._failure_message = PREVIEW_UNAVAILABLE_MESSAGE
        if not confirmed:
            # Do not allow another owner to open inputs whose release is uncertain.
            self._release_failed = True
            self.back_button.setEnabled(False)
            self.status_label.setText(
                "GazeCut couldn't confirm that the devices were released. "
                "Close GazeCut completely before trying again."
            )
            return
        if self._controller is not None:
            self._controller.deleteLater()
            self._controller = None
        self._session = None
        if self._closing_result is not None:
            self._closed = True
            super().done(self._closing_result)
            return
        self.retry_button.setEnabled(True)
        self.microphone_status.setText(
            "Sound was detected during this preview."
            if self._heard_sound
            else "No usable sound was detected. Unmute or choose another microphone."
        )
        self.status_label.setText(
            self._failure_message
            or "Preview ended. Nothing was saved. Try again or go back to equipment."
        )
        self.retry_button.setFocus()

    def done(self, result: int) -> None:
        self._closing_result = result
        self._finish_preview()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        self.reject()
