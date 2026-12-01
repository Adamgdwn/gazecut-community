from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut import describe
from gazecut.describe import DescribeResult
from gazecut.media import ffmpeg


def test_sidecar_replacement_failure_preserves_previous_bytes(monkeypatch, tmp_path):
    video = tmp_path / "take.mp4"
    sidecar = tmp_path / "take_describe.txt"
    sidecar.write_bytes(b"Earlier reviewed text")

    def denied(*args):
        raise PermissionError(errno.EACCES, "private path and transcript")

    monkeypatch.setattr("os.replace", denied)
    with pytest.raises(OSError):
        describe._save_describe_txt(video, DescribeResult("New text", "", "", None))
    assert sidecar.read_bytes() == b"Earlier reviewed text"
    assert set(tmp_path.iterdir()) == {sidecar}


@pytest.fixture
def transcribed_video(monkeypatch, tmp_path):
    video = tmp_path / "Séance 東京 🎬.mp4"
    video.write_bytes(b"original video")
    monkeypatch.setattr(
        ffmpeg,
        "locate_ffmpeg",
        lambda: SimpleNamespace(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe")),
    )
    monkeypatch.setattr(describe, "extract_audio_wav", lambda *args: None)
    monkeypatch.setattr(
        describe,
        "transcribe_wav_with_segments",
        lambda *args, **kwargs: (
            "Private transcript café",
            [{"start": i * 30, "end": i * 30 + 1, "text": "Bonjour"} for i in range(3)],
        ),
    )
    monkeypatch.setattr(
        describe,
        "probe_media",
        lambda *args: SimpleNamespace(
            has_video=True, has_audio=True, audio_start_time_seconds=0, duration_seconds=70
        ),
    )
    return video


@pytest.mark.parametrize(
    "error_code, action",
    [(errno.ENOSPC, "space"), (errno.EACCES, "permissions"), (errno.EIO, "drive")],
)
@pytest.mark.parametrize("use_provider", [False, True])
def test_save_failure_returns_generated_text_without_private_diagnostics(
    monkeypatch, transcribed_video, capsys, caplog, error_code, action, use_provider
):
    def full(*args):
        raise OSError(error_code, "private path and transcript")

    monkeypatch.delattr(errno, "EDQUOT", raising=False)
    sidecar = transcribed_video.with_name(transcribed_video.stem + "_describe.txt")
    if use_provider:
        sidecar.write_bytes(b"Previous reviewed description")
    provider = describe.ProviderConfig("ollama", "", "http://localhost:11434/api", "local")
    monkeypatch.setattr(
        describe,
        "generate_publishing_text",
        lambda *args, **kwargs: describe.PublishingText("New description"),
    )
    monkeypatch.setattr("os.replace", full)
    result = describe.describe_video(transcribed_video, provider=provider if use_provider else None)
    assert result.transcript == "Private transcript café"
    assert result.chapters
    assert "not saved" in result.save_notice
    assert action in result.save_notice
    assert "private path" not in result.save_notice
    assert transcribed_video.read_bytes() == b"original video"
    if use_provider:
        assert result.description == "New description"
        assert sidecar.read_bytes() == b"Previous reviewed description"
    else:
        assert not sidecar.exists()
    assert set(transcribed_video.parent.iterdir()) == (
        {transcribed_video, sidecar} if use_provider else {transcribed_video}
    )
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text


def test_complete_sidecar_beside_unicode_video(transcribed_video):
    result = describe.describe_video(transcribed_video)
    assert result.save_notice == "Text saved beside your video."
    sidecar = transcribed_video.with_name(transcribed_video.stem + "_describe.txt")
    text = sidecar.read_text(encoding="utf-8")
    assert result.transcript in text
    assert result.chapters in text
    assert "TRANSCRIPT" in text and "TIMESTAMPED EXCERPTS" in text
    assert transcribed_video.read_bytes() == b"original video"


def test_first_review_keeps_earlier_export_and_reopens_without_transcription(
    transcribed_video, monkeypatch
):
    from gazecut.publishing_review import open_review

    sidecar = transcribed_video.with_name(transcribed_video.stem + "_describe.txt")
    sidecar.write_bytes(b"Earlier reviewed text")
    initial = open_review(transcribed_video)
    assert sidecar.read_bytes() == b"Earlier reviewed text"
    assert initial.segments and initial.transcript
    monkeypatch.setattr(
        describe,
        "transcribe_wav_with_segments",
        lambda *args, **kwargs: pytest.fail("retranscribed"),
    )
    assert open_review(transcribed_video).transcript == initial.transcript
    assert sidecar.read_bytes() == b"Earlier reviewed text"


@pytest.mark.parametrize("save_fails", [False, True])
def test_result_dialog_reports_save_outcome_and_keeps_all_text_copyable(
    qtbot, monkeypatch, transcribed_video, save_fails
):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from gazecut.desktop import APPLICATION_STYLE
    from gazecut.ui.describe_dialog import DescribeDialog

    def denied(*args):
        raise PermissionError(errno.EACCES, "private path")

    if save_fails:
        monkeypatch.setattr("os.replace", denied)
    monkeypatch.setattr(
        describe,
        "generate_publishing_text",
        lambda *args, **kwargs: describe.PublishingText("New description"),
    )
    provider = describe.ProviderConfig("ollama", "", "http://localhost:11434/api", "local")
    result = describe.describe_video(transcribed_video, provider=provider)
    dialog = DescribeDialog(result)
    dialog.setStyleSheet(APPLICATION_STYLE)
    qtbot.addWidget(dialog)
    dialog.show()
    for width in (700, 1000):
        dialog.resize(width, 600)
        QApplication.processEvents()
        notice = dialog._save_notice_label
        assert notice.isVisible()
        assert notice.textFormat() == Qt.TextFormat.PlainText
        assert notice.text() == result.save_notice
        assert notice.height() >= notice.heightForWidth(notice.width())
        assert notice.geometry().bottom() < dialog._steps.geometry().top()
    assert ("not saved" in notice.text()) == save_fails
    assert dialog._desc_edit.toPlainText() == result.description
    assert dialog._copy_desc_btn.isEnabled()
    qtbot.mouseClick(dialog._copy_desc_btn, Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == result.description
    dialog._copy_all()
    copied = QApplication.clipboard().text()
    assert (
        result.transcript in copied and result.chapters in copied and result.description in copied
    )
    assert result.save_notice not in copied
