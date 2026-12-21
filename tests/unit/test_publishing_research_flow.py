from __future__ import annotations

import io
import json
import threading
from itertools import pairwise
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from gazecut import describe, publishing_research, publishing_review, subscriptions
from gazecut.describe import DescribeResult, PublishingText
from gazecut.settings import ApplicationSettings
from gazecut.ui.describe_dialog import DescribeDialog


@pytest.fixture
def timed_review(tmp_path):
    path = tmp_path / "Camera setup.mp4"
    path.write_bytes(b"unchanged original video")
    segments = tuple(
        {"start": n * 20.0, "end": n * 20.0 + 18, "text": text}
        for n, text in enumerate(
            (
                "Choose a camera.",
                "Place the light.",
                "Select a microphone.",
                "Check the sound.",
                "Save your recording.",
            )
        )
    )
    return DescribeResult(
        " ".join(s["text"] for s in segments),
        "00:00 sentence fragment",
        "",
        None,
        video_path=path,
        segments=segments,
        video_duration_seconds=100,
        captions="original captions",
        caption_notice="Captions available.",
    )


@pytest.fixture
def complete_text():
    chapters = (
        "00:00 Choose camera and lighting\n00:40 Set up your microphone\n01:20 Save your recording"
    )
    sources = tuple(
        {
            "url": f"https://www.youtube.com/watch?v={letter * 11}",
            "title": f"Camera tutorial {letter}",
            "channel": "Example channel",
            "views": 1000 * (3 - index),
            "published_at": "2025-01-01",
            "checked_at": "2026-10-27T03:30:00+00:00",
        }
        for index, letter in enumerate("ABC")
    )
    return PublishingText(
        "Set up camera and sound. Check the recording before upload.\n\nIn this video:\n"
        "• Choose a camera\n• Check your microphone\n\nChapters:\n"
        + chapters
        + "\n\n#CameraSetup #Microphone #YouTube",
        ("Camera and microphone setup",),
        "",
        chapters,
        "Topic chapters use recorded speech boundaries. Check them against your video.",
        sources,
        "Three verified public examples. Highest visible views in this sample, "
        "not a global ranking.",
        "A direct opening and scannable steps adapt the examples' structure.",
        "youtube-package-2026-10-26",
    )


def open_review(qtbot, monkeypatch, timed_review):
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda _: True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Discard)
    dialog = DescribeDialog(
        timed_review, session_settings=ApplicationSettings(llm_preset="chatgpt_subscription")
    )
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def test_transcript_is_readable_and_old_excerpt_noise_is_not_presented_as_chapters(
    qtbot, monkeypatch, timed_review
):
    dialog = open_review(qtbot, monkeypatch, timed_review)
    assert "\n\n" in dialog._transcript_edit.toPlainText()
    assert dialog._edited_result().transcript == timed_review.transcript
    assert dialog._edited_result().captions == timed_review.captions
    assert dialog._facts_panel.isHidden()
    assert dialog._caption_details.isHidden()
    assert dialog._chapters_edit.isHidden()
    assert "sentence fragment" not in dialog._transcript_edit.toPlainText()
    dialog._transcript_edit.setPlainText("Corrected names and terms.")
    assert not dialog._edited_result().captions
    assert "cannot safely realign captions" in dialog._edited_result().caption_notice
    dialog.close()


def test_researched_package_runs_only_after_public_topic_and_explicit_send(
    qtbot, monkeypatch, timed_review, complete_text
):
    generate = Mock(return_value=complete_text)
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    dialog = open_review(qtbot, monkeypatch, timed_review)
    assert dialog._research_checkbox.isChecked()
    dialog._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not dialog._busy)
    assert "Research is ON" in dialog._generation_notice_label.text()
    assert "same selected AI only for drafting" in dialog._generation_notice_label.text()
    dialog._generate_description()
    generate.assert_not_called()
    assert "public video topic" in dialog._generation_notice_label.text()
    assert "public video topic" in dialog._activity_label.text()
    dialog._research_topic.setText("camera and microphone setup")
    generate.assert_not_called()
    qtbot.mouseClick(dialog._generate_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not dialog._busy)
    assert generate.call_count == 1
    assert generate.call_args.kwargs["research_topic"] == "camera and microphone setup"
    assert generate.call_args.kwargs["segments"] == timed_review.segments
    assert generate.call_args.kwargs["duration_seconds"] == 100
    assert generate.call_args.kwargs["complete_package"] is True
    assert dialog._steps.currentIndex() == 2
    assert dialog._chapters_edit.toPlainText() == complete_text.chapters
    assert dialog._chapters_edit.isReadOnly()
    assert "3 videos" in dialog._research_evidence_toggle.text()
    assert "3,000 views" in dialog._research_evidence.toPlainText()
    dialog._copy_description()
    assert QApplication.clipboard().text() == complete_text.description
    dialog._copy_chapters()
    assert QApplication.clipboard().text() == complete_text.chapters
    dialog._save_review()
    qtbot.waitUntil(lambda: not dialog._busy)
    saved = publishing_review.load_review(timed_review.video_path)
    assert saved.chapter_kind == "topics"
    assert saved.research_sources == complete_text.research_sources
    assert saved.video_duration_seconds == 100
    assert saved.research_topic == "camera and microphone setup"
    assert saved.description == complete_text.description
    assert saved.publishing_prompt_version == complete_text.prompt_version
    assert timed_review.video_path.read_bytes() == b"unchanged original video"
    reopened = DescribeDialog(saved)
    qtbot.addWidget(reopened)
    assert reopened._description_chapters() == saved.chapters
    assert reopened._research_topic.text() == saved.research_topic
    dialog.close()


def test_missing_transcript_is_explained_in_visible_activity_area(qtbot, monkeypatch, timed_review):
    generate = Mock()
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    dialog = open_review(qtbot, monkeypatch, timed_review)
    dialog._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not dialog._busy)
    dialog._research_topic.setText("camera and microphone setup")
    dialog._transcript_edit.clear()

    dialog._generate_btn.click()

    generate.assert_not_called()
    assert "enter a transcript" in dialog._activity_label.text()
    dialog._dirty = False
    dialog.close()


def test_research_with_no_public_examples_stops_and_suggests_broader_topic(monkeypatch):
    search = Mock(return_value='{"candidates": []}')
    monkeypatch.setattr(subscriptions, "generate_subscription_text", search)

    with pytest.raises(publishing_research.ResearchError, match="broader public topic"):
        publishing_research.research_video_styles(
            "chatgpt_subscription", "gpt-6-sol", "A very specific public topic"
        )

    assert search.call_count == 1
    assert search.call_args.kwargs["web_research"] is True


def _reference(url: str, views: int) -> publishing_research.VideoReference:
    return publishing_research.VideoReference(
        url, f"Video {views}", "Channel", views, "2025-01-01", "2026-12-20T00:00:00+00:00", "d"
    )


# Shape of a real Claude web-search reply (2026-12-20): valid JSON followed by a
# "Sources:" list that the web search tool asks the model to add.
CLAUDE_REPLY_WITH_SOURCES = (
    '{"candidates": ["https://www.youtube.com/watch?v=AAAAAAAAAAA", '
    '"https://www.youtube.com/watch?v=BBBBBBBBBBB", '
    '"https://www.youtube.com/watch?v=CCCCCCCCCCC", '
    '"https://www.youtube.com/watch?v=DDDDDDDDDDD"]}\n\nSources:\n'
    "- [Cybersecurity Basics](https://www.youtube.com/watch?v=AAAAAAAAAAA)\n"
    "- [Small Business Security](https://www.youtube.com/watch?v=BBBBBBBBBBB)"
)


@pytest.mark.parametrize(
    "reply",
    [
        CLAUDE_REPLY_WITH_SOURCES,
        "```json\n" + CLAUDE_REPLY_WITH_SOURCES.split("\n\n")[0] + "\n```",
        "Here are the videos: " + CLAUDE_REPLY_WITH_SOURCES,
    ],
)
def test_research_reads_candidates_when_the_reply_adds_prose(monkeypatch, reply):
    monkeypatch.setattr(subscriptions, "generate_subscription_text", Mock(return_value=reply))
    fetched = []

    def fetch(url, cancel=None):
        fetched.append(url)
        return _reference(url, 100 * len(fetched))

    monkeypatch.setattr(publishing_research, "fetch_video_reference", fetch)

    bundle = publishing_research.research_video_styles(
        "claude_subscription", "sonnet", "cybersecurity basics for small businesses"
    )

    assert len(fetched) == 4
    assert [v.views for v in bundle.videos] == [400, 300, 200]


def test_research_skips_non_watch_entries_and_tolerates_one_unverifiable_page(monkeypatch):
    reply = json.dumps(
        {
            "candidates": [
                "https://www.youtube.com/shorts/AAAAAAAAAAA",
                "https://www.youtube.com/@somechannel",
                *(f"https://www.youtube.com/watch?v={c * 11}" for c in "BCDE"),
                *(f"https://www.youtube.com/watch?v={c * 11}" for c in "FGH"),
            ]
        }
    )
    monkeypatch.setattr(subscriptions, "generate_subscription_text", Mock(return_value=reply))
    fetched = []

    def fetch(url, cancel=None):
        fetched.append(url)
        if url.endswith("B" * 11):
            raise publishing_research.ResearchError("no checkable description")
        return _reference(url, len(fetched))

    monkeypatch.setattr(publishing_research, "fetch_video_reference", fetch)

    bundle = publishing_research.research_video_styles(
        "chatgpt_subscription", "gpt-6-sol", "cybersecurity"
    )

    assert not any("shorts" in url or "@" in url for url in fetched)
    assert len(fetched) == publishing_research.MAX_CANDIDATES
    assert len(bundle.videos) == 3


def test_unreadable_research_reply_does_not_blame_the_topic(monkeypatch):
    monkeypatch.setattr(
        subscriptions, "generate_subscription_text", Mock(return_value="I could not search.")
    )
    with pytest.raises(publishing_research.ResearchError) as raised:
        publishing_research.research_video_styles("claude_subscription", "sonnet", "cybersecurity")
    assert "could not be read" in str(raised.value)
    assert "broader" not in str(raised.value)


def test_verification_shortfall_reports_counts(monkeypatch):
    reply = json.dumps(
        {"candidates": [f"https://www.youtube.com/watch?v={c * 11}" for c in "ABCD"]}
    )
    monkeypatch.setattr(subscriptions, "generate_subscription_text", Mock(return_value=reply))

    def fetch(url, cancel=None):
        if url.endswith(("A" * 11, "B" * 11)):
            raise publishing_research.ResearchError("no checkable description")
        return _reference(url, 1)

    monkeypatch.setattr(publishing_research, "fetch_video_reference", fetch)
    with pytest.raises(
        publishing_research.ResearchError, match="found 4 related videos, but only 2"
    ):
        publishing_research.research_video_styles("claude_subscription", "sonnet", "cybersecurity")


@pytest.mark.parametrize(
    ("stderr", "events", "category"),
    [
        ("error: unexpected argument '--disable' found", [], "helper version"),
        ("You've hit your usage limit. Try again later.", [], "usage limit"),
        ("Not logged in. Please run /login", [], "sign-in"),
        ("", [{"type": "result", "is_error": True, "result": "Invalid model: sonnet-x"}], "model"),
        ("", [{"type": "turn.failed", "error": {"message": "stream error: network"}}], "network"),
        ("", [], "unspecified"),
    ],
)
def test_component_failures_are_classified_without_keeping_their_text(stderr, events, category):
    output = "\n".join(map(json.dumps, events))
    assert subscriptions.failure_category(output, stderr) == category


def test_ordinary_research_results_never_drive_the_failure_category():
    # A cybersecurity search result naturally mentions authentication and rate limits.
    output = json.dumps(
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "authentication 401"}]},
        }
    )
    assert subscriptions.failure_category(output, "") == "unspecified"


@pytest.mark.parametrize("preset", ["chatgpt_subscription", "claude_subscription"])
def test_failed_research_message_names_the_reason(monkeypatch, preset):
    from pathlib import Path

    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda _: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: True)
    monkeypatch.setattr(
        subscriptions, "_run", Mock(return_value=(1, "", "You've hit your usage limit"))
    )
    with pytest.raises(subscriptions.SubscriptionError, match="usage limit"):
        subscriptions.generate_subscription_text(
            preset, "chosen", "rules", "public topic", web_research=True
        )
    with pytest.raises(subscriptions.SubscriptionError, match="usage limit"):
        subscriptions.generate_subscription_text(preset, "chosen", "rules", "reviewed text")


def test_cancel_discards_a_late_generation_result_and_keeps_prior_draft(
    qtbot, monkeypatch, timed_review, complete_text
):
    entered = threading.Event()

    def generate(*args, cancel, **kwargs):
        entered.set()
        assert cancel.wait(3)
        return complete_text

    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    timed_review = timed_review._replace(description="Earlier draft", titles=("Earlier title",))
    dialog = open_review(qtbot, monkeypatch, timed_review)
    monkeypatch.setattr(dialog, "_confirm_replacement", lambda: True)
    dialog._research_topic.setText("camera and microphone setup")
    dialog._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not dialog._busy)
    dialog._generate_description()
    qtbot.waitUntil(entered.is_set)
    assert dialog._cancel_generation_btn.isVisible()
    dialog._cancel_generation_btn.click()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog._desc_edit.toPlainText() == "Earlier draft"
    assert dialog._title_edits[0].text() == "Earlier title"
    assert "cancelled" in dialog._generation_notice_label.text()
    assert "failed" not in dialog._activity_label.text().casefold()
    assert "Connection needs rechecking" not in dialog._connection_summary.text()
    assert not dialog._cancel_generation_btn.isVisible()
    assert timed_review.video_path.read_bytes() == b"unchanged original video"
    dialog.close()


def test_manual_chapter_edits_keep_one_copy_and_block_invalid_timing(
    qtbot, monkeypatch, timed_review, complete_text
):
    dialog = open_review(qtbot, monkeypatch, timed_review)
    generated = timed_review._replace(
        description=complete_text.description,
        chapters=complete_text.chapters,
        chapter_kind="topics",
        chapter_notice=complete_text.chapter_notice,
    )
    dialog._description_generated(generated, "")
    assert dialog._copy_desc_btn.isEnabled()
    dialog._desc_edit.setPlainText(complete_text.description.replace("00:40", "00:05"))
    assert "00:05" in dialog._chapters_edit.toPlainText()
    assert dialog._edited_result().chapters == dialog._chapters_edit.toPlainText()
    assert not dialog._copy_desc_btn.isEnabled()
    assert not dialog._copy_chapters_btn.isEnabled()
    assert "ten seconds" in dialog._chapter_notice_label.text()
    dialog._desc_edit.setPlainText(complete_text.description)
    assert dialog._copy_desc_btn.isEnabled()
    dialog.close()


def test_video_review_opens_only_on_click_and_topic_edit_keeps_research_provenance(
    qtbot, monkeypatch, timed_review, complete_text
):
    opened = Mock(return_value=True)
    monkeypatch.setattr("gazecut.ui.describe_dialog.QDesktopServices.openUrl", opened)
    review = timed_review._replace(
        research_topic="original public topic", research_sources=complete_text.research_sources
    )
    dialog = open_review(qtbot, monkeypatch, review)
    opened.assert_not_called()
    dialog._review_video_btn.click()
    assert opened.call_count == 1 and opened.call_args.args[0].isLocalFile()
    dialog._research_topic.setText("new candidate topic")
    assert dialog._edited_result().research_topic == "original public topic"
    assert dialog._edited_result().research_sources == complete_text.research_sources
    dialog.close()


@pytest.mark.parametrize("size", [(980, 820), (620, 520)])
def test_expanded_research_and_upload_help_never_overlap_draft_controls(
    qtbot, monkeypatch, timed_review, complete_text, size, tmp_path
):
    from gazecut.desktop import APPLICATION_STYLE

    dialog = open_review(qtbot, monkeypatch, timed_review)
    dialog.setStyleSheet(APPLICATION_STYLE)
    dialog.resize(*size)
    dialog._description_generated(
        timed_review._replace(
            description=complete_text.description,
            chapters=complete_text.chapters,
            chapter_kind="topics",
            research_sources=complete_text.research_sources,
            research_notice=complete_text.research_notice,
            style_notes=complete_text.style_notes,
            titles=complete_text.titles,
        ),
        "",
    )
    dialog._steps.setCurrentIndex(2)
    for expanded in (False, True, False):
        dialog._handoff_toggle.setChecked(expanded)
        dialog._research_evidence_toggle.setChecked(expanded)
        qtbot.wait(20)
        assert dialog.width() == size[0] and dialog.height() == size[1]
        controls = [
            dialog._desc_edit,
            dialog._description_limit,
            dialog._chapter_heading,
            dialog._chapters_edit,
            dialog._chapter_notice_label,
            dialog._research_evidence_toggle,
        ]
        if expanded:
            controls.append(dialog._research_evidence)
        controls.extend(
            [dialog._style_notes_label, dialog._title_notice_label, dialog._title_edits[0]]
        )
        for first, second in pairwise(controls):
            assert first.geometry().bottom() < second.geometry().top()
        dialog.grab().save(str(tmp_path / f"review-{size[0]}-{expanded}.png"))
    dialog.close()


def test_inflight_old_source_result_remains_copyable_after_update(qtbot):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QLabel, QPushButton

    old = SimpleNamespace(transcript="Transcript from an in-flight older source app.")
    dialog = DescribeDialog(old)
    qtbot.addWidget(dialog)
    assert "Close and reopen" in " ".join(label.text() for label in dialog.findChildren(QLabel))
    button = next(
        button for button in dialog.findChildren(QPushButton) if button.text() == "Copy transcript"
    )
    button.click()
    assert QApplication.clipboard().text() == old.transcript
    dialog.close()


def test_old_review_defaults_new_metadata_and_bad_source_never_overwrites_it(timed_review):
    publishing_review.save_review(timed_review)
    path = publishing_review._review_path(timed_review.video_path)
    payload = json.loads(path.read_text())
    fields = (
        "video_duration_seconds",
        "chapter_kind",
        "research_sources",
        "research_topic",
        "research_notice",
        "style_notes",
        "publishing_prompt_version",
    )
    for field in fields:
        payload["result"].pop(field)
    path.write_text(json.dumps(payload))
    old_bytes = path.read_bytes()
    restored = publishing_review.load_review(timed_review.video_path)
    assert restored.video_duration_seconds == 0 and restored.chapter_kind == "excerpts"
    assert restored.research_sources == () and restored.research_topic == ""
    with pytest.raises(describe.DescribeError, match="metadata is invalid"):
        publishing_review.save_review(
            restored._replace(research_sources=({"url": "file:///secret"},))
        )
    assert path.read_bytes() == old_bytes


class PublicResponse(io.BytesIO):
    def geturl(self):
        return "https://www.youtube.com/watch?v=AAAAAAAAAAA"


def test_public_fetch_is_size_bounded_and_never_follows_private_destinations(monkeypatch):
    monkeypatch.setattr(publishing_research, "MAX_PAGE_BYTES", 10)
    opener = Mock()
    opener.open.return_value = PublicResponse(b"x" * 20)
    monkeypatch.setattr(publishing_research.urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(publishing_research.ResearchError, match="size limit"):
        publishing_research.fetch_video_reference("https://www.youtube.com/watch?v=AAAAAAAAAAA")
    request = opener.open.call_args.args[0]
    assert not request.has_header("Cookie") and not request.has_header("Authorization")
    redirect = publishing_research._PublicVideoRedirect()
    with pytest.raises(publishing_research.ResearchError):
        redirect.redirect_request(request, None, 302, "Found", {}, "https://127.0.0.1/private")
    with pytest.raises(publishing_research.ResearchError):
        publishing_research.fetch_video_reference(
            "https://youtube.com.evil.test/watch?v=AAAAAAAAAAA"
        )
    assert opener.open.call_count == 1


@pytest.mark.parametrize("preset", ["chatgpt_subscription", "claude_subscription"])
def test_research_command_enables_only_web_search_and_keeps_topic_on_stdin(monkeypatch, preset):
    from pathlib import Path

    monkeypatch.setattr(subscriptions, "find_subscription_helper", lambda _: Path("native"))
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *a, **k: True)
    if preset == "chatgpt_subscription":
        events = [
            {"type": "item.completed", "item": {"type": "web_search"}},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": '{"candidates":[]}'},
            },
        ]
    else:
        events = [
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "WebSearch", "id": "search"}]},
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "search", "content": "results"}
                    ]
                },
            },
            {"type": "result", "result": '{"candidates":[]}'},
        ]
    run = Mock(return_value=(0, "\n".join(map(json.dumps, events)), ""))
    monkeypatch.setattr(subscriptions, "_run", run)
    subscriptions.generate_subscription_text(
        preset, "chosen", "research rules", "public topic", web_research=True
    )
    command = run.call_args.args[0]
    assert "public topic" not in " ".join(command)
    assert run.call_args.kwargs["input_text"].endswith("public topic")
    assert run.call_args.kwargs["timeout"] == 180
    if preset == "claude_subscription":
        assert command[command.index("--tools") + 1] == "WebSearch"
        assert command[command.index("--allowedTools") + 1] == "WebSearch"
        assert "--safe-mode" in command and "--strict-mcp-config" in command
        assert command[command.index("--max-turns") + 1] == "8"
    else:
        assert 'web_search="live"' in command and "--json" in command
        assert "--disable" in command and "shell_tool" in command and "multi_agent" in command
