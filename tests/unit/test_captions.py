from __future__ import annotations

import errno
import math
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication

from gazecut import application_directories as storage
from gazecut import describe
from gazecut.cli import main
from gazecut.settings import ApplicationSettings
from gazecut.ui.describe_dialog import DescribeDialog


def test_srt_rounding_hours_unicode_and_blank_lines() -> None:
    captions = describe.generate_srt(
        [
            {"start": 0, "end": 1, "text": "  "},
            {"start": 1.2346, "end": 2.9996, "text": "Café\n\n東京 🎬"},
            {"start": 3599.9996, "end": 3601.1239, "text": "Last --> line"},
        ],
        3601.1239,
    )
    assert captions == (
        "1\n00:00:01,235 --> 00:00:03,000\nCafé 東京 🎬\n\n"
        "2\n01:00:00,000 --> 01:00:01,123\nLast -> line\n\n"
    )
    assert describe.generate_srt([], 2) == ""


@pytest.mark.parametrize(
    "segment",
    [
        {},
        None,
        {"start": -1, "end": 2, "text": "bad"},
        {"start": 2, "end": 1, "text": "bad"},
        {"start": 2, "end": 2, "text": "bad"},
        {"start": 10, "end": 11, "text": "starts after the final"},
        {"start": math.nan, "end": 2, "text": "bad"},
        {"start": 0, "end": math.inf, "text": "bad"},
        {"start": "0", "end": 2, "text": "bad"},
        {"start": True, "end": 2, "text": "bad"},
        {"start": 0, "end": 2, "text": None},
        {"start": 0, "end": 2, "text": "bad\x00text"},
        {"start": 0, "end": 0.0001, "text": "unrepresentable"},
        {"start": 10**400, "end": 10**401, "text": "overflow"},
    ],
)
def test_invalid_caption_cue_is_rejected(segment) -> None:
    with pytest.raises(describe.DescribeError, match="Caption cue 1 rejected"):
        describe.generate_srt([segment], 10)


@pytest.mark.parametrize("duration", [0, -1, math.nan, math.inf, 1e308])
def test_invalid_final_duration_is_rejected(duration) -> None:
    with pytest.raises(describe.DescribeError, match="duration"):
        describe.generate_srt([], duration)


def test_final_cue_running_past_the_video_ends_with_it() -> None:
    # Whisper often times the last words past the end of the audio.
    segments = [
        {"start": 0, "end": 2, "text": "first"},
        {"start": 8.5, "end": 16.3, "text": "goodbye"},
    ]
    captions = describe.generate_srt(segments, 10)
    assert captions.endswith("2\n00:00:08,500 --> 00:00:10,000\ngoodbye\n\n")
    assert segments[-1]["end"] == 16.3


def test_only_the_final_cue_may_run_past_the_video() -> None:
    with pytest.raises(describe.DescribeError, match="Caption cue 1 rejected"):
        describe.generate_srt(
            [{"start": 0, "end": 11, "text": "early"}, {"start": 11, "end": 12, "text": "late"}],
            10,
        )


def test_overlapping_and_reversed_cues_are_not_silently_retimed() -> None:
    with pytest.raises(describe.DescribeError):
        describe.generate_srt(
            [{"start": 2, "end": 4, "text": "first"}, {"start": 3, "end": 5, "text": "next"}],
            10,
        )


@pytest.fixture
def local_pipeline(monkeypatch, tmp_path):
    video = tmp_path / "Final café 東京.mp4"
    video.write_bytes(b"retained final fixture")
    calls = []
    segments = [{"start": 0.2, "end": 1.8, "text": "Local speech."}]

    class Engine:
        def transcribe(self, wav_path, model_reference=None, *, stream=True, progress=None):
            calls.append(wav_path)
            return describe.TranscriptionResult("Local speech.", segments)

    monkeypatch.setattr(describe, "default_transcription_engine", Engine)
    monkeypatch.setattr(describe, "extract_audio_wav", lambda ffmpeg, mp4, wav: calls.append(mp4))
    monkeypatch.setattr(
        describe,
        "probe_media",
        lambda *args: SimpleNamespace(
            duration_seconds=2,
            has_video=True,
            has_audio=True,
            audio_start_time_seconds=0,
            video_start_time_seconds=0,
        ),
    )
    monkeypatch.setattr(
        "gazecut.media.ffmpeg.locate_ffmpeg",
        lambda: SimpleNamespace(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe")),
    )
    monkeypatch.setattr(
        "gazecut.settings.load_settings",
        lambda: SimpleNamespace(settings=ApplicationSettings(llm_preset="none")),
    )
    return video, calls, segments


def test_describe_reuses_final_transcription_and_captions_survive_provider_failure(
    local_pipeline, monkeypatch
):
    video, calls, _ = local_pipeline

    def fail(*args, **kwargs):
        raise describe.DescribeError("Description service unavailable.")

    monkeypatch.setattr(describe, "generate_publishing_text", fail)
    result = describe.describe_video(video, provider=describe.ProviderConfig("test", "", "", ""))
    assert len(calls) == 2 and calls[0] == video
    assert not calls[1].exists()  # Extracted audio is removed.
    assert result.captions.startswith("1\n00:00:00,200 --> 00:00:01,800")
    assert result.transcript == "Local speech."
    assert "unavailable" in result.description_notice
    assert result.video_path == video
    assert not video.with_suffix(".srt").exists()  # Explicit save only.
    output = describe.save_srt(video, result.captions)
    assert output.read_bytes() == result.captions.encode("utf-8")
    assert video.read_bytes() == b"retained final fixture"
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with pytest.raises(describe.DescribeError, match="already exists"):
        describe.save_srt(video, "replacement")
    assert output.read_bytes() == result.captions.encode("utf-8")


@pytest.mark.parametrize("bad", [False, True])
def test_silent_or_invalid_transcription_keeps_text_without_caption_success(local_pipeline, bad):
    video, _, segments = local_pipeline
    segments.clear()
    if bad:
        segments.append({"start": math.nan, "end": 1, "text": "Bad timing"})
    result = describe.describe_video(video)
    assert not result.captions
    assert ("invalid" if bad else "No captioned speech") in result.caption_notice
    assert result.transcript == "Local speech."
    assert not video.with_suffix(".srt").exists()


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC, errno.EIO])
def test_caption_failed_atomic_save_then_retry(local_pipeline, monkeypatch, failure):
    video, _, _ = local_pipeline
    captions = describe.describe_video(video).captions
    real_replace = storage.os.replace

    def fail(*args):
        raise OSError(failure, "controlled failure")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(describe.DescribeError, match="not saved"):
        describe.save_srt(video, captions)
    assert not video.with_suffix(".srt").exists()
    assert not list(video.parent.glob(".gazecut-*.tmp"))
    assert video.read_bytes() == b"retained final fixture"
    monkeypatch.setattr(storage.os, "replace", real_replace)
    assert describe.save_srt(video, captions).read_text() == captions


@pytest.mark.parametrize("srt", [False, True])
def test_cli_export_is_opt_in_and_preserves_stdout(local_pipeline, capsys, srt):
    video, calls, _ = local_pipeline
    args = ["describe", str(video), "--provider", "none", "--no-stream"]
    assert main(args + (["--srt"] if srt else [])) == 0
    output = capsys.readouterr()
    assert "Local speech." in output.out and "TRANSCRIPT" in output.out
    assert video.with_suffix(".srt").exists() == srt
    assert len(calls) == 2
    if srt:
        assert "Captions saved:" in output.err
        assert main([*args, "--srt"]) == 1
        assert "already exists" in capsys.readouterr().err


def test_cli_bad_timing_and_silence_have_honest_status(local_pipeline, capsys):
    video, _, segments = local_pipeline
    args = ["describe", str(video), "--provider", "none", "--srt"]
    segments[0]["start"] = 2.0  # after its own end
    assert main(args) == 1
    assert "Captions unavailable" in capsys.readouterr().err
    segments.clear()
    assert main(args) == 0
    assert "No captioned speech" in capsys.readouterr().err
    assert not video.with_suffix(".srt").exists()


def test_caption_dialog_pending_failure_retry_and_copy(local_pipeline, qtbot, monkeypatch):
    video, calls, _ = local_pipeline
    result = describe.describe_video(video)
    dialog = DescribeDialog(result)
    qtbot.addWidget(dialog)
    dialog.show()
    gate = threading.Event()
    attempts = []
    real_save = describe.save_srt

    def save(path, captions):
        attempts.append(path)
        if len(attempts) == 1:
            assert gate.wait(3)
            raise describe.DescribeError("Free some space on the output drive.")
        return real_save(path, captions)

    monkeypatch.setattr("gazecut.ui.describe_dialog.save_srt", save)
    try:
        dialog._save_captions_btn.click()
        qtbot.waitUntil(lambda: bool(attempts))
        dialog._save_captions()
        dialog.close()
        qtbot.keyClick(dialog, Qt.Key.Key_Escape)
        assert dialog.isVisible() and not dialog._save_captions_btn.isEnabled()
        gate.set()
        qtbot.waitUntil(lambda: not dialog._caption_busy)
        assert dialog._save_captions_btn.isEnabled()
        assert "Free some space" in dialog._caption_notice_label.text()
        dialog._save_captions_btn.click()
        qtbot.waitUntil(lambda: not dialog._caption_busy)
        assert not dialog._save_captions_btn.isEnabled()
        assert "Captions saved beside your video:" in dialog._caption_notice_label.text()
        assert attempts == [video, video] and len(calls) == 2
        dialog._copy_captions_btn.click()
        assert QGuiApplication.clipboard().text() == result.captions
    finally:
        gate.set()
        if dialog._caption_worker:
            dialog._caption_worker.join(3)
        qtbot.waitUntil(lambda: not dialog._caption_busy)
        dialog.close()


def test_caption_dialog_empty_state_keeps_transcript(local_pipeline, qtbot):
    video, _, segments = local_pipeline
    segments.clear()
    result = describe.describe_video(video)
    dialog = DescribeDialog(result)
    qtbot.addWidget(dialog)
    assert not dialog._save_captions_btn.isEnabled()
    assert not dialog._copy_captions_btn.isEnabled()
    assert "No captioned speech" in dialog._caption_notice_label.text()
    dialog._copy_transcript()
    assert QGuiApplication.clipboard().text() == result.transcript


@pytest.mark.parametrize("start", [None, 0.5, -0.5])
def test_nonzero_or_unknown_media_start_cannot_offer_shifted_captions(
    local_pipeline, monkeypatch, start
):
    video, _, segments = local_pipeline
    monkeypatch.setattr(
        describe,
        "probe_media",
        lambda *args: SimpleNamespace(
            duration_seconds=2,
            has_video=True,
            has_audio=True,
            audio_start_time_seconds=start,
            video_start_time_seconds=0,
        ),
    )
    result = describe.prepare_captions(video, segments, Path("ffprobe"))
    assert result.failed and not result.text and "aligned" in result.notice


def test_caption_probe_failure_is_not_reported_as_silence(local_pipeline, monkeypatch, capsys):
    video, _, segments = local_pipeline
    segments.clear()

    def fail(*args):
        raise describe.MediaProbeError("controlled unavailable drive")

    monkeypatch.setattr(describe, "probe_media", fail)
    assert main(["describe", str(video), "--srt", "--provider", "none"]) == 1
    assert "Captions unavailable" in capsys.readouterr().err


def test_long_caption_notice_remains_readable_at_compact_size(local_pipeline, qtbot):
    from gazecut.desktop import APPLICATION_STYLE

    video, _, _ = local_pipeline
    result = describe.describe_video(video)
    dialog = DescribeDialog(
        result._replace(caption_notice="Saved: " + "Long folder café 東京/" * 12)
    )
    dialog.setStyleSheet(APPLICATION_STYLE)
    qtbot.addWidget(dialog)
    dialog.resize(700, 600)
    dialog.show()
    dialog._caption_details_toggle.setChecked(True)
    qtbot.wait(10)
    label = dialog._caption_notice_label
    qtbot.waitUntil(lambda: label.height() >= label.heightForWidth(label.width()))
    assert dialog.height() <= 700
    assert label.geometry().bottom() < dialog._save_captions_btn.geometry().top()
    scroll = dialog._steps.widget(0)
    scroll.ensureWidgetVisible(dialog._save_captions_btn)
    qtbot.wait(10)
    assert (
        scroll.viewport()
        .rect()
        .contains(dialog._save_captions_btn.mapTo(scroll.viewport(), QPoint(0, 0)))
    )
    assert dialog._steps.geometry().bottom() < dialog._save_review_btn.geometry().top()


def test_first_video_frame_delay_keeps_audio_caption_clock(local_pipeline, monkeypatch):
    video, _, segments = local_pipeline
    monkeypatch.setattr(
        describe,
        "probe_media",
        lambda *args: SimpleNamespace(
            duration_seconds=2,
            has_video=True,
            has_audio=True,
            audio_start_time_seconds=0,
            video_start_time_seconds=0.021029,
        ),
    )
    result = describe.prepare_captions(video, segments, Path("ffprobe"))
    assert not result.failed
    assert "00:00:00,200 --> 00:00:01,800" in result.text
