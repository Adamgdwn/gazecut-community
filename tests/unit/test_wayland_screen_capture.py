from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QImage

from gazecut.media.screen_capture import (
    LinuxScreenCaptureBackend,
    ScreenCaptureError,
    ScreenCapturePermission,
    screen_capture_backend_for_platform,
)
from gazecut.media.wayland_screen_capture import (
    LinuxWaylandScreenCaptureBackend,
)

if sys.platform.startswith("linux"):
    from PySide6.QtDBus import QDBusMessage

    from gazecut.media.wayland_portal_monitor import _PortalSessionMonitor

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Wayland screen capture needs os.mkfifo and a Linux portal",
)


class FakeSignal:
    def __init__(self) -> None:
        self._callbacks = []

    def connect(self, callback) -> None:
        self._callbacks.append(callback)

    def emit(self, *args) -> None:
        for callback in tuple(self._callbacks):
            callback(*args)


class FakeVideoSink:
    def __init__(self) -> None:
        self.videoFrameChanged = FakeSignal()


class FakeCaptureSession:
    def __init__(self) -> None:
        self.capture = None
        self.sink = None

    def setScreenCapture(self, capture) -> None:
        self.capture = capture

    def setVideoSink(self, sink) -> None:
        self.sink = sink


class FakeScreenCapture:
    def __init__(self, on_start) -> None:
        self.errorOccurred = FakeSignal()
        self._on_start = on_start
        self.stop_calls = 0

    def start(self) -> None:
        QTimer.singleShot(0, self._on_start)

    def stop(self) -> None:
        self.stop_calls += 1


def _portal_backend(image: QImage | None, *, selection_timeout_ms: int = 250):
    state = SimpleNamespace(sink=None, capture=None, session=None, monitor=None)

    def emit_frame() -> None:
        if image is not None:
            state.sink.videoFrameChanged.emit(SimpleNamespace(toImage=lambda: image))

    def capture_factory():
        state.capture = FakeScreenCapture(emit_frame)
        return state.capture

    def session_factory():
        state.session = FakeCaptureSession()
        return state.session

    def sink_factory():
        state.sink = FakeVideoSink()
        return state.sink

    def monitor_factory(on_failure):
        state.monitor = SimpleNamespace(fail=on_failure, close=lambda: None)
        return state.monitor

    backend = LinuxWaylandScreenCaptureBackend(
        capture_factory=capture_factory,
        session_factory=session_factory,
        sink_factory=sink_factory,
        portal_monitor_factory=monitor_factory,
        selection_timeout_ms=selection_timeout_ms,
    )
    return backend, state


def test_wayland_portal_loss_invalidates_preview_and_refuses_recording(
    qtbot, tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, state = _portal_backend(image)
    source = backend.enumerate_sources()[0]
    fifo = Path(backend.input_arguments(source, fps=30)[-1])

    state.monitor.fail()

    with pytest.raises(ScreenCaptureError, match="Screen sharing stopped"):
        backend.preview_image(source)
    with pytest.raises(ScreenCaptureError, match="no longer available"):
        backend.input_arguments(source, fps=30)
    assert not fifo.exists()
    assert backend._latest_preview_image().isNull()
    state.sink.videoFrameChanged.emit(SimpleNamespace(toImage=lambda: image))
    assert backend._latest_preview_image().isNull()
    backend.close()


def test_wayland_portal_loss_requires_new_selection_and_accepts_new_frames(qtbot, monkeypatch):
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, state = _portal_backend(image)
    backend.enumerate_sources()
    state.monitor.fail()

    source = backend.enumerate_sources()[0]
    assert backend.preview_image(source).pixelColor(0, 0) == QColor("red")
    image.fill(QColor("blue"))
    monkeypatch.setattr(backend, "_last_frame_conversion_at", 0.0)
    state.sink.videoFrameChanged.emit(SimpleNamespace(toImage=lambda: image))
    assert backend.preview_image(source).pixelColor(0, 0) == QColor("blue")
    backend.close()


def test_wayland_idle_display_does_not_expire(qtbot, monkeypatch):
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, _state = _portal_backend(image)
    source = backend.enumerate_sources()[0]
    monkeypatch.setattr(time, "monotonic", lambda: 1e12)
    assert backend.preview_image(source).pixelColor(0, 0) == QColor("red")
    backend.close()


def test_portal_monitor_filters_foreign_sessions_and_ignores_closed_monitor(qtbot):
    failures = []
    # Slot behavior can be checked without a real desktop or session bus.
    monitor = _PortalSessionMonitor.__new__(_PortalSessionMonitor)
    monitor._on_failure = lambda: failures.append(True)
    monitor._session_prefix = "/org/freedesktop/portal/desktop/session/1_7/"
    monitor._session_path = None
    foreign = QDBusMessage.createSignal(
        "/org/freedesktop/portal/desktop/session/1_70/token",
        "org.freedesktop.portal.Session",
        "Closed",
    )
    monitor._session_closed(foreign)
    monitor._request_response(0, {"session_handle": "/foreign/token"})
    monitor._service_owner_changed("portal", "", ":1.8")
    assert failures == []
    own = QDBusMessage.createSignal(
        monitor._session_prefix + "token",
        "org.freedesktop.portal.Session",
        "Closed",
    )
    monitor._session_closed(own)
    assert failures == []
    monitor._request_response(0, {"session_handle": monitor._session_prefix + "token"})
    monitor._session_closed(own)
    monitor._service_owner_changed("portal", ":1.8", "")
    assert failures == [True]


@pytest.mark.parametrize("new_owner", ["", ":1.9"])
def test_portal_monitor_detects_service_loss_or_replacement(qtbot, new_owner):
    failures = []
    monitor = _PortalSessionMonitor.__new__(_PortalSessionMonitor)
    monitor._on_failure = lambda: failures.append(True)
    monitor._service_owner_changed("portal", ":1.8", new_owner)
    assert failures == [True]


def test_wayland_portal_loss_during_selection_stops_waiting(qtbot):
    backend, state = _portal_backend(None, selection_timeout_ms=2_000)
    QTimer.singleShot(0, lambda: state.monitor.fail())
    with pytest.raises(ScreenCaptureError, match="could not start screen sharing"):
        backend.enumerate_sources()
    assert not backend.selection_pending
    assert state.capture.stop_calls == 1


def test_wayland_import_does_not_require_linux_dbus_module():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
sys.modules['PySide6.QtDBus'] = None
from gazecut.media.wayland_screen_capture import LinuxWaylandScreenCaptureBackend
LinuxWaylandScreenCaptureBackend()
""",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


def test_linux_backend_routes_wayland_to_portal(monkeypatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    assert screen_capture_backend_for_platform("linux").name == "linux-wayland-portal"

    monkeypatch.delenv("WAYLAND_DISPLAY")
    assert isinstance(screen_capture_backend_for_platform("linux"), LinuxScreenCaptureBackend)


def test_wayland_portal_selects_one_bounded_screen_and_closes(qtbot, monkeypatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    image = QImage(2400, 1350, QImage.Format.Format_RGB32)
    image.fill(QColor("#2474d2"))
    backend, state = _portal_backend(image)

    capability = backend.capability(Path("ffmpeg"))
    sources = backend.enumerate_sources()

    assert capability.available
    assert capability.permission is ScreenCapturePermission.UNKNOWN
    assert "system display picker" in capability.message
    assert len(sources) == 1
    source = sources[0]
    assert (source.width, source.height) == (1920, 1080)
    assert source.platform_reference == "wayland-portal"
    preview = backend.preview_image(source)
    assert (preview.width(), preview.height()) == (1920, 1080)
    assert preview.pixelColor(10, 10) == QColor("#2474d2")

    backend.close()

    assert state.capture.stop_calls == 1
    assert backend.preview_image(source).isNull()


def test_wayland_portal_selection_times_out_cleanly(qtbot, monkeypatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    backend, state = _portal_backend(None, selection_timeout_ms=10)

    with pytest.raises(ScreenCaptureError, match="timed out"):
        backend.enumerate_sources()

    assert state.capture.stop_calls == 2


def test_wayland_portal_selection_can_be_cancelled_while_pending(qtbot, monkeypatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    backend, state = _portal_backend(None)
    QTimer.singleShot(0, backend.close)

    with pytest.raises(ScreenCaptureError, match="cancelled"):
        backend.enumerate_sources()

    assert state.capture.stop_calls == 1
    assert not backend.selection_pending


def test_wayland_raw_frame_fifo_is_private_transient_and_redacted(
    qtbot,
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, _state = _portal_backend(image)
    source = backend.enumerate_sources()[0]

    arguments = backend.input_arguments(source, fps=30)
    fifo_path = Path(arguments[-1])
    assert arguments[:6] == (
        "-thread_queue_size",
        "8",
        "-use_wallclock_as_timestamps",
        "1",
        "-f",
        "rawvideo",
    )
    assert arguments[arguments.index("-pixel_format") + 1] == "rgba"
    assert arguments[arguments.index("-video_size") + 1] == "4x2"
    assert stat.S_IMODE(fifo_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(fifo_path.stat().st_mode) == 0o600
    assert stat.S_ISFIFO(fifo_path.stat().st_mode)

    reader_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
    payload = b""
    deadline = time.monotonic() + 2.0
    try:
        while len(payload) < 32 and time.monotonic() < deadline:
            with suppress(BlockingIOError):
                payload += os.read(reader_fd, 32 - len(payload))
            if len(payload) < 32:
                time.sleep(0.01)
    finally:
        os.close(reader_fd)

    assert payload == b"\xff\x00\x00\xff" * 8
    assert str(fifo_path) not in backend.redact_diagnostic(str(fifo_path), source)

    backend.close()

    assert not fifo_path.exists()
    assert not fifo_path.parent.exists()


def test_wayland_recording_input_ends_without_revoking_approved_display(
    qtbot,
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, state = _portal_backend(image)
    source = backend.enumerate_sources()[0]
    first_fifo = Path(backend.input_arguments(source, fps=30)[-1])

    backend.end_recording_input()

    assert not first_fifo.exists()
    assert state.capture.stop_calls == 0
    assert not backend.preview_image(source).isNull()

    second_fifo = Path(backend.input_arguments(source, fps=30)[-1])
    assert second_fifo.exists()

    backend.close()

    assert not second_fifo.exists()
    assert state.capture.stop_calls == 1


def test_wayland_raw_frame_fifo_feeds_one_ffmpeg_frame(qtbot, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    image = QImage(4, 2, QImage.Format.Format_RGBA8888)
    image.fill(QColor("red"))
    backend, _state = _portal_backend(image)
    source = backend.enumerate_sources()[0]
    input_arguments = backend.input_arguments(source, fps=30)

    result = subprocess.run(
        (
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            *input_arguments,
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "pipe:1",
        ),
        capture_output=True,
        check=False,
        timeout=5,
    )
    backend.close()

    assert result.returncode == 0
    assert result.stdout == b"\xff\x00\x00\xff" * 8
