from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QMessageBox

from gazecut import describe, publishing_review, subscriptions
from gazecut.describe import DescribeError, DescribeResult, PublishingText
from gazecut.settings import ApplicationSettings
from gazecut.ui import describe_dialog


@pytest.fixture
def wizard(qtbot, tmp_path, monkeypatch):
    video = tmp_path / "short clip.mp4"
    video.write_bytes(b"unchanged video")
    review = DescribeResult("A short introduction.", "", "", None, video_path=video)
    dialog = describe_dialog.DescribeDialog(
        review,
        session_settings=ApplicationSettings(llm_preset="chatgpt_subscription"),
    )
    dialog._research_checkbox.setChecked(
        False
    )  # Existing tests cover explicit drafting without research.
    dialog._dirty = False
    qtbot.addWidget(dialog)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(dialog, "_confirm_replacement", lambda: True)
    dialog.show()
    return dialog


def test_steps_distinguish_selected_login_generation_and_saved_draft(wizard, qtbot, monkeypatch):
    check = Mock(return_value=True)
    generate = Mock(return_value=PublishingText("An introduction", ("Introduction",)))
    monkeypatch.setattr(subscriptions, "subscription_connected", check)
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    assert wizard._steps.currentIndex() == 0
    assert "not checked" in wizard._connection_summary.text()
    assert "not generated" in wizard._publishing_notice_label.text()
    check.assert_not_called()
    generate.assert_not_called()
    qtbot.mouseClick(wizard._next_step_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._steps.currentIndex() == 1
    assert "Connected to ChatGPT subscription" in wizard._connection_summary.text()
    assert "Login verified" in wizard._connection_summary.text()
    assert "Next: Send to ChatGPT and generate" in wizard._activity_label.text()
    check.assert_called_once_with("chatgpt_subscription")
    generate.assert_not_called()
    qtbot.mouseClick(wizard._generate_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._steps.currentIndex() == 2
    assert "Text generated" in wizard._activity_label.text()
    assert "Unsaved" in wizard._save_notice_label.text()
    assert wizard._desc_edit.toPlainText() == "An introduction"
    assert not publishing_review._review_path(wizard._result.video_path).exists()
    qtbot.mouseClick(wizard._save_review_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert "Review saved beside" in wizard._activity_label.text()
    assert not wizard._dirty
    reopened = publishing_review.load_review(wizard._result.video_path)
    assert reopened.description == "An introduction"
    assert reopened.titles == ("Introduction",)
    assert wizard._result.video_path.read_bytes() == b"unchanged video"
    saved = describe_dialog.DescribeDialog(reopened)
    qtbot.addWidget(saved)
    assert saved._steps.currentIndex() == 2
    assert "draft available" in saved._publishing_notice_label.text()
    assert (
        "not checked" in saved._connection_summary.text()
        or "not connected" in saved._connection_summary.text()
    )


@pytest.mark.parametrize("preset", ["claude_subscription", "chatgpt_subscription"])
def test_only_selected_subscription_is_checked_without_login_or_text_transfer(
    wizard, qtbot, monkeypatch, preset
):
    wizard.session_settings = ApplicationSettings(llm_preset=preset)
    entered, release = threading.Event(), threading.Event()

    def check(selected):
        assert selected == preset
        entered.set()
        assert release.wait(3)
        return True

    monkeypatch.setattr(subscriptions, "subscription_connected", check)
    connect = Mock(side_effect=AssertionError("No automatic browser login"))
    generate = Mock(side_effect=AssertionError("No automatic text transfer"))
    monkeypatch.setattr(subscriptions, "connect_subscription", connect)
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(entered.is_set)
    try:
        assert wizard._busy
        assert wizard._progress.isVisible()
        assert "Checking login only" in wizard._activity_label.text()
        assert not wizard._generate_btn.isEnabled()
        assert not wizard._settings_btn.isEnabled()
        assert not wizard._steps.tabBar().isEnabled()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert not wizard._progress.isVisible()
    assert wizard._generate_btn.isEnabled()
    assert wizard._connection_verified
    connect.assert_not_called()
    generate.assert_not_called()


@pytest.mark.parametrize("preset", ["auto", "none", "chatgpt_subscription"])
def test_missing_or_expired_login_explains_next_action_and_keeps_manual_route(
    wizard, qtbot, monkeypatch, preset
):
    wizard.session_settings = ApplicationSettings(llm_preset=preset)
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: False)
    generate = Mock(side_effect=AssertionError("No fallback"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert not wizard._connection_verified
    assert "Connect or change AI" in wizard._connection_summary.text()
    wizard._generate_description()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert not wizard._generate_btn.isEnabled()
    generate.assert_not_called()
    wizard._next_step_btn.click()
    assert wizard._steps.currentIndex() == 2
    wizard._desc_edit.setPlainText("My own text")
    wizard._save_review()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert publishing_review.load_review(wizard._result.video_path).description == "My own text"


def test_generation_progress_cancel_failure_and_retry_are_visible(wizard, qtbot, monkeypatch):
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: True)
    generate = Mock(side_effect=AssertionError("Cancelled consent must not send"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._generate_description()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert "Send to ChatGPT and generate" in wizard._activity_label.text()
    assert not wizard._progress.isVisible()
    generate.assert_not_called()
    entered, release = threading.Event(), threading.Event()

    def fail(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        raise DescribeError("Service unavailable")

    monkeypatch.setattr(describe, "generate_publishing_text", fail)
    wizard._desc_edit.setPlainText("Existing manual draft")
    wizard._generate_description()
    qtbot.waitUntil(entered.is_set)
    try:
        assert wizard._progress.isVisible()
        assert "Generating description and titles with ChatGPT" in wizard._activity_label.text()
        assert not wizard._save_review_btn.isEnabled()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert "Service unavailable" in wizard._activity_label.text()
    assert "https://chatgpt.com" in wizard._generation_notice_label.text()
    assert "Nothing is sent until you click" in wizard._generation_notice_label.text()
    assert not wizard._connection_verified
    assert wizard._desc_edit.toPlainText() == "Existing manual draft"
    monkeypatch.setattr(
        describe, "generate_publishing_text", lambda *a, **k: PublishingText("Retry")
    )
    wizard._generate_description()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._steps.currentIndex() == 2
    assert "Text generated" in wizard._activity_label.text()


@pytest.mark.parametrize("width,height", [(620, 520), (800, 600)])
def test_steps_scroll_but_status_and_navigation_remain_visible(
    wizard, qtbot, monkeypatch, width, height
):
    from gazecut.desktop import APPLICATION_STYLE

    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: True)
    wizard.setStyleSheet(APPLICATION_STYLE)
    wizard.resize(width, height)
    for index in range(3):
        wizard._steps.setCurrentIndex(index)
        qtbot.waitUntil(lambda: not wizard._busy)
        qtbot.wait(10)
        assert wizard.width() <= width
        assert wizard.height() <= height
        scroll = wizard._steps.widget(index)
        assert scroll.horizontalScrollBar().maximum() == 0
        for button in (wizard._back_step_btn, wizard._save_review_btn, wizard._files_button):
            pos = button.mapTo(wizard, QPoint(0, 0))
            assert wizard.rect().contains(pos)
            assert wizard.rect().contains(pos + QPoint(button.width() - 1, button.height() - 1))
        if index == 1:
            assert wizard._generate_btn.isVisible()
            pos = wizard._generate_btn.mapTo(wizard, QPoint(0, 0))
            assert wizard.rect().contains(pos)
            assert wizard.rect().contains(
                pos + QPoint(wizard._generate_btn.width() - 1, wizard._generate_btn.height() - 1)
            )
            assert wizard._steps.geometry().bottom() < pos.y()
        assert wizard._activity_label.isVisible()
        assert wizard._connection_summary.isVisible()


def test_final_step_saves_locally_then_offers_copy_folder_and_done(wizard, qtbot, monkeypatch):
    open_url = Mock(return_value=True)
    monkeypatch.setattr(describe_dialog.QDesktopServices, "openUrl", open_url)
    video = wizard._result.video_path
    wizard._steps.setCurrentIndex(2)
    wizard._desc_edit.setPlainText("My final description")
    assert wizard._review_folder_field.text() == str(video.absolute().parent)
    assert wizard._review_folder_field.isReadOnly()
    assert "Unsaved edits" in wizard._finish_notice_label.text()
    assert "does not upload or publish" in wizard._finish_notice_label.text()
    open_url.assert_not_called()
    wizard._save_review_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard.isVisible()
    assert wizard._close_btn.text() == "Done"
    assert "close this window safely" in wizard._finish_notice_label.text()
    assert "Choose Done" in wizard._activity_label.text()
    assert publishing_review._review_path(video).is_file()
    export = video.with_name(video.stem + "_describe.txt")
    assert "My final description" in export.read_text(encoding="utf-8")
    open_url.assert_not_called()
    wizard._copy_desc_btn.click()
    assert QGuiApplication.clipboard().text() == "My final description"
    wizard._folder_btn.click()
    url = open_url.call_args.args[0]
    assert url.isLocalFile()
    assert Path(url.toLocalFile()) == video.absolute().parent
    wizard._close_btn.click()
    assert not wizard.isVisible()
    assert publishing_review.load_review(video).description == "My final description"
    assert video.read_bytes() == b"unchanged video"


def test_edits_after_save_clear_done_and_navigation_retains_save_status(wizard, qtbot):
    wizard._steps.setCurrentIndex(2)
    wizard._desc_edit.setPlainText("First version")
    wizard._save_review_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    wizard._steps.setCurrentIndex(0)
    wizard._steps.setCurrentIndex(2)
    assert "Review saved" in wizard._activity_label.text()
    wizard._desc_edit.setPlainText("Unsaved version")
    assert wizard._close_btn.text() == "Close"
    assert "Unsaved edits" in wizard._activity_label.text()
    assert "close this window safely" not in wizard._finish_notice_label.text()
    assert publishing_review.load_review(wizard._result.video_path).description == "First version"
    wizard._steps.setCurrentIndex(0)
    wizard._steps.setCurrentIndex(2)
    assert "Unsaved edits" in wizard._activity_label.text()


@pytest.mark.parametrize("partial", [False, True])
def test_save_failure_never_offers_done_and_preserves_copy_retry(
    wizard, qtbot, monkeypatch, partial
):
    wizard._steps.setCurrentIndex(2)
    wizard._desc_edit.setPlainText("Keep this draft")
    save = publishing_review.save_review

    def fail(result):
        if partial:
            save(result, export_text=False)
            raise DescribeError(
                "Review saved, but the text export was not saved. Retry Save review."
            )
        raise DescribeError("Review was not saved. Check the folder and retry Save review.")

    monkeypatch.setattr(publishing_review, "save_review", fail)
    wizard._save_review_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._dirty
    assert wizard._close_btn.text() == "Close"
    assert "close this window safely" not in wizard._finish_notice_label.text()
    assert (
        "Retry" in wizard._save_notice_label.text() or "retry" in wizard._save_notice_label.text()
    )
    assert wizard._desc_edit.toPlainText() == "Keep this draft"
    assert wizard._copy_desc_btn.isEnabled()
    assert wizard._folder_btn.isEnabled()
    monkeypatch.setattr(publishing_review, "save_review", save)
    wizard._save_review_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert not wizard._dirty
    assert wizard._close_btn.text() == "Done"


@pytest.mark.parametrize("opened", [False, True])
def test_final_step_folder_action_reports_outcome_without_upload(wizard, monkeypatch, opened):
    open_url = Mock(return_value=opened)
    monkeypatch.setattr(describe_dialog.QDesktopServices, "openUrl", open_url)
    wizard._steps.setCurrentIndex(2)
    wizard._folder_btn.click()
    assert open_url.call_count == 1
    assert open_url.call_args.args[0].isLocalFile()
    message = wizard._activity_label.text()
    assert "file manager" in message
    assert ("could not be opened" in message) == (not opened)


@pytest.mark.parametrize("width,height", [(620, 520), (800, 600)])
def test_saved_handoff_keeps_actions_visible_with_long_review_folder(wizard, qtbot, width, height):
    from gazecut.desktop import APPLICATION_STYLE

    wizard.setStyleSheet(APPLICATION_STYLE)
    wizard._review_folder_field.setText("/a very long review folder" * 15)
    wizard._steps.setCurrentIndex(2)
    wizard.resize(width, height)
    wizard._desc_edit.setPlainText("Ready to publish")
    wizard._save_review_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    qtbot.wait(10)
    assert wizard.width() == width
    assert wizard.height() == height
    scroll = wizard._steps.widget(2)
    assert scroll.horizontalScrollBar().maximum() == 0
    assert scroll.verticalScrollBar().value() == 0
    for button in (
        wizard._copy_desc_btn,
        wizard._folder_btn,
        wizard._files_button,
        wizard._close_btn,
    ):
        assert button.isVisible()
        pos = button.mapTo(wizard, QPoint(0, 0))
        assert wizard.rect().contains(pos)
        assert wizard.rect().contains(pos + QPoint(button.width() - 1, button.height() - 1))
        assert wizard._steps.geometry().bottom() < pos.y()
        assert not button.autoDefault()
        assert not button.isDefault()


def test_service_change_requires_fresh_named_send_without_a_popup(wizard, qtbot, monkeypatch):
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: True)
    generate = Mock(return_value=PublishingText("New service draft"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._generate_btn.text() == "Send to ChatGPT and generate"
    wizard.session_settings = ApplicationSettings(llm_preset="claude_subscription")
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    generate.assert_not_called()
    assert "Selection changed. No text sent" in wizard._activity_label.text()
    assert "ChatGPT" not in wizard._connection_summary.text()
    assert "anthropic.com" in wizard._generation_notice_label.text()
    assert wizard._generate_btn.text() == "Send to Claude and generate"
    assert not wizard._progress.isVisible()
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert generate.call_count == 1
    assert generate.call_args.args[1].name == "claude_subscription"
    assert (
        generate.call_args.kwargs["confirmed_destination"]
        == "https://api.anthropic.com/v1/messages"
    )


def test_model_change_requires_fresh_click_and_uses_updated_model(wizard, qtbot, monkeypatch):
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: True)
    generate = Mock(return_value=PublishingText("Updated model draft"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not wizard._busy)
    wizard.session_settings = ApplicationSettings(
        llm_preset="chatgpt_subscription", llm_model="new-model"
    )
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    generate.assert_not_called()
    assert "new-model" in wizard._generation_notice_label.text()
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert generate.call_args.args[1].model == "new-model"


def test_expired_login_after_disclosure_stops_before_sending(wizard, qtbot, monkeypatch):
    check = Mock(side_effect=[True, False])
    monkeypatch.setattr(subscriptions, "subscription_connected", check)
    generate = Mock(side_effect=AssertionError("No fallback or send after expired login"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not wizard._busy)
    assert wizard._generate_btn.isEnabled()
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    generate.assert_not_called()
    assert "not signed in" in wizard._activity_label.text()
    assert not wizard._connection_verified
    assert not wizard._generate_btn.isEnabled()
    assert not wizard._progress.isVisible()


def test_navigation_and_enter_never_send_but_named_click_sends_once(wizard, qtbot, monkeypatch):
    monkeypatch.setattr(subscriptions, "subscription_connected", lambda *args: True)
    generate = Mock(return_value=PublishingText("Explicit generation"))
    monkeypatch.setattr(describe, "generate_publishing_text", generate)
    wizard._steps.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not wizard._busy)
    qtbot.keyClick(wizard, Qt.Key.Key_Return)
    qtbot.keyClick(wizard, Qt.Key.Key_Enter)
    qtbot.wait(10)
    generate.assert_not_called()
    wizard._next_step_btn.click()
    assert wizard._steps.currentIndex() == 2
    generate.assert_not_called()
    wizard._back_step_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    assert "Nothing is sent until you click" in wizard._generation_notice_label.text()
    wizard._generate_btn.click()
    wizard._generate_btn.click()
    qtbot.waitUntil(lambda: not wizard._busy)
    generate.assert_called_once()
    assert wizard._steps.currentIndex() == 2
    assert wizard._dirty
