from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from gazecut.application_directories import (
    ensure_private_application_directory,
    prepare_private_application_file,
)
from gazecut.awake import AwakeRequest, create_awake_request
from gazecut.media.ffmpeg import FfmpegExecutables

logger = logging.getLogger("gazecut.preview")


class PreviewProcessError(RuntimeError):
    """Raised when the owned synthetic preview process cannot be managed safely."""


@dataclass(frozen=True)
class PreviewSpec:
    width: int = 1280
    height: int = 720
    fps: int = 10

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0 or self.fps <= 0:
            raise ValueError("Preview dimensions and frame rate must be positive.")
        if self.width % 2 or self.height % 2:
            raise ValueError("The 2-by-2 source grid requires even preview dimensions.")

    @property
    def bytes_per_line(self) -> int:
        return self.width * 3

    @property
    def frame_size(self) -> int:
        return self.bytes_per_line * self.height

    @property
    def tile_width(self) -> int:
        return self.width // self.grid_columns

    @property
    def tile_height(self) -> int:
        return self.height // self.grid_rows

    @property
    def grid_columns(self) -> int:
        return 2

    @property
    def grid_rows(self) -> int:
        return 2


@dataclass(frozen=True)
class SourceGridSpec(PreviewSpec):
    """Persist capture geometry independently of the four-slot live preview."""

    columns: int = 2
    rows: int = 2

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.columns) is not int or type(self.rows) is not int:
            raise ValueError("Source-grid rows and columns must be integers.")
        if (self.columns, self.rows) not in {(1, 1), (2, 1), (2, 2)}:
            raise ValueError("Unsupported source-grid layout.")
        if self.width % self.columns or self.height % self.rows:
            raise ValueError("Source-grid dimensions must divide into equal tiles.")

    @property
    def grid_columns(self) -> int:
        return self.columns

    @property
    def grid_rows(self) -> int:
        return self.rows


DEFAULT_PREVIEW_SPEC = PreviewSpec()


@dataclass(frozen=True)
class PreviewFrame:
    sequence: int
    captured_at_monotonic: float
    data: bytes


@dataclass(frozen=True)
class PreviewSnapshot:
    running: bool
    process_id: int | None
    published_frames: int
    replaced_frames: int
    slot_depth: int
    reader_alive: bool
    stderr_reader_alive: bool
    frame_observer_alive: bool
    last_returncode: int | None
    error: str | None
    stderr_tail: tuple[str, ...]


class LatestFrameBuffer:
    """A thread-safe, capacity-one handoff that never blocks its publisher."""

    capacity = 1

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._frame: PreviewFrame | None = None
        self._published_frames = 0
        self._replaced_frames = 0

    def reset(self) -> None:
        with self._condition:
            self._frame = None
            self._published_frames = 0
            self._replaced_frames = 0

    def publish(self, frame: PreviewFrame) -> None:
        with self._condition:
            if self._frame is not None:
                self._replaced_frames += 1
            self._frame = frame
            self._published_frames += 1
            self._condition.notify_all()

    def take_latest(self) -> PreviewFrame | None:
        with self._condition:
            return self._take_locked()

    def wait_for_frame(self, timeout_seconds: float) -> PreviewFrame | None:
        if timeout_seconds < 0:
            raise ValueError("Frame wait timeout cannot be negative.")

        deadline = time.monotonic() + timeout_seconds
        with self._condition:
            while self._frame is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)
            return self._take_locked()

    @property
    def published_frames(self) -> int:
        with self._condition:
            return self._published_frames

    @property
    def replaced_frames(self) -> int:
        with self._condition:
            return self._replaced_frames

    @property
    def depth(self) -> int:
        with self._condition:
            return int(self._frame is not None)

    def _take_locked(self) -> PreviewFrame | None:
        frame = self._frame
        self._frame = None
        return frame


def read_exactly(stream: BinaryIO, size: int) -> bytes | None:
    """Read one fixed-size frame, returning None for EOF or a trailing partial frame."""
    if size <= 0:
        raise ValueError("Read size must be positive.")

    buffer = bytearray(size)
    view = memoryview(buffer)
    offset = 0
    readinto = getattr(stream, "readinto", None)

    while offset < size:
        if readinto is not None:
            read_count = readinto(view[offset:])
            if not read_count:
                return None
            offset += read_count
            continue

        chunk = stream.read(size - offset)
        if not chunk:
            return None
        view[offset : offset + len(chunk)] = chunk
        offset += len(chunk)

    return bytes(buffer)


def build_synthetic_preview_command(
    ffmpeg: Path,
    spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
) -> tuple[str, ...]:
    tile_size = f"{spec.tile_width}x{spec.tile_height}"
    input_rate = max(spec.fps, 30)
    filter_graph = (
        "[0:v]format=yuv420p[cam0];"
        "[1:v]format=yuv420p[cam1];"
        "[2:v]format=yuv420p[cam2];"
        f"color=c=black:size={tile_size}:rate={input_rate},format=yuv420p[cam3];"
        "[cam0][cam1][cam2][cam3]"
        "xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0:fill=black[grid];"
        f"[grid]fps={spec.fps},scale={spec.width}:{spec.height},"
        "format=bgr24,realtime[preview]"
    )

    arguments: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostats",
    ]
    for source in (
        f"testsrc2=size={tile_size}:rate={input_rate}",
        f"smptebars=size={tile_size}:rate={input_rate}",
        f"testsrc=size={tile_size}:rate={input_rate}",
    ):
        arguments.extend(("-f", "lavfi", "-i", source))

    arguments.extend(
        (
            "-filter_complex",
            filter_graph,
            "-map",
            "[preview]",
            "-an",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "pipe:1",
        )
    )
    return tuple(arguments)


class SyntheticPreviewSession:
    """Own one FFmpeg process and continuously drain its raw preview output."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        awake_request: AwakeRequest | None = None,
        *,
        command_builder: Callable[[Path, PreviewSpec], tuple[str, ...]] | None = None,
        frame_observer: Callable[[PreviewFrame], None] | None = None,
        stderr_log_path: Path | None = None,
        stderr_redactor: Callable[[str], str] | None = None,
        stderr_observer: Callable[[str], None] | None = None,
        operation_label: str = "synthetic preview",
    ) -> None:
        self.executables = executables
        self.spec = spec
        self.frames = LatestFrameBuffer()
        self._observer_frames = LatestFrameBuffer()
        self._awake_request = create_awake_request() if awake_request is None else awake_request
        self._command_builder = command_builder or build_synthetic_preview_command
        self._frame_observer = frame_observer
        self._stderr_log_path = stderr_log_path
        self._stderr_redactor = stderr_redactor or (lambda value: value)
        self._stderr_observer = stderr_observer
        self._operation_label = operation_label
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._observer_thread: threading.Thread | None = None
        self._observer_ready = threading.Event()
        self._shutdown_requested = False
        self._error: str | None = None
        self._last_returncode: int | None = None
        self._stderr_lines: deque[str] = deque(maxlen=40)
        self._stderr_longest_handling = 0.0

    @property
    def stderr_longest_handling_seconds(self) -> float:
        """The longest the application spent on one FFmpeg diagnostic line, for stall hunting."""
        return self._stderr_longest_handling

    def start(self) -> None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                raise PreviewProcessError("The synthetic preview is already running.")

            self.frames.reset()
            self._observer_frames.reset()
            self._observer_ready.clear()
            self._shutdown_requested = False
            self._error = None
            self._last_returncode = None
            self._stderr_lines.clear()
            self._stderr_longest_handling = 0.0
            arguments = self._command_builder(self.executables.ffmpeg, self.spec)

            try:
                self._awake_request.acquire()
            except OSError as exc:
                raise PreviewProcessError(
                    f"The workstation could not stay awake for {self._operation_label}: {exc}"
                ) from exc

            try:
                process = subprocess.Popen(
                    arguments,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    creationflags=_hidden_process_flags(),
                    shell=False,
                )
            except OSError as exc:
                self._awake_request.release()
                raise PreviewProcessError(
                    f"FFmpeg could not start the {self._operation_label}: {exc}"
                ) from exc

            # The command line can carry a private endpoint; subprocess errors
            # such as TimeoutExpired render process.args verbatim.
            process.args = ("<redacted>",)

            if process.stdout is None or process.stderr is None:
                process.kill()
                process.wait()
                self._awake_request.release()
                raise PreviewProcessError(
                    f"FFmpeg did not provide the required {self._operation_label} pipes."
                )

            self._process = process
            if self._frame_observer is not None:
                self._observer_thread = threading.Thread(
                    target=self._observe_frames,
                    args=(process,),
                    name="gazecut-frame-observer",
                    daemon=True,
                )
            self._reader_thread = threading.Thread(
                target=self._drain_frames,
                args=(process,),
                name="gazecut-preview-reader",
                daemon=True,
            )
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(process,),
                name="gazecut-preview-stderr",
                daemon=True,
            )
            if self._observer_thread is not None:
                self._observer_thread.start()
                if not self._observer_ready.wait(timeout=1.0):
                    self._shutdown_requested = True
                    process.kill()
                    try:
                        process.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        logger.warning(
                            "FFmpeg for the %s did not confirm exit after the observer failure",
                            self._operation_label,
                        )
                    _close_process_streams(process)
                    self._observer_thread.join(timeout=1.0)
                    self._process = None
                    self._observer_thread = None
                    self._awake_request.release()
                    raise PreviewProcessError(
                        "The recording observation worker did not become ready."
                    )
            self._reader_thread.start()
            self._stderr_thread.start()
            logger.info(
                "Started %s pid=%s size=%sx%s fps=%s",
                self._operation_label,
                process.pid,
                self.spec.width,
                self.spec.height,
                self.spec.fps,
            )

    def stop(
        self,
        *,
        graceful_timeout_seconds: float = 2.0,
        terminate_timeout_seconds: float = 1.0,
    ) -> None:
        if graceful_timeout_seconds < 0 or terminate_timeout_seconds < 0:
            raise ValueError("Process stop timeouts cannot be negative.")

        with self._lock:
            process = self._process
            if process is None:
                return
            self._shutdown_requested = True

        exit_unconfirmed = False
        if process.poll() is None:
            _request_graceful_stop(process)
            try:
                self._wait_for_graceful_exit(process, graceful_timeout_seconds)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=terminate_timeout_seconds)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=terminate_timeout_seconds)
                    except subprocess.TimeoutExpired:
                        exit_unconfirmed = True

        try:
            _close_process_streams(process)
            self._join_workers(terminate_timeout_seconds)
        finally:
            with self._lock:
                self._last_returncode = process.returncode
                self._process = None
                self._reader_thread = None
                self._stderr_thread = None
                self._observer_thread = None
            self._awake_request.release()
        logger.info(
            "Stopped %s pid=%s returncode=%s published=%s replaced=%s observer_replaced=%s",
            self._operation_label,
            process.pid,
            process.returncode,
            self.frames.published_frames,
            self.frames.replaced_frames,
            self._observer_frames.replaced_frames if self._frame_observer is not None else 0,
        )
        if exit_unconfirmed:
            raise PreviewProcessError(
                f"FFmpeg for the {self._operation_label} did not confirm exit after kill."
            )

    def _wait_for_graceful_exit(
        self, process: subprocess.Popen[bytes], timeout_seconds: float
    ) -> None:
        """Wait for exit after the stop request; raise TimeoutExpired to escalate."""
        process.wait(timeout=timeout_seconds)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    @property
    def process_id(self) -> int | None:
        with self._lock:
            return self._process.pid if self._process is not None else None

    @property
    def error_message(self) -> str | None:
        with self._lock:
            if self._error is not None:
                return self._error
            process = self._process
            shutdown_requested = self._shutdown_requested
            stderr_tail = tuple(self._stderr_lines)

        if process is None or process.poll() is None or shutdown_requested:
            return None
        if process.returncode == 0:
            return f"The {self._operation_label} stopped unexpectedly."
        detail = stderr_tail[-1] if stderr_tail else "no diagnostic output"
        return f"FFmpeg stopped with exit code {process.returncode}: {detail}"

    def snapshot(self) -> PreviewSnapshot:
        with self._lock:
            process = self._process
            process_id = process.pid if process is not None else None
            running = process is not None and process.poll() is None
            last_returncode = (
                process.returncode if process is not None and process.poll() is not None else None
            )
            if process is None:
                last_returncode = self._last_returncode
            stderr_tail = tuple(self._stderr_lines)
            reader_alive = self._reader_thread is not None and self._reader_thread.is_alive()
            stderr_reader_alive = self._stderr_thread is not None and self._stderr_thread.is_alive()
            frame_observer_alive = (
                self._observer_thread is not None and self._observer_thread.is_alive()
            )

        return PreviewSnapshot(
            running=running,
            process_id=process_id,
            published_frames=self.frames.published_frames,
            replaced_frames=self.frames.replaced_frames,
            slot_depth=self.frames.depth,
            reader_alive=reader_alive,
            stderr_reader_alive=stderr_reader_alive,
            frame_observer_alive=frame_observer_alive,
            last_returncode=last_returncode,
            error=self.error_message,
            stderr_tail=stderr_tail,
        )

    def __enter__(self) -> SyntheticPreviewSession:
        self.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.stop()

    def _drain_frames(self, process: subprocess.Popen[bytes]) -> None:
        stream = process.stdout
        if stream is None:
            return

        sequence = 0
        try:
            while True:
                data = read_exactly(stream, self.spec.frame_size)
                if data is None:
                    return
                frame = PreviewFrame(
                    sequence=sequence,
                    captured_at_monotonic=time.monotonic(),
                    data=data,
                )
                self.frames.publish(frame)
                if self._frame_observer is not None:
                    self._observer_frames.publish(frame)
                sequence += 1
        except (OSError, ValueError) as exc:
            with self._lock:
                if not self._shutdown_requested:
                    self._error = f"The FFmpeg preview pipe could not be read: {exc}"
                    logger.exception("Synthetic preview pipe failed")

    def _observe_frames(self, process: subprocess.Popen[bytes]) -> None:
        assert self._frame_observer is not None
        self._observer_ready.set()
        try:
            while True:
                frame = self._observer_frames.wait_for_frame(0.1)
                if frame is not None:
                    self._frame_observer(frame)
                    continue
                with self._lock:
                    shutdown_requested = self._shutdown_requested
                if shutdown_requested or process.poll() is not None:
                    return
        except (OSError, RuntimeError, ValueError) as exc:
            with self._lock:
                if not self._shutdown_requested:
                    self._error = f"The preview observation could not be processed safely: {exc}"
                    logger.exception("Synthetic preview observation failed")

    def _drain_stderr(self, process: subprocess.Popen[bytes]) -> None:
        stream = process.stderr
        if stream is None:
            return
        log_stream = None
        stderr_observer = self._stderr_observer
        if self._stderr_log_path is not None:
            try:
                ensure_private_application_directory(self._stderr_log_path.parent)
                prepare_private_application_file(self._stderr_log_path)
                log_stream = self._stderr_log_path.open("w", encoding="utf-8", newline="\n")
            except OSError:
                logger.exception(
                    "The %s diagnostic log could not be opened; draining continues without it",
                    self._operation_label,
                )
                log_stream = None
        try:
            # Draining must outlive every optional sink: if FFmpeg's stderr
            # pipe fills, the whole media process stalls.
            while line := stream.readline():
                handling_started = time.monotonic()
                text = line.decode("utf-8", errors="replace").strip()
                text = self._stderr_redactor(text)
                if stderr_observer is not None and text:
                    try:
                        stderr_observer(text)
                    except (RuntimeError, ValueError) as exc:
                        with self._lock:
                            if not self._shutdown_requested:
                                self._error = (
                                    f"The {self._operation_label} diagnostic stream "
                                    f"could not be assessed safely: {exc}"
                                )
                        stderr_observer = None
                if log_stream is not None:
                    try:
                        log_stream.write(text + "\n")
                        log_stream.flush()
                    except OSError:
                        logger.exception(
                            "The %s diagnostic log could not be written; draining "
                            "continues without it",
                            self._operation_label,
                        )
                        with suppress(OSError):
                            log_stream.close()
                        log_stream = None
                if text:
                    with self._lock:
                        self._stderr_lines.append(text)
                self._stderr_longest_handling = max(
                    self._stderr_longest_handling, time.monotonic() - handling_started
                )
        except ValueError:
            # Closing owned pipes during shutdown can interrupt a pending read.
            with self._lock:
                if not self._shutdown_requested:
                    self._error = "The preview diagnostic pipe closed unexpectedly."
        except OSError:
            return
        finally:
            if log_stream is not None:
                with suppress(OSError):
                    log_stream.close()

    def _join_workers(self, timeout_seconds: float) -> None:
        timeout_per_thread = max(timeout_seconds, 0.25)
        for worker in (self._reader_thread, self._stderr_thread, self._observer_thread):
            if worker is not None:
                worker.join(timeout=timeout_per_thread)
                if worker.is_alive():
                    raise PreviewProcessError(
                        f"The owned {worker.name} worker did not stop after FFmpeg exited."
                    )


def _request_graceful_stop(process: subprocess.Popen[bytes]) -> None:
    stream = process.stdin
    if stream is None:
        return
    try:
        stream.write(b"q\n")
        stream.flush()
    except OSError:
        pass
    finally:
        stream.close()


def _close_process_streams(process: subprocess.Popen[bytes]) -> None:
    for stream in (process.stdout, process.stderr, process.stdin):
        if stream is not None and not stream.closed:
            stream.close()


def _hidden_process_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)
