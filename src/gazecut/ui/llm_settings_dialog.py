from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from gazecut.credentials import CredentialStoreError
from gazecut.describe import (
    _DEFAULT_LLM_MODELS,
    _OLLAMA_BASE_URL,
    DESCRIPTION_PROVIDER_URLS,
    DescribeError,
    destination_requires_confirmation,
    detect_provider,
)
from gazecut.settings import (
    ApplicationSettings,
    load_settings,
    remove_llm_key,
    resolve_llm_settings,
    save_llm_settings,
)
from gazecut.subscription_components import component_release, install_subscription_component
from gazecut.subscriptions import (
    SUBSCRIPTION_ROUTES,
    SubscriptionConnection,
    SubscriptionError,
    connect_subscription,
)

_PRESETS = [
    ("Choose an AI connection", "auto"),
    ("Claude subscription (sign in)", "claude_subscription"),
    ("ChatGPT subscription (sign in)", "chatgpt_subscription"),
    ("Transcript only (no description provider)", "none"),
    ("Ollama (local, no key required)", "ollama"),
    ("OpenAI API (last resort, separate billing)", "openai"),
    ("Anthropic API (last resort, separate billing)", "anthropic"),
    ("OpenRouter API (last resort)", "openrouter"),
    ("Custom API endpoint (last resort)", "custom"),
]

_DEFAULT_URLS = {
    **DESCRIPTION_PROVIDER_URLS,
    **{preset: route[2] for preset, route in SUBSCRIPTION_ROUTES.items()},
    "ollama": f"{_OLLAMA_BASE_URL}/v1/chat/completions",
}

_HINTS = {
    "auto": "Connect your Claude or ChatGPT subscription first. Nothing is selected "
    "automatically. Local AI is optional; API keys are a last resort. "
    "Recording and transcript review need no connection.",
    "claude_subscription": "Connect using your Claude subscription. Complete any sign-in "
    "in your browser. If the component is unavailable, choose Set up sign-in first. "
    "GazeCut uses the provider's sign-in component; "
    "your password and login tokens are not copied into GazeCut settings.",
    "chatgpt_subscription": "Connect using your ChatGPT subscription. Complete any sign-in "
    "in your browser. If the component is unavailable, choose Set up sign-in first. "
    "GazeCut uses the provider's sign-in component; "
    "your password and login tokens are not copied into GazeCut settings.",
    "none": "Keep the local transcript and chapters. No description request is sent.",
    "ollama": (
        "Enter the exact name of an installed local chat/instruction model. "
        "Code-only and embedding models are unsuitable for descriptions. "
        "GazeCut will show your model for confirmation before generation."
    ),
    "openai": "Use your OpenAI API key or OPENAI_API_KEY environment setting.",
    "anthropic": "Use your Anthropic API key or ANTHROPIC_API_KEY environment setting.",
    "openrouter": "Use your OpenRouter API key or OPENROUTER_API_KEY environment setting.",
    "custom": (
        "Enter the complete chat endpoint URL and model. Hosted endpoints require HTTPS "
        "and an API key; a loopback service can use HTTP without a key."
    ),
}


class _CredentialSignals(QObject):
    finished = Signal(object, str)
    progress = Signal(str)


class LLMSettingsDialog(QDialog):
    def __init__(
        self, parent: QWidget | None = None, *, session_settings: ApplicationSettings | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI Description Settings")
        self.setMinimumWidth(520)

        try:
            current = load_settings().settings
        except Exception:
            current = ApplicationSettings()

        self.session_cleared = False
        self.session_settings = session_settings
        self._current = current
        self._busy = False
        self._signals = _CredentialSignals(self)
        self._signals.finished.connect(self._credential_finished)
        self._signals.progress.connect(self._notice)
        self._operation = ""
        self._worker: threading.Thread | None = None
        self._connected_preset: str | None = None
        self._connection_result: SubscriptionConnection | None = None
        self._connect_cancel = threading.Event()

        root = QVBoxLayout(self)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        outer = QVBoxLayout(content)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._scroll.setWidget(content)
        root.addWidget(self._scroll)
        outer.setSpacing(12)
        outer.setContentsMargins(16, 16, 16, 12)

        intro = QLabel(
            "Use your Claude or ChatGPT subscription for descriptions and titles. "
            "Local AI is an explicit option; API access is a last resort. "
            "Transcription stays local. Hosted text requires "
            "confirmation for each video; recording never needs a provider."
        )
        intro.setWordWrap(True)
        outer.addWidget(intro)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(8)
        outer.addLayout(form)

        self._preset_combo = QComboBox()
        self._preset_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._preset_combo.setMinimumContentsLength(12)
        for label, _ in _PRESETS:
            self._preset_combo.addItem(label)
        provider_label = QLabel("Provider:")
        provider_label.setBuddy(self._preset_combo)
        form.addRow(provider_label, self._preset_combo)

        self._hint_label = QLabel()
        self._hint_label.setObjectName("Subtitle")
        self._hint_label.setWordWrap(True)
        self._connection_status = QLabel()
        self._connection_status.setTextFormat(Qt.TextFormat.PlainText)
        self._connection_status.setWordWrap(True)
        self._connection_status.setStyleSheet(
            "padding: 12px; border: 1px solid #cdc8bc; border-radius: 7px; "
            "background: #ffffff; color: #1a1510; font-weight: 700;"
        )
        self._connection_status.setAccessibleName("Subscription connection status")
        outer.addWidget(self._connection_status)
        outer.addWidget(self._hint_label)
        self._connect_button = QPushButton("Connect subscription…")
        self._connect_button.clicked.connect(self._connect_subscription)
        outer.addWidget(self._connect_button)
        self._setup_button = QPushButton("Set up sign-in…")
        self._setup_button.setToolTip(
            "Download the selected provider's verified sign-in component for this computer."
        )
        self._setup_button.clicked.connect(self._setup_subscription)
        outer.addWidget(self._setup_button)

        self._key_edit = QLineEdit()
        self._key_edit.setPlaceholderText("API key")
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_edit.setMaxLength(512)
        self._key_row_label = QLabel("API Key:")
        self._key_row_label.setBuddy(self._key_edit)
        form.addRow(self._key_row_label, self._key_edit)

        self._model_edit = QLineEdit()
        self._model_edit.setPlaceholderText("Model name")
        self._model_edit.setMaxLength(256)
        self._model_row_label = QLabel("Model:")
        self._model_row_label.setBuddy(self._model_edit)
        form.addRow(self._model_row_label, self._model_edit)

        self._url_edit = QLineEdit()
        self._url_edit.setMaxLength(2048)
        self._url_edit.setPlaceholderText("https://…/v1/chat/completions")
        self._url_row_label = QLabel("Endpoint URL:")
        self._url_row_label.setBuddy(self._url_edit)
        form.addRow(self._url_row_label, self._url_edit)

        self._destination_label = QLabel()
        self._destination_label.setTextFormat(Qt.TextFormat.PlainText)
        self._destination_label.setWordWrap(True)
        self._destination_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        outer.addWidget(self._destination_label)
        self._remember_key = QCheckBox("Remember key in this computer's credential store")
        self._remember_key.setChecked(bool(current.llm_api_key or current.llm_credential_ref))
        outer.addWidget(self._remember_key)
        self._key_notice = QLabel()
        self._key_notice.setTextFormat(Qt.TextFormat.PlainText)
        self._key_notice.setWordWrap(True)
        outer.addWidget(self._key_notice)
        self._session_button = QPushButton("Use for this session only")
        self._session_button.setToolTip(
            "Use this key until GazeCut closes. Existing saved settings are kept."
        )
        self._session_button.clicked.connect(self._use_session)
        self._remove_button = QPushButton("Remove saved key")
        self._remove_button.clicked.connect(self._remove_key)
        key_actions = QHBoxLayout()
        key_actions.addWidget(self._session_button)
        key_actions.addWidget(self._remove_button)
        outer.addLayout(key_actions)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons = buttons
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        self._url_edit.textChanged.connect(self._update_destination)
        self._last_preset: str | None = None

        self._load_current(session_settings or current)
        self._show_key_state()
        if session_settings is None and current.llm_credential_ref:
            self._run_credential("load", lambda: resolve_llm_settings(current))
        screen = self.screen().availableGeometry()
        self.resize(600, min(700, max(300, screen.height() - 80)))

    # ── helpers ──────────────────────────────────────────────────────────────

    def _load_current(self, settings: ApplicationSettings) -> None:
        preset = settings.llm_preset or "auto"
        idx = next((i for i, (_, v) in enumerate(_PRESETS) if v == preset), 0)
        self._preset_combo.blockSignals(True)
        self._preset_combo.setCurrentIndex(idx)
        self._preset_combo.blockSignals(False)
        self._key_edit.setText(settings.llm_api_key or "")
        self._model_edit.setText(settings.llm_model or "")
        self._url_edit.setText(settings.llm_base_url or "")
        self._on_preset_changed(idx)

    def _current_preset_value(self) -> str:
        return _PRESETS[self._preset_combo.currentIndex()][1]

    def _on_preset_changed(self, index: int) -> None:
        preset = _PRESETS[index][1]
        if self._last_preset is not None and preset != self._last_preset:
            # Never carry a provider's credential or model into another destination.
            self._key_edit.clear()
            self._remember_key.setChecked(False)
            self._model_edit.clear()
            self._url_edit.clear()
            self._connected_preset = None
            self._connection_result = None
            self._notice("")
        self._last_preset = preset
        key_route = preset not in ("none", "auto", "ollama", *SUBSCRIPTION_ROUTES)
        self._remember_key.setVisible(key_route)
        self._session_button.setVisible(key_route)
        self._connect_button.setVisible(preset in SUBSCRIPTION_ROUTES)
        self._setup_button.setVisible(preset in SUBSCRIPTION_ROUTES)
        self._connection_status.setVisible(preset in SUBSCRIPTION_ROUTES)
        self._connect_button.setText("Connect subscription…")
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setText("Save")
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(
            preset not in SUBSCRIPTION_ROUTES
        )
        if preset in SUBSCRIPTION_ROUTES:
            self._connection_status.setText(
                f"{SUBSCRIPTION_ROUTES[preset][0]}: connection not checked.\n"
                "Choose Connect subscription. An existing login can be reused."
            )
        self._remove_button.setVisible(key_route)
        self._hint_label.setText(_HINTS.get(preset, ""))

        show_key = key_route
        show_model = preset not in ("none", "auto")
        show_url = preset == "custom"

        self._key_row_label.setVisible(show_key)
        self._key_edit.setVisible(show_key)
        self._model_row_label.setVisible(show_model)
        self._model_edit.setVisible(show_model)
        self._url_row_label.setVisible(show_url)
        self._url_edit.setVisible(show_url)

        if show_model and not self._model_edit.text():
            default = (
                SUBSCRIPTION_ROUTES[preset][3]
                if preset in SUBSCRIPTION_ROUTES
                else _DEFAULT_LLM_MODELS.get(preset, "")
            )
            self._model_edit.setText(default)
        if show_url and not self._url_edit.text():
            self._url_edit.setText(_DEFAULT_URLS.get(preset, ""))
        self._update_destination()

    def _update_destination(self) -> None:
        preset = self._current_preset_value()
        url = self._url_edit.text().strip() if preset == "custom" else _DEFAULT_URLS.get(preset)
        if preset in SUBSCRIPTION_ROUTES:
            message = (
                f"Subscription service: {url}\n"
                "Uses the selected subscription, never an API key or local fallback."
            )
        elif preset == "auto":
            message = "No AI connection selected. No request will be sent."
        elif preset == "none":
            message = "Transcript only. No description destination."
        elif not url:
            message = "Enter the full endpoint URL to see the destination."
        else:
            try:
                hosted = destination_requires_confirmation(url)
                message = f"Destination: {url}\n" + (
                    "Transcript text leaves this computer only after confirmation."
                    if hosted
                    else "Local service on this computer. Use installed, local models."
                )
            except DescribeError as exc:
                message = str(exc)
        self._destination_label.setText(message)

    def _form_settings(self) -> ApplicationSettings | None:
        preset = self._current_preset_value()
        api_key = self._key_edit.text().strip() or None
        model = self._model_edit.text().strip() or None
        base_url = self._url_edit.text().strip() or None
        if preset in ("auto", "none", "ollama", *SUBSCRIPTION_ROUTES):
            api_key = base_url = None
        if preset in SUBSCRIPTION_ROUTES and self._connected_preset != preset:
            self._notice(
                "Choose Connect subscription and finish sign-in before saving this connection."
            )
            return None
        if preset in ("auto", "none"):
            model = None
        if preset == "ollama" and not model:
            QMessageBox.warning(
                self,
                "Choose a local chat model",
                "Enter the exact installed Ollama chat model name, or choose transcript only.",
            )
            return None
        try:
            detect_provider(
                saved_settings=ApplicationSettings(
                    llm_preset=preset,
                    llm_api_key=api_key,
                    llm_base_url=base_url,
                    llm_model=model,
                )
            )
        except DescribeError as exc:
            QMessageBox.warning(self, "Check description settings", str(exc))
            return None
        return ApplicationSettings(
            llm_preset=preset, llm_api_key=api_key, llm_base_url=base_url, llm_model=model
        )

    def _show_key_state(self) -> None:
        if self._current_preset_value() in SUBSCRIPTION_ROUTES:
            self._notice("Verify your subscription connection, then Save to use it.")
            return
        current = self._current
        if current.llm_key_migration_required:
            notice = (
                "An older key is still in local settings. Save with Remember key to move "
                "and verify it. A failed migration keeps the old copy for recovery. "
                "Saving without Remember key removes that old copy."
            )
        elif current.llm_pending_credential_ref or current.llm_retired_credential_refs:
            notice = "A previous key change is incomplete. Retry Save or Remove saved key."
        elif current.llm_credential_ref:
            notice = "A key is remembered on this computer. Clear Remember to remove it on Save."
        else:
            notice = "Keys are session-only unless you select Remember key."
        if self.session_settings is not None:
            notice += " This session uses a temporary choice; earlier saved settings still exist."
        self._notice(notice)
        self._remove_button.setEnabled(
            bool(
                current.llm_api_key
                or current.llm_credential_ref
                or current.llm_pending_credential_ref
                or current.llm_retired_credential_refs
            )
        )

    def _notice(self, text: str) -> None:
        self._key_notice.setText(text)

    def _save(self) -> None:
        if self._busy:
            return
        selected = self._form_settings()
        if selected is None:
            return
        if (
            self._current.llm_credential_ref
            and selected.llm_preset not in SUBSCRIPTION_ROUTES
            and self._remember_key.isChecked()
            and not selected.llm_api_key
        ):
            self._notice("Enter the key again, or use Remove saved key before saving.")
            return
        self._selected = selected
        remember = self._remember_key.isChecked() and selected.llm_preset not in SUBSCRIPTION_ROUTES
        self._run_credential(
            "save",
            lambda: save_llm_settings(
                selected.llm_preset,
                selected.llm_api_key,
                selected.llm_base_url,
                selected.llm_model,
                remember_key=remember,
            ),
        )

    def _use_session(self) -> None:
        if self._busy:
            return
        selected = self._form_settings()
        if selected is not None:
            self.session_settings = selected
            self.accept()

    def _remove_key(self) -> None:
        if not self._busy:
            self.session_cleared = True
            self.session_settings = None
            self._run_credential("remove", remove_llm_key)

    def _connect_subscription(self) -> None:
        if self._busy:
            return
        preset = self._current_preset_value()
        if preset not in SUBSCRIPTION_ROUTES:
            return
        self._connect_cancel.clear()
        self._connected_preset = None
        self._connection_result = None
        self._connect_button.setText("Connect subscription…")
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setText("Save")
        self._connection_status.setText(
            f"Checking {SUBSCRIPTION_ROUTES[preset][0]}…\n"
            "If you are already signed in, no new browser login is needed."
        )

        def connect() -> ApplicationSettings:
            self._connection_result = connect_subscription(preset, cancel=self._connect_cancel)
            return ApplicationSettings(llm_preset=preset)

        self._run_credential("connect", connect)
        self._buttons.setEnabled(True)
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        self._notice(
            "Checking the selected subscription. Complete sign-in in your browser if asked. "
            "Cancel stops this attempt. No API billing or alternative model is selected."
        )

    def _setup_subscription(self) -> None:
        if self._busy:
            return
        preset = self._current_preset_value()
        if preset not in SUBSCRIPTION_ROUTES:
            return
        try:
            release = component_release(preset)
        except SubscriptionError as exc:
            self._notice(str(exc))
            return
        question = QMessageBox(self)
        question.setWindowTitle("Set up subscription sign-in?")
        question.setTextFormat(Qt.TextFormat.PlainText)
        question.setText(
            f"Download the {SUBSCRIPTION_ROUTES[preset][0]} sign-in component "
            f"({release['version']}) for this computer?"
        )
        question.setInformativeText(
            "GazeCut downloads directly from the provider, verifies the download, and "
            "keeps it in your private GazeCut folder. Allow up to 350 MB and five minutes. "
            "You can cancel. No transcript, account details or API keys are sent. "
            "Existing provider installations and logins are kept. "
            "Provider software and subscription terms apply.\n\n"
            f"Download: {release['url']}\nProvider setup information: {release['setup_url']}"
        )
        download = question.addButton("Download component", QMessageBox.ButtonRole.AcceptRole)
        keep = question.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        question.setDefaultButton(keep)
        question.setEscapeButton(keep)
        question.exec()
        if question.clickedButton() is not download:
            return
        self._connect_cancel.clear()
        self._connected_preset = None
        self._connect_button.setText("Connect subscription…")
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setText("Save")
        self._connection_status.setText("Preparing sign-in. Connection has not been verified.")

        def setup() -> ApplicationSettings:
            install_subscription_component(
                preset,
                consent=True,
                cancel=self._connect_cancel,
                progress=self._signals.progress.emit,
            )
            return ApplicationSettings(llm_preset=preset)

        self._run_credential("setup", setup)
        self._buttons.setEnabled(True)
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)

    def _run_credential(self, operation: str, action: Callable[[], ApplicationSettings]) -> None:
        self._busy = True
        self._operation = operation
        for widget in (
            self._preset_combo,
            self._key_edit,
            self._model_edit,
            self._url_edit,
            self._remember_key,
            self._buttons,
            self._session_button,
            self._remove_button,
            self._connect_button,
            self._setup_button,
        ):
            widget.setEnabled(False)
        self._notice(
            "Preparing the provider download. Cancel to stop."
            if operation == "setup"
            else "Checking the selected subscription. Complete browser sign-in if asked."
            if operation == "connect"
            else "Checking the computer's credential store. Complete or cancel any OS prompt."
        )
        signals = self._signals

        def work() -> None:
            try:
                result = action()
            except (CredentialStoreError, SubscriptionError) as exc:
                signals.finished.emit(None, str(exc))
            except Exception:
                if operation in {"connect", "setup"}:
                    signals.finished.emit(
                        None,
                        "Subscription connection failed. Your text is kept. "
                        "Check the selected sign-in component and retry. No API billing used.",
                    )
                    return
                signals.finished.emit(
                    None,
                    "Could not finish the settings change. Previous keys remain recoverable. "
                    "Check local settings access and retry, or use this session only.",
                )
            else:
                signals.finished.emit(result, "")

        self._worker = threading.Thread(target=work, name="gazecut-credentials", daemon=True)
        self._worker.start()

    def _credential_finished(self, result: object, error: str) -> None:
        self._busy = False
        for widget in (
            self._preset_combo,
            self._key_edit,
            self._model_edit,
            self._url_edit,
            self._remember_key,
            self._buttons,
            self._session_button,
            self._remove_button,
            self._connect_button,
            self._setup_button,
        ):
            widget.setEnabled(True)
        if self._operation == "setup":
            self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
            self._connection_status.setText(
                "Connection not checked. Choose Connect subscription after setup."
            )
            self._notice(
                "Subscription setup cancelled. Your selection was not saved."
                if self._connect_cancel.is_set()
                else error or "Sign-in component ready. Choose Connect subscription, then Save."
            )
            return
        if self._operation == "connect":
            self._scroll.verticalScrollBar().setValue(0)
            self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
            if self._connect_cancel.is_set():
                self._connection_status.setText(
                    "Connection cancelled. Choose Connect subscription to try again."
                )
                self._notice("Subscription connection cancelled. Your selection was not saved.")
            elif error:
                self._connection_status.setText("Subscription not connected.\n" + error)
                self._notice(error)
            else:
                self._connected_preset = result.llm_preset
                label = SUBSCRIPTION_ROUTES[result.llm_preset][0]
                detail = (
                    "Your existing login was verified. No new browser sign-in was needed."
                    if self._connection_result == SubscriptionConnection.EXISTING_LOGIN
                    else "Sign-in was completed and verified."
                )
                self._connection_status.setText(
                    f"Connected to {label}.\n{detail}\n"
                    "Next: Save connected subscription to use it for descriptions and titles."
                )
                self._connect_button.setText("Check connection again")
                self._buttons.button(QDialogButtonBox.StandardButton.Save).setText(
                    "Save connected subscription"
                )
                self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)
                self._notice(
                    "Subscription connected. Save to remember this choice on this computer."
                )
            return
        if error:
            self._notice(
                error + " Earlier or unfinished key entries may remain until removal succeeds."
            )
            return
        assert isinstance(result, ApplicationSettings)
        if self._operation == "load":
            self._key_edit.setText(result.llm_api_key or "")
            self._show_key_state()
        elif self._operation == "save":
            self.session_settings = (
                None
                if result.llm_credential_ref or not self._selected.llm_api_key
                else self._selected
            )
            self.accept()
        else:
            self.session_cleared = True
            self._current = result
            self.session_settings = None
            self._key_edit.clear()
            self._remember_key.setChecked(False)
            self._remove_button.setEnabled(False)
            self._notice("Saved keys removed. This does not erase copies in old backups.")

    def reject(self) -> None:
        if self._busy and self._operation in {"connect", "setup"}:
            self._connect_cancel.set()
            self._notice("Cancelling subscription setup or sign-in…")
            return
        if not self._busy:
            super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)
