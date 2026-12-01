from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from contextlib import suppress

from PySide6.QtCore import QIODevice, QObject, QSaveFile, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from gazecut import __version__
from gazecut.customer_support import (
    ORDER_RECOVERY_URL,
    SETUP_URL,
    SUPPORT_EMAIL,
    UPDATE_HELP_URL,
)
from gazecut.updates import UpdateCheckError, UpdateStatus, check_for_updates

UPDATE_STEPS = (
    "1. Finish and save your current recording or review, then close GazeCut before installing.\n\n"
    "2. Open your private order page from your purchase email. If you lost it, use Recover "
    "purchase link. Download the package for this computer. Use that existing purchase "
    "link for updates included with your purchase.\n\n"
    "3. Follow the official setup guide. Check the full SHA-256 on the order page and "
    "the platform trust checks. Windows must show Guided AI Labs Ltd; Mac must pass "
    "Gatekeeper; Linux must use the official release with its signing evidence. If trust "
    "verification fails, stop and contact support. Keep security protections enabled.\n\n"
    "4. Keep the previous build and install the new version using the platform instructions. "
    "Do not delete recordings, profiles or settings. GazeCut does not replace these through "
    "this update check.\n\n"
    "5. Open the new build, confirm its version in Help, run Test my setup and make a short "
    "recording before an important take. If the update fails, close it and reopen the retained "
    "previous build. Keep your videos and diagnostic report for support."
)


class _UpdateSignals(QObject):
    completed = Signal(object)


class SupportDialog(QDialog):
    """Review before export, and request public update metadata only on a click."""

    def __init__(
        self,
        report: str,
        guidance: str,
        parent: QWidget | None = None,
        *,
        update_checker: Callable[[], UpdateStatus] = check_for_updates,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("GazeCut help and updates")
        self.resize(720, 680)
        self.setMinimumSize(520, 420)
        self._report = report
        self._update_checker = update_checker
        self._pending = False
        self._closed = False
        self._signals = _UpdateSignals(self)
        self._signals.completed.connect(self._update_finished)
        layout = QVBoxLayout(self)
        installation = "installed package" if getattr(sys, "frozen", False) else "source build"
        self.version_label = QLabel(f"GazeCut {__version__} ({installation})")
        self.version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.version_label)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        help_page = QWidget()
        help_layout = QVBoxLayout(help_page)
        self.guidance_view = QPlainTextEdit()
        self.guidance_view.setReadOnly(True)
        self.guidance_view.setAccessibleName("Setup check explanation and recovery steps")
        self.guidance_view.setPlainText(guidance)
        help_layout.addWidget(self.guidance_view)
        self.review_button = QPushButton("Review diagnostic report")
        self.review_button.clicked.connect(lambda: self.tabs.setCurrentIndex(1))
        help_layout.addWidget(self.review_button)
        guide_button = QPushButton("Open setup guide")
        guide_button.clicked.connect(lambda: self._open_url(SETUP_URL))
        help_layout.addWidget(guide_button)
        self.updates_button = QPushButton("Check for updates")
        self.updates_button.clicked.connect(self.start_update_check)
        help_layout.addWidget(self.updates_button)
        contact = QLabel(f"Still stuck? Email {SUPPORT_EMAIL} with the report you reviewed.")
        contact.setWordWrap(True)
        help_layout.addWidget(contact)
        self._add_page(help_page, "Get help")

        report_page = QWidget()
        report_layout = QVBoxLayout(report_page)
        privacy = QLabel(
            "Review exactly what you will share below. It contains version, system, anonymous "
            "device modes and setup-check measurements. No recordings, transcripts, logs, "
            "device identities, file paths or credentials. Nothing is sent automatically."
        )
        privacy.setWordWrap(True)
        report_layout.addWidget(privacy)
        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setAccessibleName("Diagnostic report to review before sharing")
        self.report_view.setPlainText(report)
        report_layout.addWidget(self.report_view)
        report_buttons = QHBoxLayout()
        self.copy_button = QPushButton("Copy report")
        self.copy_button.clicked.connect(self._copy_report)
        report_buttons.addWidget(self.copy_button)
        self.save_button = QPushButton("Save report…")
        self.save_button.clicked.connect(self._save_report)
        report_buttons.addWidget(self.save_button)
        report_layout.addLayout(report_buttons)
        self._add_page(report_page, "Diagnostic report")

        update_page = QWidget()
        update_layout = QVBoxLayout(update_page)
        self.update_label = QLabel(
            "Check the latest published customer version. This contacts gazecut.com for public "
            "release information only. No report, licence or device details are sent. "
            "Your internet connection address is visible to the website as with any request."
        )
        self.update_label.setTextFormat(Qt.TextFormat.PlainText)
        self.update_label.setWordWrap(True)
        update_layout.addWidget(self.update_label)
        self.check_button = QPushButton("Check now")
        self.check_button.clicked.connect(self.start_update_check)
        update_layout.addWidget(self.check_button)
        steps = QPlainTextEdit()
        steps.setReadOnly(True)
        steps.setAccessibleName("Safe update and rollback instructions")
        steps.setPlainText(UPDATE_STEPS)
        update_layout.addWidget(steps)
        self.update_guide_button = QPushButton("Open update guide")
        self.update_guide_button.clicked.connect(lambda: self._open_url(UPDATE_HELP_URL))
        update_layout.addWidget(self.update_guide_button)
        recover_button = QPushButton("Recover purchase link")
        recover_button.clicked.connect(lambda: self._open_url(ORDER_RECOVERY_URL))
        update_layout.addWidget(recover_button)
        self._add_page(update_page, "Updates")

        self.feedback_label = QLabel()
        self.feedback_label.setWordWrap(True)
        self.feedback_label.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback_label.setAccessibleName("Help action result")
        layout.addWidget(self.feedback_label)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        layout.addWidget(close)

    def _add_page(self, page: QWidget, title: str) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, title)

    def _copy_report(self) -> None:
        QApplication.clipboard().setText(self._report)
        self.feedback_label.setText(
            "Report copied. Review it before pasting into your support email."
        )

    def _save_report(self) -> None:
        filename, _filter = QFileDialog.getSaveFileName(
            self,
            "Save reviewed diagnostic report",
            "GazeCut-diagnostic-report.json",
            "JSON (*.json)",
        )
        if not filename:
            return
        output = QSaveFile(filename)
        payload = self._report.encode("utf-8")
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            self.feedback_label.setText(
                "Report could not be saved. Choose a writable folder or copy the report."
            )
            return
        if output.write(payload) != len(payload) or not output.commit():
            output.cancelWriting()
            self.feedback_label.setText(
                "Report could not be saved. Choose a writable folder or copy the report."
            )
            return
        self.feedback_label.setText(
            "Report saved. Attach that file to your support email when ready."
        )

    def _open_url(self, url: str) -> None:
        if not QDesktopServices.openUrl(QUrl(url)):
            self.feedback_label.setText(
                f"The browser could not open. Open this address manually: {url}"
            )

    def start_update_check(self) -> None:
        self.tabs.setCurrentIndex(2)
        if self._pending or self._closed:
            return
        self._pending = True
        self.check_button.setEnabled(False)
        self.updates_button.setEnabled(False)
        self.update_label.setText(
            "Checking published release information… You can close this window."
        )
        signals = self._signals

        def run() -> None:
            try:
                result = self._update_checker()
            except UpdateCheckError as exc:
                result = str(exc)
            except Exception:
                result = (
                    "GazeCut could not complete the update check. Use the official update guide "
                    "or contact support. Your app and saved work have not changed."
                )
            with suppress(RuntimeError):
                # A deleted dialog never blocks on the bounded network request.
                signals.completed.emit(result)

        threading.Thread(target=run, daemon=True, name="gazecut-update-check").start()

    def _update_finished(self, result: UpdateStatus | str) -> None:
        if self._closed:
            return
        self._pending = False
        self.check_button.setEnabled(True)
        self.updates_button.setEnabled(True)
        self.update_label.setText(result.message if isinstance(result, UpdateStatus) else result)

    def done(self, result: int) -> None:
        self._closed = True
        super().done(result)
