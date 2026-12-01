from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest

if os.name != "nt":
    pytest.skip("Windows-pinned FFmpeg integration contract", allow_module_level=True)

from gazecut.desktop import GazeCutWindow
from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg, probe_ffmpeg
from gazecut.media.physical import PHYSICAL_SOURCE_SPEC
from gazecut.media.preview import PreviewSpec, SyntheticPreviewSession
from gazecut.media.probe import probe_media
from gazecut.media.renderer import RecordingAudioError, RenderCancelled, RenderError, render_session
from gazecut.session import (
    PauseInterval,
    SessionState,
    SwitchEvent,
    create_session,
    load_manifest,
    load_timeline_journal,
    update_manifest,
)
from gazecut.workflow import SyntheticDemoWorkflow

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("sound_location", ["startup", "pause", "middle_pause", "kept"])
def test_physical_audio_validation_excludes_discarded_sound(tmp_path, sound_location):
    from gazecut.media.probe import probe_audio_peak_dbfs

    executables = _pinned_executables_or_skip()
    spec = PreviewSpec(width=320, height=180, fps=30)
    paths = create_session(
        tmp_path,
        ffmpeg_version="native discarded-audio regression",
        encoder="libopenh264",
        source_spec=spec,
        preview_spec=spec,
    )
    # A startup tone models the observed EMEET transient. No private audio.
    active = "between(t\\,1.5\\,2.5)" if sound_location == "middle_pause" else "lt(t\\,1)"
    subprocess.run(
        [
            str(executables.ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=320x180:r=30:d=4",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc=if({active}\\,0.2*sin(2*PI*440*t)\\,0):s=48000:d=4",
            "-c:v",
            "libopenh264",
            "-c:a",
            "aac",
            "-ac",
            "2",
            str(paths.source_master),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    original_hash = _sha256(paths.source_master)
    assert probe_audio_peak_dbfs(executables.ffmpeg, paths.source_master) > -60
    audio = {**load_manifest(paths)["audio"], "synthetic": False}
    update_manifest(
        paths, audio=audio, final_video_start_ms=1500 if sound_location == "startup" else 0
    )
    pauses = {
        "pause": (PauseInterval(0, 1500),),
        "middle_pause": (PauseInterval(1200, 2800),),
    }.get(sound_location, ())
    kwargs = dict(
        pause_intervals=pauses,
        encoder="libopenh264",
        source_spec=spec,
        final_spec=spec,
    )
    args = (
        executables,
        paths,
        [SwitchEvent(0, "camera_1", "session_start")],
        probe_media(executables.ffprobe, paths.source_master),
    )
    if sound_location == "kept":
        result = render_session(*args, **kwargs)
        assert result.output_path.is_file()
        assert probe_audio_peak_dbfs(executables.ffmpeg, result.output_path) > -60
    else:
        with pytest.raises(RecordingAudioError, match="Creating the video again cannot restore"):
            render_session(*args, **kwargs)
        assert load_manifest(paths)["state"] == SessionState.RECOVERABLE.value
        assert not paths.final_output.exists()
        assert not paths.render_log.exists()  # Reject before expensive video encoding.
    assert _sha256(paths.source_master) == original_hash


def test_long_audio_tail_keeps_late_camera_cut_visible(tmp_path) -> None:
    executables = _pinned_executables_or_skip()
    source_spec = PreviewSpec(width=640, height=360, fps=30)
    paths = create_session(
        tmp_path,
        ffmpeg_version="native timing regression",
        encoder="libopenh264",
        source_spec=source_spec,
        preview_spec=PreviewSpec(width=640, height=360, fps=10),
    )
    subprocess.run(
        [
            str(executables.ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=640x360:r=30:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=4",
            "-vf",
            "drawbox=x=320:y=0:w=320:h=180:color=blue:t=fill",
            "-c:v",
            "libopenh264",
            "-c:a",
            "aac",
            "-ac",
            "2",
            str(paths.source_master),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    original_hash = _sha256(paths.source_master)
    info = probe_media(executables.ffprobe, paths.source_master)
    assert info.duration_seconds > 3.9
    assert info.video_end_time_seconds == pytest.approx(2.0, abs=0.05)
    update_manifest(paths, final_video_start_ms=300, automatic_cut_lead_ms=650)
    result = render_session(
        executables,
        paths,
        [SwitchEvent(0, "camera_1", "session_start"), SwitchEvent(1600, "camera_2", "automatic")],
        info,
        encoder="libopenh264",
        source_spec=source_spec,
        final_spec=PreviewSpec(width=320, height=180, fps=30),
    )
    final = probe_media(executables.ffprobe, result.output_path)
    assert final.duration_seconds == pytest.approx(1.7, abs=0.07)
    assert final.video_end_time_seconds == pytest.approx(final.duration_seconds, abs=0.05)
    assert load_manifest(paths)["switch_events"][-1]["at_ms"] == 650
    for at_seconds, channel in [(0.3, 0), (1.1, 2)]:
        frame = subprocess.run(
            [
                str(executables.ffmpeg),
                "-v",
                "error",
                "-ss",
                str(at_seconds),
                "-i",
                str(result.output_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=15,
        ).stdout
        assert len(frame) == 3
        assert frame[channel] > 200
        assert all(value < 40 for index, value in enumerate(frame) if index != channel)
    assert _sha256(paths.source_master) == original_hash


def test_pinned_ffmpeg_records_renders_and_retries_without_touching_source(
    tmp_path,
    record_property,
) -> None:
    executables = _pinned_executables_or_skip()
    doctor = probe_ffmpeg(executables)
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    record_property("ffmpeg_version", doctor.ffmpeg_version)
    record_property("encoder", encoder)
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
    )
    workflow.configure_output(tmp_path, "Weekly Update")

    session = workflow.start_recording()
    process_id = session.process_id
    try:
        first = session.frames.wait_for_frame(8.0)
        assert first is not None
        snapshot = session.snapshot()
        assert snapshot.reader_alive
        assert snapshot.stderr_reader_alive
        assert snapshot.frame_observer_alive
        _wait_until(
            lambda: (
                workflow.director_status is not None
                and workflow.director_status.current_camera_id == "camera_2"
            ),
            timeout_seconds=5.0,
        )
        time.sleep(0.5)
        manual = workflow.manual_cut("camera_3")
        assert manual.event is not None
        time.sleep(0.5)
        workflow.stop_recording()
        with workflow.current_paths.timeline_journal.open("ab") as stream:
            stream.write(b'{"record_type":"switch_event","at_ms":')
        source = workflow.finish_source_recording()
    finally:
        if session.is_running:
            session.stop()

    source_hash = _sha256(source.paths.source_master)
    source_info = probe_media(executables.ffprobe, source.paths.source_master)
    manifest = load_manifest(source.paths)

    assert process_id is not None
    assert not session.is_running
    assert source.paths.root.name.startswith("GazeCut_Weekly Update_")
    assert source.paths.final_output.name == "Weekly Update.mp4"
    assert source_info.has_video
    assert source_info.has_audio
    assert manifest["state"] == SessionState.SOURCE_COMPLETE.value
    assert len(source.events) == 3
    assert [event.reason for event in source.events] == [
        "session_start",
        "automatic",
        "manual",
    ]
    journal = load_timeline_journal(source.paths)
    assert journal.events == source.events
    assert not journal.truncated_tail

    missing_ffmpeg = replace(executables, ffmpeg=tmp_path / "missing-ffmpeg.exe")
    failed_workflow = SyntheticDemoWorkflow(
        missing_ffmpeg,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
    )
    with pytest.raises(RenderError):
        failed_workflow.retry_render(source.paths)

    assert _sha256(source.paths.source_master) == source_hash
    assert load_manifest(source.paths)["state"] == SessionState.RECOVERABLE.value

    cancel_event = threading.Event()
    cancel_event.set()
    with pytest.raises(RenderCancelled):
        workflow.retry_render(source.paths, cancel_event=cancel_event)

    assert _sha256(source.paths.source_master) == source_hash
    assert load_manifest(source.paths)["state"] == SessionState.RECOVERABLE.value

    rendered = workflow.retry_render(source.paths)
    final_info = probe_media(executables.ffprobe, rendered.output_path)

    assert rendered.output_path.is_file()
    assert not source.paths.partial_output.exists()
    assert final_info.has_video
    assert final_info.has_audio
    assert (final_info.video_width, final_info.video_height) == (
        PHYSICAL_SOURCE_SPEC.tile_width,
        PHYSICAL_SOURCE_SPEC.tile_height,
    )
    completed_manifest = load_manifest(source.paths)
    assert completed_manifest["state"] == SessionState.COMPLETE.value
    assert completed_manifest["automatic_cut_lead_ms"] == 950
    source_automatic = next(event for event in source.events if event.reason == "automatic")
    rendered_automatic = next(
        event for event in completed_manifest["switch_events"] if event["reason"] == "automatic"
    )
    assert rendered_automatic["at_ms"] == source_automatic.at_ms - 950
    assert _sha256(source.paths.source_master) == source_hash
    assert (
        len(
            set(
                _sample_hashes(
                    executables.ffmpeg,
                    rendered.output_path,
                    final_info.duration_seconds,
                    source.events,
                )
            )
        )
        == 3
    )


def test_desktop_controls_complete_real_synthetic_recording(
    tmp_path,
    qtbot,
    record_property,
) -> None:
    executables = _pinned_executables_or_skip()
    doctor = probe_ffmpeg(executables)
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    record_property("ffmpeg_version", doctor.ffmpeg_version)
    record_property("encoder", encoder)
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
    )
    preview = SyntheticPreviewSession(executables)
    window = GazeCutWindow(preview, workflow=workflow)
    qtbot.addWidget(window)
    window.show()

    qtbot.waitUntil(lambda: preview.frames.published_frames >= 1, timeout=8_000)
    window.record_button.click()
    qtbot.waitUntil(
        lambda: "source master is recording" in window.status_label.text(),
        timeout=8_000,
    )
    qtbot.waitUntil(lambda: window.camera_buttons["camera_2"].isEnabled())
    qtbot.wait(400)
    window.camera_buttons["camera_2"].click()
    qtbot.wait(500)
    window.camera_buttons["camera_3"].click()
    qtbot.wait(500)
    window.record_button.click()
    try:
        qtbot.waitUntil(
            # 3ea2a2f retired demo mode and renamed this to "take". This assertion kept
            # waiting for text the application no longer sets, so no timeout could ever
            # have satisfied it; the fail-open bootstrap gate is why that went unseen.
            lambda: window.record_button.text() == "Record another take",
            # cd65a60 raised the grid to 3840x2160 and the rendered cut to 1920x1080, so
            # the render is roughly nine times the pixels this bound was first sized for.
            timeout=60_000,
        )
    except Exception:
        # Only generated test media/logs are inspected. Preserve useful native
        # failure evidence before the hosted runner removes its temporary folder.
        if workflow.current_paths is not None:
            paths = workflow.current_paths
            print(
                "Synthetic source bytes:",
                paths.source_master.stat().st_size if paths.source_master.is_file() else 0,
            )
            if paths.capture_log.is_file():
                print(
                    "Synthetic FFmpeg log tail:",
                    paths.capture_log.read_text(errors="replace")[-12000:],
                )
        print("Synthetic desktop status:", window.status_label.text())
        raise

    assert workflow.current_paths is not None
    assert workflow.current_paths.source_master.is_file()
    assert workflow.current_paths.final_output.is_file()
    assert load_manifest(workflow.current_paths)["state"] == SessionState.COMPLETE.value
    assert [event.reason for event in load_timeline_journal(workflow.current_paths).events] == [
        "session_start",
        "manual",
        "manual",
    ]
    window.close()


def test_pinned_ffmpeg_pause_removes_video_and_audio_from_final(
    tmp_path,
    record_property,
) -> None:
    executables = _pinned_executables_or_skip()
    doctor = probe_ffmpeg(executables)
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    record_property("ffmpeg_version", doctor.ffmpeg_version)
    record_property("encoder", encoder)
    workflow = SyntheticDemoWorkflow(
        executables,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        output_root=tmp_path,
    )

    session = workflow.start_recording()
    try:
        assert session.frames.wait_for_frame(8.0) is not None
        _wait_until(lambda: workflow.director_status is not None, timeout_seconds=5.0)
        time.sleep(0.5)
        workflow.pause_recording()
        time.sleep(0.8)
        paused = workflow.resume_recording()
        time.sleep(0.5)
        source = workflow.finish_source_recording()
    finally:
        if session.is_running:
            session.stop()

    source_hash = _sha256(source.paths.source_master)
    rendered = workflow.render_current()
    source_info = probe_media(executables.ffprobe, source.paths.source_master)
    final_info = probe_media(executables.ffprobe, rendered.output_path)
    manifest = load_manifest(source.paths)

    assert paused.end_ms is not None
    assert paused.end_ms - paused.start_ms >= 500
    assert source_info.has_video and source_info.has_audio
    assert final_info.has_video and final_info.has_audio
    assert final_info.duration_seconds < source_info.duration_seconds - 0.4
    assert final_info.duration_seconds == pytest.approx(
        source_info.duration_seconds - (paused.end_ms - paused.start_ms) / 1000,
        abs=0.5,
    )
    assert manifest["pause_intervals"] == [{"start_ms": paused.start_ms, "end_ms": paused.end_ms}]
    assert manifest["removed_pause_seconds"] == pytest.approx(
        (paused.end_ms - paused.start_ms) / 1000,
        abs=0.01,
    )
    assert _sha256(source.paths.source_master) == source_hash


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

    version = subprocess.run(
        [str(executables.ffmpeg), "-version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.splitlines()[0]
    assert manifest["source_revision"] in version
    return executables


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _sample_hashes(
    ffmpeg: Path,
    media_path: Path,
    duration_seconds: float,
    events: tuple[SwitchEvent, ...],
) -> tuple[str, ...]:
    hashes: list[str] = []
    boundaries = [event.at_ms / 1000 for event in events] + [duration_seconds]
    sample_times = [(start + end) / 2 for start, end in pairwise(boundaries)]
    for sample_time in sample_times:
        result = subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{sample_time:.3f}",
                "-i",
                str(media_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=64:36",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        hashes.append(hashlib.sha256(result.stdout).hexdigest())
    return tuple(hashes)


def _wait_until(predicate, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for the synthetic director state.")
