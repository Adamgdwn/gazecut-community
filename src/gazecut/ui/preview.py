from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QImage

from gazecut.media.preview import LatestFrameBuffer, PreviewFrame, PreviewProcessError, PreviewSpec
from gazecut.phone_camera import PhoneCameraError

DEVICE_FIRST_FRAME_TIMEOUT_MS = 8_000
PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS = 20_000
PREVIEW_STALL_TIMEOUT_SECONDS = 5.0


class PreviewSession(Protocol):
    spec: PreviewSpec

    @property
    def frames(self) -> LatestFrameBuffer: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    @property
    def is_running(self) -> bool: ...

    @property
    def error_message(self) -> str | None: ...


def qimage_from_bgr24(frame: PreviewFrame, spec: PreviewSpec) -> QImage:
    if len(frame.data) != spec.frame_size:
        raise ValueError(
            f"Preview frame {frame.sequence} has {len(frame.data)} bytes; "
            f"expected {spec.frame_size}."
        )
    image = QImage(
        frame.data,
        spec.width,
        spec.height,
        spec.bytes_per_line,
        QImage.Format.Format_BGR888,
    )
    return image.copy()


class PreviewController(QObject):
    frame_ready = Signal(object)
    state_changed = Signal(str, str)
    frame_stats_changed = Signal(str)
    microphone_level_changed = Signal(object)

    def __init__(
        self,
        session: PreviewSession,
        parent: QObject | None = None,
        *,
        starting_message: str = "Starting synthetic cameras…",
        live_message: str = "Synthetic preview is live",
        stall_timeout_seconds: float = PREVIEW_STALL_TIMEOUT_SECONDS,
        startup_timeout_seconds: float = DEVICE_FIRST_FRAME_TIMEOUT_MS / 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        if stall_timeout_seconds <= 0 or startup_timeout_seconds <= 0:
            raise ValueError("Preview stall timeout must be positive.")
        self._session = session
        self._starting_message = starting_message
        self._live_message = live_message
        self._stall_timeout_seconds = stall_timeout_seconds
        self._startup_timeout_seconds = startup_timeout_seconds
        self._clock = clock
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.poll)
        self._first_frame_seen = False
        self._last_frame_at: float | None = None
        self._microphone_only = False

    @Slot()
    def start(self) -> None:
        if self._session.is_running:
            return
        self._first_frame_seen = False
        self._last_frame_at = None
        self.state_changed.emit("waiting", self._starting_message)
        try:
            self._session.start()
        except (OSError, PreviewProcessError, PhoneCameraError) as exc:
            self.state_changed.emit("error", f"Preview could not start. {exc}")
            return
        self.monitor_started_session()

    @Slot()
    def monitor_started_session(self) -> None:
        if not self._session.is_running:
            self.state_changed.emit("error", "The media process did not start.")
            return
        self._first_frame_seen = False
        self._microphone_only = False
        # Baseline the watchdog at monitoring start so a session that never
        # produces its first frame still times out instead of waiting forever.
        self._last_frame_at = self._clock()
        self._timer.start()

    @Slot()
    def poll(self) -> None:
        self.microphone_level_changed.emit(getattr(self._session, "microphone_level_dbfs", None))
        if self._microphone_only:
            error = self._session.error_message
            if error is not None:
                self._timer.stop()
                self.state_changed.emit("error", f"Preview stopped. {error}")
            return
        frame = self._session.frames.take_latest()
        if frame is not None:
            self._last_frame_at = self._clock()
            spec = self._session.spec
            self.frame_ready.emit(frame)
            self.frame_stats_changed.emit(
                f"Frame {frame.sequence + 1:,} · "
                f"{spec.width} x {spec.height} BGR24 · {spec.fps} fps"
            )
            if not self._first_frame_seen:
                self._first_frame_seen = True
                self.state_changed.emit("live", self._live_message)
        elif (
            self._last_frame_at is not None
            and self._session.is_running
            and self._clock() - self._last_frame_at
            >= (
                self._stall_timeout_seconds
                if self._first_frame_seen
                else self._startup_timeout_seconds
            )
        ):
            self._timer.stop()
            if self._first_frame_seen:
                message = (
                    "The camera preview stopped receiving complete frames. Check that "
                    "every selected camera is still connected and sending video, then "
                    "choose the cameras again."
                )
            else:
                message = (
                    "The cameras did not start sending video in time. Check that every "
                    "selected camera is connected - if the phone camera is selected, "
                    "keep its screen on and tap Start camera - then try again."
                )
            self.state_changed.emit("error", message)
            return

        error = self._session.error_message
        if error is not None:
            self._timer.stop()
            self.state_changed.emit("error", f"Preview stopped. {error}")

    @Slot()
    def stop(self) -> None:
        self._timer.stop()
        self._last_frame_at = None
        try:
            self._session.stop()
        except PreviewProcessError as exc:
            self.state_changed.emit("error", f"Preview cleanup failed. {exc}")
            raise
        self.state_changed.emit("waiting", "Synthetic preview stopped")

    @Slot()
    def pause_polling(self) -> None:
        self._timer.stop()

    @Slot()
    def monitor_microphone_only(self) -> None:
        """Keep source audio/error monitoring live while the final preview is paused."""
        self._microphone_only = True
        self._timer.start()
