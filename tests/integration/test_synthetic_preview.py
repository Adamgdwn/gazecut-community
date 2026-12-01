from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

if os.name != "nt":
    pytest.skip("Windows-pinned FFmpeg integration contract", allow_module_level=True)

from ctypes import Structure, WinDLL, byref, c_size_t, sizeof, wintypes

from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg
from gazecut.media.physical import _MICROPHONE_PEAK_FILTER, _MicrophoneLevelTracker
from gazecut.media.preview import PreviewFrame, PreviewSpec, SyntheticPreviewSession

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
LONG_PREVIEW_SECONDS = int(os.environ.get("GAZECUT_LONG_PREVIEW_SECONDS", "0"))

pytestmark = pytest.mark.integration


def test_microphone_peak_arrives_while_capture_is_running() -> None:
    """A short device check must not wait for stderr metadata to flush on exit."""
    executables = _pinned_executables_or_skip()
    tracker = _MicrophoneLevelTracker()
    observed = threading.Event()

    def observe(text: str) -> None:
        tracker.observe(text)
        if tracker.peak_dbfs is not None:
            observed.set()

    def command(ffmpeg, spec):
        return (
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "warning",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x64:rate=10",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=48000",
            "-filter_complex",
            f"[1:a]{_MICROPHONE_PEAK_FILTER}[audio]",
            "-map",
            "[audio]",
            "-f",
            "null",
            os.devnull,
            "-map",
            "0:v",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "pipe:1",
        )

    session = SyntheticPreviewSession(
        executables,
        PreviewSpec(64, 64, 10),
        command_builder=command,
        stderr_observer=observe,
    )
    try:
        session.start()
        assert session.frames.wait_for_frame(10) is not None, session.snapshot()
        assert observed.wait(1.0), "Live microphone metadata was buffered"
        assert session.is_running
        assert tracker.peak_dbfs is not None and tracker.peak_dbfs > -30
    finally:
        session.stop()
    assert not session.is_running


def test_pinned_ffmpeg_produces_distinct_grid_and_survives_slow_consumer(
    record_property,
) -> None:
    executables = _pinned_executables_or_skip()
    version = _ffmpeg_version(executables.ffmpeg)
    record_property("ffmpeg_version", version)
    session = SyntheticPreviewSession(executables)

    session.start()
    process_id = session.process_id
    try:
        first = session.frames.wait_for_frame(5.0)
        assert first is not None
        assert len(first.data) == session.spec.frame_size
        assert len(set(_tile_hashes(first, session.spec)[:3])) == 3

        time.sleep(1.25)
        latest = session.frames.take_latest()
        snapshot = session.snapshot()

        assert latest is not None
        assert latest.sequence > first.sequence
        assert snapshot.published_frames >= 8
        assert snapshot.replaced_frames >= 1
        assert snapshot.slot_depth == 0
        assert snapshot.running
        assert snapshot.error is None
    finally:
        session.stop()

    assert process_id is not None
    assert not session.is_running
    assert session.process_id is None
    assert not _tasklist_contains(process_id)


def test_pinned_ffmpeg_accepts_timestamp_and_exact_frame_sync_filters(
    record_property,
) -> None:
    executables = _pinned_executables_or_skip()
    version = _ffmpeg_version(executables.ffmpeg)
    record_property("ffmpeg_version", version)

    result = subprocess.run(
        [
            str(executables.ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-copyts",
            "-start_at_zero",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30",
            "-isync",
            "0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=48000",
            "-filter_complex",
            "[0:v]settb=AVTB,"
            "fps=30,scale=320:180,format=yuv420p,"
            "tpad=start=3:start_mode=clone[video];"
            "[1:a]aresample=48000:async=1,"
            "adelay=3200S:all=1[audio]",
            "-map",
            "[video]",
            "-map",
            "[audio]",
            "-t",
            "1",
            "-f",
            "null",
            os.devnull,
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.long_preview
@pytest.mark.skipif(
    LONG_PREVIEW_SECONDS <= 0,
    reason="set GAZECUT_LONG_PREVIEW_SECONDS=600 to run the ten-minute gate",
)
def test_sustained_preview_is_bounded_and_cleans_up(record_property) -> None:
    executables = _pinned_executables_or_skip()
    version = _ffmpeg_version(executables.ffmpeg)
    record_property("ffmpeg_version", version)
    record_property("duration_seconds", LONG_PREVIEW_SECONDS)
    session = SyntheticPreviewSession(executables)

    session.start()
    process_id = session.process_id
    try:
        first = session.frames.wait_for_frame(5.0)
        assert first is not None
        time.sleep(2.0)
        session.frames.take_latest()
        baseline_working_set = _current_working_set_bytes()
        peak_working_set = baseline_working_set
        deadline = time.monotonic() + LONG_PREVIEW_SECONDS

        while time.monotonic() < deadline:
            time.sleep(0.5)
            session.frames.take_latest()
            peak_working_set = max(peak_working_set, _current_working_set_bytes())

        current_working_set = _current_working_set_bytes()
        snapshot = session.snapshot()
        record_property("published_frames", snapshot.published_frames)
        record_property("replaced_frames", snapshot.replaced_frames)
        record_property(
            "python_working_set_growth_bytes",
            current_working_set - baseline_working_set,
        )
        record_property(
            "python_peak_working_set_above_baseline_bytes",
            peak_working_set - baseline_working_set,
        )

        assert snapshot.published_frames >= LONG_PREVIEW_SECONDS * 8
        assert snapshot.replaced_frames > 0
        assert snapshot.slot_depth <= 1
        assert snapshot.reader_alive
        assert snapshot.stderr_reader_alive
        assert current_working_set - baseline_working_set < 64 * 1024 * 1024
        assert peak_working_set - baseline_working_set < 96 * 1024 * 1024
        assert snapshot.error is None
    finally:
        session.stop()

    assert process_id is not None
    assert not session.is_running
    assert not _tasklist_contains(process_id)


def _pinned_executables_or_skip():
    manifest = json.loads(
        (REPOSITORY_ROOT / "third_party" / "ffmpeg" / "windows-x64.json").read_text(
            encoding="utf-8"
        )
    )
    try:
        executables = locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    except FfmpegNotFoundError:
        pytest.skip("install the pinned development pair with scripts/install-ffmpeg.ps1")

    version = _ffmpeg_version(executables.ffmpeg)
    assert manifest["source_revision"] in version
    return executables


def _ffmpeg_version(ffmpeg: Path) -> str:
    result = subprocess.run(
        [str(ffmpeg), "-version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout.splitlines()[0]


def _tile_hashes(frame: PreviewFrame, spec: PreviewSpec) -> tuple[str, ...]:
    hashes: list[str] = []
    view = memoryview(frame.data)
    for row in range(2):
        for column in range(2):
            digest = hashlib.sha256()
            for y in range(row * spec.tile_height, (row + 1) * spec.tile_height):
                start = y * spec.bytes_per_line + column * spec.tile_width * 3
                digest.update(view[start : start + spec.tile_width * 3])
            hashes.append(digest.hexdigest())
    return tuple(hashes)


def _tasklist_contains(process_id: int) -> bool:
    result = subprocess.run(
        ["tasklist", "/FI", f"PID eq {process_id}", "/FO", "CSV", "/NH"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return f'"{process_id}"' in result.stdout


class _ProcessMemoryCounters(Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("page_fault_count", wintypes.DWORD),
        ("peak_working_set_size", c_size_t),
        ("working_set_size", c_size_t),
        ("quota_peak_paged_pool_usage", c_size_t),
        ("quota_paged_pool_usage", c_size_t),
        ("quota_peak_non_paged_pool_usage", c_size_t),
        ("quota_non_paged_pool_usage", c_size_t),
        ("pagefile_usage", c_size_t),
        ("peak_pagefile_usage", c_size_t),
    ]


def _current_working_set_bytes() -> int:
    kernel32 = WinDLL("kernel32", use_last_error=True)
    psapi = WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    counters = _ProcessMemoryCounters()
    counters.cb = sizeof(counters)
    if not psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(),
        byref(counters),
        counters.cb,
    ):
        raise OSError("Windows could not report the GazeCut test process memory.")
    return counters.working_set_size
