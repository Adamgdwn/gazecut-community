import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QMessageBox

from gazecut.application_directories import (
    temporary_demonstration_directories,
)
from gazecut.demonstration import SampleWorkflow, create_demonstration_window
from gazecut.device_setup import PhysicalSetupDialog
from gazecut.media.ffmpeg import locate_ffmpeg
from gazecut.workflow import StorageAssessment

pytestmark = pytest.mark.integration


def test_demo_clickthrough_records_sample(qtbot, monkeypatch):
    # This short 640x360 fixture tests real encoding and rendering, not whether a
    # shared CI disk can hold a physical recording. Low-disk rejection has its
    # own workflow test; production thresholds remain unchanged.
    monkeypatch.setattr(
        SampleWorkflow, "storage_assessment", lambda _: StorageAssessment(50 * 1024**3)
    )
    with temporary_demonstration_directories() as directories:
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes
        )
        window = create_demonstration_window(directories, locate_ffmpeg())
        qtbot.addWidget(window)
        window.show()
        original_exec = QDialog.exec

        def accept_equipment(dialog):
            if isinstance(dialog, PhysicalSetupDialog):
                QTimer.singleShot(
                    50, lambda: qtbot.mouseClick(dialog.continue_button, Qt.MouseButton.LeftButton)
                )
            return original_exec(dialog)

        monkeypatch.setattr(QDialog, "exec", accept_equipment)
        try:
            qtbot.mouseClick(window.idle_setup_cta_button, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(lambda: window._session_mode == "hardware_selected", timeout=10000)
            assert window.profile_combo.count() == 1
            assert window.profile_use_button.isEnabled()
            qtbot.mouseClick(window.profile_use_button, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(lambda: window._session_mode == "calibration_ready", timeout=15000)
            window.recording_name_input.setText("Demo take")
            qtbot.mouseClick(window.record_button, Qt.MouseButton.LeftButton)
            try:
                qtbot.waitUntil(
                    lambda: window._recording and not window._recording_start_pending, timeout=15000
                )
            except Exception as exc:
                snapshot = window._session.snapshot()
                exc.add_note(
                    f"Sample recording: mode={window._session_mode}, "
                    f"recording={window._recording}, pending={window._recording_start_pending}, "
                    f"preview={snapshot}, status={window.status_label.text()}"
                )
                raise
            qtbot.wait(3500)
            qtbot.mouseClick(window.pause_button, Qt.MouseButton.LeftButton)
            qtbot.wait(500)
            qtbot.mouseClick(window.pause_button, Qt.MouseButton.LeftButton)
            qtbot.wait(1000)
            qtbot.mouseClick(window.record_button, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(lambda: window._session_mode == "project_complete", timeout=25000)
            assert window._completed_videos[0].is_file()
            # Hosted Windows TEMP can use an 8.3 alias for the same directory.
            assert (
                window._completed_videos[0]
                .resolve()
                .is_relative_to(directories.recordings.resolve())
            )
            window.close()
        finally:
            if window._workflow is not None:
                window._workflow.stop_recording()
            window._recording = False
            window._processing = False
            window.close()
