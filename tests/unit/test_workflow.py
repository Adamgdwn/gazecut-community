from __future__ import annotations

from pathlib import Path

import pytest

from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.probe import MediaInfo
from gazecut.session import SessionState, create_session, load_manifest
from gazecut.workflow import RecordingWorkflowError, SyntheticDemoWorkflow


def test_source_finalization_preserves_source_state_when_journal_is_corrupt(
    tmp_path,
    monkeypatch,
) -> None:
    executables = FfmpegExecutables(
        ffmpeg=Path("ffmpeg.exe"),
        ffprobe=Path("ffprobe.exe"),
        source="test",
    )
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=workflow.source_spec,
        preview_spec=workflow.preview_spec,
        session_id="abcdef1234567890",
    )
    source_info = MediaInfo(
        path=paths.source_master,
        duration_seconds=2.0,
        size_bytes=1_000_000,
        video_width=workflow.source_spec.width,
        video_height=workflow.source_spec.height,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
    )
    workflow.current_paths = paths
    with paths.timeline_journal.open("ab") as stream:
        stream.write(b"{not-json}\n")
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: source_info)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kwargs: None)

    with pytest.raises(RecordingWorkflowError, match="could not be recovered safely"):
        workflow.finish_source_recording()

    manifest = load_manifest(paths)
    assert manifest["state"] == SessionState.RECOVERABLE.value
    assert manifest["source_result"]["status"] == "complete"
    assert workflow.last_source is None


def test_workflow_configures_next_recording_name_and_existing_destination(tmp_path) -> None:
    workflow = SyntheticDemoWorkflow(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
    )

    workflow.configure_output(tmp_path, " Weekly Update.mp4 ")

    assert workflow.output_root == tmp_path.resolve()
    assert workflow.recording_name == "Weekly Update"


def test_workflow_begins_new_session_without_changing_output_or_setup(tmp_path) -> None:
    workflow = SyntheticDemoWorkflow(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    completed_folder = tmp_path / "GazeCut_completed"
    completed_paths = object()
    completed_source = object()
    workflow.session_folder = completed_folder
    workflow.recording_name = "Completed Video"
    workflow.current_paths = completed_paths  # type: ignore[assignment]
    workflow.last_source = completed_source  # type: ignore[assignment]

    workflow.begin_new_session()

    assert workflow.output_root == tmp_path
    assert workflow.session_folder is None
    assert workflow.recording_name is None
    assert workflow.current_paths is None
    assert workflow.last_source is None


def test_workflow_refuses_new_session_while_recording(tmp_path) -> None:
    workflow = SyntheticDemoWorkflow(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    workflow.active_session = object()  # type: ignore[assignment]

    with pytest.raises(RecordingWorkflowError, match="while a recording is active"):
        workflow.begin_new_session()
