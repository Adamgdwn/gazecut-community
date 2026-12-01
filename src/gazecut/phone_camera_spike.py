from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg

PROFILE_ID = "reliable-720p30"
FRAME_WIDTH = 1280
FRAME_HEIGHT = 720
FRAME_RATE = 30
BITRATE_BITS_PER_SECOND = 4_000_000
PREVIEW_WIDTH = 640
PREVIEW_HEIGHT = 360
PREVIEW_FRAME_RATE = 10
DEVELOPMENT_LOOPBACK_ADDRESS = "127.0.0.1"
DEVELOPMENT_LOOPBACK_PORT = 41_931
DEVELOPMENT_STREAM_PATH = "live/gazecut"
_VIDEO_LINE = re.compile(r"Stream #\d+:\d+.*Video:\s*(?P<codec>[a-zA-Z0-9_]+)")
_RESOLUTION = re.compile(r"(?P<width>\d{2,5})x(?P<height>\d{2,5})")
_FRAME_RATE = re.compile(r"(?P<fps>\d+(?:\.\d+)?)\s+fps")


class ReceiverState(Enum):
    WAITING = "waiting"
    RECEIVING = "receiving"
    STOPPED = "stopped"
    ENDED = "ended"
    FAILED = "failed"


@dataclass(frozen=True)
class ReceiverSnapshot:
    state: ReceiverState
    frames_received: int
    input_codec: str | None
    input_width: int | None
    input_height: int | None
    input_frame_rate: float | None
    input_has_audio: bool
    output_seconds: float
    first_frame_seconds: float | None
    max_working_set_bytes: int | None


class ReceiverSession:
    def __init__(
        self,
        address: str = DEVELOPMENT_LOOPBACK_ADDRESS,
        port: int = DEVELOPMENT_LOOPBACK_PORT,
    ) -> None:
        if address != DEVELOPMENT_LOOPBACK_ADDRESS or port != DEVELOPMENT_LOOPBACK_PORT:
            raise ValueError("The development receiver must remain on its fixed loopback endpoint.")
        self._address = address
        self._port = port
        self._closed = False

    @classmethod
    def create(cls) -> ReceiverSession:
        return cls()

    def with_endpoint(self, operation: Callable[[str, int], Any]) -> Any:
        if self._closed:
            raise RuntimeError("The receiver session is already closed.")
        return operation(self._address, self._port)

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> ReceiverSession:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return "ReceiverSession(profile_id='reliable-720p30', endpoint=development-loopback)"


def build_listener_arguments(ffmpeg: Path, session: ReceiverSession) -> list[str]:
    def build(address: str, port: int) -> list[str]:
        return [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "info",
            "-nostdin",
            "-fflags",
            "+nobuffer",
            "-flags",
            "low_delay",
            "-listen",
            "1",
            "-i",
            f"rtmp://{address}:{port}/{DEVELOPMENT_STREAM_PATH}",
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            (
                f"setpts=PTS-STARTPTS,fps={PREVIEW_FRAME_RATE},"
                f"scale={PREVIEW_WIDTH}:{PREVIEW_HEIGHT}:force_original_aspect_ratio=decrease,"
                f"pad={PREVIEW_WIDTH}:{PREVIEW_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black"
            ),
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
            "-progress",
            "pipe:2",
            "-stats_period",
            "0.5",
            "-nostats",
        ]

    return session.with_endpoint(build)


class ReceiverFacts:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = ReceiverState.WAITING
        self._frames_received = 0
        self._input_codec: str | None = None
        self._input_width: int | None = None
        self._input_height: int | None = None
        self._input_frame_rate: float | None = None
        self._input_has_audio = False
        self._output_seconds = 0.0
        self._first_frame_seconds: float | None = None
        self._max_working_set_bytes: int | None = None
        self._started_at = time.monotonic()
        self._reading_input_description = True

    def record_frame(self) -> bool:
        with self._lock:
            first = self._frames_received == 0
            self._frames_received += 1
            if first:
                self._first_frame_seconds = time.monotonic() - self._started_at
                self._state = ReceiverState.RECEIVING
            return first

    def ingest_diagnostic_line(self, line: str) -> None:
        with self._lock:
            if line.startswith("Output #"):
                self._reading_input_description = False
            if self._reading_input_description and "Stream #" in line:
                if "Audio:" in line:
                    self._input_has_audio = True
                match = _VIDEO_LINE.search(line)
                if match:
                    self._input_codec = match.group("codec").lower()
                    resolution = _RESOLUTION.search(line)
                    if resolution:
                        self._input_width = int(resolution.group("width"))
                        self._input_height = int(resolution.group("height"))
                    frame_rate = _FRAME_RATE.search(line)
                    if frame_rate:
                        self._input_frame_rate = float(frame_rate.group("fps"))
            if line.startswith("out_time_us="):
                value = _safe_int(line.partition("=")[2])
                if value is not None:
                    self._output_seconds = max(self._output_seconds, value / 1_000_000)

    def observe_working_set(self, value: int | None) -> None:
        if value is None:
            return
        with self._lock:
            current = self._max_working_set_bytes or 0
            self._max_working_set_bytes = max(current, value)

    def set_state(self, state: ReceiverState) -> None:
        with self._lock:
            self._state = state

    def snapshot(self) -> ReceiverSnapshot:
        with self._lock:
            return ReceiverSnapshot(
                state=self._state,
                frames_received=self._frames_received,
                input_codec=self._input_codec,
                input_width=self._input_width,
                input_height=self._input_height,
                input_frame_rate=self._input_frame_rate,
                input_has_audio=self._input_has_audio,
                output_seconds=self._output_seconds,
                first_frame_seconds=self._first_frame_seconds,
                max_working_set_bytes=self._max_working_set_bytes,
            )


class PhoneCameraReceiver:
    def __init__(
        self,
        ffmpeg: Path,
        session: ReceiverSession,
        *,
        on_frame: Callable[[bytes], None],
        on_snapshot: Callable[[ReceiverSnapshot], None],
    ) -> None:
        self._ffmpeg = ffmpeg
        self._session = session
        self._on_frame = on_frame
        self._on_snapshot = on_snapshot
        self._facts = ReceiverFacts()
        self._process: subprocess.Popen[bytes] | None = None
        self._stop_requested = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self._process is not None:
            raise RuntimeError("The receiver is already active.")
        arguments = build_listener_arguments(self._ffmpeg, self._session)
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                shell=False,
            )
        except OSError as exc:
            self._facts.set_state(ReceiverState.FAILED)
            raise RuntimeError("The local camera receiver could not start.") from exc
        finally:
            for index in range(len(arguments)):
                arguments[index] = "<redacted>"

        process.args = ("<redacted>",)
        self._process = process
        self._threads = [
            threading.Thread(target=self._read_frames, name="camera-preview", daemon=True),
            threading.Thread(target=self._read_diagnostics, name="camera-facts", daemon=True),
            threading.Thread(target=self._watch_process, name="camera-receiver", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> ReceiverSnapshot:
        self._stop_requested.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3.0)
            except OSError:
                pass
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._facts.set_state(ReceiverState.STOPPED)
        snapshot = self._facts.snapshot()
        self._on_snapshot(snapshot)
        self._session.close()
        return snapshot

    def snapshot(self) -> ReceiverSnapshot:
        return self._facts.snapshot()

    def _read_frames(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        frame_size = PREVIEW_WIDTH * PREVIEW_HEIGHT * 3
        last_preview_at = 0.0
        while not self._stop_requested.is_set():
            frame = _read_exactly(process.stdout, frame_size)
            if frame is None:
                return
            first = self._facts.record_frame()
            now = time.monotonic()
            if first or now - last_preview_at >= 0.1:
                last_preview_at = now
                self._on_frame(frame)

    def _read_diagnostics(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while not self._stop_requested.is_set():
            raw_line = process.stderr.readline()
            if not raw_line:
                return
            line = raw_line.decode("utf-8", errors="replace").strip()
            self._facts.ingest_diagnostic_line(line)

    def _watch_process(self) -> None:
        process = self._process
        if process is None:
            return
        while process.poll() is None:
            self._facts.observe_working_set(_windows_working_set_bytes(process.pid))
            self._on_snapshot(self._facts.snapshot())
            self._stop_requested.wait(0.5)
        if self._stop_requested.is_set():
            return
        snapshot = self._facts.snapshot()
        terminal_state = (
            ReceiverState.ENDED
            if process.returncode == 0 and snapshot.frames_received > 0
            else ReceiverState.FAILED
        )
        self._facts.set_state(terminal_state)
        self._on_snapshot(self._facts.snapshot())


class _WindowSignals(QObject):
    frame_ready = Signal(bytes)
    snapshot_ready = Signal(object)


class PhoneCameraReceiverWindow(QMainWindow):
    def __init__(self, ffmpeg: Path) -> None:
        super().__init__()
        self._ffmpeg = ffmpeg
        self._receiver: PhoneCameraReceiver | None = None
        self._closing = False
        self._signals = _WindowSignals()
        self._signals.frame_ready.connect(self._show_frame)
        self._signals.snapshot_ready.connect(self._show_snapshot)

        self.setWindowTitle("GazeCut · Phone camera")
        self.setMinimumSize(820, 650)

        root = QWidget(self)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(14)

        title = QLabel("Phone camera")
        title.setStyleSheet("font-size: 24px; font-weight: 700;")
        layout.addWidget(title)

        instructions = QLabel(
            "Keep the phone connected by USB. On the phone, choose the camera and frame, "
            "then tap Start camera. No tethering, pairing code, address, or password is needed."
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)

        self._status = QLabel("Preparing the local camera receiver…")
        self._status.setWordWrap(True)
        self._status.setStyleSheet(
            "background: #e9f7ef; color: #12372a; border-radius: 8px; padding: 12px;"
        )
        layout.addWidget(self._status)

        self._preview = QLabel("Live preview appears here after you tap Start camera.")
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setMinimumSize(PREVIEW_WIDTH, PREVIEW_HEIGHT)
        self._preview.setFrameShape(QFrame.Shape.StyledPanel)
        self._preview.setStyleSheet("background: #101418; color: #d6e1e8;")
        layout.addWidget(self._preview, 1)

        action_row = QHBoxLayout()
        self._facts = QLabel("Reliable · 1280x720 · 30 fps · H.264 · no phone audio")
        action_row.addWidget(self._facts, 1)
        self._restart_button = QPushButton("Restart receiver")
        self._restart_button.clicked.connect(self._restart_receiver)
        action_row.addWidget(self._restart_button)
        self._stop_button = QPushButton("Stop receiver")
        self._stop_button.setEnabled(False)
        self._stop_button.clicked.connect(self._stop_receiver)
        action_row.addWidget(self._stop_button)
        layout.addLayout(action_row)

        self.setCentralWidget(root)
        QTimer.singleShot(0, self._restart_receiver)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closing = True
        self._stop_receiver()
        event.accept()

    def _restart_receiver(self) -> None:
        self._stop_receiver(show_status=False)
        self._show_waiting_preview("Waiting for the phone camera…")
        try:
            session = ReceiverSession.create()
            receiver = PhoneCameraReceiver(
                self._ffmpeg,
                session,
                on_frame=self._signals.frame_ready.emit,
                on_snapshot=self._signals.snapshot_ready.emit,
            )
            receiver.start()
        except RuntimeError:
            if "session" in locals():
                session.close()
            self._status.setText(
                "GazeCut could not open the local camera receiver. Close another receiver "
                "window and choose Restart receiver."
            )
            return

        self._receiver = receiver
        self._status.setText("Waiting for the phone. Tap Start camera on the phone.")
        self._stop_button.setEnabled(True)

    def _show_frame(self, frame: bytes) -> None:
        image = QImage(
            frame,
            PREVIEW_WIDTH,
            PREVIEW_HEIGHT,
            PREVIEW_WIDTH * 3,
            QImage.Format.Format_RGB888,
        ).copy()
        self._preview.setPixmap(QPixmap.fromImage(image))

    def _show_snapshot(self, value: object) -> None:
        if not isinstance(value, ReceiverSnapshot):
            return
        if value.state is ReceiverState.RECEIVING:
            first_frame = (
                f"{value.first_frame_seconds:.2f}s"
                if value.first_frame_seconds is not None
                else "pending"
            )
            self._status.setText(
                f"Camera connected · {value.frames_received:,} preview frames · "
                f"first frame {first_frame} · {value.output_seconds:.1f}s"
            )
            self._facts.setText(_media_summary(value))
        elif value.state is ReceiverState.FAILED:
            self._show_waiting_preview("Camera connection ended.")
            self._status.setText(
                "The camera connection ended. Keep the USB cable attached, choose Restart "
                "receiver, and tap Start camera on the phone."
            )
        elif value.state is ReceiverState.ENDED and not self._closing:
            self._show_waiting_preview("Switching cameras…")
            self._status.setText("Camera stopped. Preparing for the next connection…")
            QTimer.singleShot(600, self._restart_receiver)

    def _show_waiting_preview(self, message: str) -> None:
        self._preview.clear()
        self._preview.setText(message)

    def _stop_receiver(self, *, show_status: bool = True) -> None:
        receiver = self._receiver
        self._receiver = None
        if receiver is not None:
            snapshot = receiver.stop()
            if show_status:
                self._status.setText(
                    f"Stopped safely · {snapshot.frames_received:,} preview frames · "
                    "no camera connection remains."
                )
                self._facts.setText(_media_summary(snapshot))
        self._stop_button.setEnabled(False)


def main() -> int:
    if not sys.platform.startswith("win"):
        print("The phone-camera development receiver is available only on Windows.")
        return 2
    try:
        executables = locate_ffmpeg()
    except FfmpegNotFoundError:
        _show_startup_error(
            "The pinned Windows FFmpeg pair is not installed. Run the repository FFmpeg "
            "installer, then reopen the phone-camera receiver."
        )
        return 2

    application = QApplication.instance() or QApplication(sys.argv)
    window = PhoneCameraReceiverWindow(executables.ffmpeg)
    window.show()
    return application.exec()


def _show_startup_error(message: str) -> None:
    application = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.critical(None, "GazeCut Camera receiver", message)
    application.processEvents()


def _read_exactly(stream: Any, byte_count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < byte_count:
        chunk = stream.read(byte_count - len(chunks))
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _safe_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _windows_working_set_bytes(process_id: int) -> int | None:
    if os.name != "nt":
        return None

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    query_information = 0x0400
    read_memory = 0x0010
    handle = ctypes.windll.kernel32.OpenProcess(
        query_information | read_memory,
        False,
        process_id,
    )
    if not handle:
        return None
    try:
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        success = ctypes.windll.psapi.GetProcessMemoryInfo(
            handle,
            ctypes.byref(counters),
            counters.cb,
        )
        return int(counters.WorkingSetSize) if success else None
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _media_summary(snapshot: ReceiverSnapshot) -> str:
    codec = snapshot.input_codec or "waiting"
    resolution = (
        f"{snapshot.input_width}x{snapshot.input_height}"
        if snapshot.input_width is not None and snapshot.input_height is not None
        else "waiting"
    )
    frame_rate = (
        f"{snapshot.input_frame_rate:g} fps" if snapshot.input_frame_rate is not None else "waiting"
    )
    audio = "unexpected phone audio" if snapshot.input_has_audio else "no phone audio"
    memory = (
        f" · peak receiver {snapshot.max_working_set_bytes / (1024 * 1024):.0f} MiB"
        if snapshot.max_working_set_bytes is not None
        else ""
    )
    return f"{codec.upper()} · {resolution} · {frame_rate} · {audio}{memory}"


if __name__ == "__main__":
    raise SystemExit(main())
