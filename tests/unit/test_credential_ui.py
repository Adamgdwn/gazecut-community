from __future__ import annotations

import threading

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox
from test_credentials import KEY, NEW_KEY, MemoryBackend

from gazecut import credentials, settings
from gazecut.ui.llm_settings_dialog import _PRESETS, LLMSettingsDialog


@pytest.fixture
def storage(monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    backend = MemoryBackend()
    monkeypatch.setattr(credentials, "_native_backend", lambda: backend)
    monkeypatch.setattr(settings, "default_settings_path", lambda: path)
    return path, backend


def open_dialog(qtbot, **kwargs):
    dialog = LLMSettingsDialog(**kwargs)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(lambda: not dialog._busy)
    return dialog


def select_key(dialog, key=KEY):
    index = next(i for i, (_, preset) in enumerate(_PRESETS) if preset == "openai")
    dialog._preset_combo.setCurrentIndex(index)
    dialog._key_edit.setText(key)


def click_save(qtbot, dialog):
    qtbot.mouseClick(dialog._buttons.button(QDialogButtonBox.StandardButton.Save), Qt.LeftButton)
    qtbot.waitUntil(lambda: not dialog._busy)


def test_remember_restart_update_remove_through_actual_dialog(qtbot, storage):
    path, backend = storage
    dialog = open_dialog(qtbot)
    select_key(dialog)
    assert not dialog._remember_key.isChecked()
    dialog._remember_key.setChecked(True)
    click_save(qtbot, dialog)
    assert dialog.result() == QDialog.Accepted
    assert dialog.session_settings is None
    assert KEY not in path.read_text()
    reopened = open_dialog(qtbot)
    assert reopened._key_edit.text() == KEY
    assert reopened._key_edit.echoMode() == reopened._key_edit.EchoMode.Password
    reopened._key_edit.setText(NEW_KEY)
    click_save(qtbot, reopened)
    assert list(backend.values.values()) == [NEW_KEY]
    final = open_dialog(qtbot)
    qtbot.mouseClick(final._remove_button, Qt.LeftButton)
    qtbot.waitUntil(lambda: not final._busy)
    assert final.session_cleared
    assert "removed" in final._key_notice.text()
    assert not backend.values
    assert final._key_edit.text() == ""


@pytest.mark.parametrize("failure", ["write", "read", "verify"])
def test_failed_remember_retains_entered_key_and_allows_session_use(qtbot, storage, failure):
    path, backend = storage
    backend.fail = failure
    dialog = open_dialog(qtbot)
    select_key(dialog)
    dialog._remember_key.setChecked(True)
    click_save(qtbot, dialog)
    assert dialog.result() != QDialog.Accepted
    assert dialog._key_edit.text() == KEY
    assert "could not be saved" in dialog._key_notice.text()
    assert KEY not in dialog._key_notice.text()
    before = path.read_bytes()
    qtbot.mouseClick(dialog._session_button, Qt.LeftButton)
    assert dialog.result() == QDialog.Accepted
    assert dialog.session_settings.llm_api_key == KEY
    assert path.read_bytes() == before
    assert KEY not in path.read_text()


def test_session_only_save_does_not_open_native_store(qtbot, storage):
    path, backend = storage
    backend.fail = "write"
    dialog = open_dialog(qtbot)
    select_key(dialog)
    click_save(qtbot, dialog)
    assert dialog.result() == QDialog.Accepted
    assert dialog.session_settings.llm_api_key == KEY
    assert not backend.values
    assert KEY not in path.read_text()
    reopened = open_dialog(qtbot, session_settings=dialog.session_settings)
    assert reopened._key_edit.text() == KEY
    assert "temporary choice" in reopened._key_notice.text()
    restarted = open_dialog(qtbot)
    assert restarted._key_edit.text() == ""


def test_pending_os_operation_keeps_ui_responsive_and_blocks_duplicates(qtbot, storage):
    _path, backend = storage
    entered, release = threading.Event(), threading.Event()

    def slow_store():
        entered.set()
        assert release.wait(3)

    backend.after_write = slow_store
    dialog = open_dialog(qtbot)
    select_key(dialog)
    dialog._remember_key.setChecked(True)
    try:
        dialog._save()
        qtbot.waitUntil(entered.is_set)
        assert dialog._busy
        assert not dialog._preset_combo.isEnabled()
        dialog._save()
        dialog.reject()
        QApplication.processEvents()
        assert dialog.isVisible()
        assert len(backend.values) == 1
    finally:
        release.set()
        qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog.result() == QDialog.Accepted


def test_missing_key_recovery_and_scaled_error_layout(qtbot, storage):
    from gazecut.desktop import APPLICATION_STYLE

    path, backend = storage
    settings.save_llm_settings("openai", KEY, None, "model", path)
    backend.values.clear()
    dialog = open_dialog(qtbot)
    dialog.setStyleSheet(APPLICATION_STYLE)
    assert "missing" in dialog._key_notice.text()
    assert dialog._key_edit.text() == ""
    for width in (520, 600):
        dialog.resize(width, 400)
        QApplication.processEvents()
        assert dialog._key_notice.height() >= dialog._key_notice.heightForWidth(
            dialog._key_notice.width()
        )
        assert dialog._key_notice.geometry().bottom() < dialog._session_button.geometry().top()
        dialog._scroll.ensureWidgetVisible(dialog._remove_button)
        viewport = dialog._scroll.viewport()
        assert viewport.rect().contains(
            QRect(dialog._remove_button.mapTo(viewport, QPoint()), dialog._remove_button.size())
        )
        assert dialog._scroll.geometry().bottom() < dialog._buttons.geometry().top()
        assert dialog._buttons.geometry().bottom() < dialog.height()
    select_key(dialog, NEW_KEY)
    click_save(qtbot, dialog)
    assert dialog.result() == QDialog.Accepted


def test_failed_removal_is_visible_and_retryable(qtbot, storage):
    path, backend = storage
    settings.save_llm_settings("openai", KEY, None, "model", path)
    dialog = open_dialog(qtbot)
    backend.fail = "delete"
    dialog._remove_key()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert "could not be removed" in dialog._key_notice.text()
    assert dialog.session_cleared
    backend.fail = None
    dialog._remove_key()
    qtbot.waitUntil(lambda: not dialog._busy)
    assert dialog.session_cleared
    assert not backend.values
