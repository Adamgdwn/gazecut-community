from __future__ import annotations

from itertools import pairwise

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from gazecut.describe import DescribeResult, ProviderConfig
from gazecut.settings import ApplicationSettings, SettingsLoadResult
from gazecut.ui import llm_settings_dialog
from gazecut.ui.describe_dialog import DescribeDialog


def test_settings_switch_does_not_reuse_another_providers_key(qtbot, monkeypatch):
    monkeypatch.setattr(
        llm_settings_dialog,
        "load_settings",
        lambda: SettingsLoadResult(
            ApplicationSettings(
                llm_preset="openai",
                llm_api_key="dummy-openai-key",  # pragma: allowlist secret
                llm_model="saved-model",
            )
        ),
    )
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog._key_edit.text() == "dummy-openai-key"
    assert dialog._model_edit.text() == "saved-model"
    index = next(
        i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == "anthropic"
    )
    dialog._preset_combo.setCurrentIndex(index)
    assert dialog._key_edit.text() == ""
    assert dialog._model_edit.text().startswith("claude")
    assert "https://api.anthropic.com/v1/messages" in dialog._destination_label.text()
    assert "dummy" not in dialog._destination_label.text()


def test_transcript_only_settings_save_and_local_load_make_no_request(qtbot, monkeypatch):
    import urllib.request

    def unexpected(*args, **kwargs):
        raise AssertionError("settings must not access the network")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", unexpected)
    monkeypatch.setattr(
        llm_settings_dialog,
        "load_settings",
        lambda: SettingsLoadResult(ApplicationSettings(llm_preset="ollama")),
    )
    saved = []

    def save(*args, **kwargs):
        saved.append(args)
        return ApplicationSettings(llm_preset=args[0])

    monkeypatch.setattr(llm_settings_dialog, "save_llm_settings", save)
    dialog = llm_settings_dialog.LLMSettingsDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    index = next(i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == "none")
    dialog._preset_combo.setCurrentIndex(index)
    assert not dialog._key_edit.isVisible()
    assert not dialog._url_edit.isVisible()
    buttons = dialog.findChild(QDialogButtonBox)
    qtbot.mouseClick(
        buttons.button(QDialogButtonBox.StandardButton.Save), Qt.MouseButton.LeftButton
    )
    qtbot.waitUntil(lambda: not dialog._busy)
    assert saved == [("none", None, None, None)]


def test_inline_consent_shows_exact_destination_and_defaults_to_no_send(qtbot):
    provider = ProviderConfig(
        "custom", "dummy-private", "https://selected.example/v1/chat/completions", "selected-model"
    )
    dialog = DescribeDialog(DescribeResult("Reviewed words", "", "", None))
    dialog._research_checkbox.setChecked(False)
    dialog._dirty = False
    qtbot.addWidget(dialog)
    assert not dialog._generate_btn.isEnabled()
    dialog._connection_checked(provider, "Selected custom route")
    notice = dialog._generation_notice_label
    assert provider.base_url in notice.text()
    assert provider.model in notice.text()
    assert provider.api_key not in notice.text()
    assert notice.textFormat() == Qt.TextFormat.PlainText
    assert "Nothing is sent until you click" in notice.text()
    assert not dialog._generate_btn.autoDefault()
    assert not dialog._generate_btn.isDefault()
    assert not dialog._busy
    assert dialog._desc_edit.toPlainText() == ""


def test_local_generation_names_model_without_sharing_popup(qtbot):
    provider = ProviderConfig(
        "ollama", "dummy-private", "http://localhost:11434/api", "chosen-chat"
    )
    dialog = DescribeDialog(DescribeResult("Reviewed words", "", "", None))
    dialog._research_checkbox.setChecked(False)
    dialog._dirty = False
    qtbot.addWidget(dialog)
    dialog._connection_checked(provider, "Local route selected")
    assert provider.model in dialog._generation_notice_label.text()
    assert provider.base_url in dialog._generation_notice_label.text()
    assert provider.api_key not in dialog._generation_notice_label.text()
    assert dialog._generate_btn.text() == "Generate with local AI"
    assert not dialog._busy


def test_saved_review_readiness_explains_no_retranscription(qtbot):
    from gazecut.ui.describe_dialog import confirm_transcript_review

    def refuse():
        dialog = QApplication.activeModalWidget()
        assert "does not transcribe again" in dialog.informativeText()
        assert "Description settings do not improve speech recognition" in dialog.informativeText()
        assert dialog.defaultButton().text() == "Cancel"
        qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    QTimer.singleShot(0, refuse)
    assert not confirm_transcript_review()


def test_local_failure_result_keeps_transcript_copyable(qtbot):
    result = DescribeResult(
        "retained transcript",
        "0:00 Start",
        "",
        "ollama",
        "Ollama is unavailable. Start it and retry.",
    )
    dialog = DescribeDialog(result)
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog._transcript_edit.toPlainText() == result.transcript
    assert "Nothing has been uploaded to YouTube" in dialog._publishing_notice_label.text()
    assert "retry" in dialog._generation_notice_label.text()
    assert dialog._desc_edit.toPlainText() == ""
    assert not dialog._copy_desc_btn.isEnabled()
    dialog._copy_transcript()
    assert QApplication.clipboard().text() == result.transcript


def test_styled_settings_rows_remain_readable_after_resize_and_provider_change(qtbot, monkeypatch):
    from gazecut.desktop import APPLICATION_STYLE

    monkeypatch.setattr(
        llm_settings_dialog,
        "load_settings",
        lambda: SettingsLoadResult(ApplicationSettings(llm_preset="ollama")),
    )
    dialog = llm_settings_dialog.LLMSettingsDialog()
    dialog.setStyleSheet(APPLICATION_STYLE)
    qtbot.addWidget(dialog)
    dialog.show()
    index = next(
        i for i, (_, value) in enumerate(llm_settings_dialog._PRESETS) if value == "custom"
    )
    dialog._preset_combo.setCurrentIndex(index)
    dialog._url_edit.setText("https://selected.example/v1/chat/completions")
    for width in (600, 520):
        dialog.resize(width, 400)
        QApplication.processEvents()
        fields = [dialog._preset_combo, dialog._key_edit, dialog._model_edit, dialog._url_edit]
        for previous, following in pairwise(fields):
            assert previous.geometry().bottom() < following.geometry().top()
        assert fields[-1].geometry().bottom() < dialog._hint_label.geometry().top()
