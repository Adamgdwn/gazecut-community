from __future__ import annotations

import json
import wave
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from gazecut import describe, publishing_review, settings
from gazecut.describe import DescribeError, DescribeResult, PublishingText
from gazecut.ui import describe_dialog


@pytest.fixture
def review(tmp_path):
    video = tmp_path / "October café 東京.mp4"
    video.write_bytes(b"saved video fixture")
    return DescribeResult(
        "Adam Given discusses the utility.",
        "0:00 Adam Given",
        "",
        None,
        captions="1\n00:00:00,000 --> 00:00:01,000\nAdam Given\n\n",
        video_path=video,
        segments=({"start": 0, "end": 1, "text": "Adam Given"},),
    )


def test_reopen_retains_timed_speech_and_edits_without_transcription_or_provider(
    review, monkeypatch
):
    transcribe = Mock(return_value=review)
    monkeypatch.setattr(publishing_review, "describe_video", transcribe)
    first = publishing_review.open_review(review.video_path)
    assert first.segments == review.segments
    assert transcribe.call_args.kwargs["provider"] is None
    edited = first._replace(
        transcript="Adam Goodwin discusses the utility.", description="My draft"
    )
    saved = publishing_review.save_review(edited)
    monkeypatch.setattr(publishing_review, "describe_video", Mock(side_effect=AssertionError))
    monkeypatch.setattr(describe, "_http_post", Mock(side_effect=AssertionError))
    reopened = publishing_review.open_review(review.video_path)
    assert reopened.transcript == edited.transcript
    assert reopened.description == "My draft"
    assert reopened.segments == review.segments
    assert reopened.source_signature == saved.source_signature
    export = review.video_path.with_name(review.video_path.stem + "_describe.txt")
    assert edited.transcript in export.read_text(encoding="utf-8")
    assert review.video_path.read_bytes() == b"saved video fixture"


def test_silent_recording_cannot_save_a_misleading_review_or_send_text(review, monkeypatch):
    video = review.video_path
    export = video.with_name(video.stem + "_describe.txt")
    export.write_text("Preserved earlier notes", encoding="utf-8")

    def extract(ffmpeg, source, destination):
        assert source == video
        with wave.open(str(destination), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16_000)
            stream.writeframes(b"\x01\x00\xff\xff" * 16_000)

    monkeypatch.setattr(describe, "extract_audio_wav", extract)
    monkeypatch.setattr(describe.WhisperTranscriptionEngine, "verify_runtime", lambda self: None)
    decode = Mock(side_effect=AssertionError("Silent audio must not reach the model"))
    send = Mock(side_effect=AssertionError("No private text may be sent"))
    monkeypatch.setattr("whisper.load_model", decode)
    monkeypatch.setattr(describe, "generate_publishing_text", send)

    with pytest.raises(describe.TranscriptionAudioError, match="effectively silent"):
        publishing_review.open_review(video)

    assert not publishing_review._review_path(video).exists()
    assert export.read_text(encoding="utf-8") == "Preserved earlier notes"
    assert video.read_bytes() == b"saved video fixture"
    assert not list(video.parent.glob("*.wav"))
    decode.assert_not_called()
    send.assert_not_called()


def test_changed_video_cannot_reuse_or_overwrite_earlier_review(review):
    saved = publishing_review.save_review(review)
    path = publishing_review._review_path(review.video_path)
    before = path.read_bytes()
    review.video_path.write_bytes(b"different video")
    with pytest.raises(DescribeError, match="does not match"):
        publishing_review.load_review(review.video_path)
    with pytest.raises(DescribeError, match="video changed"):
        publishing_review.save_review(saved._replace(transcript="edits for earlier video"))
    assert path.read_bytes() == before


@pytest.mark.parametrize("corrupt", ["{", '{"version": 500}', "[]"])
def test_invalid_review_is_preserved_without_silent_retranscription(review, monkeypatch, corrupt):
    path = publishing_review._review_path(review.video_path)
    path.write_text(corrupt, encoding="utf-8")
    transcribe = Mock(side_effect=AssertionError)
    monkeypatch.setattr(publishing_review, "describe_video", transcribe)
    with pytest.raises(DescribeError, match="Keep it for recovery"):
        publishing_review.open_review(review.video_path)
    assert path.read_text(encoding="utf-8") == corrupt
    transcribe.assert_not_called()


def test_failed_review_save_preserves_earlier_bytes_and_copies_no_private_error(
    review, monkeypatch
):
    publishing_review.save_review(review)
    path = publishing_review._review_path(review.video_path)
    before = path.read_bytes()

    def denied(*args):
        raise PermissionError("private transcript and path")

    monkeypatch.setattr("os.replace", denied)
    with pytest.raises(DescribeError) as caught:
        publishing_review.save_review(review._replace(transcript="new words"))
    assert "private transcript" not in str(caught.value)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".gazecut-*.tmp"))


def test_export_failure_distinguishes_saved_review_from_kept_text(review, monkeypatch):
    publishing_review.save_review(review)
    export = review.video_path.with_name(review.video_path.stem + "_describe.txt")
    before = export.read_bytes()

    def denied(*args):
        raise PermissionError("private text")

    monkeypatch.setattr(publishing_review, "_save_describe_txt", denied)
    with pytest.raises(DescribeError, match="Review saved, but the text export"):
        publishing_review.save_review(review._replace(transcript="Saved corrections"))
    assert publishing_review.load_review(review.video_path).transcript == "Saved corrections"
    assert export.read_bytes() == before


@pytest.fixture
def dialog(qtbot, review, monkeypatch):
    dialog = describe_dialog.DescribeDialog(
        review,
        session_settings=settings.ApplicationSettings(llm_preset="ollama", llm_model="chosen-chat"),
    )
    dialog._research_checkbox.setChecked(False)
    dialog._dirty = False
    qtbot.addWidget(dialog)
    # Tests intentionally discard any unsaved edits during widget teardown.
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(dialog, "_confirm_replacement", lambda: True)
    dialog.show()
    dialog._connection_checked(
        describe.detect_provider(saved_settings=dialog.session_settings), "Local route selected"
    )
    return dialog


def test_corrected_transcript_drives_generation_and_copy_save_reopen(dialog, qtbot, monkeypatch):
    corrected = "Adam Goodwin discusses the utility."
    calls = []

    def generate(transcript, provider, **kwargs):
        calls.append((transcript, provider.model))
        assert dialog._busy and dialog._transcript_edit.isReadOnly()
        return PublishingText("Reviewed utility discussion", ("Utility discussion",))

    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    dialog._transcript_edit.setPlainText(corrected)
    assert not dialog._save_captions_btn.isEnabled()
    assert not dialog._copy_captions_btn.isEnabled()
    assert "subtitle editor" in dialog._caption_notice_label.text()
    dialog._generate_description()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert calls == [(corrected, "chosen-chat")]
    assert not dialog._transcript_edit.isReadOnly()
    dialog._desc_edit.setPlainText("My edited description")
    dialog._title_edits[0].setText("My edited title")
    dialog._copy_transcript()
    assert QApplication.clipboard().text() == corrected
    dialog._copy_description()
    assert QApplication.clipboard().text() == "My edited description"
    dialog._copy_all()
    assert corrected in QApplication.clipboard().text()
    assert "My edited title" in QApplication.clipboard().text()
    assert "Adam Given discusses" not in QApplication.clipboard().text()
    qtbot.mouseClick(dialog._save_review_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not dialog._busy)
    assert not dialog._dirty
    saved = publishing_review.load_review(dialog._result.video_path)
    assert saved.transcript == corrected
    assert saved.description == "My edited description"
    assert saved.titles == ("My edited title",)
    assert not saved.captions
    assert saved.segments == dialog._result.segments
    assert "chosen-chat" in dialog._model_label.text()
    raw = publishing_review._review_path(saved.video_path).read_text(encoding="utf-8")
    assert "api_key" not in raw and "base_url" not in raw
    assert json.loads(raw)["version"] == 1


@pytest.mark.parametrize("preset", ["auto", "none", "ollama"])
def test_missing_model_keeps_edits_and_sends_nothing(dialog, qtbot, monkeypatch, preset):
    dialog.session_settings = settings.ApplicationSettings(llm_preset=preset)
    request = Mock(side_effect=AssertionError)
    monkeypatch.setattr(describe, "_http_post", request)
    dialog._transcript_edit.setPlainText("Reviewed words")
    dialog._generate_description()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert "settings" in dialog._generation_notice_label.text().lower()
    assert dialog._transcript_edit.toPlainText() == "Reviewed words"
    request.assert_not_called()


@pytest.mark.parametrize("allow", [False, True])
def test_hosted_generation_confirms_reviewed_text_for_every_attempt(
    dialog, qtbot, monkeypatch, allow
):
    dialog.session_settings = settings.ApplicationSettings(
        llm_preset="openai",
        llm_api_key="dummy-selected",  # pragma: allowlist secret
        llm_model="selected-chat",
    )
    generate = Mock(return_value=PublishingText("Draft", ("Title",)))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    for words in ("Reviewed words", "Corrected again"):
        dialog._transcript_edit.setPlainText(words)
        dialog._check_connection()
        qtbot.waitUntil(lambda: not dialog._busy)
        assert describe._OPENAI_URL in dialog._generation_notice_label.text()
        assert dialog._generate_btn.text() == "Send to openai and generate"
        if allow:
            dialog._generate_btn.click()
            qtbot.waitUntil(lambda: not dialog._busy)
    assert generate.call_count == (2 if allow else 0)
    if allow:
        assert generate.call_args.args[0] == "Corrected again"
        assert generate.call_args.kwargs["confirmed_destination"] == describe._OPENAI_URL


def test_generate_failure_keeps_user_description(dialog, qtbot, monkeypatch, caplog):
    monkeypatch.setattr(
        describe,
        "generate_publishing_text",
        Mock(side_effect=DescribeError("Service unavailable. Private transcript detail.")),
    )
    dialog._desc_edit.setPlainText("My draft")
    dialog._generate_description()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._desc_edit.toPlainText() == "My draft"
    assert "Service unavailable" in dialog._generation_notice_label.text()
    assert "Service unavailable" in dialog._activity_label.text()
    assert "Publishing draft failed (DescribeError)" in caplog.text
    assert "Private transcript detail" not in caplog.text


def test_unsaved_close_can_cancel_or_save(dialog, qtbot, monkeypatch):
    dialog._transcript_edit.setPlainText("Correction")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
    dialog.reject()
    assert dialog.isVisible()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Save)
    dialog.reject()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert not dialog.isVisible()
    assert publishing_review.load_review(dialog._result.video_path).transcript == "Correction"


def test_caption_notice_identifies_exact_rejected_cue_without_speech():
    with pytest.raises(DescribeError) as caught:
        describe.generate_srt(
            [
                {"start": 0, "end": 2, "text": "private words"},
                {"start": 1.5, "end": 4, "text": "more private words"},
            ],
            10,
        )
    message = str(caught.value)
    assert "cue 2" in message and "1.500s" in message and "2.000s" in message
    assert "overlaps" in message and "private words" not in message


def test_publishing_rejects_invented_month_and_filters_invented_title_year():
    with pytest.raises(DescribeError, match="month or year"):
        describe._check_publishing_dates(PublishingText("July recap"), "October council recap")
    result = describe._check_publishing_dates(
        PublishingText("Council recap", ("July update", "Council 2027", "Council recap")),
        "October council recap",
    )
    assert result.titles == ("Council recap",)
    assert "Removed" in result.title_notice
    supported = PublishingText("October 2026 recap", ("October 2026 update",))
    assert describe._check_publishing_dates(supported, "Recorded Oct 2026") == supported
