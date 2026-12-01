from __future__ import annotations

import json
from unittest.mock import Mock

import numpy as np
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from gazecut import describe, publishing_review
from gazecut.describe import DescribeError, DescribeResult, PublishingText, TranscriptionOptions
from gazecut.ui import describe_dialog, transcription_options_dialog


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("options", [None, TranscriptionOptions("en", "Adam Goodwin, Red Deer")])
def test_selected_speech_hints_reach_local_decoder_only(monkeypatch, tmp_path, stream, options):
    monkeypatch.setattr(describe.WhisperTranscriptionEngine, "verify_runtime", lambda self: None)
    monkeypatch.setattr(describe, "_load_transcription_wav", lambda path: np.zeros(16))
    model = Mock()
    model.transcribe.return_value = {"text": "Recognised words", "segments": []}
    load = Mock(return_value=model)
    monkeypatch.setattr("whisper.load_model", load)
    text, segments = describe.transcribe_wav_with_segments(
        tmp_path / "fixture.wav", stream=stream, options=options
    )
    assert text == "Recognised words" and not segments
    assert load.call_args.args == (str(describe.whisper_base_model_path()),)
    kwargs = model.transcribe.call_args.kwargs
    assert kwargs["fp16"] is False
    assert kwargs.get("verbose", False) == stream
    if options:
        assert kwargs["language"] == "en"
        assert kwargs["initial_prompt"] == options.vocabulary
    else:
        assert "language" not in kwargs and "initial_prompt" not in kwargs


@pytest.mark.parametrize(
    "language,vocabulary", [("unknown", ""), ([], ""), ("en", "x" * 1001), (None, "bad\0hint")]
)
def test_bad_speech_inputs_fail_before_model_use(language, vocabulary):
    with pytest.raises(DescribeError):
        TranscriptionOptions(language, vocabulary)


def test_speech_options_dialog_rejects_long_hints_and_saves_chosen_language(qtbot):
    dialog = transcription_options_dialog.TranscriptionOptionsDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.language.setCurrentIndex(dialog.language.findData("en"))
    dialog.vocabulary.setPlainText("x" * 1001)
    assert not dialog.prepare.isEnabled()
    assert "1,000" in dialog.notice.text()
    dialog.vocabulary.setPlainText("Adam Goodwin, Red Deer")
    assert dialog.prepare.isEnabled()
    qtbot.mouseClick(dialog.prepare, Qt.MouseButton.LeftButton)
    assert dialog.options == TranscriptionOptions("en", "Adam Goodwin, Red Deer")
    assert dialog.result() == dialog.DialogCode.Accepted


def test_cancel_speech_preparation_returns_no_options(qtbot, tmp_path):
    QTimer.singleShot(
        0, lambda: qtbot.keyClick(QApplication.activeModalWidget(), Qt.Key.Key_Escape)
    )
    assert transcription_options_dialog.choose_transcription_options(tmp_path / "new.mp4") is None


@pytest.fixture
def review(tmp_path):
    video = tmp_path / "Saved recap.mp4"
    video.write_bytes(b"original media")
    return DescribeResult("Council recap", "", "", None, video_path=video)


def test_legacy_review_defaults_restore_without_retranscribing(review, monkeypatch):
    publishing_review.save_review(review)
    path = publishing_review._review_path(review.video_path)
    payload = json.loads(path.read_text())
    for key in (
        "publishing_context",
        "description_source_hash",
        "transcription_language",
        "transcription_vocabulary",
    ):
        payload["result"].pop(key)
    path.write_text(json.dumps(payload))
    transcribe = Mock(side_effect=AssertionError)
    monkeypatch.setattr(publishing_review, "describe_video", transcribe)
    reopened = publishing_review.open_review(
        review.video_path, speech_options=TranscriptionOptions("fr", "New hint")
    )
    assert reopened.transcript == review.transcript
    assert reopened.transcription_language == "auto"
    assert reopened.transcription_vocabulary == reopened.publishing_context == ""
    transcribe.assert_not_called()


def test_existing_review_uses_reopen_notice_instead_of_new_speech_options(review, monkeypatch):
    publishing_review.save_review(review)
    monkeypatch.setattr(describe_dialog, "confirm_transcript_review", lambda parent: True)
    monkeypatch.setattr(
        transcription_options_dialog.TranscriptionOptionsDialog,
        "exec",
        Mock(side_effect=AssertionError),
    )
    assert (
        transcription_options_dialog.choose_transcription_options(review.video_path)
        == TranscriptionOptions()
    )


def test_older_draft_without_provenance_needs_review_after_open(review, qtbot):
    publishing_review.save_review(review._replace(description="Earlier description"))
    reopened = publishing_review.open_review(review.video_path)
    dialog = describe_dialog.DescribeDialog(reopened)
    qtbot.addWidget(dialog)
    assert "source inputs were not saved" in dialog._draft_notice_label.text()
    assert dialog._checked_btn.isEnabled()


def test_first_review_passes_options_and_persists_local_hints(review, monkeypatch):
    options = TranscriptionOptions("en", "Private spelling hint")
    transcribe = Mock(
        return_value=review._replace(
            transcription_language="en", transcription_vocabulary=options.vocabulary
        )
    )
    monkeypatch.setattr(publishing_review, "describe_video", transcribe)
    publishing_review.open_review(review.video_path, speech_options=options)
    assert transcribe.call_args.kwargs["speech_options"] == options
    reopened = publishing_review.load_review(review.video_path)
    assert reopened.transcription_language == "en"
    assert reopened.transcription_vocabulary == options.vocabulary


@pytest.mark.parametrize("provider_name", ["ollama", "custom", "openai", "openrouter", "anthropic"])
def test_reviewed_context_is_in_same_consented_request_and_supports_date(
    monkeypatch, provider_name
):
    text = json.dumps({"description": "October 2026 council recap", "titles": ["October 2026"]})
    response = (
        {"content": [{"text": text}]}
        if provider_name == "anthropic"
        else {"choices": [{"message": {"content": text}}]}
    )
    post = Mock(return_value=response)
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig(provider_name, "", "https://selected.example/api", "model")
    context = "Recorded October 13, 2026. Speaker: Adam Goodwin."
    with pytest.raises(DescribeError, match="confirm"):
        describe.generate_publishing_text("Council recap", provider, context=context)
    post.assert_not_called()
    result = describe.generate_publishing_text(
        "Council recap", provider, context=context, confirmed_destination=provider.base_url
    )
    assert result.titles == ("October 2026",)
    post.assert_called_once()
    source = json.loads(post.call_args.args[2]["messages"][-1]["content"].split("\n", 1)[1])
    assert source == {
        "reviewed_context": context,
        "transcript": "Council recap",
        "duration_seconds": None,
        "timed_speech": [],
        "verified_style_examples": [],
    }


@pytest.mark.parametrize("context", ["x" * 4001, "bad\x00context"])
def test_invalid_context_cannot_send_or_replace_saved_review(review, monkeypatch, context):
    publishing_review.save_review(review)
    path = publishing_review._review_path(review.video_path)
    before = path.read_bytes()
    post = Mock(side_effect=AssertionError)
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig("ollama", "", "http://localhost/api", "model")
    with pytest.raises(DescribeError, match="4,000"):
        describe.generate_publishing_text("Transcript", provider, context=context)
    with pytest.raises(DescribeError, match="4,000"):
        publishing_review.save_review(review._replace(publishing_context=context))
    assert path.read_bytes() == before
    post.assert_not_called()


@pytest.fixture
def dialog(qtbot, review, monkeypatch):
    widget = describe_dialog.DescribeDialog(review)
    widget._research_checkbox.setChecked(False)
    widget._dirty = False
    qtbot.addWidget(widget)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    widget.show()
    return widget


def test_stale_draft_survives_save_reopen_and_explicit_review(dialog, qtbot):
    dialog._description_generated(
        dialog._result._replace(
            description="Earlier description",
            titles=("Earlier title",),
            description_source_hash=describe.publishing_source_hash(dialog._result.transcript, ""),
        ),
        "",
    )
    dialog._context_edit.setPlainText("October 13, 2026")
    assert "earlier inputs" in dialog._draft_notice_label.text()
    dialog._save_review()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert "earlier inputs" in dialog._draft_notice_label.text()
    reopened = publishing_review.load_review(dialog._result.video_path)
    assert describe.publishing_draft_notice(reopened)
    reopened_dialog = describe_dialog.DescribeDialog(reopened)
    qtbot.addWidget(reopened_dialog)
    assert "earlier inputs" in reopened_dialog._draft_notice_label.text()
    dialog._copy_all()
    assert "earlier inputs" in QApplication.clipboard().text()
    export = reopened.video_path.with_name(reopened.video_path.stem + "_describe.txt")
    assert "earlier inputs" in export.read_text()
    dialog._desc_edit.setPlainText("Updated October recap")
    dialog._confirm_draft_checked()
    assert not dialog._draft_notice_label.text()
    dialog._save_review()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert not describe.publishing_draft_notice(publishing_review.load_review(reopened.video_path))
    dialog._transcript_edit.setPlainText("Another transcript correction")
    assert "earlier inputs" in dialog._draft_notice_label.text()


def test_manual_title_is_available_without_provider_and_round_trips(dialog, qtbot):
    dialog._title_edits[0].setText("My council recap")
    qtbot.mouseClick(dialog._copy_title_buttons[0], Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == "My council recap"
    dialog._save_review()
    qtbot.waitUntil(lambda: not dialog._busy)
    saved = publishing_review.load_review(dialog._result.video_path)
    assert saved.titles == ("My council recap",)
    assert saved.video_path.read_bytes() == b"original media"


def test_replacement_defaults_cancel_before_any_provider_work(dialog, qtbot, monkeypatch):
    dialog._connection_checked(
        describe.ProviderConfig(
            "ollama", "ollama", "http://localhost:11434/v1/chat/completions", "m"
        ),
        "Selected local route",
    )
    dialog._desc_edit.setPlainText("Keep my draft")
    resolve = Mock(side_effect=AssertionError)
    monkeypatch.setattr("gazecut.settings.resolve_llm_settings", resolve)

    def cancel():
        modal = QApplication.activeModalWidget()
        try:
            # macOS clears QMessageBox window titles when showing the dialog.
            assert "replace" in modal.text().casefold()
            assert modal.defaultButton() is modal.button(QMessageBox.StandardButton.Cancel)
        finally:
            qtbot.keyClick(modal, Qt.Key.Key_Escape)

    QTimer.singleShot(0, cancel)
    dialog._generate_description()
    assert dialog._desc_edit.toPlainText() == "Keep my draft"
    assert not dialog._busy
    resolve.assert_not_called()


def test_confirmed_generation_uses_current_context_and_records_basis(dialog, qtbot, monkeypatch):
    from gazecut.settings import ApplicationSettings

    dialog.session_settings = ApplicationSettings(llm_preset="ollama", llm_model="chosen-chat")
    dialog._context_edit.setPlainText("Recorded October 13, 2026")
    dialog._check_connection()
    qtbot.waitUntil(lambda: not dialog._busy)
    generate = Mock(return_value=PublishingText("October recap", ("October recap",)))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    dialog._generate_description()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert generate.call_args.kwargs["context"] == dialog._context_edit.toPlainText()
    assert not dialog._draft_notice_label.text()
    assert dialog._result.description_source_hash == describe.publishing_source_hash(
        dialog._transcript_edit.toPlainText(), dialog._context_edit.toPlainText()
    )
