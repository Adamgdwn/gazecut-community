from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gazecut.capture_optimization import CaptureResourceSample

_MAX_PROC_LINE_LENGTH = 4096


@dataclass(frozen=True)
class _ProcessCounters:
    parent_pid: int
    cpu_seconds: float
    resident_bytes: int


def sample_capture_resources(
    ffmpeg_process_id: int,
    *,
    proc_root: Path = Path("/proc"),
    clock_ticks: int | None = None,
    page_size: int | None = None,
    captured_at_monotonic: Callable[[], float] = time.monotonic,
) -> CaptureResourceSample:
    """Sample Linux totals plus GazeCut and its verified direct FFmpeg child."""
    if ffmpeg_process_id <= 0:
        raise ValueError("The owned FFmpeg process ID must be positive.")
    current_pid = os.getpid()
    ticks = clock_ticks if clock_ticks is not None else os.sysconf("SC_CLK_TCK")
    memory_page_size = page_size if page_size is not None else os.sysconf("SC_PAGE_SIZE")
    if ticks <= 0 or memory_page_size <= 0:
        raise OSError("Linux did not expose valid process counter units.")

    ffmpeg = _read_process_counters(
        proc_root / str(ffmpeg_process_id) / "stat",
        expected_pid=ffmpeg_process_id,
        clock_ticks=ticks,
        page_size=memory_page_size,
    )
    if ffmpeg.parent_pid != current_pid:
        raise OSError("The requested process is not an owned FFmpeg child.")
    gazecut = _read_process_counters(
        proc_root / str(current_pid) / "stat",
        expected_pid=current_pid,
        clock_ticks=ticks,
        page_size=memory_page_size,
    )
    total_cpu_seconds, idle_cpu_seconds = _read_system_cpu_counters(
        proc_root / "stat",
        clock_ticks=ticks,
    )
    return CaptureResourceSample(
        captured_at_monotonic=captured_at_monotonic(),
        logical_processors=os.cpu_count() or 1,
        system_total_cpu_seconds=total_cpu_seconds,
        system_idle_cpu_seconds=idle_cpu_seconds,
        gazecut_cpu_seconds=gazecut.cpu_seconds,
        ffmpeg_cpu_seconds=ffmpeg.cpu_seconds,
        gazecut_working_set_bytes=gazecut.resident_bytes,
        ffmpeg_working_set_bytes=ffmpeg.resident_bytes,
    )


def _read_process_counters(
    path: Path,
    *,
    expected_pid: int,
    clock_ticks: int,
    page_size: int,
) -> _ProcessCounters:
    line = _read_first_line(path)
    opening = line.find("(")
    closing = line.rfind(")")
    if opening <= 0 or closing <= opening:
        raise OSError("Linux process counters were malformed.")
    try:
        reported_pid = int(line[:opening].strip())
        fields = line[closing + 1 :].split()
        parent_pid = int(fields[1])
        user_ticks = int(fields[11])
        system_ticks = int(fields[12])
        resident_pages = int(fields[21])
    except (IndexError, ValueError) as exc:
        raise OSError("Linux process counters were malformed.") from exc
    if (
        reported_pid != expected_pid
        or parent_pid < 0
        or user_ticks < 0
        or system_ticks < 0
        or resident_pages < 0
    ):
        raise OSError("Linux process counters were invalid.")
    return _ProcessCounters(
        parent_pid=parent_pid,
        cpu_seconds=(user_ticks + system_ticks) / clock_ticks,
        resident_bytes=resident_pages * page_size,
    )


def _read_system_cpu_counters(path: Path, *, clock_ticks: int) -> tuple[float, float]:
    fields = _read_first_line(path).split()
    if not fields or fields[0] != "cpu" or len(fields) < 5:
        raise OSError("Linux aggregate processor counters were malformed.")
    try:
        values = tuple(int(value) for value in fields[1:])
    except ValueError as exc:
        raise OSError("Linux aggregate processor counters were malformed.") from exc
    if any(value < 0 for value in values):
        raise OSError("Linux aggregate processor counters were invalid.")
    total_ticks = sum(values)
    idle_ticks = values[3] + (values[4] if len(values) > 4 else 0)
    if total_ticks <= 0:
        raise OSError("Linux aggregate processor counters were invalid.")
    return total_ticks / clock_ticks, idle_ticks / clock_ticks


def _read_first_line(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="strict") as stream:
            line = stream.readline(_MAX_PROC_LINE_LENGTH + 1)
    except (OSError, UnicodeError) as exc:
        raise OSError("Linux process resource counters are unavailable.") from exc
    if not line or len(line) > _MAX_PROC_LINE_LENGTH or not line.endswith("\n"):
        raise OSError("Linux process resource counters were malformed.")
    return line.rstrip("\n")
