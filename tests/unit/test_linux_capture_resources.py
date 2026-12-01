from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from gazecut.linux_capture_resources import sample_capture_resources


def _process_stat(
    pid: int,
    *,
    parent_pid: int,
    user_ticks: int,
    system_ticks: int,
    resident_pages: int,
) -> str:
    fields = ["S", str(parent_pid), *("0" for _ in range(9))]
    fields.extend((str(user_ticks), str(system_ticks)))
    fields.extend("0" for _ in range(8))
    fields.append(str(resident_pages))
    return f"{pid} (gazecut fixture) {' '.join(fields)}\n"


def test_linux_resource_sampler_reads_aggregate_and_owned_process_counters(
    tmp_path: Path,
) -> None:
    proc_root = tmp_path / "proc"
    current_pid = os.getpid()
    child_pid = current_pid + 1000
    (proc_root / str(current_pid)).mkdir(parents=True)
    (proc_root / str(child_pid)).mkdir()
    (proc_root / "stat").write_text(
        "cpu 100 10 20 70 5 3 2 0 0 0\n",
        encoding="utf-8",
    )
    (proc_root / str(current_pid) / "stat").write_text(
        _process_stat(
            current_pid,
            parent_pid=1,
            user_ticks=25,
            system_ticks=5,
            resident_pages=10,
        ),
        encoding="utf-8",
    )
    (proc_root / str(child_pid) / "stat").write_text(
        _process_stat(
            child_pid,
            parent_pid=current_pid,
            user_ticks=50,
            system_ticks=10,
            resident_pages=20,
        ),
        encoding="utf-8",
    )

    sample = sample_capture_resources(
        child_pid,
        proc_root=proc_root,
        clock_ticks=100,
        page_size=4096,
        captured_at_monotonic=lambda: 42.5,
    )

    assert sample.captured_at_monotonic == 42.5
    assert sample.system_total_cpu_seconds == 2.1
    assert sample.system_idle_cpu_seconds == 0.75
    assert sample.gazecut_cpu_seconds == 0.3
    assert sample.ffmpeg_cpu_seconds == 0.6
    assert sample.gazecut_working_set_bytes == 40_960
    assert sample.ffmpeg_working_set_bytes == 81_920


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc sampler contract")
def test_linux_resource_sampler_rejects_a_process_not_owned_by_gazecut(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    child_pid = os.getpid() + 1000
    (proc_root / str(os.getpid())).mkdir(parents=True)
    (proc_root / str(child_pid)).mkdir()
    (proc_root / "stat").write_text("cpu 1 1 1 1 0 0 0 0\n", encoding="utf-8")
    (proc_root / str(os.getpid()) / "stat").write_text(
        _process_stat(os.getpid(), parent_pid=1, user_ticks=1, system_ticks=1, resident_pages=1),
        encoding="utf-8",
    )
    (proc_root / str(child_pid) / "stat").write_text(
        _process_stat(child_pid, parent_pid=1, user_ticks=1, system_ticks=1, resident_pages=1),
        encoding="utf-8",
    )

    with pytest.raises(OSError, match="not an owned FFmpeg child"):
        sample_capture_resources(child_pid, proc_root=proc_root)


@pytest.mark.parametrize("pid", [0, -1])
def test_linux_resource_sampler_rejects_invalid_process_ids(pid: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        sample_capture_resources(pid)
