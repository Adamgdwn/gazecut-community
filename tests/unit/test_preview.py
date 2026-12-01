from __future__ import annotations

import io
import types
from pathlib import Path

import pytest

from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import (
    LatestFrameBuffer,
    PreviewFrame,
    PreviewSpec,
    SyntheticPreviewSession,
    build_synthetic_preview_command,
    read_exactly,
)


class FragmentedStream(io.BytesIO):
    def readinto(self, buffer) -> int:
        return super().readinto(buffer[:2])


def test_preview_spec_owns_fixed_bgr24_frame_contract() -> None:
    spec = PreviewSpec()

    assert spec.frame_size == 2_764_800
    assert spec.bytes_per_line == 3_840
    assert (spec.tile_width, spec.tile_height, spec.fps) == (640, 360, 10)


@pytest.mark.parametrize(
    ("width", "height", "fps"),
    [
        (0, 720, 10),
        (1280, -1, 10),
        (1280, 720, 0),
        (1279, 720, 10),
        (1280, 719, 10),
    ],
)
def test_preview_spec_rejects_invalid_grid_contract(width: int, height: int, fps: int) -> None:
    with pytest.raises(ValueError):
        PreviewSpec(width=width, height=height, fps=fps)


def test_read_exactly_assembles_fragmented_frame() -> None:
    assert read_exactly(FragmentedStream(b"abcdef"), 6) == b"abcdef"


def test_read_exactly_discards_incomplete_trailing_frame() -> None:
    assert read_exactly(FragmentedStream(b"abc"), 6) is None


def test_latest_frame_buffer_replaces_stale_frame_without_growing() -> None:
    frames = LatestFrameBuffer()
    first = PreviewFrame(sequence=0, captured_at_monotonic=1.0, data=b"first")
    second = PreviewFrame(sequence=1, captured_at_monotonic=2.0, data=b"second")

    frames.publish(first)
    frames.publish(second)

    assert frames.capacity == 1
    assert frames.depth == 1
    assert frames.published_frames == 2
    assert frames.replaced_frames == 1
    assert frames.take_latest() is second
    assert frames.depth == 0
    assert frames.take_latest() is None


def test_stderr_drain_survives_an_unwritable_diagnostic_log(tmp_path) -> None:
    session = SyntheticPreviewSession(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        stderr_log_path=tmp_path,  # a directory cannot be opened as the log file
    )
    fake_process = types.SimpleNamespace(stderr=io.BytesIO(b"alpha\nbravo\n"))

    session._drain_stderr(fake_process)

    assert list(session._stderr_lines) == ["alpha", "bravo"]


def test_synthetic_command_has_three_lavfi_inputs_and_raw_preview_contract() -> None:
    spec = PreviewSpec()
    arguments = build_synthetic_preview_command(Path("ffmpeg.exe"), spec)

    assert arguments.count("-i") == 3
    assert arguments.count("lavfi") == 3
    assert any(argument.startswith("testsrc=") for argument in arguments)
    assert not any(argument.startswith("mandelbrot=") for argument in arguments)
    assert "dshow" not in arguments
    assert "xstack=inputs=4" in arguments[arguments.index("-filter_complex") + 1]
    assert f"fps={spec.fps}" in arguments[arguments.index("-filter_complex") + 1]
    assert "realtime" in arguments[arguments.index("-filter_complex") + 1]
    assert "-re" not in arguments
    assert arguments[-5:] == ("-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1")


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("pipe", ["frames", "stderr"])
def test_closed_preview_pipe_is_quiet_only_during_owned_shutdown(shutdown, pipe) -> None:
    session = SyntheticPreviewSession(FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"))
    stream = io.BytesIO()
    stream.close()
    process = types.SimpleNamespace(stdout=stream, stderr=stream)
    session._shutdown_requested = shutdown
    if pipe == "frames":
        session._drain_frames(process)
    else:
        session._drain_stderr(process)
    assert (session.error_message is None) == shutdown
