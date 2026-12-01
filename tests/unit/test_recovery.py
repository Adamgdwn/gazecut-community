from __future__ import annotations

import hashlib
import stat
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import MediaInfo, MediaProbeError, VideoStreamInfo
from gazecut.presentation import LAYOUT_BOTTOM_RIGHT, presentation_manifest_payload
from gazecut.recovery import recover_and_render, scan_recoverable_sessions
from gazecut.session import (
    PauseInterval,
    SessionPaths,
    SessionState,
    SwitchEvent,
    append_timeline_event,
    create_session,
    create_session_collection,
    load_manifest,
    load_timeline_journal,
    update_manifest,
)
from gazecut.workflow import SyntheticDemoWorkflow


def _executables() -> FfmpegExecutables:
    return FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test")


def _media(paths: SessionPaths) -> MediaInfo:
    return MediaInfo(
        path=paths.source_master,
        duration_seconds=3.0,
        size_bytes=1_000_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
    )


def _recoverable_session(
    tmp_path,
    *,
    state: SessionState = SessionState.RECORDING,
    session_id: str = "abcdef1234567890",
    recording_name: str | None = None,
    collection_root: Path | None = None,
):
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(width=1280, height=720, fps=10),
        session_id=session_id,
        recording_name=recording_name,
        collection_root=collection_root,
    )
    paths.source_master.write_bytes(b"retained-source")
    append_timeline_event(paths, SwitchEvent(0, "camera_1", "session_start"))
    update_manifest(paths, state=state, source_kind="physical")
    return paths


def test_scan_reconstructs_custom_final_output_name(tmp_path, monkeypatch) -> None:
    paths = _recoverable_session(tmp_path, recording_name="Weekly Update")
    paths.source_master.chmod(0o664)
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: _media(paths))

    candidate = scan_recoverable_sessions((tmp_path,), _executables()).candidates[0]

    assert candidate.paths.final_output.name == "Weekly Update.mp4"
    assert candidate.paths.partial_output.name == "Weekly Update.partial.mp4"
    if sys.platform.startswith("linux"):
        assert stat.S_IMODE(paths.source_master.stat().st_mode) == 0o600


@pytest.mark.parametrize("changed_source", [False, True])
def test_startup_recovery_uses_saved_4k_grid_and_rejects_changed_source(
    tmp_path, monkeypatch, changed_source
):
    paths = _recoverable_session(tmp_path)
    update_manifest(paths, source_grid={"width": 3840, "height": 2160, "fps": 30})
    media = replace(_media(paths), video_width=3840, video_height=2160)
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: media)
    candidate = scan_recoverable_sessions((tmp_path,), _executables()).candidates[0]
    workflow = SyntheticDemoWorkflow(
        _executables(), ffmpeg_version="test", encoder="libx264", output_root=tmp_path
    )
    original_spec = workflow.source_spec
    source_before = paths.source_master.read_bytes()
    paths.final_output.write_bytes(b"earlier finished video")
    monkeypatch.setattr(
        "gazecut.workflow.probe_media",
        lambda *_args: _media(paths) if changed_source else media,
    )
    calls = []

    def render(*args, **kwargs):
        calls.append(kwargs["source_spec"])
        return SimpleNamespace(output_path=paths.final_output)

    monkeypatch.setattr("gazecut.workflow.render_session", render)
    if changed_source:
        with pytest.raises(MediaProbeError, match="expected 3840 x 2160"):
            recover_and_render(workflow, candidate)
        assert not calls
    else:
        result = recover_and_render(workflow, candidate)
        assert result.source.media_info == media
        assert len(calls) == 1
        assert (calls[0].width, calls[0].height, calls[0].fps) == (3840, 2160, 30)
    assert workflow.source_spec == original_spec
    assert paths.source_master.read_bytes() == source_before
    assert paths.final_output.read_bytes() == b"earlier finished video"


def test_render_rejects_grid_metadata_changed_after_source_load(tmp_path, monkeypatch):
    paths = _recoverable_session(tmp_path, state=SessionState.RECOVERABLE)
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: _media(paths))
    workflow = SyntheticDemoWorkflow(
        _executables(), ffmpeg_version="test", encoder="libx264", output_root=tmp_path
    )
    from gazecut.session import compact_timeline_journal

    compact_timeline_journal(paths)
    workflow.last_source = workflow._load_source(paths)
    update_manifest(paths, source_grid={"width": 3840, "height": 2160, "fps": 30})
    called = []
    monkeypatch.setattr("gazecut.workflow.render_session", lambda *_a, **_k: called.append(True))
    with pytest.raises(MediaProbeError, match="expected 3840 x 2160"):
        workflow.render_current()
    assert not called
    assert paths.source_master.read_bytes() == b"retained-source"


def test_scan_finds_recovery_data_inside_a_shared_video_collection(
    tmp_path,
    monkeypatch,
) -> None:
    collection = create_session_collection(tmp_path)
    paths = _recoverable_session(
        tmp_path,
        recording_name="Interrupted Interview",
        collection_root=collection,
    )
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: _media(paths))

    result = scan_recoverable_sessions((tmp_path,), _executables())

    assert len(result.candidates) == 1
    assert result.candidates[0].paths == paths
    assert result.candidates[0].paths.final_output == collection / "Interrupted Interview.mp4"


def test_scan_accepts_full_hd_presentation_second_stream(tmp_path, monkeypatch) -> None:
    paths = _recoverable_session(tmp_path)
    update_manifest(
        paths,
        presentation=presentation_manifest_payload(LAYOUT_BOTTOM_RIGHT),
        program_view_events=[{"at_ms": 0, "view": "screen-with-camera"}],
    )
    media = replace(
        _media(paths),
        video_streams=(
            VideoStreamInfo(1280, 720, "h264"),
            VideoStreamInfo(1920, 1080, "h264"),
        ),
    )
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: media)

    result = scan_recoverable_sessions((tmp_path,), _executables())

    assert len(result.candidates) == 1
    assert not result.issues


def test_scan_finds_valid_recovery_and_isolates_corrupt_or_missing_sessions(
    tmp_path,
    monkeypatch,
) -> None:
    valid = _recoverable_session(tmp_path)
    corrupt = tmp_path / "GazeCut_2026-07-29_00-00-00_corrupt"
    corrupt.mkdir()
    (corrupt / "session.json").write_text("{not-json", encoding="utf-8")
    missing = _recoverable_session(
        tmp_path,
        state=SessionState.FAILED,
        session_id="bbbbbbbbbbbbbbbb",
    )
    missing.source_master.unlink()
    complete = _recoverable_session(
        tmp_path,
        state=SessionState.COMPLETE,
        session_id="cccccccccccccccc",
    )
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: _media(valid))

    result = scan_recoverable_sessions((tmp_path,), _executables())

    assert [candidate.paths.root for candidate in result.candidates] == [valid.root]
    assert result.candidates[0].source_kind == "physical"
    assert len(result.issues) == 2
    assert complete.root not in {issue.session_root for issue in result.issues}


def test_scan_rejects_session_link_that_escapes_output_root(tmp_path, monkeypatch) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    link = tmp_path / "GazeCut_link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Windows developer mode does not permit this symlink test")
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: _media(SessionPaths(link)))

    result = scan_recoverable_sessions((tmp_path,), _executables())

    assert not result.candidates
    assert len(result.issues) == 1
    assert "cannot be links" in result.issues[0].message


def test_recovery_repairs_truncated_tail_renders_and_preserves_source(
    tmp_path,
    monkeypatch,
) -> None:
    paths = _recoverable_session(tmp_path)
    with paths.timeline_journal.open("ab") as stream:
        stream.write(b'{"record_type":"switch_event","at_ms":')
    source_hash = hashlib.sha256(paths.source_master.read_bytes()).hexdigest()
    media = _media(paths)
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: media)
    scan = scan_recoverable_sessions((tmp_path,), _executables())
    candidate = scan.candidates[0]
    workflow = SyntheticDemoWorkflow(
        _executables(),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    rendered = SimpleNamespace(
        output_path=paths.final_output,
        duration_seconds=3.0,
        size_bytes=100,
        width=640,
        height=360,
    )

    def retry_render(*_args, **_kwargs):
        workflow.last_source = SimpleNamespace(
            paths=paths,
            media_info=media,
            events=candidate.events,
        )
        return rendered

    monkeypatch.setattr(workflow, "retry_render", retry_render)

    result = recover_and_render(workflow, candidate)

    assert result.render is rendered
    assert not load_timeline_journal(paths).truncated_tail
    assert load_manifest(paths)["state"] == SessionState.RECOVERABLE.value
    assert hashlib.sha256(paths.source_master.read_bytes()).hexdigest() == source_hash


def test_scan_does_not_mutate_a_truncated_journal(tmp_path, monkeypatch) -> None:
    paths = _recoverable_session(tmp_path)
    with paths.timeline_journal.open("ab") as stream:
        stream.write(b'{"record_type":"switch_event"')
    before = paths.timeline_journal.read_bytes()
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: _media(paths))

    candidate = scan_recoverable_sessions((tmp_path,), _executables()).candidates[0]

    assert candidate.truncated_journal_tail
    assert paths.timeline_journal.read_bytes() == before


def test_recovery_closes_an_interrupted_open_pause_at_source_end(
    tmp_path,
    monkeypatch,
) -> None:
    paths = _recoverable_session(tmp_path)
    update_manifest(
        paths,
        pause_intervals=[{"start_ms": 1_000, "end_ms": None}],
    )
    media = _media(paths)
    monkeypatch.setattr("gazecut.recovery.probe_media", lambda *_args: media)
    candidate = scan_recoverable_sessions((tmp_path,), _executables()).candidates[0]
    workflow = SyntheticDemoWorkflow(
        _executables(),
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        output_root=tmp_path,
    )
    monkeypatch.setattr("gazecut.workflow.probe_media", lambda *_args: media)
    monkeypatch.setattr("gazecut.workflow.validate_source_master", lambda *_args, **_kw: None)
    captured: dict[str, object] = {}
    rendered = SimpleNamespace(
        output_path=paths.final_output,
        duration_seconds=1.0,
        size_bytes=100,
        width=640,
        height=360,
    )

    def render_session(*_args, **kwargs):
        captured["pause_intervals"] = kwargs["pause_intervals"]
        return rendered

    monkeypatch.setattr("gazecut.workflow.render_session", render_session)

    result = recover_and_render(workflow, candidate)

    assert result.render is rendered
    assert captured["pause_intervals"] == (PauseInterval(1_000, 3_000),)
    assert workflow.last_source is not None
    assert workflow.last_source.pause_intervals == (PauseInterval(1_000, 3_000),)


@pytest.mark.parametrize("condition", ["missing", "empty", "corrupt", "denied"])
def test_recovery_issue_reason_preserves_source_and_journal(tmp_path, monkeypatch, condition):
    from gazecut.media.probe import MediaProbeError

    paths = _recoverable_session(tmp_path)
    if condition == "missing":
        paths.source_master.unlink()
    elif condition == "empty":
        paths.source_master.write_bytes(b"")
    before = {path: path.read_bytes() for path in paths.root.iterdir() if path.is_file()}

    def probe(*_args):
        if condition == "denied":
            raise PermissionError("controlled source access denial")
        raise MediaProbeError("controlled corrupt recording")

    monkeypatch.setattr("gazecut.recovery.probe_media", probe)
    result = scan_recoverable_sessions((tmp_path,), _executables())
    assert not result.candidates
    assert len(result.issues) == 1
    assert (
        result.issues[0].kind
        == {
            "missing": "missing_source",
            "empty": "unusable_source",
            "corrupt": "unusable_source",
            "denied": "unavailable",
        }[condition]
    )
    assert {path: path.read_bytes() for path in before} == before


def test_recovery_disk_failure_then_retry_preserves_original_source(tmp_path, monkeypatch):
    import errno

    import gazecut.recovery as recovery

    paths = _recoverable_session(tmp_path)
    monkeypatch.setattr(recovery, "probe_media", lambda *_args: _media(paths))
    candidate = scan_recoverable_sessions((tmp_path,), _executables()).candidates[0]
    before = paths.source_master.read_bytes()
    journal_before = paths.timeline_journal.read_bytes()
    compact = recovery.compact_timeline_journal

    def disk_full(*_args):
        raise OSError(errno.ENOSPC, "controlled disk-full write")

    workflow = SyntheticDemoWorkflow(
        _executables(), ffmpeg_version="test", encoder="libx264", output_root=tmp_path
    )
    monkeypatch.setattr(recovery, "compact_timeline_journal", disk_full)
    with pytest.raises(OSError, match="disk-full"):
        recover_and_render(workflow, candidate)
    assert paths.source_master.read_bytes() == before
    assert paths.timeline_journal.read_bytes() == journal_before
    monkeypatch.setattr(recovery, "compact_timeline_journal", compact)

    def retry(*_args, **_kwargs):
        workflow.last_source = SimpleNamespace(paths=paths)
        return SimpleNamespace(output_path=paths.final_output)

    monkeypatch.setattr(workflow, "retry_render", retry)
    recover_and_render(workflow, candidate)
    assert paths.source_master.read_bytes() == before
