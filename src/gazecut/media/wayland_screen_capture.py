from __future__ import annotations

import errno
import logging
import os
import select
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QCoreApplication, QEventLoop, Qt, QTimer
from PySide6.QtGui import QImage

from gazecut.media.ffmpeg import CommandRunner, run_command
from gazecut.media.screen_capture import (
    ScreenCaptureCapability,
    ScreenCaptureError,
    ScreenCapturePermission,
    ScreenCaptureSource,
)

if TYPE_CHECKING:
    from gazecut.media.wayland_portal_monitor import _PortalSessionMonitor

try:
    from PySide6.QtMultimedia import QMediaCaptureSession, QScreenCapture, QVideoSink
except ImportError:  # pragma: no cover - exercised by a dependency-absence subprocess test.
    QMediaCaptureSession = None  # type: ignore[assignment,misc]
    QScreenCapture = None  # type: ignore[assignment,misc]
    QVideoSink = None  # type: ignore[assignment,misc]


logger = logging.getLogger(__name__)

WAYLAND_PORTAL_REFERENCE = "wayland-portal"
WAYLAND_PORTAL_SELECTION_TIMEOUT_MS = 300_000
WAYLAND_CAPTURE_MAX_WIDTH = 1920
WAYLAND_CAPTURE_MAX_HEIGHT = 1080
_PIPE_OPEN_RETRY_SECONDS = 0.02
_PIPE_WRITE_WAIT_SECONDS = 0.10
WAYLAND_CAPTURE_LOST_MESSAGE = (
    "Screen sharing stopped. The selected display is no longer being captured. "
    "Choose Screen + camera again and approve a display before recording another video."
)


def _bounded_even_size(width: int, height: int) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        raise ValueError("Screen frames require positive dimensions.")
    scale = min(
        1.0,
        WAYLAND_CAPTURE_MAX_WIDTH / width,
        WAYLAND_CAPTURE_MAX_HEIGHT / height,
    )
    bounded_width = max(2, int(width * scale) // 2 * 2)
    bounded_height = max(2, int(height * scale) // 2 * 2)
    return bounded_width, bounded_height


def _normalise_frame(image: QImage, width: int, height: int) -> QImage:
    if image.width() != width or image.height() != height:
        image = image.scaled(
            width,
            height,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return image.convertToFormat(QImage.Format.Format_RGBA8888)


class _RawFramePipe:
    """Publish the latest portal frame to one private non-persistent FIFO."""

    def __init__(
        self,
        image_provider: Callable[[], QImage],
        *,
        width: int,
        height: int,
        fps: int,
    ) -> None:
        self._image_provider = image_provider
        self.width = width
        self.height = height
        self.fps = fps
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._directory = Path(self._make_private_directory())
        self.path = self._directory / "frames.rgba"
        os.mkfifo(self.path, 0o600)

    @staticmethod
    def _make_private_directory() -> str:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        base = (
            runtime if runtime and os.path.isdir(runtime) and os.access(runtime, os.W_OK) else None
        )
        directory = tempfile.mkdtemp(prefix="gazecut-screen-", dir=base)
        os.chmod(directory, 0o700)
        return directory

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._publish,
            name="gazecut-wayland-screen-pipe",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)
            if thread.is_alive():
                logger.warning("The Wayland screen-frame pipe did not stop within one second")
        self._thread = None
        with suppress(FileNotFoundError):
            self.path.unlink()
        with suppress(FileNotFoundError, OSError):
            self._directory.rmdir()

    def _publish(self) -> None:
        writer_fd: int | None = None
        interval = 1.0 / self.fps
        next_frame_at = time.monotonic()
        try:
            while not self._stop.is_set():
                if writer_fd is None:
                    writer_fd = self._open_writer()
                    if writer_fd is None:
                        continue
                    next_frame_at = time.monotonic()

                wait_seconds = next_frame_at - time.monotonic()
                if wait_seconds > 0 and self._stop.wait(wait_seconds):
                    break
                image = self._image_provider()
                if image.isNull():
                    if self._stop.wait(interval):
                        break
                    continue
                payload = bytes(_normalise_frame(image, self.width, self.height).constBits())
                try:
                    self._write_frame(writer_fd, payload)
                except (BrokenPipeError, OSError):
                    with suppress(OSError):
                        os.close(writer_fd)
                    writer_fd = None
                    continue
                next_frame_at = max(next_frame_at + interval, time.monotonic())
        finally:
            if writer_fd is not None:
                with suppress(OSError):
                    os.close(writer_fd)

    def _open_writer(self) -> int | None:
        try:
            return os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno not in {errno.ENXIO, errno.ENOENT}:
                logger.warning("The private Wayland screen-frame pipe could not be opened")
                self._stop.set()
                return None
            self._stop.wait(_PIPE_OPEN_RETRY_SECONDS)
            return None

    def _write_frame(self, writer_fd: int, payload: bytes) -> None:
        view = memoryview(payload)
        written = 0
        while written < len(view) and not self._stop.is_set():
            _readable, writable, _exceptional = select.select(
                (),
                (writer_fd,),
                (),
                _PIPE_WRITE_WAIT_SECONDS,
            )
            if not writable:
                continue
            written += os.write(writer_fd, view[written:])


class LinuxWaylandScreenCaptureBackend:
    """Wayland monitor capture through Qt's XDG portal and PipeWire adapter."""

    name = "linux-wayland-portal"
    uses_capture_clock_timestamps = True

    def __init__(
        self,
        *,
        capture_factory: Callable[[], Any] | None = None,
        session_factory: Callable[[], Any] | None = None,
        sink_factory: Callable[[], Any] | None = None,
        portal_monitor_factory: Callable[[Callable[[], None]], _PortalSessionMonitor] | None = None,
        selection_timeout_ms: int = WAYLAND_PORTAL_SELECTION_TIMEOUT_MS,
    ) -> None:
        self._capture_factory = capture_factory
        self._session_factory = session_factory
        self._sink_factory = sink_factory
        self._portal_monitor_factory = portal_monitor_factory
        self._portal_monitor: _PortalSessionMonitor | None = None
        self._selection_timeout_ms = selection_timeout_ms
        self._capture: Any | None = None
        self._capture_session: Any | None = None
        self._video_sink: Any | None = None
        self._selection_loop: QEventLoop | None = None
        self._selection_timed_out = False
        self._capture_failed = False
        self._latest_image = QImage()
        self._source: ScreenCaptureSource | None = None
        self._frame_pipe: _RawFramePipe | None = None
        self._frame_lock = threading.Lock()
        self._last_frame_conversion_at = 0.0

    def capability(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 5.0,
    ) -> ScreenCaptureCapability:
        del ffmpeg, runner
        if timeout_seconds <= 0:
            raise ValueError("Screen-capture capability timeout must be positive.")
        if not os.environ.get("WAYLAND_DISPLAY"):
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "The Wayland screen-sharing service is not available in this session.",
            )
        if QScreenCapture is None or QMediaCaptureSession is None or QVideoSink is None:
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "This GazeCut build does not include native Wayland screen sharing.",
            )
        if QCoreApplication.instance() is None:
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not open the Wayland screen-sharing service.",
            )
        return ScreenCaptureCapability(
            True,
            ScreenCapturePermission.UNKNOWN,
            "Wayland screen sharing is ready through the system display picker. GazeCut "
            "records only the approved display and stops sharing when Presentation mode ends.",
        )

    @property
    def selection_pending(self) -> bool:
        return self._selection_loop is not None

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        if self._source is not None and not self._latest_preview_image().isNull():
            return (self._source,)
        if self._selection_timeout_ms <= 0:
            raise ValueError("Wayland screen selection timeout must be positive.")
        if QCoreApplication.instance() is None:
            raise ScreenCaptureError("GazeCut could not open the system display picker.")

        self.close()
        capture_factory = self._capture_factory or QScreenCapture
        session_factory = self._session_factory or QMediaCaptureSession
        sink_factory = self._sink_factory or QVideoSink
        if capture_factory is None or session_factory is None or sink_factory is None:
            raise ScreenCaptureError("Native Wayland screen sharing is unavailable.")

        monitor_factory = self._portal_monitor_factory
        if monitor_factory is None:
            # Qt D-Bus is Linux-only. Keep other platforms importable without it.
            from gazecut.media.wayland_portal_monitor import _PortalSessionMonitor

            monitor_factory = _PortalSessionMonitor
        self._portal_monitor = monitor_factory(self._portal_capture_lost)
        capture = capture_factory()
        capture_session = session_factory()
        video_sink = sink_factory()
        capture_session.setScreenCapture(capture)
        capture_session.setVideoSink(video_sink)
        self._capture = capture
        self._capture_session = capture_session
        self._video_sink = video_sink
        self._selection_timed_out = False
        self._capture_failed = False
        self._last_frame_conversion_at = 0.0
        video_sink.videoFrameChanged.connect(self._receive_video_frame)
        capture.errorOccurred.connect(self._screen_capture_error)

        loop = QEventLoop()
        self._selection_loop = loop
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(self._screen_selection_timed_out)
        timer.start(self._selection_timeout_ms)
        logger.info("Wayland system display selection requested")
        capture.start()
        loop.exec()
        timer.stop()
        self._selection_loop = None

        if self._source is not None and not self._latest_preview_image().isNull():
            return (self._source,)
        self._stop_capture_objects()
        if self._selection_timed_out:
            logger.info("Wayland system display selection timed out")
            raise ScreenCaptureError(
                "Screen sharing timed out. Choose Screen + camera to try again."
            )
        if self._capture_failed:
            raise ScreenCaptureError(
                "The system could not start screen sharing. Check screen-sharing permission "
                "and try again."
            )
        logger.info("Wayland system display selection was cancelled")
        raise ScreenCaptureError("Screen sharing was cancelled.")

    def preview_image(self, source: ScreenCaptureSource) -> QImage:
        if self._capture_failed:
            raise ScreenCaptureError(WAYLAND_CAPTURE_LOST_MESSAGE)
        if self._source != source:
            return QImage()
        return self._latest_preview_image()

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]:
        if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("Screen capture requires a frame rate between 1 and 60 fps.")
        if self._capture_failed or self._source != source or self._latest_preview_image().isNull():
            raise ScreenCaptureError("The approved Wayland display is no longer available.")
        if self._frame_pipe is not None:
            self._frame_pipe.close()
        frame_pipe = _RawFramePipe(
            self._latest_preview_image,
            width=source.width,
            height=source.height,
            fps=fps,
        )
        frame_pipe.start()
        self._frame_pipe = frame_pipe
        logger.info("Wayland screen recording bridge started")
        return (
            "-thread_queue_size",
            "8",
            "-use_wallclock_as_timestamps",
            "1",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgba",
            "-video_size",
            f"{source.width}x{source.height}",
            "-framerate",
            str(fps),
            "-i",
            str(frame_pipe.path),
        )

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        frame_pipe = self._frame_pipe
        if frame_pipe is not None:
            value = value.replace(str(frame_pipe.path), source.label)
        return value.replace(WAYLAND_PORTAL_REFERENCE, source.label)

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        del diagnostic, source
        return (
            "Wayland screen sharing stopped unexpectedly. Choose Presentation mode again and "
            "approve one display; Camera-only recording remains available."
        )

    def end_recording_input(self) -> None:
        """Release the per-take FIFO while retaining the approved portal display."""
        frame_pipe = self._frame_pipe
        self._frame_pipe = None
        if frame_pipe is not None:
            frame_pipe.close()
            logger.info("Wayland screen recording bridge stopped")

    def close(self) -> None:
        had_capture = self._capture is not None or self._frame_pipe is not None
        loop = self._selection_loop
        if loop is not None:
            loop.quit()
        self.end_recording_input()
        self._stop_capture_objects()
        with self._frame_lock:
            self._latest_image = QImage()
        self._source = None
        if had_capture:
            logger.info("Wayland screen sharing stopped")

    def _receive_video_frame(self, frame: Any) -> None:
        if self._capture_failed or self._capture is None:
            return
        now = time.monotonic()
        if self._source is not None and now - self._last_frame_conversion_at < 1 / 30:
            return
        image = frame.toImage()
        if image.isNull():
            return
        if self._source is None:
            width, height = _bounded_even_size(image.width(), image.height())
            self._source = ScreenCaptureSource(
                ordinal=1,
                x=0,
                y=0,
                width=width,
                height=height,
                primary=False,
                platform_reference=WAYLAND_PORTAL_REFERENCE,
            )
            logger.info("Wayland screen sharing delivered its first frame")
        source = self._source
        image = _normalise_frame(image, source.width, source.height)
        with self._frame_lock:
            self._latest_image = image
        self._last_frame_conversion_at = now
        loop = self._selection_loop
        if loop is not None:
            loop.quit()

    def _latest_preview_image(self) -> QImage:
        with self._frame_lock:
            return self._latest_image.copy()

    def _screen_capture_error(self, _error: Any, _message: str) -> None:
        self._portal_capture_lost()

    def _portal_capture_lost(self) -> None:
        if self._capture_failed or self._capture is None:
            return
        logger.warning("Wayland screen sharing reported a capture failure")
        self._capture_failed = True
        with self._frame_lock:
            self._latest_image = QImage()
        frame_pipe = self._frame_pipe
        self._frame_pipe = None
        if frame_pipe is not None:
            frame_pipe.close()
        loop = self._selection_loop
        if loop is not None:
            loop.quit()

    def _screen_selection_timed_out(self) -> None:
        self._selection_timed_out = True
        capture = self._capture
        if capture is not None:
            capture.stop()
        loop = self._selection_loop
        if loop is not None:
            loop.quit()

    def _stop_capture_objects(self) -> None:
        monitor = self._portal_monitor
        self._portal_monitor = None
        if monitor is not None:
            monitor.close()
        capture = self._capture
        self._capture = None
        self._capture_session = None
        self._video_sink = None
        if capture is not None:
            with suppress(RuntimeError):
                capture.stop()
