import threading

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gazecut.ui import support_dialog
from gazecut.ui.support_dialog import SupportDialog
from gazecut.updates import UpdateCheckError, UpdateStatus


def test_report_review_is_exact_and_network_is_only_requested_on_click(qtbot):
    calls = []
    dialog = SupportDialog(
        '{"check": "failed"}\n', "Recovery steps", update_checker=lambda: calls.append(1)
    )
    qtbot.addWidget(dialog)
    dialog.show()
    assert "source build" in dialog.version_label.text()
    assert dialog.report_view.toPlainText() == '{"check": "failed"}\n'
    assert dialog.guidance_view.toPlainText() == "Recovery steps"
    qtbot.mouseClick(dialog.review_button, Qt.MouseButton.LeftButton)
    assert dialog.tabs.currentIndex() == 1
    assert calls == []
    previous = QApplication.clipboard().text()
    try:
        qtbot.mouseClick(dialog.copy_button, Qt.MouseButton.LeftButton)
        assert QApplication.clipboard().text() == dialog.report_view.toPlainText()
    finally:
        QApplication.clipboard().setText(previous)
    dialog.reject()


def test_report_save_cancel_and_atomic_write_failure_preserve_existing_file(
    qtbot, tmp_path, monkeypatch
):
    dialog = SupportDialog("reviewed report", "Recovery steps")
    qtbot.addWidget(dialog)
    target = tmp_path / "report.json"
    target.write_text("previous report")
    monkeypatch.setattr(support_dialog.QFileDialog, "getSaveFileName", lambda *_: ("", ""))
    dialog._save_report()
    assert target.read_text() == "previous report"
    monkeypatch.setattr(support_dialog.QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    dialog._save_report()
    assert target.read_text() == "reviewed report"
    assert "Report saved" in dialog.feedback_label.text()
    monkeypatch.setattr(
        support_dialog.QFileDialog,
        "getSaveFileName",
        lambda *_: (str(tmp_path / "missing" / "report.json"), ""),
    )
    dialog._save_report()
    assert "could not be saved" in dialog.feedback_label.text()
    assert target.read_text() == "reviewed report"


@pytest.mark.parametrize("close_pending", [False, True])
def test_update_is_responsive_prevents_duplicates_and_handles_close(qtbot, close_pending):
    started, release = threading.Event(), threading.Event()
    calls = []

    def check():
        calls.append(1)
        started.set()
        release.wait(5)
        return UpdateStatus("available", "0.1.0b6", "Version 0.1.0b6 available")

    dialog = SupportDialog("{}", "Recovery steps", update_checker=check)
    qtbot.addWidget(dialog)
    dialog.show()
    try:
        dialog.start_update_check()
        qtbot.waitUntil(started.is_set)
        assert not dialog.check_button.isEnabled()
        dialog.start_update_check()
        assert calls == [1]
        assert dialog.tabs.currentIndex() == 2
        if close_pending:
            dialog.reject()
            assert not dialog.isVisible()
        release.set()
        if not close_pending:
            qtbot.waitUntil(lambda: not dialog._pending)
            assert dialog.check_button.isEnabled()
            assert dialog.update_label.text() == "Version 0.1.0b6 available"
    finally:
        release.set()


def test_update_error_and_browser_failure_have_recovery_steps(qtbot, monkeypatch):
    def offline():
        raise UpdateCheckError("Offline. Use the official update guide.")

    dialog = SupportDialog("{}", "Recovery steps", update_checker=offline)
    qtbot.addWidget(dialog)
    dialog.start_update_check()
    qtbot.waitUntil(lambda: not dialog._pending)
    assert "official update guide" in dialog.update_label.text()
    monkeypatch.setattr(support_dialog.QDesktopServices, "openUrl", lambda *_: False)
    dialog._open_url(support_dialog.UPDATE_HELP_URL)
    assert support_dialog.UPDATE_HELP_URL in dialog.feedback_label.text()


def test_support_dialog_fits_a_small_window_with_scrollable_report_and_instructions(qtbot):
    dialog = SupportDialog("x\n" * 300, "Recovery step\n" * 30)
    qtbot.addWidget(dialog)
    dialog.resize(520, 420)
    dialog.show()
    for tab in range(3):
        dialog.tabs.setCurrentIndex(tab)
        qtbot.wait(20)
        assert dialog.tabs.currentWidget().isVisible()
        for button in dialog.tabs.currentWidget().findChildren(support_dialog.QPushButton):
            scroll = dialog.tabs.currentWidget()
            scroll.ensureWidgetVisible(button)
            qtbot.wait(10)
            assert (
                scroll.viewport()
                .rect()
                .contains(button.mapTo(scroll.viewport(), button.rect().bottomRight()))
            )
    assert dialog.report_view.verticalScrollBar().maximum() > 0
    dialog.reject()
