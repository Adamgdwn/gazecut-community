from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from gazecut.describe import SPEECH_LANGUAGES, DescribeError, TranscriptionOptions


class TranscriptionOptionsDialog(QDialog):
    """Choose local speech hints before the first transcription of a video."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Prepare local transcript")
        self.setMinimumWidth(520)
        self.options = TranscriptionOptions()
        layout = QVBoxLayout(self)
        guidance = QLabel(
            "Your video is already saved. Transcript, captions and descriptions are optional; "
            "you can close this window and use Publishing files to upload the MP4.\n\n"
            "Transcription uses the included local Whisper base model. Names and technical "
            "terms can be wrong. Choose a known language and add spellings below to guide "
            "recognition, then listen and correct the transcript. Hints do not guarantee "
            "accuracy. Description settings do not improve speech recognition. "
            "Video, audio and these speech hints stay on this computer."
        )
        guidance.setWordWrap(True)
        layout.addWidget(guidance)
        self.language = QComboBox()
        for label, code in SPEECH_LANGUAGES:
            self.language.addItem(label, code)
        self.language.setAccessibleName("Speech language")
        language_label = QLabel("Speech language")
        language_label.setBuddy(self.language)
        layout.addWidget(language_label)
        layout.addWidget(self.language)
        self.vocabulary = QPlainTextEdit()
        self.vocabulary.setAccessibleName("Names and terms for speech recognition")
        self.vocabulary.setPlaceholderText(
            "Optional exact spellings, for example: Adam Goodwin, Red Deer, municipal utility"
        )
        self.vocabulary.setMinimumHeight(90)
        vocabulary_label = QLabel("Names and terms (optional, up to 1,000 characters)")
        vocabulary_label.setBuddy(self.vocabulary)
        layout.addWidget(vocabulary_label)
        layout.addWidget(self.vocabulary)
        self.notice = QLabel("Speech hints are saved privately with this video's review.")
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.prepare = buttons.addButton(
            "Prepare local transcript", QDialogButtonBox.ButtonRole.AcceptRole
        )
        buttons.accepted.connect(self._accept_options)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        layout.addWidget(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.vocabulary.textChanged.connect(self._validate)

    def _validate(self) -> bool:
        try:
            self.options = TranscriptionOptions(
                self.language.currentData(), self.vocabulary.toPlainText().strip()
            )
        except DescribeError as exc:
            self.notice.setText(str(exc))
            self.prepare.setEnabled(False)
            return False
        self.notice.setText("Speech hints are saved privately with this video's review.")
        self.prepare.setEnabled(True)
        return True

    def _accept_options(self) -> None:
        if self._validate():
            self.accept()


def choose_transcription_options(video: Path, parent=None) -> TranscriptionOptions | None:
    from gazecut.publishing_review import _review_path
    from gazecut.ui.describe_dialog import confirm_transcript_review

    if _review_path(video).exists():
        # A saved review always wins. Do not imply new options alter saved speech.
        return TranscriptionOptions() if confirm_transcript_review(parent) else None
    dialog = TranscriptionOptionsDialog(parent)
    return dialog.options if dialog.exec() == QDialog.DialogCode.Accepted else None
