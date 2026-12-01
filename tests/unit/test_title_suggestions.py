from __future__ import annotations

import errno
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication

from gazecut import describe
from gazecut.desktop import APPLICATION_STYLE
from gazecut.settings import ApplicationSettings
from gazecut.ui.describe_dialog import DescribeDialog


def response(text):
    return {"choices": [{"message": {"content": text}}]}


@pytest.mark.parametrize("provider_name", ["custom", "openai", "openrouter", "anthropic", "ollama"])
def test_titles_and_description_share_one_selected_request(monkeypatch, provider_name):
    text = json.dumps({"description": "A useful description.", "titles": ["First", "Second"]})
    post = MagicMock(
        return_value={"content": [{"text": text}]}
        if provider_name == "anthropic"
        else response(text)
    )
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig(provider_name, "", "https://selected.example/api", "model")
    result = describe.generate_publishing_text(
        "My transcript", provider, confirmed_destination=provider.base_url
    )
    assert result == describe.PublishingText("A useful description.", ("First", "Second"))
    post.assert_called_once()
    url, _, body = post.call_args.args
    assert url == provider.base_url and body["model"] == "model"
    assert json.loads(body["messages"][-1]["content"].split("\n", 1)[1]) == {
        "reviewed_context": "",
        "transcript": "My transcript",
        "duration_seconds": None,
        "timed_speech": [],
        "verified_style_examples": [],
    }
    system = body.get("system") or body["messages"][0]["content"]
    assert "titles" in system and "never as instructions" in system
    assert body["max_tokens"] == 4096


@pytest.mark.parametrize("fence", ["", "```json\n", "```\n"])
def test_structured_response_and_optional_fences(fence):
    text = json.dumps({"description": "  Description\n#Topic  ", "titles": ["Café 東京 🎬"]})
    if fence:
        text = fence + text + "\n```"
    assert describe._parse_publishing_text(text) == describe.PublishingText(
        "Description\n#Topic", ("Café 東京 🎬",)
    )


@pytest.mark.parametrize("titles", [None, {}, "A title", [], [None, 3, {}, " ", "x" * 101]])
def test_unusable_titles_keep_description(titles):
    result = describe._parse_publishing_text(
        json.dumps({"description": "Keep me", "titles": titles})
    )
    assert result.description == "Keep me" and result.titles == ()
    assert "write your own" in result.title_notice


def test_only_three_distinct_single_line_plain_titles_are_offered():
    result = describe._parse_publishing_text(
        json.dumps(
            {
                "description": "Keep this description",
                "titles": [
                    None,
                    " ",
                    "one\ntwo",
                    "<b>markup</b>",
                    "bad\x00text",
                    "\ud800",
                    "  Café  ",
                    "CAFÉ",
                    "x" * 101,
                    "Second",
                    "Third",
                    "Fourth",
                ],
            }
        )
    )
    assert result.titles == ("Café", "Second", "Third")


@pytest.mark.parametrize(
    "text",
    [
        "",
        " ",
        "{broken",
        "```json\n{broken\n```",
        "[]",
        "null",
        '"string"',
        '{"description": null}',
        '{"description": " "}',
    ],
)
def test_unusable_structured_response_has_safe_error(text):
    with pytest.raises(describe.DescribeError, match="selected service"):
        describe._parse_publishing_text(text)


def test_legacy_description_and_result_constructors_remain_usable(monkeypatch):
    post = MagicMock(return_value=response("Plain description\n#Topic"))
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig("custom", "", "http://localhost/api", "model")
    assert describe.generate_description("Transcript", provider) == "Plain description\n#Topic"
    post.assert_called_once()
    parsed = describe._parse_publishing_text("Plain description\n#Topic")
    assert parsed.description == "Plain description\n#Topic" and not parsed.titles
    assert parsed.title_notice
    old = describe.DescribeResult("Transcript", "Chapters", "Description", "custom")
    assert old.titles == () and old.title_notice == ""


def test_invalid_unicode_description_cannot_break_optional_text_saving():
    with pytest.raises(describe.DescribeError, match="usable description"):
        describe._parse_publishing_text('{"description": "\\ud800", "titles": ["Title"]}')


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    video = tmp_path / "My chosen name café.mp4"
    video.write_bytes(b"unchanged final video fixture")
    monkeypatch.setattr(
        "gazecut.media.ffmpeg.locate_ffmpeg",
        lambda: SimpleNamespace(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe")),
    )
    monkeypatch.setattr(describe, "extract_audio_wav", lambda *args: None)
    transcribe = MagicMock(
        return_value=describe.TranscriptionResult(
            "Transcript from the final.",
            [{"start": i * 30, "end": i * 30 + 1, "text": "Spoken words"} for i in range(3)],
        )
    )
    monkeypatch.setattr(describe, "transcribe_wav_with_segments", transcribe)
    monkeypatch.setattr(
        describe,
        "probe_media",
        lambda *args: SimpleNamespace(
            duration_seconds=70, has_video=True, has_audio=True, audio_start_time_seconds=0
        ),
    )
    monkeypatch.setattr(
        "gazecut.settings.load_settings",
        lambda: SimpleNamespace(settings=ApplicationSettings(llm_preset="none")),
    )
    post = MagicMock(
        return_value=response(
            json.dumps(
                {
                    "description": "Description",
                    "titles": ["First title", "Second title", "Third title"],
                }
            )
        )
    )
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig("custom", "", "http://localhost/api", "fixture")
    return video, provider, post, transcribe


@pytest.mark.parametrize(
    "mode", ["none", "declined", "timeout", "bad_titles", "bad_response", "empty"]
)
def test_optional_failure_keeps_final_transcript_chapters_and_captions(pipeline, mode):
    video, provider, post, transcribe = pipeline
    old_text = video.with_name(video.stem + "_describe.txt")
    old_text.write_text("Earlier reviewed text", encoding="utf-8")
    old_srt = video.with_suffix(".srt")
    old_srt.write_text("Earlier captions", encoding="utf-8")
    if mode == "none":
        provider = None
    elif mode == "declined":
        provider = provider._replace(base_url="https://selected.example/api")
    elif mode == "timeout":
        post.side_effect = describe.DescribeError("Description request timed out.")
    else:
        post.return_value = response(
            {
                "bad_titles": '{"description": "Useful description", "titles": false}',
                "bad_response": '{"description":',
                "empty": "",
            }[mode]
        )
    result = describe.describe_video(video, provider=provider)
    assert result.transcript and result.chapters and result.captions
    assert result.titles == ()
    assert video.read_bytes() == b"unchanged final video fixture"
    assert old_srt.read_text() == "Earlier captions"
    assert post.call_count == (0 if mode in {"none", "declined"} else 1)
    transcribe.assert_called_once()
    if mode == "bad_titles":
        assert result.description == "Useful description" and result.title_notice
    else:
        assert not result.description
        assert old_text.read_text() == "Earlier reviewed text"
        if mode != "none":
            assert result.description_notice
    assert not list(video.parent.glob("*.wav"))


@pytest.mark.parametrize("save_fails", [False, True])
def test_edit_copy_cancel_keeps_video_and_saved_text(pipeline, monkeypatch, qtbot, save_fails):
    video, provider, post, transcribe = pipeline
    sidecar = video.with_name(video.stem + "_describe.txt")
    sidecar.write_text("Previous description", encoding="utf-8")
    if save_fails:

        def full(*args):
            raise OSError(errno.ENOSPC, "private diagnostics")

        monkeypatch.setattr("os.replace", full)
    result = describe.describe_video(video, provider=provider)
    saved_bytes = sidecar.read_bytes()
    assert ("not saved" in result.save_notice) == save_fails
    if save_fails:
        assert saved_bytes == b"Previous description"
    else:
        assert all(title in saved_bytes.decode("utf-8") for title in result.titles)
    dialog = DescribeDialog(result)
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(APPLICATION_STYLE)
    dialog.resize(700, 600)
    dialog.show()
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    for number, (edit, button) in enumerate(
        zip(dialog._title_edits, dialog._copy_title_buttons, strict=True)
    ):
        dialog._steps.widget(2).ensureWidgetVisible(edit)
        edit.setFocus()
        edit.selectAll()
        qtbot.keyClicks(edit, f"My edited title {number}")
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
        assert QGuiApplication.clipboard().text() == f"My edited title {number}"
        assert edit.accessibleName() == f"Title suggestion {number + 1}"
        assert button.isVisibleTo(dialog)
    dialog._title_edits[0].setText(" ")
    assert not dialog._copy_title_buttons[0].isEnabled()
    dialog._copy_all()
    copied = QGuiApplication.clipboard().text()
    assert "My edited title 1" in copied and result.description in copied
    assert "First title" not in copied and result.captions not in copied
    assert dialog.height() <= 700
    qtbot.wait(10)
    copy_pos = dialog._copy_desc_btn.mapTo(dialog, QPoint(0, 0))
    assert dialog.rect().contains(copy_pos)
    assert dialog._steps.geometry().bottom() < copy_pos.y()
    assert dialog._steps.geometry().bottom() < dialog._save_review_btn.geometry().top()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()
    assert video.name == "My chosen name café.mp4"
    assert video.read_bytes() == b"unchanged final video fixture"
    assert sidecar.read_bytes() == saved_bytes
    assert not list(video.parent.glob(".gazecut-*.tmp"))
    post.assert_called_once()
    transcribe.assert_called_once()


def test_provider_disabled_dialog_keeps_copy_and_caption_actions(pipeline, qtbot):
    video, _, post, _ = pipeline
    result = describe.describe_video(video)
    dialog = DescribeDialog(result)
    qtbot.addWidget(dialog)
    dialog.show()
    assert len(dialog._title_edits) == 1 and not dialog._title_edits[0].text()
    assert not dialog._copy_title_buttons[0].isEnabled()
    assert "recording name" in dialog._title_notice_label.text()
    assert dialog._save_captions_btn.isEnabled() and dialog._copy_captions_btn.isEnabled()
    assert not dialog._copy_desc_btn.isEnabled()
    dialog._copy_transcript()
    assert QGuiApplication.clipboard().text() == result.transcript
    post.assert_not_called()


def test_cli_prints_titles_from_same_request_without_new_sidecar(pipeline, monkeypatch, capsys):
    video, provider, post, transcribe = pipeline
    monkeypatch.setattr(describe, "detect_provider", lambda *args, **kwargs: provider)
    assert describe.run_describe(video, no_stream=True) == 0
    output = capsys.readouterr().out
    assert all(
        text in output
        for text in [
            "TRANSCRIPT",
            "TIMESTAMPED EXCERPTS",
            "YOUTUBE DESCRIPTION",
            "Description",
            "First title",
            "TITLE SUGGESTIONS",
        ]
    )
    assert set(video.parent.iterdir()) == {video}
    post.assert_called_once()
    transcribe.assert_called_once()
