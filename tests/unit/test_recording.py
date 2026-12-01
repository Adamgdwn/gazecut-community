from __future__ import annotations

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut.media import recording
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewProcessError, SyntheticPreviewSession
from gazecut.media.recording import (
    DEMO_SOURCE_SPEC,
    SyntheticRecordingSession,
    build_synthetic_recording_command,
    h264_encoder_arguments,
)


class _FinalizingProcess:
    """Exit after a fixed delay, like FFmpeg flushing buffered frames after 'q'."""

    pid = 4321

    def __init__(self, exits_after_seconds: float) -> None:
        self._exit_at = time.monotonic() + exits_after_seconds

    def wait(self, timeout: float) -> int:
        remaining = self._exit_at - time.monotonic()
        if remaining > timeout:
            time.sleep(timeout)
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        time.sleep(max(0.0, remaining))
        return 0


def _finalizing_session(tmp_path: Path) -> SyntheticRecordingSession:
    session = SyntheticRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        source_master=tmp_path / "source_grid.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
    )
    session.finalize_ceiling_seconds = 0.6
    session.finalize_progress_interval_seconds = 0.05
    return session


def test_recording_stop_keeps_waiting_while_ffmpeg_is_still_encoding(tmp_path, monkeypatch) -> None:
    session = _finalizing_session(tmp_path)
    cpu = iter(float(step) for step in range(100))
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: next(cpu))

    session._wait_for_graceful_exit(_FinalizingProcess(0.35), 0.2)


@pytest.mark.parametrize("cpu_seconds", [None, 5.0], ids=["no-sampler", "idle"])
def test_recording_stop_escalates_at_graceful_end_without_cpu_progress(
    tmp_path, monkeypatch, cpu_seconds: float | None
) -> None:
    session = _finalizing_session(tmp_path)
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: cpu_seconds)
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        session._wait_for_graceful_exit(_FinalizingProcess(10.0), 0.2)
    assert time.monotonic() - started < 0.4


def test_recording_stop_escalates_at_ceiling_even_while_busy(tmp_path, monkeypatch) -> None:
    session = _finalizing_session(tmp_path)
    cpu = iter(float(step) for step in range(1000))
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: next(cpu))
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        session._wait_for_graceful_exit(_FinalizingProcess(10.0), 0.2)
    assert 0.55 < time.monotonic() - started < 1.0


class _WritingFinalizingProcess(_FinalizingProcess):
    def __init__(self, source: Path, exits_after_seconds: float, *, stop_writing_after=100):
        super().__init__(exits_after_seconds)
        self.source = source
        self.writes_remaining = stop_writing_after
        source.write_bytes(b"captured source")

    def wait(self, timeout: float) -> int:
        try:
            return super().wait(timeout)
        except subprocess.TimeoutExpired:
            if self.writes_remaining:
                with self.source.open("ab") as stream:
                    stream.write(b"more encoded frames")
                self.writes_remaining -= 1
            raise


@pytest.mark.parametrize("cpu_seconds", [None, 5.0], ids=["no-native-sampler", "idle-sampler"])
def test_growing_recording_finishes_without_cpu_evidence(tmp_path, monkeypatch, cpu_seconds):
    session = _finalizing_session(tmp_path)
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: cpu_seconds)
    process = _WritingFinalizingProcess(session.source_master, 0.35)

    session._wait_for_graceful_exit(process, 0.2)


def test_file_growth_does_not_remove_recording_stop_ceiling(tmp_path, monkeypatch):
    session = _finalizing_session(tmp_path)
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: None)
    process = _WritingFinalizingProcess(session.source_master, 10)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        session._wait_for_graceful_exit(process, 0.2)
    assert 0.55 < time.monotonic() - started < 1.0


def test_recording_stop_escalates_when_file_growth_stalls(tmp_path, monkeypatch):
    session = _finalizing_session(tmp_path)
    monkeypatch.setattr(recording, "_process_cpu_seconds", lambda _pid: None)
    process = _WritingFinalizingProcess(session.source_master, 10, stop_writing_after=2)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        session._wait_for_graceful_exit(process, 0.2)
    assert time.monotonic() - started < 0.5


def test_missing_or_unreadable_source_is_not_finalization_progress(tmp_path, monkeypatch):
    session = _finalizing_session(tmp_path)
    assert session._source_size() is None

    def unavailable_stat(_path):
        raise OSError("unavailable")

    monkeypatch.setattr(Path, "stat", unavailable_stat)
    assert session._source_size() is None


def test_zero_graceful_timeout_does_not_extend_for_progress(tmp_path, monkeypatch):
    session = _finalizing_session(tmp_path)

    def unexpected_sample(_pid):
        pytest.fail("A zero timeout must not start sampling progress")

    monkeypatch.setattr(recording, "_process_cpu_seconds", unexpected_sample)
    with pytest.raises(subprocess.TimeoutExpired):
        session._wait_for_graceful_exit(_FinalizingProcess(10), 0)


@pytest.mark.parametrize("returncode", [0, 1])
def test_recording_stop_waits_for_trailer_and_rejects_unclean_exit(
    tmp_path, monkeypatch, returncode: int
) -> None:
    session = SyntheticRecordingSession(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "fixture"),
        source_master=tmp_path / "source_grid.mkv",
        capture_log=tmp_path / "capture.log",
        encoder="libx264",
    )
    session._process = SimpleNamespace(pid=123)
    received: list[float] = []

    def stop_process(_session, *, graceful_timeout_seconds, terminate_timeout_seconds):
        received.append(graceful_timeout_seconds)
        assert terminate_timeout_seconds == 1.0
        _session._last_returncode = returncode
        _session._process = None

    monkeypatch.setattr(SyntheticPreviewSession, "stop", stop_process)
    if returncode:
        with pytest.raises(PreviewProcessError, match="did not finalize"):
            session.stop()
    else:
        session.stop()
    assert received == [8.0]


def test_synthetic_recording_command_owns_grid_audio_master_and_preview(tmp_path) -> None:
    source_master = tmp_path / "source_grid.mkv"

    arguments = build_synthetic_recording_command(
        Path("ffmpeg.exe"),
        source_master,
        "h264_qsv",
    )
    filter_graph = arguments[arguments.index("-filter_complex") + 1]

    assert arguments.count("-i") == 4
    assert arguments.count("lavfi") == 4
    assert "dshow" not in arguments
    assert "xstack=inputs=4" in filter_graph
    assert "split=2[master][preview_source]" in filter_graph
    assert "realtime[grid]" in filter_graph
    assert "[master]" in arguments
    assert "[preview]" in arguments
    assert "3:a:0" in arguments
    assert "aac" in arguments
    assert "48000" in arguments
    assert "h264_qsv" in arguments
    assert str(source_master) in arguments
    assert arguments[-5:] == ("-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1")


def test_source_grid_spec_uses_four_equal_tiles() -> None:
    assert (DEMO_SOURCE_SPEC.width, DEMO_SOURCE_SPEC.height, DEMO_SOURCE_SPEC.fps) == (
        1280,
        720,
        30,
    )
    assert (DEMO_SOURCE_SPEC.tile_width, DEMO_SOURCE_SPEC.tile_height) == (640, 360)


@pytest.mark.parametrize(
    "encoder",
    [
        "h264_qsv",
        "h264_nvenc",
        "h264_amf",
        "h264_videotoolbox",
        "libx264",
        "libopenh264",
    ],
)
def test_encoder_argument_builder_supports_probed_preference_set(encoder: str) -> None:
    arguments = h264_encoder_arguments(encoder, bitrate="5M")

    assert arguments[:2] == ("-c:v", encoder)
    assert "-pix_fmt" in arguments


def test_encoder_argument_builder_rejects_unprobed_encoder() -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        h264_encoder_arguments("h264_unknown", bitrate="5M")
