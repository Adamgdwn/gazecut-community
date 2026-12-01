from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QResizeEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

YOUTUBE_STUDIO_URL = "https://studio.youtube.com/"


class PublishingDialog(QDialog):
    """Identify one video's existing files and hand control to the user's browser."""

    def __init__(self, video_path: Path, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Publishing files and YouTube")
        self.setMinimumWidth(560)
        self._video_path = video_path.absolute()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self._guidance = QLabel(
            "Review the finished MP4 before uploading. These files belong to the selected video. "
            "Captions and text are optional. Keep recovery files in their folder."
        )
        self._guidance.setWordWrap(True)
        layout.addWidget(self._guidance)

        files = (
            ("Video to upload", self._video_path),
            ("Captions (optional)", self._video_path.with_suffix(".srt")),
            (
                "Transcript, chapters and AI text (optional)",
                self._video_path.with_name(self._video_path.stem + "_describe.txt"),
            ),
        )
        for label_text, path in files:
            try:
                available = path.is_file() and path.stat().st_size > 0
            except OSError:
                available = False
            label = QLabel(label_text + (" · File present" if available else " · Unavailable"))
            label.setWordWrap(True)
            layout.addWidget(label)
            row = QHBoxLayout()
            field = QLineEdit(str(path))
            field.setReadOnly(True)
            field.setAccessibleName(label_text + " path")
            field.setToolTip(str(path))
            field.setCursorPosition(len(str(path)))
            label.setBuddy(field)
            row.addWidget(field, 1)
            copy = QPushButton("Copy path")
            copy.setAccessibleName("Copy " + label_text.lower() + " path")
            # An unavailable path is still useful for locating a moved file or drive.
            copy.clicked.connect(
                lambda checked=False, value=str(path): QGuiApplication.clipboard().setText(value)
            )
            row.addWidget(copy)
            layout.addLayout(row)

        self._review_note = QLabel(
            "File present means a non-empty file was found; review its contents. "
            "Saved text may be from an earlier attempt. Choose Save review in the text window "
            "to export your edits. Earlier caption files are unchanged when you edit prose; "
            "review their words and timing separately. If a file is unavailable, check the folder "
            "or reconnect its drive."
        )
        self._review_note.setWordWrap(True)
        layout.addWidget(self._review_note)
        self._studio_note = QLabel(
            "Open YouTube Studio opens your browser only. GazeCut sends no files, text or "
            "credentials. In Studio, choose Create > Upload videos and select the MP4 above. "
            "Choose Private for your first review; you control publication in Studio."
        )
        self._studio_note.setWordWrap(True)
        layout.addWidget(self._studio_note)
        self._status = QLabel("")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        self._status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._status)

        actions = QHBoxLayout()
        self._folder_button = QPushButton("Open folder")
        self._folder_button.clicked.connect(self._open_folder)
        actions.addWidget(self._folder_button)
        self._studio_button = QPushButton("Open YouTube Studio")
        self._studio_button.clicked.connect(self._open_studio)
        actions.addWidget(self._studio_button)
        actions.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        close.setDefault(True)
        actions.addWidget(close)
        layout.addLayout(actions)
        # Enter on an unrelated field must not launch an external application.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _open_folder(self) -> None:
        folder = self._video_path.parent
        try:
            opened = folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        except OSError:
            opened = False
        self._status.setText(
            "Folder sent to your file manager. Select the video by its filename above."
            if opened
            else "The folder could not be opened. Open it manually or reconnect its drive: "
            f"{folder}"
        )
        self._fit_notices()

    def _open_studio(self) -> None:
        opened = QDesktopServices.openUrl(QUrl(YOUTUBE_STUDIO_URL))
        self._status.setText(
            "YouTube Studio was sent to your browser. No files were sent. "
            "If no page appears, open studio.youtube.com manually."
            if opened
            else "The browser could not be opened. Open https://studio.youtube.com/ manually. "
            "No files were sent."
        )
        self._fit_notices()

    def _fit_notices(self) -> None:
        margins = self.layout().contentsMargins()
        width = self.width() - margins.left() - margins.right()
        for label in self.findChildren(QLabel):
            if label.wordWrap():
                label.setMinimumHeight(max(0, label.heightForWidth(width)))
        self.setMinimumHeight(self.layout().minimumHeightForWidth(self.width()))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_notices()
