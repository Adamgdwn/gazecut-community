from __future__ import annotations

import hashlib
import stat
import sys
import time
from pathlib import Path

import pytest

if not sys.platform.startswith("linux"):
    pytest.skip("Linux system-FFmpeg integration contract", allow_module_level=True)

from gazecut.media.ffmpeg import locate_ffmpeg, probe_ffmpeg
from gazecut.media.preview import PreviewSpec
from gazecut.session import SessionState, load_manifest
from gazecut.workflow import SyntheticDemoWorkflow

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.integration


class _CollectedSyntheticWorkflow(SyntheticDemoWorkflow):
    """Exercise the physical collection writer with generated local media."""

    @property
    def recording_kind(self) -> str:
        return "physical"


def test_linux_system_ffmpeg_records_pauses_renders_and_keeps_private_modes(tmp_path) -> None:
    executables = locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    doctor = probe_ffmpeg(executables)
    assert doctor.synthetic_ready, doctor.synthetic_problems
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
        source_spec=PreviewSpec(width=640, height=360, fps=30),
        preview_spec=PreviewSpec(width=320, height=180, fps=10),
        final_spec=PreviewSpec(width=320, height=180, fps=30),
    )

    session = workflow.start_recording()
    try:
        assert session.frames.wait_for_frame(8.0) is not None
        time.sleep(0.4)
        workflow.pause_recording()
        time.sleep(0.4)
        workflow.resume_recording()
        workflow.manual_cut("camera_2")
        time.sleep(0.5)
    finally:
        workflow.stop_recording()

    source = workflow.finish_source_recording()
    source_hash = _sha256(source.paths.source_master)
    completed = workflow.render_current()

    assert load_manifest(source.paths)["state"] == SessionState.COMPLETE.value
    assert completed.output_path == source.paths.final_output
    assert completed.output_path.is_file()
    assert _sha256(source.paths.source_master) == source_hash
    assert not source.paths.partial_output.exists()
    assert not session.is_running
    assert stat.S_IMODE(source.paths.root.stat().st_mode) == 0o700
    for path in (
        source.paths.manifest,
        source.paths.timeline,
        source.paths.timeline_journal,
        source.paths.source_master,
        source.paths.final_output,
        source.paths.capture_log,
        source.paths.render_log,
        source.paths.render_commands,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_linux_system_ffmpeg_keeps_two_named_finals_in_one_session_folder(tmp_path) -> None:
    executables = locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    doctor = probe_ffmpeg(executables)
    assert doctor.synthetic_ready, doctor.synthetic_problems
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    workflow = _CollectedSyntheticWorkflow(
        executables,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
        source_spec=PreviewSpec(width=640, height=360, fps=30),
        preview_spec=PreviewSpec(width=320, height=180, fps=10),
        final_spec=PreviewSpec(width=320, height=180, fps=30),
    )

    completed = []
    for name in ("Opening", "Closing"):
        workflow.configure_output(tmp_path, name)
        recording = workflow.start_recording()
        try:
            assert recording.frames.wait_for_frame(8.0) is not None
            time.sleep(0.3)
        finally:
            workflow.stop_recording()
        completed.append(workflow.finish_and_render())

    first, second = completed
    assert workflow.session_folder is not None
    assert [path.name for path in tmp_path.iterdir()] == [workflow.session_folder.name]
    assert first.render.output_path == workflow.session_folder / "Opening.mp4"
    assert second.render.output_path == workflow.session_folder / "Closing.mp4"
    assert first.render.output_path.is_file()
    assert second.render.output_path.is_file()
    assert first.source.paths.root != second.source.paths.root
    assert first.source.paths.source_master.is_file()
    assert second.source.paths.source_master.is_file()
    assert stat.S_IMODE(workflow.session_folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(first.render.output_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(second.render.output_path.stat().st_mode) == 0o600


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
