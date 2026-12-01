"""Local-only licence import and installation code for personal onboarding."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from gazecut import __version__
from gazecut.licensing import (
    LicenceError,
    import_licence,
    installation_id,
    installed_licence,
    licence_directory,
)


class LicenceDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("GazeCut licence")
        self.setMinimumWidth(440)
        self.directory = licence_directory()
        self.major = int(__version__.split(".")[0])
        layout = QVBoxLayout(self)
        introduction = QLabel(
            "For personal onboarding, send this installation code to support@gazecut.com. "
            "Import the licence file returned for this installation. "
            "GazeCut checks licences locally and does not send this code automatically."
        )
        introduction.setWordWrap(True)
        layout.addWidget(introduction)
        label = QLabel("Installation code")
        self.code = QLineEdit()
        self.code.setReadOnly(True)
        self.code.setAccessibleName("Installation code")
        label.setBuddy(self.code)
        layout.addWidget(label)
        layout.addWidget(self.code)
        copy = QPushButton("Copy installation code")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.code.text()))
        layout.addWidget(copy)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.import_button = QPushButton("Import licence…")
        self.import_button.clicked.connect(self.choose_licence)
        layout.addWidget(self.import_button)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        try:
            self.code.setText(installation_id(self.directory))
        except (OSError, UnicodeError, LicenceError):
            self.status.setText(
                "Cannot read local licence information. Contact support@gazecut.com."
            )
            self.import_button.setEnabled(False)
            copy.setEnabled(False)
            return
        try:
            self.refresh()
        except (OSError, UnicodeError, LicenceError):
            self.status.setText(
                "The saved licence cannot be verified. Import a replacement or contact support."
            )

    def refresh(self):
        payload = installed_licence(self.directory, major_version=self.major)
        if payload is None:
            self.status.setText(
                "No purchased licence is installed. This evaluation build remains available. "
                "Importing a licence does not upload recordings or camera information."
            )
        else:
            self.status.setText(
                f"Licence verified for this installation. Major version {self.major} "
                f"can be used offline without a licence expiry. Support through "
                f"{payload['support_until']}. Activation slot {payload['activation_slot']} of 2."
            )

    def choose_licence(self):
        name, _ = QFileDialog.getOpenFileName(
            self, "Import GazeCut licence", "", "Licence (*.json)"
        )
        if not name:
            return
        try:
            import_licence(Path(name), self.directory, major_version=self.major)
            self.refresh()
        except LicenceError as error:
            self.status.setText(str(error))
        except (OSError, UnicodeError):
            self.status.setText(
                "Could not read or save the licence. Your previous licence is unchanged."
            )
