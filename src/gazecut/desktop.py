from __future__ import annotations

import logging
import math
import os
import platform
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QPointF, QProcess, QRectF, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QScreen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gazecut import __version__
from gazecut.application_log import (
    LOGGER_NAME,
    close_application_logging,
    configure_application_logging,
)
from gazecut.calibration_profiles import (
    AcceptedCalibration,
    CalibrationProfile,
    CalibrationProfileError,
    CalibrationProfileStore,
    DuplicateCalibrationProfileNameError,
    accepted_calibration_from_status,
)
from gazecut.calibration_workflow import (
    CalibrationCoordinator,
    CalibrationPhase,
    CalibrationStatus,
    DirectionObserver,
    PhysicalCalibrationBundle,
    build_physical_calibration,
    build_physical_observer,
)
from gazecut.capture_optimization import (
    CaptureLoadAssessment,
    CaptureOptimizationError,
    CaptureOptimizationStore,
    CapturePreset,
    CaptureResourceSample,
    assess_capture_load,
    detect_machine_capacity,
    machine_fingerprint,
    next_lower_preset,
    sample_capture_resources,
    selection_for_preset,
    setup_fingerprint,
)
from gazecut.customer_support import device_check_guidance, diagnostic_report
from gazecut.device_setup import (
    MacHardwarePreviewDisabled,
    PhysicalSetupChoice,
    choose_physical_inputs,
    connect_phone_camera,
    discover_device_inventory,
)
from gazecut.director import RESPONSIVE_PRESET, STABLE_PRESET, DirectorPreset, DirectorStatus
from gazecut.exception_hooks import install_exception_hooks
from gazecut.linux_launcher import DESKTOP_ID as LINUX_DESKTOP_ID
from gazecut.media.backend import (
    MediaInputRouter,
    media_backend_for_platform,
    media_input_router_for_selection,
)
from gazecut.media.devices import DeviceInventory, PhysicalInputSelection
from gazecut.media.ffmpeg import (
    FfmpegExecutables,
    FfmpegNotFoundError,
    locate_ffmpeg,
    probe_ffmpeg,
)
from gazecut.media.physical import (
    MINIMUM_MICROPHONE_PEAK_DBFS,
    DeviceCheckAssessment,
    PhysicalPreviewSession,
    PhysicalSyncSession,
    assess_device_check,
    physical_failure_message,
)
from gazecut.media.preview import (
    PreviewFrame,
    PreviewProcessError,
    PreviewSpec,
    SyntheticPreviewSession,
)
from gazecut.media.screen_capture import (
    ScreenCaptureBackend,
    ScreenCaptureError,
    ScreenCaptureSource,
    screen_capture_backend_for_platform,
)
from gazecut.phone_camera import PHONE_CAMERA_BACKEND_NAME, PhoneCameraError, PhoneCameraProvider
from gazecut.physical_setup import (
    CALIBRATION_COMPATIBILITY_VERSION,
    CAPTURE_TIMESTAMP_SYNC_METHOD,
    MAX_CAMERA_SYNC_CORRECTION_FRAMES,
    SOURCE_SYNC_FPS,
    PhysicalRecordingSetup,
)
from gazecut.presentation import (
    LAYOUT_BOTTOM_LEFT,
    LAYOUT_BOTTOM_RIGHT,
    LAYOUT_TOP_LEFT,
    LAYOUT_TOP_RIGHT,
    PRESENTATION_PROGRAM_SPEC,
    OverlayLayout,
    ProgramView,
)
from gazecut.recovery import (
    RecoveryCandidate,
    RecoveryScanResult,
    recover_and_render,
    scan_recoverable_sessions,
)
from gazecut.runtime_paths import application_icon_path
from gazecut.session import RecordingNameError, default_session_root, normalize_recording_name
from gazecut.settings import (
    SettingsDataError,
    dismiss_recovery_session,
    get_or_create_camera_link_profile_identity,
    load_settings,
    recovery_output_roots,
    remember_output_root,
)
from gazecut.synchronization import (
    SYNC_TEST_DURATION_MS,
    SyncFeatureCollector,
    SyncGuidePhase,
    SyncGuideState,
    SyncMeasurement,
    SyncMeasurementError,
    sync_guide_state_at,
)
from gazecut.ui.preview import (
    DEVICE_FIRST_FRAME_TIMEOUT_MS,
    PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS,
    PreviewController,
    PreviewSession,
    qimage_from_bgr24,
)
from gazecut.workflow import (
    CompletedSession,
    PhysicalRecordingWorkflow,
    RecordingWorkflowError,
    SyntheticDemoWorkflow,
)

WINDOW_TITLE = "GazeCut"
WINDOW_DEFAULT_SIZE = (1440, 900)
WINDOW_MINIMUM_SIZE = (1100, 700)
DEVICE_RELEASE_DELAY_MS = 750
DISK_CHECK_INTERVAL_MS = 60_000
RECORDING_COUNTDOWN_SECONDS = 3
MICROPHONE_METER_FLOOR_DBFS = -80.0
PRESENTATION_PREVIEW_INTERVAL_MS = 200
PRESENTATION_PREVIEW_FPS = 5
PRESENTATION_PREVIEW_GRAB_FPS = 30
PRESENTATION_PREVIEW_TIMEOUT_MS = 3_000
PICTURE_IN_PICTURE_GUIDANCE = "Choose Screen + camera above"
COMBO_MINIMUM_CHARACTERS = 12
PROFILE_SCREEN_CONTROLS_GUIDANCE = (
    "Screen and picture-in-picture choices appear after the profile and device check."
)
CAMERA_ONLY_START_TEXT = "Start recording"
FINISH_RECORDING_TEXT = "Finish and create video"
PREPARATION_GO_BACK_TEXT = "Go back"
PREPARATION_GO_BACK_STATUS = (
    "You went back before the final video began. Nothing was lost: your cameras and "
    "microphone are still selected and the recording source is kept. Check the "
    "microphone, then choose a saved profile to start again."
)
PRESENTATION_LAYOUT_CHOICES = (
    ("Bottom right", LAYOUT_BOTTOM_RIGHT),
    ("Bottom left", LAYOUT_BOTTOM_LEFT),
    ("Top right", LAYOUT_TOP_RIGHT),
    ("Top left", LAYOUT_TOP_LEFT),
)
APPLICATION_ICON_PATH = application_icon_path()
logger = logging.getLogger(f"{LOGGER_NAME}.desktop")

APPLICATION_STYLE = """
QWidget {
    background: #f0ece2;
    color: #1a1510;
    font-size: 15px;
}
QLabel {
    background: transparent;
}
QFrame#Header, QFrame#StatusBar {
    background: #ffffff;
    border: 1px solid #e0dbd0;
    border-radius: 12px;
}
QScrollArea#CalibrationScroll, QWidget#CalibrationViewport, QWidget#CalibrationControls {
    background: #f8f5f0;
    border: none;
}
QLabel#Title {
    font-size: 28px;
    font-weight: 700;
}
QLabel#CalibrationInstruction {
    font-size: 18px;
    font-weight: 700;
}
QLabel#Subtitle, QLabel#FrameStats {
    color: #6e6858;
}
QLabel#SessionStatus {
    background: transparent;
    color: #455468;
    border: none;
    font-size: 13px;
    font-weight: 600;
    padding: 0;
}
QLabel#StatusLive {
    color: #1a8a4a;
    font-weight: 600;
}
QLabel#StatusWaiting {
    color: #b06818;
    font-weight: 600;
}
QLabel#StatusError {
    color: #c03030;
    font-weight: 600;
}
QLabel#StatusProcessing {
    color: #235fb8;
    font-weight: 600;
}
QLabel#SyncStage {
    color: #235fb8;
    font-size: 22px;
    font-weight: 700;
}
QLabel#SyncStage[syncPhase="clap_now"] {
    color: #c03848;
    font-size: 28px;
}
QLabel#SyncStage[syncPhase="ready"] {
    color: #1a8a4a;
}
QLabel#SyncStage[syncPhase="error"] {
    color: #c03030;
}
QPushButton {
    background: #eeeae0;
    border: 1px solid #cdc8bc;
    border-radius: 8px;
    min-height: 38px;
    padding: 0 18px;
    font-weight: 600;
    color: #1a1510;
}
QPushButton:hover {
    background: #e4dfd4;
    border-color: #bdb8ac;
}
QPushButton[buttonRole="primary"] {
    background: #235fb8;
    border-color: #3270cc;
    color: #ffffff;
}
QPushButton[buttonRole="primary"]:hover {
    background: #2d6ec8;
}
QPushButton[sceneChoice="true"] {
    min-width: 142px;
}
QPushButton[sceneChoice="true"]:checked {
    background: #235fb8;
    border: 2px solid #7cb4f0;
    color: #ffffff;
}
QPushButton[sceneChoice="true"]:checked:disabled {
    background: #dce8f8;
    border-color: #7cb4f0;
    color: #4a6890;
}
QPushButton:focus, QLineEdit:focus, QComboBox:focus {
    border: 2px solid #7cb4f0;
}
QPushButton:disabled {
    background: #e8e3d8;
    border-color: #d0cabe;
    color: #a8a494;
}
QPushButton#RecordButton {
    background: #bf3550;
    border-color: #e05070;
    color: #ffffff;
}
QPushButton#RecordButton:hover {
    background: #cc3c5a;
}
QPushButton#RecordButton:disabled {
    background: #e8e3d8;
    border-color: #d0cabe;
    color: #a8a494;
}
QPushButton#PauseButton {
    background: #8a5c1a;
    border-color: #c47a2c;
    color: #ffffff;
}
QPushButton#PauseButton:hover {
    background: #a06a1f;
}
QPushButton#PauseButton:disabled {
    background: #e8e3d8;
    border-color: #d0cabe;
    color: #a8a494;
}
QLineEdit, QComboBox {
    background: #ffffff;
    border: 1px solid #cdc8bc;
    border-radius: 7px;
    min-height: 38px;
    padding: 0 10px;
    color: #1a1510;
}
QComboBox QAbstractItemView {
    background: #ffffff;
    border: 1px solid #cdc8bc;
    color: #1a1510;
    selection-background-color: #235fb8;
    selection-color: #ffffff;
}
QProgressBar {
    background: #e8e3d8;
    border: 1px solid #d0cabe;
    border-radius: 6px;
    min-height: 12px;
    max-height: 12px;
}
QProgressBar::chunk {
    background: #235fb8;
    border-radius: 5px;
}
QProgressBar#MicrophoneMeter {
    min-height: 18px;
    max-height: 18px;
}
QProgressBar#MicrophoneMeter[micState="quiet"]::chunk {
    background: #e8952e;
}
QProgressBar#MicrophoneMeter[micState="ready"]::chunk {
    background: #2a9060;
}
QFrame#FirstSetupCard, QFrame#IdleWelcomeCard {
    background: transparent;
    border: none;
    border-radius: 24px;
}
QFrame#CompletionCard {
    background: transparent;
    border: none;
    border-radius: 24px;
}
QFrame#CameraSetupCard {
    background: transparent;
    border: none;
    border-radius: 24px;
}
QWidget#CameraWorkingOverlay {
    background: rgba(4, 12, 24, 176);
}
QFrame#CameraWorkingCard {
    background: rgba(8, 23, 39, 246);
    border: 1px solid rgba(112, 225, 206, 120);
    border-radius: 22px;
}
QWidget#GazeCutWorkingSpinner {
    background: transparent;
}
QLabel#CameraWorkingEyebrow {
    color: #70e1ce;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.12em;
}
QLabel#CameraWorkingTitle {
    color: #ffffff;
    font-size: 27px;
    font-weight: 700;
}
QLabel#CameraWorkingDetail {
    color: #c6d0de;
    font-size: 14px;
}
QWidget#CameraSetupCopy {
    background: transparent;
}
QLabel#CameraSetupEyebrow {
    color: #70e1ce;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.12em;
}
QLabel#CameraSetupTitle {
    color: #ffffff;
    font-size: 34px;
    font-weight: 700;
}
QLabel#CameraSetupDescription {
    color: #c6d0de;
    font-size: 15px;
}
QFrame#CameraSetupControls {
    background: rgba(4, 12, 24, 232);
    border: 1px solid rgba(149, 175, 198, 110);
    border-radius: 16px;
}
QFrame#CameraSetupControls QLabel#Subtitle {
    color: #d6dee8;
}
QComboBox#CameraSetupProfileCombo {
    background: rgba(10, 25, 42, 235);
    border: 1px solid rgba(149, 175, 198, 135);
    border-radius: 9px;
    color: #ffffff;
    min-height: 42px;
    padding: 0 12px;
}
QComboBox#CameraSetupProfileCombo:focus {
    border: 2px solid #70e1ce;
}
QComboBox#CameraSetupProfileCombo QAbstractItemView {
    background: #0d1d2e;
    border: 1px solid #617b93;
    color: #ffffff;
    selection-background-color: #ef6548;
    selection-color: #ffffff;
}
QPushButton[cameraSetupAction="true"] {
    background: rgba(12, 30, 49, 232);
    border: 1px solid rgba(149, 175, 198, 130);
    border-radius: 9px;
    color: #f3f7fb;
    min-height: 42px;
    padding: 0 15px;
}
QPushButton[cameraSetupAction="true"]:hover {
    background: rgba(29, 57, 80, 242);
    border-color: #70e1ce;
}
QPushButton#CameraSetupPrimary,
QPushButton[buttonRole="cameraSetupPrimary"] {
    background: #ef6548;
    border: 1px solid #ff917a;
    color: #ffffff;
}
QPushButton#CameraSetupPrimary:hover,
QPushButton[buttonRole="cameraSetupPrimary"]:hover {
    background: #f5775c;
    border-color: #ffad9a;
}
QPushButton#CameraSetupPrimary:disabled {
    background: #263442;
    border-color: #526170;
    color: #b8c1cb;
}
QPushButton[buttonRole="cameraSetupSecondary"] {
    background: #0d1d2e;
    border: 1px solid #58738d;
    color: #ffffff;
}
QPushButton[buttonRole="cameraSetupSecondary"]:hover {
    background: #19354d;
    border-color: #70e1ce;
}
QFrame#CompletionControls {
    background: rgba(4, 12, 24, 232);
    border: 1px solid rgba(149, 175, 198, 110);
    border-radius: 18px;
}
QLabel#CompletionEyebrow {
    color: #70e1ce;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.12em;
}
QLabel#CompletionTitle {
    color: #ffffff;
    font-size: 34px;
    font-weight: 700;
}
QLabel#CompletionPromise {
    color: #ffffff;
    font-size: 16px;
    font-weight: 700;
}
QLabel#CompletionSummary, QLabel#CompletionDescription {
    color: #c6d0de;
}
QComboBox#CompletedVideosCombo {
    background: rgba(10, 25, 42, 235);
    border: 1px solid rgba(149, 175, 198, 135);
    border-radius: 9px;
    color: #ffffff;
    min-height: 42px;
    padding: 0 12px;
}
QComboBox#CompletedVideosCombo:focus {
    border: 2px solid #70e1ce;
}
QComboBox#CompletedVideosCombo QAbstractItemView {
    background: #0d1d2e;
    border: 1px solid #617b93;
    color: #ffffff;
    selection-background-color: #ef6548;
    selection-color: #ffffff;
}
QPushButton[completionAction="true"] {
    background: rgba(12, 30, 49, 225);
    border: 1px solid rgba(149, 175, 198, 130);
    border-radius: 9px;
    color: #f3f7fb;
    min-height: 42px;
    padding: 0 16px;
}
QPushButton[completionAction="true"]:hover {
    background: rgba(29, 57, 80, 238);
    border-color: #70e1ce;
}
QPushButton[completionAction="true"]:disabled {
    background: #172330;
    border-color: #465564;
    color: #8995a2;
}
QPushButton#CompletionPrimary {
    background: #ef6548;
    border: 1px solid #ff917a;
    color: #ffffff;
}
QPushButton#CompletionPrimary:hover {
    background: #f5775c;
    border-color: #ffad9a;
}
QPushButton#NextButton {
    background: #0d1d2e;
    border: 1px solid #58738d;
    color: #ffffff;
    min-height: 42px;
}
QPushButton#NextButton:hover {
    background: #19354d;
    border-color: #70e1ce;
}
QPushButton#NextButton:disabled {
    background: #263543;
    border-color: #4d6174;
    color: #8fa0af;
}
QLabel#CreatorEyebrow {
    color: #70e1ce;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.12em;
}
QLabel#CreatorHeading {
    font-size: 36px;
    font-weight: 700;
    color: #f8fbff;
}
QLabel#CreatorDescription {
    color: #c6d0de;
    font-size: 16px;
}
QLabel#CreatorPromise {
    color: #ffffff;
    font-size: 14px;
    font-weight: 700;
}
QFrame#CreatorBenefit {
    background: rgba(7, 18, 33, 198);
    border: 1px solid rgba(139, 164, 190, 96);
    border-radius: 12px;
}
QLabel#CreatorBenefitTitle {
    color: #ff917a;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
}
QLabel#CreatorBenefitBody {
    color: #f3f7fb;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#FirstSetupCTA, QPushButton#IdleSetupCTA {
    background: #ef6548;
    border: 1px solid #ff8f77;
    border-radius: 10px;
    color: #ffffff;
    font-size: 16px;
    min-height: 48px;
    padding: 0 26px;
}
QPushButton#FirstSetupCTA:hover, QPushButton#IdleSetupCTA:hover {
    background: #f5775c;
    border-color: #ffad9a;
}
QFrame#DeviceBar {
    background: transparent;
    border: none;
    border-radius: 0;
}
QFrame#MicPanel {
    background: transparent;
    border: none;
    border-radius: 0;
}
QFrame#RecoveryPanel {
    background: #fef9f0;
    border: 1px solid #e8d8b8;
    border-left: 3px solid #c47a2c;
    border-radius: 8px;
}
QFrame#StepStrip {
    background: transparent;
    border: none;
}
QFrame#StepConnector {
    background: #dedad0;
    border: none;
    min-height: 2px;
    max-height: 2px;
    border-radius: 1px;
}
QLabel#StepDot {
    background: #dedad0;
    color: #a0998e;
    border-radius: 10px;
    min-width: 20px;
    max-width: 20px;
    min-height: 20px;
    max-height: 20px;
    font-size: 11px;
    font-weight: 700;
}
QLabel#StepDot[stepState="active"] {
    background: #ef6548;
    color: #ffffff;
}
QLabel#StepDot[stepState="done"] {
    background: #dff4ef;
    color: #167464;
}
QLabel#StepLabel {
    color: #a0998e;
    font-size: 11px;
    font-weight: 600;
}
QLabel#StepLabel[stepState="active"] {
    color: #1a1510;
    font-weight: 700;
}
QLabel#StepLabel[stepState="done"] {
    color: #167464;
}
"""


def build_physical_recording_workflow(
    demo_workflow: SyntheticDemoWorkflow,
    selection: PhysicalInputSelection,
    accepted: AcceptedCalibration,
    observer: DirectionObserver,
    director_preset: DirectorPreset = STABLE_PRESET,
    input_router: MediaInputRouter | None = None,
) -> PhysicalRecordingWorkflow:
    return PhysicalRecordingWorkflow(
        demo_workflow.executables,
        ffmpeg_version=demo_workflow.ffmpeg_version,
        encoder=demo_workflow.encoder,
        setup=PhysicalRecordingSetup.from_selection(selection).with_frame_corrections(
            accepted.sync_correction_frames
        ),
        calibrations=accepted.calibrations,
        calibration_quality=accepted.quality,
        calibration_profile=accepted.profile_reference,
        output_root=demo_workflow.output_root,
        director_preset=director_preset,
        prepared_observer=observer,
        input_router=input_router,
    )


def _ui_font(point_size: int) -> QFont:
    """Use the active platform UI family consistently in custom-painted widgets."""
    font = QFont(QApplication.font())
    font.setPointSize(point_size)
    return font


def _draw_recording_start_overlay(
    painter: QPainter,
    target: QRectF,
    text: str | None,
) -> None:
    if text is None:
        return
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(5, 8, 13, 175))
    painter.drawRoundedRect(target.adjusted(12, 12, -12, -12), 18, 18)
    painter.setPen(QColor("#ffffff"))
    point_size = 72 if text.isdecimal() else 24
    font = _ui_font(point_size)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(target, Qt.AlignmentFlag.AlignCenter, text)
    painter.restore()


def let_combo_shrink(combo: QComboBox) -> None:
    """Let a combo box take the width its row can spare.

    A combo box's minimum width is otherwise whatever its longest entry needs, and
    that minimum propagates up every enclosing layout. One long option can therefore
    force a whole panel wider than the window allows, and inside a scroll area with
    no horizontal bar the excess is clipped rather than reported. Bounding the
    minimum lets the closed combo elide instead; the full text stays in the
    drop-down and in the tooltip.
    """
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(COMBO_MINIMUM_CHARACTERS)
    combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)


def _creator_benefit(title: str, body: str) -> QFrame:
    benefit = QFrame()
    benefit.setObjectName("CreatorBenefit")
    layout = QVBoxLayout(benefit)
    layout.setContentsMargins(12, 9, 12, 9)
    layout.setSpacing(2)
    title_label = QLabel(title)
    title_label.setObjectName("CreatorBenefitTitle")
    body_label = QLabel(body)
    body_label.setObjectName("CreatorBenefitBody")
    body_label.setWordWrap(True)
    layout.addWidget(title_label)
    layout.addWidget(body_label)
    return benefit


class CreatorWorkflowCard(QFrame):
    """Paint the creator workflow as a premium, full-card studio scene."""

    _BACKGROUND_PATH = Path(__file__).with_name("resources") / "creator-workflow-premium.png"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._background_image = QImage(str(self._BACKGROUND_PATH))
        self.setAccessibleName(
            "Creator workflow from three camera views to a finished video, transcript, "
            "and description"
        )

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        bounds = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if bounds.width() <= 0 or bounds.height() <= 0:
            return

        card_path = QPainterPath()
        card_path.addRoundedRect(bounds, 24, 24)
        painter.save()
        painter.setClipPath(card_path)

        fallback = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        fallback.setColorAt(0.0, QColor("#071221"))
        fallback.setColorAt(1.0, QColor("#15314b"))
        painter.fillRect(bounds, QBrush(fallback))

        if not self._background_image.isNull():
            source = _aspect_fill_source_rect(
                QRectF(self._background_image.rect()),
                bounds.width() / bounds.height(),
            )
            painter.drawImage(bounds, self._background_image, source)

        copy_scrim = QLinearGradient(
            bounds.topLeft(),
            QPointF(bounds.left() + bounds.width() * 0.72, bounds.top()),
        )
        copy_scrim.setColorAt(0.0, QColor(4, 12, 24, 252))
        copy_scrim.setColorAt(0.52, QColor(4, 12, 24, 235))
        copy_scrim.setColorAt(0.78, QColor(4, 12, 24, 112))
        copy_scrim.setColorAt(1.0, QColor(4, 12, 24, 12))
        painter.fillRect(bounds, QBrush(copy_scrim))

        vertical_scrim = QLinearGradient(bounds.topLeft(), bounds.bottomLeft())
        vertical_scrim.setColorAt(0.0, QColor(4, 12, 24, 28))
        vertical_scrim.setColorAt(0.62, QColor(4, 12, 24, 8))
        vertical_scrim.setColorAt(1.0, QColor(4, 12, 24, 105))
        painter.fillRect(bounds, QBrush(vertical_scrim))
        painter.restore()

        painter.setPen(QPen(QColor(100, 134, 165, 105), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bounds, 24, 24)


class CompletionRoomCard(QFrame):
    """Paint the saved-video workspace over a premium analog cutting room."""

    _BACKGROUND_PATH = Path(__file__).with_name("resources") / "cutting-room-premium.png"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._background_image = QImage(str(self._BACKGROUND_PATH))
        self.setAccessibleName(
            "Saved-video actions over an old-school film cutting room representing editing "
            "time already saved"
        )

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        bounds = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if bounds.width() <= 0 or bounds.height() <= 0:
            return

        card_path = QPainterPath()
        card_path.addRoundedRect(bounds, 24, 24)
        painter.save()
        painter.setClipPath(card_path)

        fallback = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        fallback.setColorAt(0.0, QColor("#06111f"))
        fallback.setColorAt(1.0, QColor("#2b211c"))
        painter.fillRect(bounds, QBrush(fallback))

        if not self._background_image.isNull():
            source = _aspect_fill_source_rect(
                QRectF(self._background_image.rect()),
                bounds.width() / bounds.height(),
            )
            painter.drawImage(bounds, self._background_image, source)

        copy_scrim = QLinearGradient(
            bounds.topLeft(),
            QPointF(bounds.left() + bounds.width() * 0.72, bounds.top()),
        )
        copy_scrim.setColorAt(0.0, QColor(3, 10, 20, 238))
        copy_scrim.setColorAt(0.54, QColor(3, 10, 20, 188))
        copy_scrim.setColorAt(0.82, QColor(3, 10, 20, 62))
        copy_scrim.setColorAt(1.0, QColor(3, 10, 20, 4))
        painter.fillRect(bounds, QBrush(copy_scrim))

        vertical_scrim = QLinearGradient(bounds.topLeft(), bounds.bottomLeft())
        vertical_scrim.setColorAt(0.0, QColor(3, 10, 20, 22))
        vertical_scrim.setColorAt(0.68, QColor(3, 10, 20, 5))
        vertical_scrim.setColorAt(1.0, QColor(3, 10, 20, 90))
        painter.fillRect(bounds, QBrush(vertical_scrim))
        painter.restore()

        painter.setPen(QPen(QColor(143, 116, 91, 135), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bounds, 24, 24)


class CameraSetupRoomCard(QFrame):
    """Paint saved camera setup choices over a premium camera prep room."""

    _BACKGROUND_PATH = Path(__file__).with_name("resources") / "camera-prep-room-premium.png"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._background_image = QImage(str(self._BACKGROUND_PATH))
        self.setAccessibleName(
            "Saved camera setup choices over a professional camera preparation room"
        )

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        bounds = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if bounds.width() <= 0 or bounds.height() <= 0:
            return

        card_path = QPainterPath()
        card_path.addRoundedRect(bounds, 24, 24)
        painter.save()
        painter.setClipPath(card_path)

        fallback = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        fallback.setColorAt(0.0, QColor("#06111f"))
        fallback.setColorAt(1.0, QColor("#2b211c"))
        painter.fillRect(bounds, QBrush(fallback))

        if not self._background_image.isNull():
            source = _aspect_fill_source_rect(
                QRectF(self._background_image.rect()),
                bounds.width() / bounds.height(),
            )
            painter.drawImage(bounds, self._background_image, source)

        copy_scrim = QLinearGradient(
            bounds.topLeft(),
            QPointF(bounds.left() + bounds.width() * 0.72, bounds.top()),
        )
        copy_scrim.setColorAt(0.0, QColor(3, 10, 20, 248))
        copy_scrim.setColorAt(0.54, QColor(3, 10, 20, 218))
        copy_scrim.setColorAt(0.82, QColor(3, 10, 20, 68))
        copy_scrim.setColorAt(1.0, QColor(3, 10, 20, 3))
        painter.fillRect(bounds, QBrush(copy_scrim))

        vertical_scrim = QLinearGradient(bounds.topLeft(), bounds.bottomLeft())
        vertical_scrim.setColorAt(0.0, QColor(3, 10, 20, 18))
        vertical_scrim.setColorAt(0.68, QColor(3, 10, 20, 6))
        vertical_scrim.setColorAt(1.0, QColor(3, 10, 20, 105))
        painter.fillRect(bounds, QBrush(vertical_scrim))
        painter.restore()

        painter.setPen(QPen(QColor(143, 116, 91, 145), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bounds, 24, 24)


class GazeCutWorkingSpinner(QWidget):
    """Animate the packaged GazeCut icon during camera preparation."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GazeCutWorkingSpinner")
        self.setAccessibleName("GazeCut is working")
        self.setFixedSize(120, 120)
        self._icon_image = QIcon(str(APPLICATION_ICON_PATH)).pixmap(96, 96).toImage()
        self._icon_source_bounds = QRectF(self._icon_image.rect())
        self._phase_degrees = 0
        self._animation_timer = QTimer(self)
        self._animation_timer.setInterval(36)
        self._animation_timer.timeout.connect(self._advance)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._animation_timer.start()

    def hideEvent(self, event) -> None:
        self._animation_timer.stop()
        super().hideEvent(event)

    @Slot()
    def _advance(self) -> None:
        self._phase_degrees = (self._phase_degrees + 5) % 360
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        bounds = QRectF(self.rect()).adjusted(7, 7, -7, -7)

        pulse = (math.sin(math.radians(self._phase_degrees * 2)) + 1.0) / 2.0
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(112, 225, 206, round(30 + pulse * 42)), 2.0))
        painter.drawEllipse(bounds.adjusted(6, 6, -6, -6))

        painter.save()
        painter.translate(bounds.center())
        painter.rotate(self._phase_degrees)
        painter.translate(-bounds.center())
        painter.setPen(
            QPen(
                QColor("#70e1ce"),
                4.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
        )
        painter.drawArc(bounds, 18 * 16, 112 * 16)
        painter.setPen(
            QPen(
                QColor("#ef6548"),
                4.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
        )
        painter.drawArc(bounds, 198 * 16, 72 * 16)
        painter.restore()

        if not self._icon_image.isNull():
            icon_width = 82.0
            icon_height = icon_width * (
                self._icon_source_bounds.height() / self._icon_source_bounds.width()
            )
            icon_bounds = QRectF(
                (self.width() - icon_width) / 2,
                (self.height() - icon_height) / 2,
                icon_width,
                icon_height,
            )
            painter.drawImage(icon_bounds, self._icon_image, self._icon_source_bounds)


class CameraWorkingOverlay(QWidget):
    """Center a branded camera-loading signal over the current workflow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CameraWorkingOverlay")
        self.setAccessibleName("GazeCut camera preparation in progress")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        overlay_layout = QVBoxLayout(self)
        overlay_layout.setContentsMargins(28, 28, 28, 28)
        overlay_layout.addStretch(1)

        card = QFrame()
        card.setObjectName("CameraWorkingCard")
        card.setMinimumWidth(520)
        card.setMaximumWidth(570)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(34, 26, 34, 28)
        card_layout.setSpacing(8)

        self.spinner = GazeCutWorkingSpinner()
        self.eyebrow = QLabel("GUIDED AI LABS")
        self.eyebrow.setObjectName("CameraWorkingEyebrow")
        self.eyebrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel("Opening your camera views")
        self.title.setObjectName("CameraWorkingTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setWordWrap(True)
        self.detail = QLabel(
            "GazeCut is connecting every selected camera. Live views will appear here."
        )
        self.detail.setObjectName("CameraWorkingDetail")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail.setWordWrap(True)

        card_layout.addWidget(self.eyebrow)
        card_layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignHCenter)
        card_layout.addWidget(self.title)
        card_layout.addWidget(self.detail)
        overlay_layout.addWidget(card, 0, Qt.AlignmentFlag.AlignHCenter)
        overlay_layout.addStretch(1)

    def show_working(self, title: str, detail: str) -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        self.show()
        self.raise_()


class CreatorJourneyCanvas(QWidget):
    """Overlay a readable completion pathway on the photographic workflow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(
            "Three-step pathway from camera views to natural recording and ready content"
        )
        self.setMinimumSize(410, 290)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        bounds = QRectF(self.rect()).adjusted(8, 8, -8, -8)
        if bounds.width() <= 0 or bounds.height() <= 0:
            return

        title = QRectF(bounds.left(), bounds.top(), min(230.0, bounds.width()), 28)
        painter.setPen(QPen(QColor(112, 225, 206, 155), 1.0))
        painter.setBrush(QColor(4, 12, 24, 210))
        painter.drawRoundedRect(title, 12, 12)
        title_font = _ui_font(8)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor("#d5f4ef"))
        painter.drawText(title, Qt.AlignmentFlag.AlignCenter, "FROM SETUP TO SHARE READY")

        panel_height = 116.0
        panel = QRectF(
            bounds.left(),
            bounds.bottom() - panel_height,
            bounds.width(),
            panel_height,
        )
        panel_fill = QLinearGradient(panel.topLeft(), panel.bottomRight())
        panel_fill.setColorAt(0.0, QColor(4, 12, 24, 225))
        panel_fill.setColorAt(1.0, QColor(9, 28, 43, 210))
        painter.setPen(QPen(QColor(136, 169, 194, 120), 1.0))
        painter.setBrush(QBrush(panel_fill))
        painter.drawRoundedRect(panel, 16, 16)

        line_y = panel.top() + 39
        centers = (0.17, 0.5, 0.83)
        center_points = [
            QPointF(panel.left() + panel.width() * center, line_y) for center in centers
        ]
        painter.setPen(QPen(QColor(112, 225, 206, 135), 2.0))
        painter.drawLine(center_points[0], center_points[-1])

        step_titles = ("TEACH VIEWS", "RECORD NATURALLY", "SHARE READY")
        step_bodies = ("One-time setup", "Gaze-directed cuts", "Video + content")
        node_colors = (QColor("#ff917a"), QColor("#ffd166"), QColor("#70e1ce"))
        label_width = panel.width() * 0.30

        for number, point, step_title, step_body, node_color in zip(
            (1, 2, 3),
            center_points,
            step_titles,
            step_bodies,
            node_colors,
            strict=True,
        ):
            painter.setPen(QPen(node_color, 2.0))
            painter.setBrush(QColor(4, 12, 24, 245))
            painter.drawEllipse(point, 14, 14)
            number_font = _ui_font(8)
            number_font.setBold(True)
            painter.setFont(number_font)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(
                QRectF(point.x() - 14, point.y() - 14, 28, 28),
                Qt.AlignmentFlag.AlignCenter,
                str(number),
            )

            label = QRectF(
                point.x() - label_width / 2,
                line_y + 20,
                label_width,
                panel.bottom() - line_y - 24,
            )
            title_label_font = _ui_font(7)
            title_label_font.setBold(True)
            painter.setFont(title_label_font)
            painter.setPen(node_color)
            painter.drawText(
                label,
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter,
                step_title,
            )

            body_label_font = _ui_font(7)
            painter.setFont(body_label_font)
            painter.setPen(QColor("#d7e0ea"))
            painter.drawText(
                label.adjusted(0, 20, 0, 0),
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter,
                step_body,
            )


class SourceGridCanvas(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image = QImage()
        self._selected_camera_id: str | None = None
        self._camera_labels = (
            "Camera 1 · Test pattern",
            "Camera 2 · Colour bars",
            "Camera 3 · RGB pattern",
            "Unused",
        )
        self._active_camera_count = 3
        self._recording_start_text: str | None = None
        self.setObjectName("SourceGrid")
        self.setAccessibleName("Synthetic source preview grid")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(480, 270)

    @property
    def has_frame(self) -> bool:
        return not self._image.isNull()

    @property
    def active_camera_count(self) -> int:
        return self._active_camera_count

    def set_image(self, image: QImage) -> None:
        self._image = image
        self.update()

    def clear_image(self) -> None:
        self._image = QImage()
        self.update()

    def set_selected_camera(self, camera_id: str | None) -> None:
        self._selected_camera_id = camera_id
        self.update()

    def set_camera_labels(self, labels: tuple[str, str, str, str]) -> None:
        self._camera_labels = labels
        self._active_camera_count = sum(label.casefold() != "unused" for label in labels)
        camera_word = "camera" if self._active_camera_count == 1 else "cameras"
        self.setAccessibleName(f"Live preview for {self._active_camera_count} active {camera_word}")
        self.update()

    def set_recording_start_text(self, text: str | None) -> None:
        self._recording_start_text = text
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor("#05080d"))

        target = _aspect_fit_rect(self.rect(), 16 / 9)
        if self._image.isNull():
            painter.setPen(QColor("#78869a"))
            painter.setFont(_ui_font(16))
            painter.drawText(target, Qt.AlignmentFlag.AlignCenter, "Waiting for camera frames…")
            _draw_recording_start_overlay(painter, target, self._recording_start_text)
            return

        if self._active_camera_count == 1:
            source = QRectF(0, 0, self._image.width() / 2, self._image.height() / 2)
            painter.drawImage(target, self._image, source)
            badge = QRectF(target.left() + 12, target.top() + 12, min(target.width() - 24, 220), 30)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(5, 8, 13, 205)))
            painter.drawRoundedRect(badge, 6, 6)
            painter.setPen(QColor("#f4f7fb"))
            painter.drawText(
                badge.adjusted(10, 0, -8, 0),
                Qt.AlignmentFlag.AlignVCenter,
                self._camera_labels[0],
            )
            if self._selected_camera_id == "camera_1":
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor("#ff526c"), 4))
                painter.drawRect(target.adjusted(3, 3, -3, -3))
            _draw_recording_start_overlay(painter, target, self._recording_start_text)
            return

        painter.drawImage(target, self._image)
        painter.setPen(QPen(QColor("#53647d"), 1))
        painter.drawLine(target.center().x(), target.top(), target.center().x(), target.bottom())
        painter.drawLine(target.left(), target.center().y(), target.right(), target.center().y())

        for index, label in enumerate(self._camera_labels):
            column = index % 2
            row = index // 2
            tile = QRectF(
                target.left() + column * target.width() / 2,
                target.top() + row * target.height() / 2,
                target.width() / 2,
                target.height() / 2,
            )
            badge = QRectF(tile.left() + 12, tile.top() + 12, min(tile.width() - 24, 220), 30)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(5, 8, 13, 205)))
            painter.drawRoundedRect(badge, 6, 6)
            painter.setPen(QColor("#f4f7fb") if index < 3 else QColor("#9ba9bd"))
            painter.drawText(badge.adjusted(10, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, label)
            if self._selected_camera_id == f"camera_{index + 1}":
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor("#ff526c"), 4))
                painter.drawRect(tile.adjusted(3, 3, -3, -3))
        _draw_recording_start_overlay(painter, target, self._recording_start_text)


class PresentationPreviewCanvas(QWidget):
    """Render the selected screen and directed camera without retaining pixels."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._screen_image = QImage()
        self._grid_image = QImage()
        self._selected_camera_id = "camera_1"
        self._layout = LAYOUT_BOTTOM_RIGHT
        self._program_view = ProgramView.SCREEN_WITH_CAMERA
        self._display_label = "Display"
        self._recording_start_text: str | None = None
        self.setObjectName("PresentationPreview")
        self.setAccessibleName("Presentation program preview")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(480, 270)

    def set_screen_image(self, image: QImage) -> None:
        self._screen_image = image.copy()
        self.update()

    def clear_screen_image(self) -> None:
        self._screen_image = QImage()
        self.update()

    def set_grid_image(self, image: QImage) -> None:
        self._grid_image = image.copy()
        self.update()

    def clear_grid_image(self) -> None:
        self._grid_image = QImage()
        self.update()

    def set_selected_camera(self, camera_id: str) -> None:
        if camera_id not in {"camera_1", "camera_2", "camera_3", "camera_4"}:
            raise ValueError(f"Unsupported camera preview id: {camera_id}")
        self._selected_camera_id = camera_id
        self.update()

    def set_layout(self, layout: OverlayLayout) -> None:
        self._layout = layout
        self.update()

    def set_program_view(self, view: ProgramView) -> None:
        self._program_view = ProgramView(view)
        self.update()

    def set_display_label(self, label: str) -> None:
        self._display_label = label.strip() or "Display"
        self.setAccessibleName(f"Presentation preview for {self._display_label}")
        self.update()

    def set_recording_start_text(self, text: str | None) -> None:
        self._recording_start_text = text
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor("#05080d"))
        target = _aspect_fit_rect(self.rect(), 16 / 9)
        painter.fillRect(target, QColor("#000000"))

        if self._program_view is ProgramView.FULL_CAMERA:
            if not self._draw_camera(painter, target):
                self._draw_waiting_text(painter, target, "Waiting for camera preview…")
            _draw_recording_start_overlay(painter, target, self._recording_start_text)
            return

        if self._screen_image.isNull():
            self._draw_waiting_text(painter, target, "Waiting for the selected display…")
        else:
            _draw_fitted_image(painter, target, self._screen_image)
        geometry = self._layout.geometry(PRESENTATION_PROGRAM_SPEC)
        scale_x = target.width() / PRESENTATION_PROGRAM_SPEC.width
        scale_y = target.height() / PRESENTATION_PROGRAM_SPEC.height
        overlay = QRectF(
            target.left() + geometry.x * scale_x,
            target.top() + geometry.y * scale_y,
            geometry.width * scale_x,
            geometry.height * scale_y,
        )
        self._draw_fifties_screen(painter, overlay)
        _draw_recording_start_overlay(painter, target, self._recording_start_text)

    def _draw_fifties_screen(self, painter: QPainter, target: QRectF) -> None:
        frame = _fifties_screen_path(target)
        border = max(2.0, target.width() / 128)
        inner = _fifties_screen_path(target.adjusted(border, border, -border, -border))
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#2b2522"))
        painter.drawPath(frame)
        painter.setClipPath(inner)
        if not self._draw_camera(painter, target.adjusted(border, border, -border, -border)):
            painter.fillPath(inner, QColor("#10141b"))
        painter.restore()
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("#5a4840"), max(1.5, border / 3)))
        painter.drawPath(frame)
        painter.restore()

    def _draw_camera(self, painter: QPainter, target: QRectF) -> bool:
        if self._grid_image.isNull():
            return False
        camera_index = int(self._selected_camera_id.removeprefix("camera_")) - 1
        source = QRectF(
            (camera_index % 2) * self._grid_image.width() / 2,
            (camera_index // 2) * self._grid_image.height() / 2,
            self._grid_image.width() / 2,
            self._grid_image.height() / 2,
        )
        painter.drawImage(
            target,
            self._grid_image,
            _aspect_fill_source_rect(source, target.width() / target.height()),
        )
        return True

    def _draw_waiting_text(self, painter: QPainter, target: QRectF, message: str) -> None:
        painter.setPen(QColor("#9ba9bd"))
        painter.setFont(_ui_font(15))
        painter.drawText(target, Qt.AlignmentFlag.AlignCenter, message)


class WorkflowSignals(QObject):
    completed = Signal(object)
    failed = Signal(object)


class DeviceDiscoverySignals(QObject):
    completed = Signal(object)
    failed = Signal(object)


class CalibrationPreparationSignals(QObject):
    completed = Signal(object)
    failed = Signal(str)


class ProfilePreparationSignals(QObject):
    completed = Signal(object)
    failed = Signal(str)


class RecoverySignals(QObject):
    completed = Signal(object)
    failed = Signal(str)


class FatalErrorSignals(QObject):
    reported = Signal(str)


class DescribeSignals(QObject):
    completed = Signal(object)
    failed = Signal(str)
    progress = Signal(str)


class AIConnectionSignals(QObject):
    checked = Signal(int, str, str)


@dataclass(frozen=True)
class _PreparedCalibrationProfile:
    profile: CalibrationProfile
    observer: DirectionObserver


@dataclass(frozen=True)
class _CompatibleProfileOptions:
    profiles: tuple[CalibrationProfile, ...]
    registered_profiles: tuple[CalibrationProfile, ...]
    quarantined_path: Path | None = None


@dataclass(frozen=True)
class _DeviceCheckContinuation:
    profile_id: str | None


class GazeCutWindow(QMainWindow):
    def __init__(
        self,
        session: PreviewSession | None,
        *,
        startup_error: str | None = None,
        auto_start: bool = True,
        workflow: SyntheticDemoWorkflow | None = None,
        executables: FfmpegExecutables | None = None,
        device_discovery: Callable[[FfmpegExecutables], DeviceInventory] | None = None,
        device_selection: (
            Callable[
                [DeviceInventory, QWidget | None],
                PhysicalSetupChoice | PhysicalInputSelection | None,
            ]
            | None
        ) = None,
        physical_session_factory: (
            Callable[[FfmpegExecutables, PhysicalInputSelection], PhysicalPreviewSession] | None
        ) = None,
        physical_sync_session_factory: (
            Callable[
                [FfmpegExecutables, PhysicalInputSelection, SyncFeatureCollector],
                PhysicalSyncSession,
            ]
            | None
        ) = None,
        sync_measurement_assessor: (
            Callable[[SyncFeatureCollector], SyncMeasurement] | None
        ) = None,
        calibration_factory: (
            Callable[
                [FfmpegExecutables, PhysicalInputSelection],
                PhysicalCalibrationBundle,
            ]
            | None
        ) = None,
        profile_observer_factory: Callable[[], DirectionObserver] | None = None,
        calibration_profile_store: CalibrationProfileStore | None = None,
        capture_optimization_store: CaptureOptimizationStore | None = None,
        capture_resource_sampler: (Callable[[int], CaptureResourceSample | None] | None) = None,
        physical_workflow_factory: (
            Callable[
                [
                    SyntheticDemoWorkflow,
                    PhysicalInputSelection,
                    AcceptedCalibration,
                    DirectionObserver,
                    DirectorPreset,
                ],
                PhysicalRecordingWorkflow,
            ]
            | None
        ) = None,
        recording_confirmation: Callable[[str], bool] | None = None,
        recording_folder_chooser: Callable[[Path], Path | None] | None = None,
        recovery_roots: tuple[Path, ...] = (),
        recovery_scanner: Callable[..., RecoveryScanResult] | None = None,
        recovery_renderer: Callable[..., CompletedSession] | None = None,
        dismissed_recovery_sessions: tuple[Path, ...] = (),
        recovery_dismisser: Callable[[Path], object] | None = None,
        folder_opener: Callable[[Path], bool] | None = None,
        video_opener: Callable[[Path], bool] | None = None,
        screen_capture_backend: ScreenCaptureBackend | None = None,
        screen_preview_provider: Callable[[ScreenCaptureSource], QImage] | None = None,
        auto_open_device_setup: bool = False,
        camera_link_profile_identity: str | None = None,
        device_check_duration_ms: int = 10_000,
        disk_check_interval_ms: int = DISK_CHECK_INTERVAL_MS,
        recording_countdown_seconds: int = RECORDING_COUNTDOWN_SECONDS,
    ) -> None:
        super().__init__()
        if device_check_duration_ms <= 0:
            raise ValueError("Device-check duration must be positive.")
        if disk_check_interval_ms <= 0:
            raise ValueError("Disk-check interval must be positive.")
        if (
            isinstance(recording_countdown_seconds, bool)
            or not isinstance(recording_countdown_seconds, int)
            or not 0 <= recording_countdown_seconds <= 10
        ):
            raise ValueError("Recording countdown must be between zero and ten seconds.")
        self.setWindowTitle(WINDOW_TITLE)
        self.setWindowIcon(application_icon())
        self.setMinimumSize(*WINDOW_MINIMUM_SIZE)
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(*WINDOW_DEFAULT_SIZE)
        else:
            available = screen.availableGeometry()
            desktop_margin = 32
            self.resize(
                max(
                    WINDOW_MINIMUM_SIZE[0],
                    min(WINDOW_DEFAULT_SIZE[0], available.width() - desktop_margin),
                ),
                max(
                    WINDOW_MINIMUM_SIZE[1],
                    min(WINDOW_DEFAULT_SIZE[1], available.height() - desktop_margin),
                ),
            )

        self.preview_canvas = SourceGridCanvas()
        self.presentation_canvas = PresentationPreviewCanvas()
        self.presentation_canvas.hide()
        self.status_label = QLabel()
        self.status_label.setAccessibleName("Preview status")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.frame_stats_label = QLabel("Waiting for the first complete frame")
        self.frame_stats_label.setObjectName("FrameStats")
        self.action_button = QPushButton("Stop preview")
        self.action_button.setAccessibleName("Start or stop the synthetic preview")
        self.record_button = QPushButton("Start recording")
        self.record_button.setObjectName("RecordButton")
        self.record_button.setAccessibleName("Start recording")
        self.new_session_button = QPushButton("Start in a new folder")
        self.new_session_button.setAccessibleName(
            "Start a new session with the current cameras, microphone, calibration, and timing"
        )
        self.new_session_button.setToolTip(
            "Keeps every saved video and creates a new session folder for the next recording."
        )
        self.new_session_button.hide()
        self.pause_button = QPushButton("Pause final video")
        self.pause_button.setObjectName("PauseButton")
        self.pause_button.setAccessibleName(
            "Pause the final video while the recoverable source continues recording"
        )
        self.pause_button.setToolTip(
            "Paused time is removed from the final video; the recoverable source continues."
        )
        self.pause_button.setEnabled(False)
        self.pause_button.hide()
        self.cancel_button = QPushButton("Cancel video creation")
        self.cancel_button.setAccessibleName("Cancel final video creation")
        self.cancel_button.setToolTip("Stops video creation. The recovery source is kept.")
        self.cancel_button.hide()
        self.progress_bar = QProgressBar()
        self.progress_bar.setAccessibleName("Final video creation progress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        self.output_label = QLabel(
            "Your footage stays private on this computer in your GazeCut folder."
        )
        self.output_label.setObjectName("Subtitle")
        self.output_label.setWordWrap(True)
        self.completed_videos_panel = CompletionRoomCard()
        self.completed_videos_panel.setObjectName("CompletionCard")
        self.completed_videos_panel.setMinimumWidth(760)
        self.completed_videos_panel.setMinimumHeight(380)
        self.completed_videos_panel.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        completed_videos_layout = QVBoxLayout(self.completed_videos_panel)
        completed_videos_layout.setContentsMargins(38, 30, 38, 30)
        completed_videos_layout.setSpacing(0)
        completed_videos_layout.addStretch(1)

        self.completion_controls = QFrame()
        self.completion_controls.setObjectName("CompletionControls")
        controls_layout = QVBoxLayout(self.completion_controls)
        controls_layout.setContentsMargins(26, 18, 26, 18)
        controls_layout.setSpacing(8)

        self.completion_eyebrow = QLabel("SAVED ON THIS COMPUTER")
        self.completion_eyebrow.setObjectName("CompletionEyebrow")
        self.completed_video_title = QLabel("Your video is ready")
        self.completed_video_title.setObjectName("CompletionTitle")
        self.completed_video_title.setAccessibleName("Video saved successfully")
        self.completion_promise = QLabel("Ready to review. Nothing has been uploaded.")
        self.completion_promise.setObjectName("CompletionPromise")
        self.completion_promise.setWordWrap(True)
        self.completion_description = QLabel(
            "Open your video to check the picture, sound and camera changes before uploading. "
            "Open folder shows where the selected video is saved."
        )
        self.completion_description.setObjectName("CompletionDescription")
        self.completion_description.setWordWrap(True)
        self.completed_videos_label = QLabel("No videos saved in this session yet.")
        self.completed_videos_label.setObjectName("CompletionSummary")
        self.completed_videos_label.setAccessibleName("Saved video count for this session")
        self.completed_videos_combo = QComboBox()
        self.completed_videos_combo.setObjectName("CompletedVideosCombo")
        self.completed_videos_combo.setAccessibleName("Videos saved during this session")
        self.completed_videos_combo.setMinimumWidth(360)
        self.completed_videos_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.completed_videos_combo.setMinimumContentsLength(25)
        self.play_completed_video_button = QPushButton("Open video")
        self.play_completed_video_button.setObjectName("CompletionPrimary")
        self.play_completed_video_button.setAccessibleName(
            "Open the selected completed video in the default video player"
        )
        self.play_completed_video_button.setEnabled(False)
        _set_button_role(self.play_completed_video_button, "primary")
        self.open_completed_video_button = QPushButton("Open folder")
        self.open_completed_video_button.setAccessibleName(
            "Open the folder containing the selected video"
        )
        self.open_completed_video_button.setEnabled(False)
        self.completed_hardware_button = QPushButton("Change cameras or microphone")
        self.completed_hardware_button.setToolTip(
            "Return to hardware setup. Your completed videos stay saved."
        )
        self.completed_hardware_button.setEnabled(executables is not None)
        self.completed_hardware_button.clicked.connect(self._cancel_to_device_selection)
        self.publishing_files_button = QPushButton("Publishing files…")
        self.publishing_files_button.setToolTip(
            "Find this video's files and open YouTube Studio for manual upload."
        )
        self.publishing_files_button.setEnabled(False)
        self.publishing_files_button.clicked.connect(self._open_publishing_files)
        self.describe_button = QPushButton("Prepare for YouTube…")
        self.describe_button.setToolTip(
            "Convert speech to text on this computer, then review it. Your selected AI "
            "subscription can research and write descriptions, chapters, key points, "
            "hashtags and titles."
        )
        self.describe_button.setEnabled(False)
        self.llm_settings_button = QPushButton("AI connection…")
        self.llm_settings_button.setAccessibleName(
            "Connect or check the AI subscription used for descriptions"
        )
        self.llm_settings_button.setToolTip(
            "Choose how GazeCut generates video descriptions. Settings are saved locally."
        )
        self.llm_settings_button.clicked.connect(self._open_llm_settings)
        self.header_llm_settings_button = QPushButton("Connect AI…")
        _set_button_role(self.header_llm_settings_button, "primary")
        self.header_llm_settings_button.setAccessibleName(
            "Connect or check an AI subscription. This does not generate a description."
        )
        self.header_llm_settings_button.setToolTip(
            "Connect or check Claude or ChatGPT. After recording, choose Prepare for YouTube "
            "for the guided transcript, generation and save steps."
        )
        self.header_llm_settings_button.clicked.connect(self._open_llm_settings)
        self.header_llm_settings_button.hide()
        completed_video_actions = QGridLayout()
        completed_video_actions.setContentsMargins(0, 0, 0, 0)
        completed_video_actions.setSpacing(8)
        completion_actions = (
            self.completed_hardware_button,
            self.play_completed_video_button,
            self.open_completed_video_button,
            self.describe_button,
            self.llm_settings_button,
            self.publishing_files_button,
        )
        for button in completion_actions:
            button.setProperty("completionAction", True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        completed_video_actions.addWidget(self.play_completed_video_button, 0, 0)
        completed_video_actions.addWidget(self.open_completed_video_button, 0, 1)
        completed_video_actions.addWidget(self.publishing_files_button, 0, 2)
        completed_video_actions.setColumnStretch(0, 1)
        completed_video_actions.setColumnStretch(1, 1)
        completed_video_actions.setColumnStretch(2, 1)
        self.completion_extras_label = QLabel(
            "Optional: create a researched description, chapters, key points, hashtags and "
            "titles. Speech-to-text runs on this computer first."
        )
        self.completion_extras_label.setWordWrap(True)
        self.completion_extras_label.setObjectName("CompletionDescription")
        self.ai_connection_status_label = QLabel()
        self.ai_connection_status_label.setWordWrap(True)
        self.ai_connection_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.ai_connection_status_label.setAccessibleName(
            "AI connection status for publishing text"
        )
        self.ai_connection_status_label.setObjectName("CompletionDescription")
        optional_actions = QHBoxLayout()
        optional_actions.addWidget(self.describe_button)
        optional_actions.addWidget(self.llm_settings_button)
        controls_layout.addWidget(self.completion_eyebrow)
        controls_layout.addWidget(self.completed_video_title)
        controls_layout.addWidget(self.completion_promise)
        controls_layout.addWidget(self.completion_description)
        controls_layout.addSpacing(4)
        controls_layout.addWidget(self.completed_videos_label)
        controls_layout.addWidget(self.completed_videos_combo)
        controls_layout.addLayout(completed_video_actions)
        controls_layout.addWidget(self.completed_hardware_button)
        controls_layout.addWidget(self.ai_connection_status_label)
        controls_layout.addWidget(self.completion_extras_label)
        controls_layout.addLayout(optional_actions)
        completed_videos_layout.addWidget(self.completion_controls)
        completed_videos_layout.addStretch(1)
        self.completed_videos_panel.hide()
        self.creation_failure_panel = QFrame()
        self.creation_failure_panel.setObjectName("RecoveryPanel")
        failure_layout = QVBoxLayout(self.creation_failure_panel)
        failure_layout.setContentsMargins(26, 24, 26, 24)
        failure_title = QLabel("Your video was not created")
        failure_title.setObjectName("SetupTitle")
        failure_layout.addWidget(failure_title)
        self.creation_failure_help = QLabel()
        self.creation_failure_help.setWordWrap(True)
        self.creation_failure_help.setTextFormat(Qt.TextFormat.PlainText)
        failure_layout.addWidget(self.creation_failure_help)
        failure_layout.addStretch(1)
        self.creation_failure_panel.hide()
        self.recovery_dialog = QDialog(self)
        self.recovery_dialog.setWindowTitle("Recover a recording")
        self.recovery_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self.recovery_dialog.resize(700, 440)
        dialog_layout = QVBoxLayout(self.recovery_dialog)
        dialog_layout.setContentsMargins(20, 20, 20, 20)
        self.recovery_title = QLabel()
        self.recovery_title.setObjectName("SetupTitle")
        self.recovery_title.setWordWrap(True)
        dialog_layout.addWidget(self.recovery_title)
        recovery_scroll = QScrollArea()
        recovery_scroll.setWidgetResizable(True)
        recovery_scroll.setFrameShape(QFrame.Shape.NoFrame)
        recovery_contents = QWidget()
        recovery_layout = QVBoxLayout(recovery_contents)
        recovery_layout.setContentsMargins(0, 0, 8, 0)
        recovery_layout.setSpacing(8)
        self.recovery_label = QLabel("Keep the recording folder intact while GazeCut checks it.")
        self.recovery_label.setObjectName("Subtitle")
        self.recovery_label.setWordWrap(True)
        self.recovery_label.setTextFormat(Qt.TextFormat.PlainText)
        self.recovery_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.recovery_skip_help = QLabel(
            "Skip this take excludes it from future recovery checks. Your files are kept."
        )
        self.recovery_skip_help.setWordWrap(True)
        self.recovery_skip_help.setTextFormat(Qt.TextFormat.PlainText)
        self.recovery_button = QPushButton("Create video from recording")
        self.recovery_button.setAccessibleName(
            "Recover the interrupted recording and create its final video"
        )
        self.recovery_folder_button = QPushButton("Open recording folder")
        self.recovery_folder_button.setAccessibleName(
            "Open the interrupted recording folder in the file manager"
        )
        self.recovery_dismiss_button = QPushButton("Skip this take")
        self.recovery_dismiss_button.setAccessibleName(
            "Exclude this take from recovery checks; keep all recording files"
        )
        self.recovery_check_button = QPushButton("Check again")
        self.recovery_check_button.setAccessibleName("Check saved recordings again")
        self.recovery_check_button.setEnabled(False)
        self.recovery_button.setEnabled(False)
        self.recovery_folder_button.setEnabled(False)
        self.recovery_dismiss_button.setEnabled(False)
        recovery_actions = QHBoxLayout()
        recovery_actions.setContentsMargins(0, 0, 0, 0)
        recovery_actions.setSpacing(8)
        recovery_actions.addWidget(self.recovery_button)
        recovery_actions.addWidget(self.recovery_folder_button)
        recovery_actions.addWidget(self.recovery_check_button)
        recovery_actions.addStretch()
        recovery_layout.addWidget(self.recovery_label)
        recovery_layout.addLayout(recovery_actions)
        recovery_layout.addWidget(self.recovery_skip_help)
        recovery_layout.addWidget(self.recovery_dismiss_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.recovery_details_button = QPushButton("Technical details")
        self.recovery_details_button.setCheckable(True)
        self.recovery_details_button.hide()
        self.recovery_details = QPlainTextEdit()
        self.recovery_details.setReadOnly(True)
        self.recovery_details.setAccessibleName("Saved recording technical details")
        self.recovery_details.setMaximumHeight(130)
        self.recovery_details.hide()
        self.recovery_details_button.toggled.connect(self.recovery_details.setVisible)
        recovery_layout.addWidget(self.recovery_details_button, 0, Qt.AlignmentFlag.AlignLeft)
        recovery_layout.addWidget(self.recovery_details)
        recovery_layout.addStretch(1)
        recovery_scroll.setWidget(recovery_contents)
        dialog_layout.addWidget(recovery_scroll, 1)
        self.recovery_close_button = QPushButton("Close")
        self.recovery_close_button.setDefault(True)
        self.recovery_close_button.clicked.connect(self.recovery_dialog.reject)
        dialog_layout.addWidget(self.recovery_close_button, 0, Qt.AlignmentFlag.AlignRight)
        self.recovery_dialog.hide()
        self.device_summary_label = QLabel(
            "Choose the cameras and microphone you want to use. "
            "GazeCut will show matching calibration profiles next."
        )
        self.device_summary_label.setObjectName("Subtitle")
        self.device_summary_label.setWordWrap(True)
        self.setup_help_button = QPushButton("Review diagnostic report")
        self.setup_help_button.setAccessibleName(
            "Review diagnostics and recovery for this setup check"
        )
        self.setup_help_button.clicked.connect(lambda: self._open_support(report_tab=True))
        self.setup_help_button.hide()
        self.microphone_meter_panel = QFrame()
        self.microphone_meter_panel.setObjectName("MicPanel")
        microphone_meter_layout = QHBoxLayout(self.microphone_meter_panel)
        microphone_meter_layout.setContentsMargins(18, 6, 18, 6)
        self.microphone_meter_label = QLabel("Selected microphone activity: waiting")
        self.microphone_meter_label.setObjectName("Subtitle")
        self.microphone_meter_label.setTextFormat(Qt.TextFormat.PlainText)
        self.microphone_meter_label.setAccessibleName("Selected microphone activity level")
        self.microphone_meter_label.setWordWrap(True)
        self.microphone_meter = QProgressBar()
        self.microphone_meter.setObjectName("MicrophoneMeter")
        self.microphone_meter.setAccessibleName("Live selected microphone activity meter")
        self.microphone_meter.setRange(0, abs(round(MICROPHONE_METER_FLOOR_DBFS)))
        self.microphone_meter.setValue(0)
        self.microphone_meter.setTextVisible(False)
        self.microphone_meter.setMinimumWidth(260)
        self.microphone_meter.setProperty("micState", "waiting")
        microphone_meter_layout.addWidget(self.microphone_meter_label, 1)
        microphone_meter_layout.addWidget(self.microphone_meter)
        self.microphone_meter_panel.hide()
        self.device_button = QPushButton("Choose cameras and microphone")
        self.device_button.setAccessibleName(
            "Choose the cameras and microphone for physical recording"
        )
        self.back_button = QPushButton("← Back")
        self.back_button.setAccessibleName("Go back from the current setup step")
        self.back_button.setToolTip(
            "Cancel the current setup step and return to the previous safe screen."
        )
        self.back_button.hide()
        self.calibration_button = QPushButton("Continue to calibration")
        self.calibration_button.setAccessibleName(
            "Start a new guided face-direction calibration for the selected cameras"
        )
        self.calibration_button.setEnabled(False)
        self.camera_setup_panel = CameraSetupRoomCard()
        self.camera_setup_panel.setObjectName("CameraSetupCard")
        self.camera_setup_panel.setMinimumWidth(760)
        self.camera_setup_panel.setMaximumWidth(1720)
        self.camera_setup_panel.setMinimumHeight(350)
        self.camera_setup_panel.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        camera_setup_layout = QVBoxLayout(self.camera_setup_panel)
        camera_setup_layout.setContentsMargins(38, 30, 38, 28)
        camera_setup_layout.setSpacing(0)
        camera_setup_copy = QWidget()
        camera_setup_copy.setObjectName("CameraSetupCopy")
        camera_setup_copy.setMinimumWidth(680)
        camera_setup_copy.setMaximumWidth(680)
        camera_setup_copy.setMinimumHeight(290)
        camera_setup_copy_layout = QVBoxLayout(camera_setup_copy)
        camera_setup_copy_layout.setContentsMargins(0, 0, 0, 0)
        camera_setup_copy_layout.setSpacing(9)
        self.camera_setup_eyebrow = QLabel("YOUR CAMERA ROOM  /  STEP 2 OF 3")
        self.camera_setup_eyebrow.setObjectName("CameraSetupEyebrow")
        self.camera_setup_title = QLabel("Set once. Start faster.")
        self.camera_setup_title.setObjectName("CameraSetupTitle")
        self.camera_setup_title.setWordWrap(True)
        self.camera_setup_description = QLabel("Choose a saved profile, or calibrate a new setup.")
        self.camera_setup_description.setObjectName("CameraSetupDescription")
        self.camera_setup_description.setWordWrap(True)
        camera_setup_copy_layout.addWidget(self.camera_setup_eyebrow)
        camera_setup_copy_layout.addWidget(self.camera_setup_title)
        camera_setup_copy_layout.addWidget(self.camera_setup_description)
        camera_setup_copy_layout.addSpacing(5)

        self.profile_panel = QFrame()
        self.profile_panel.setObjectName("CameraSetupControls")
        self.profile_panel.setMinimumHeight(116)
        profile_layout = QVBoxLayout(self.profile_panel)
        profile_layout.setContentsMargins(18, 15, 18, 16)
        profile_layout.setSpacing(10)
        self.profile_status_label = QLabel("Select a saved setup below to continue.")
        self.profile_status_label.setObjectName("Subtitle")
        self.profile_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.profile_status_label.setWordWrap(True)
        self.profile_combo = QComboBox()
        self.profile_combo.setObjectName("CameraSetupProfileCombo")
        self.profile_combo.setAccessibleName("Saved calibration profile")
        profile_heading = QLabel("Saved profile")
        profile_heading.setObjectName("Subtitle")
        profile_heading.setBuddy(self.profile_combo)
        self.profile_use_button = QPushButton("Continue with this setup")
        self.profile_use_button.setObjectName("CameraSetupPrimary")
        self.profile_use_button.setAccessibleName(
            "Verify the selected face-direction calibration, then continue to screen controls"
        )
        self.profile_rename_button = QPushButton("Rename")
        self.profile_rename_button.setAccessibleName(
            "Rename the selected saved calibration profile"
        )
        self.profile_delete_button = QPushButton("Delete")
        self.profile_delete_button.setAccessibleName(
            "Delete the selected saved calibration profile"
        )
        self.profile_combo.setEnabled(False)
        self.profile_use_button.setEnabled(False)
        self.profile_rename_button.setEnabled(False)
        self.profile_delete_button.setEnabled(False)
        profile_actions = QHBoxLayout()
        profile_actions.setContentsMargins(0, 0, 0, 0)
        profile_actions.setSpacing(8)
        for button in (
            self.profile_use_button,
            self.profile_rename_button,
            self.profile_delete_button,
        ):
            button.setProperty("cameraSetupAction", True)
        profile_actions.addWidget(self.profile_use_button)
        profile_actions.addStretch(1)
        profile_actions.addWidget(self.profile_rename_button)
        profile_actions.addWidget(self.profile_delete_button)
        profile_choice = QHBoxLayout()
        profile_choice.addWidget(profile_heading)
        profile_choice.addWidget(self.profile_combo, 1)
        profile_layout.addLayout(profile_choice)
        profile_layout.addWidget(self.profile_status_label)
        profile_layout.addLayout(profile_actions)
        camera_setup_copy_layout.addWidget(self.profile_panel)
        camera_setup_layout.addWidget(
            camera_setup_copy,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
        )
        camera_setup_layout.addStretch(1)
        self.profile_panel.hide()
        self.camera_setup_panel.hide()
        self.first_setup_panel = CreatorWorkflowCard()
        self.first_setup_panel.setObjectName("FirstSetupCard")
        first_setup_layout = QHBoxLayout(self.first_setup_panel)
        first_setup_layout.setContentsMargins(40, 32, 32, 30)
        first_setup_layout.setSpacing(32)
        first_setup_copy = QVBoxLayout()
        first_setup_copy.setSpacing(11)
        _first_setup_eyebrow = QLabel("YOUR CREATOR WORKFLOW  /  STEP 2 OF 3")
        _first_setup_eyebrow.setObjectName("CreatorEyebrow")
        self.first_setup_heading = QLabel("Create once.\nShow up everywhere.")
        self.first_setup_heading.setObjectName("CreatorHeading")
        self.first_setup_heading.setWordWrap(True)
        self.first_setup_heading.setMinimumHeight(86)
        self.first_setup_desc = QLabel(
            "A quick two-minute calibration teaches GazeCut your camera views once. "
            "After that, it follows your attention and keeps every take visually alive."
        )
        self.first_setup_desc.setObjectName("CreatorDescription")
        self.first_setup_desc.setWordWrap(True)
        _first_setup_promise = QLabel(
            "No camera crew. No live switching. Far less time in the edit."
        )
        _first_setup_promise.setObjectName("CreatorPromise")
        _first_setup_promise.setWordWrap(True)
        self.first_setup_cta_button = QPushButton("Teach my camera views")
        self.first_setup_cta_button.setObjectName("FirstSetupCTA")
        self.first_setup_cta_button.setAccessibleName("Start guided camera direction calibration")
        self.first_setup_cta_button.setMaximumWidth(390)
        first_setup_benefits = QHBoxLayout()
        first_setup_benefits.setSpacing(8)
        first_setup_benefits.addWidget(_creator_benefit("SMART CUTS", "Follows your attention"))
        first_setup_benefits.addWidget(_creator_benefit("ONE FLOW", "Camera plus screen"))
        first_setup_benefits.addWidget(
            _creator_benefit("POST FASTER", "No final-cut editing required")
        )
        first_setup_copy.addWidget(_first_setup_eyebrow)
        first_setup_copy.addWidget(self.first_setup_heading)
        first_setup_copy.addWidget(self.first_setup_desc)
        first_setup_copy.addSpacing(2)
        first_setup_copy.addWidget(_first_setup_promise)
        first_setup_copy.addSpacing(4)
        first_setup_copy.addLayout(first_setup_benefits)
        first_setup_copy.addSpacing(8)
        first_setup_copy.addWidget(self.first_setup_cta_button, 0, Qt.AlignmentFlag.AlignLeft)
        first_setup_copy.addStretch()
        self.first_setup_journey = CreatorJourneyCanvas()
        first_setup_layout.addLayout(first_setup_copy, 10)
        first_setup_layout.addWidget(self.first_setup_journey, 11)
        self.first_setup_panel.hide()

        self.idle_welcome_panel = CreatorWorkflowCard()
        self.idle_welcome_panel.setObjectName("IdleWelcomeCard")
        idle_welcome_layout = QHBoxLayout(self.idle_welcome_panel)
        idle_welcome_layout.setContentsMargins(32, 24, 32, 24)
        idle_welcome_layout.setSpacing(32)
        idle_welcome_copy = QVBoxLayout()
        idle_welcome_copy.setSpacing(8)
        _idle_eyebrow = QLabel("YOUR CREATOR WORKFLOW  /  STEP 1 OF 3")
        _idle_eyebrow.setObjectName("CreatorEyebrow")
        self.idle_welcome_heading = QLabel("Your content studio,\nwithout the crew.")
        self.idle_welcome_heading.setObjectName("CreatorHeading")
        self.idle_welcome_heading.setWordWrap(True)
        self.idle_welcome_heading.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        _idle_desc = QLabel(
            "Choose your cameras and microphone. We'll help you teach GazeCut your camera views."
        )
        _idle_desc.setObjectName("CreatorDescription")
        _idle_desc.setWordWrap(True)
        _idle_promise = QLabel("Same equipment? Reuse your saved setup.")
        _idle_promise.setObjectName("CreatorPromise")
        _idle_promise.setWordWrap(True)
        self.idle_setup_cta_button = QPushButton("Test my setup")
        self.idle_setup_cta_button.setObjectName("IdleSetupCTA")
        self.idle_setup_cta_button.setAccessibleName(
            "Test my setup: choose cameras and microphone, then check or reuse a saved setup"
        )
        self.idle_setup_cta_button.setMaximumWidth(390)
        idle_benefits = QHBoxLayout()
        idle_benefits.setSpacing(8)
        idle_benefits.addWidget(_creator_benefit("AUTO-DIRECTED", "Dynamic camera cuts"))
        idle_benefits.addWidget(_creator_benefit("SCREEN READY", "Picture-in-picture"))
        idle_benefits.addWidget(_creator_benefit("YOUR FILES", "Private and local"))
        idle_welcome_copy.addWidget(_idle_eyebrow)
        idle_welcome_copy.addWidget(self.idle_welcome_heading)
        idle_welcome_copy.addWidget(_idle_desc)
        idle_welcome_copy.addWidget(_idle_promise)
        idle_welcome_copy.addLayout(idle_benefits)
        idle_welcome_copy.addWidget(self.idle_setup_cta_button, 0, Qt.AlignmentFlag.AlignLeft)
        idle_welcome_copy.addStretch()
        self.idle_creator_journey = CreatorJourneyCanvas()
        idle_welcome_layout.addLayout(idle_welcome_copy, 10)
        idle_welcome_layout.addWidget(self.idle_creator_journey, 11)
        self.idle_welcome_panel.hide()

        self.calibration_panel = QFrame()
        self.calibration_panel.setObjectName("StatusBar")
        calibration_panel_layout = QVBoxLayout(self.calibration_panel)
        calibration_panel_layout.setContentsMargins(0, 0, 0, 0)
        calibration_panel_layout.setSpacing(0)
        self.calibration_step_eyebrow = QLabel("STEP 2 OF 3")
        self.calibration_step_eyebrow.setObjectName("SetupStepEyebrow")
        self.calibration_step_eyebrow.setContentsMargins(18, 14, 18, 0)
        self.calibration_step_eyebrow.hide()
        calibration_panel_layout.addWidget(self.calibration_step_eyebrow)
        self.calibration_scroll = QScrollArea()
        self.calibration_scroll.setObjectName("CalibrationScroll")
        self.calibration_scroll.viewport().setObjectName("CalibrationViewport")
        self.calibration_scroll.setAccessibleName("Calibration guidance and controls")
        self.calibration_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.calibration_scroll.setWidgetResizable(True)
        self.calibration_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.calibration_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.calibration_controls = QWidget()
        self.calibration_controls.setObjectName("CalibrationControls")
        self.calibration_controls.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        calibration_layout = QVBoxLayout(self.calibration_controls)
        calibration_layout.setContentsMargins(18, 14, 18, 14)
        calibration_layout.setSpacing(8)
        self.calibration_camera_label = QLabel("Teach your camera views")
        self.calibration_camera_label.setObjectName("CalibrationInstruction")
        self.calibration_camera_label.setWordWrap(True)
        self.calibration_camera_label.setAccessibleName("Current camera lesson")
        self.calibration_lesson_progress_label = QLabel()
        self.calibration_lesson_progress_label.setObjectName("Subtitle")
        self.calibration_lesson_progress_label.setWordWrap(True)
        self.calibration_instruction_label = QLabel(
            "Run a successful physical device check before calibration."
        )
        self.calibration_instruction_label.setObjectName("CalibrationGuidance")
        self.calibration_instruction_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.calibration_instruction_label.setWordWrap(True)
        self.calibration_instruction_label.setTextFormat(Qt.TextFormat.PlainText)
        self.calibration_face_label = QLabel("Face status: waiting")
        self.calibration_face_label.setObjectName("FrameStats")
        self.calibration_face_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.calibration_face_label.setWordWrap(True)
        self.calibration_targets_label = QLabel("No calibration targets are active.")
        self.calibration_targets_label.setObjectName("Subtitle")
        self.calibration_targets_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.calibration_targets_label.setWordWrap(True)
        self.calibration_targets_label.setTextFormat(Qt.TextFormat.PlainText)
        self.calibration_diagnostics_label = QLabel()
        self.calibration_diagnostics_label.setObjectName("FrameStats")
        self.calibration_diagnostics_label.setTextFormat(Qt.TextFormat.PlainText)
        self.calibration_diagnostics_label.setWordWrap(True)
        self.calibration_diagnostics_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.calibration_details_button = QPushButton("Calibration details")
        self.calibration_details_button.setCheckable(True)
        self.calibration_details_button.setAccessibleName("Show or hide calibration details")
        self.calibration_details_panel = QWidget()
        calibration_details_layout = QVBoxLayout(self.calibration_details_panel)
        calibration_details_layout.setContentsMargins(0, 0, 0, 0)
        calibration_details_layout.addWidget(self.calibration_targets_label)
        calibration_details_layout.addWidget(self.calibration_diagnostics_label)
        self.calibration_details_panel.hide()
        self.calibration_details_button.toggled.connect(self.calibration_details_panel.setVisible)
        self.calibration_progress = QProgressBar()
        self.calibration_progress.setAccessibleName("Current camera calibration progress")
        self.calibration_progress.setRange(0, 100)
        self.calibration_progress.setValue(0)
        calibration_actions = QGridLayout()
        calibration_actions.setContentsMargins(0, 0, 0, 0)
        calibration_actions.setHorizontalSpacing(8)
        calibration_actions.setVerticalSpacing(8)
        calibration_actions.setColumnStretch(0, 1)
        calibration_actions.setColumnStretch(1, 1)
        self.calibration_start_button = QPushButton("Start Camera 1")
        self.calibration_start_button.setAccessibleName(
            "Start the current camera direction calibration"
        )
        self.calibration_retry_button = QPushButton("Try Camera 1 again")
        self.calibration_retry_button.setAccessibleName(
            "Retry the current failed camera direction calibration"
        )
        self.calibration_retry_button.hide()
        self.calibration_restart_button = QPushButton("Restart all camera views")
        self.calibration_restart_button.setAccessibleName(
            "Discard this in-memory calibration and restart from Camera 1"
        )
        self.calibration_finish_button = QPushButton("Finish calibration")
        self.calibration_finish_button.setAccessibleName(
            "Accept the completed in-memory calibration and stop the physical preview"
        )
        self.calibration_finish_button.setEnabled(False)
        self.calibration_finish_button.hide()
        self.calibration_profile_name_input = QLineEdit()
        self.calibration_profile_name_input.setAccessibleName(
            "Unique name for this saved calibration profile"
        )
        self.calibration_profile_name_input.setPlaceholderText(
            "Profile name, for example Adam's Home Office"
        )
        self.calibration_profile_name_input.setMaxLength(80)
        self.calibration_profile_name_input.setEnabled(False)
        self.calibration_profile_name_input.hide()
        self.calibration_profile_error_label = QLabel()
        self.calibration_profile_error_label.setObjectName("StatusError")
        self.calibration_profile_error_label.setAccessibleName("Calibration profile name error")
        self.calibration_profile_error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.calibration_profile_error_label.setWordWrap(True)
        self.calibration_profile_error_label.hide()
        self.calibration_save_button = QPushButton("Save profile and continue")
        self.calibration_save_button.setAccessibleName(
            "Save this calibration under the entered unique name and continue"
        )
        self.calibration_save_button.setEnabled(False)
        self.calibration_save_button.hide()
        calibration_actions.addWidget(self.calibration_start_button, 0, 0, 1, 2)
        calibration_actions.addWidget(self.calibration_retry_button, 0, 0, 1, 2)
        calibration_details_layout.addWidget(self.calibration_restart_button)
        calibration_actions.addWidget(self.calibration_profile_name_input, 2, 0, 1, 2)
        calibration_actions.addWidget(self.calibration_profile_error_label, 3, 0, 1, 2)
        calibration_actions.addWidget(self.calibration_save_button, 4, 0, 1, 2)
        calibration_actions.addWidget(self.calibration_finish_button, 5, 0, 1, 2)
        self.calibration_reuse_label = QLabel(
            "Keep the cameras and your filming position the same when reusing this setup. "
            "If either changes, teach the views again. GazeCut cannot detect a moved camera."
        )
        self.calibration_reuse_label.setObjectName("Subtitle")
        self.calibration_reuse_label.setWordWrap(True)
        self.calibration_reuse_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.calibration_reuse_label.hide()
        calibration_layout.addWidget(self.calibration_camera_label)
        calibration_layout.addWidget(self.calibration_lesson_progress_label)
        calibration_layout.addWidget(self.calibration_instruction_label)
        calibration_layout.addWidget(self.calibration_face_label)
        calibration_layout.addWidget(self.calibration_progress)
        calibration_layout.addLayout(calibration_actions)
        calibration_layout.addWidget(self.calibration_reuse_label)
        calibration_layout.addWidget(self.calibration_details_button)
        calibration_layout.addWidget(self.calibration_details_panel)
        calibration_layout.addStretch()
        self.calibration_scroll.setWidget(self.calibration_controls)
        calibration_panel_layout.addWidget(self.calibration_scroll)
        self.calibration_panel.hide()
        self.recording_setup_panel = QFrame()
        self.recording_setup_panel.setObjectName("StatusBar")
        recording_setup_layout = QVBoxLayout(self.recording_setup_panel)
        recording_setup_layout.setContentsMargins(18, 14, 18, 14)
        recording_setup_layout.setSpacing(10)
        self.sync_stage_label = QLabel("AUTOMATIC CAMERA / AUDIO TIMING")
        self.sync_stage_label.setObjectName("SyncStage")
        self.sync_stage_label.setProperty("syncPhase", "idle")
        self.sync_stage_label.setAccessibleName("Automatic camera and audio timing setup")
        self.sync_status_label = QLabel(
            "Finish direction calibration before setting camera and microphone timing."
        )
        self.sync_status_label.setObjectName("Subtitle")
        self.sync_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.sync_status_label.setWordWrap(True)
        self.sync_status_label.setAccessibleName("Camera and microphone synchronization status")
        self.sync_correction_panel = QWidget()
        sync_correction_layout = QGridLayout(self.sync_correction_panel)
        sync_correction_layout.setContentsMargins(0, 0, 0, 0)
        sync_correction_layout.setHorizontalSpacing(10)
        sync_correction_layout.setVerticalSpacing(6)
        self.sync_correction_rows: dict[
            str,
            tuple[QLabel, QPushButton, QLabel, QPushButton],
        ] = {}
        for camera_number in range(1, 5):
            camera_id = f"camera_{camera_number}"
            camera_label = QLabel(f"Camera {camera_number}")
            earlier_button = QPushButton("Earlier")
            earlier_button.setAccessibleName(
                f"Move Camera {camera_number} one frame earlier than the microphone"
            )
            correction_label = QLabel("0 frames · timestamp only")
            correction_label.setAccessibleName(f"Camera {camera_number} timing correction")
            later_button = QPushButton("Later")
            later_button.setAccessibleName(
                f"Move Camera {camera_number} one frame later than the microphone"
            )
            row = camera_number - 1
            sync_correction_layout.addWidget(camera_label, row, 0)
            sync_correction_layout.addWidget(earlier_button, row, 1)
            sync_correction_layout.addWidget(correction_label, row, 2, 1, 2)
            sync_correction_layout.addWidget(later_button, row, 4)
            earlier_button.clicked.connect(
                lambda _checked=False, selected=camera_id: self._adjust_camera_timing(selected, -1)
            )
            later_button.clicked.connect(
                lambda _checked=False, selected=camera_id: self._adjust_camera_timing(selected, 1)
            )
            self.sync_correction_rows[camera_id] = (
                camera_label,
                earlier_button,
                correction_label,
                later_button,
            )
        self.sync_correction_panel.hide()
        self.sync_progress = QProgressBar()
        self.sync_progress.setAccessibleName("Guided camera and audio timing progress")
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(0)
        self.sync_progress.hide()
        recording_setup_actions = QHBoxLayout()
        self.directing_preset_combo = QComboBox()
        self.directing_preset_combo.setAccessibleName("Automatic directing response")
        self.directing_preset_combo.addItem(
            "Stable · 3.0 s minimum shot · 0.8 s dwell",
            STABLE_PRESET,
        )
        self.directing_preset_combo.addItem(
            "Responsive · 1.8 s minimum shot · 0.5 s dwell (default)",
            RESPONSIVE_PRESET,
        )
        self.directing_preset_combo.setCurrentIndex(1)
        self.directing_preset_combo.setToolTip(
            "Responsive is the default for prompt camera changes. "
            "Stable deliberately holds shots longer to reduce frequent cuts."
        )
        self.directing_preset_combo.setEnabled(False)
        let_combo_shrink(self.directing_preset_combo)
        self.directing_preset_label = QLabel("Directing response")
        self.directing_preset_label.setBuddy(self.directing_preset_combo)
        self.sync_button = QPushButton("Reset timing adjustments")
        self.sync_button.setAccessibleName(
            "Reset every manual camera timing adjustment to timestamp-only alignment"
        )
        self.sync_button.setEnabled(False)
        self.sync_skip_button = QPushButton("Timestamp sync active")
        self.sync_skip_button.setAccessibleName(
            "Camera and microphone timestamp synchronization is active"
        )
        self.sync_skip_button.setEnabled(False)
        self.sync_skip_button.hide()
        recording_setup_actions.addStretch()
        recording_setup_actions.addWidget(self.sync_skip_button)
        recording_setup_actions.addWidget(self.sync_button)
        self.recording_details_panel = QWidget()
        recording_details_layout = QVBoxLayout(self.recording_details_panel)
        recording_details_layout.setContentsMargins(0, 0, 0, 0)
        recording_details_layout.setSpacing(10)
        self.directing_preset_row = QWidget()
        directing_preset_layout = QVBoxLayout(self.directing_preset_row)
        directing_preset_layout.setContentsMargins(0, 0, 0, 0)
        directing_preset_layout.setSpacing(4)
        directing_preset_layout.addWidget(self.directing_preset_label)
        directing_preset_layout.addWidget(self.directing_preset_combo)
        self.presentation_mode_row = QWidget()
        presentation_mode_layout = QVBoxLayout(self.presentation_mode_row)
        presentation_mode_layout.setContentsMargins(0, 0, 0, 0)
        presentation_mode_layout.setSpacing(4)
        self.presentation_mode_label = QLabel("Recording view")
        self.presentation_mode_group = QButtonGroup(self)
        self.presentation_mode_group.setExclusive(True)
        self.presentation_camera_only_button = QRadioButton("Camera only")
        self.presentation_camera_only_button.setAccessibleName(
            "Record the physical cameras and microphone only"
        )
        self.presentation_picture_in_picture_button = QRadioButton("Screen + camera")
        self.presentation_picture_in_picture_button.setAccessibleName(
            "Capture a display so picture-in-picture can be shown or hidden while recording"
        )
        self.presentation_picture_in_picture_button.setToolTip(
            "Choose a display now, then show or hide picture-in-picture while recording."
        )
        self.presentation_picture_in_picture_help = QLabel(
            "Show or hide picture-in-picture while recording."
        )
        self.presentation_picture_in_picture_help.setObjectName("Subtitle")
        self.presentation_picture_in_picture_help.setWordWrap(True)
        self.presentation_mode_group.addButton(self.presentation_camera_only_button)
        self.presentation_mode_group.addButton(self.presentation_picture_in_picture_button)
        self.presentation_camera_only_button.setChecked(True)
        self.presentation_camera_only_button.setEnabled(False)
        self.presentation_picture_in_picture_button.setEnabled(False)
        self.presentation_mode_label.setBuddy(self.presentation_camera_only_button)
        # Keep choices stacked and explanatory copy wrapped so native fonts cannot
        # push the sidebar beyond the minimum-size viewport.
        presentation_mode_choices = QVBoxLayout()
        presentation_mode_choices.setContentsMargins(0, 0, 0, 0)
        presentation_mode_choices.setSpacing(6)
        presentation_mode_choices.addWidget(self.presentation_camera_only_button)
        presentation_mode_choices.addWidget(self.presentation_picture_in_picture_button)
        presentation_mode_choices.addWidget(self.presentation_picture_in_picture_help)
        presentation_mode_layout.addWidget(self.presentation_mode_label)
        presentation_mode_layout.addLayout(presentation_mode_choices)
        self.recording_primary_options_row = QWidget()
        recording_primary_options_layout = QVBoxLayout(self.recording_primary_options_row)
        recording_primary_options_layout.setContentsMargins(0, 0, 0, 0)
        recording_primary_options_layout.setSpacing(10)
        recording_primary_options_layout.addWidget(self.presentation_mode_row)

        self.presentation_options_row = QWidget()
        presentation_options_layout = QVBoxLayout(self.presentation_options_row)
        presentation_options_layout.setContentsMargins(0, 0, 0, 0)
        presentation_options_layout.setSpacing(10)
        self.presentation_display_label = QLabel("Display to record")
        self.presentation_display_combo = QComboBox()
        self.presentation_display_combo.setAccessibleName("Display to record")
        self.presentation_display_combo.addItem(PICTURE_IN_PICTURE_GUIDANCE)
        self.presentation_display_combo.setEnabled(False)
        let_combo_shrink(self.presentation_display_combo)
        self.presentation_display_label.setBuddy(self.presentation_display_combo)
        self.presentation_corner_label = QLabel("Camera position")
        self.presentation_corner_combo = QComboBox()
        self.presentation_corner_combo.setAccessibleName("Camera overlay position")
        self.presentation_corner_combo.addItem(PICTURE_IN_PICTURE_GUIDANCE)
        self.presentation_corner_combo.setEnabled(False)
        let_combo_shrink(self.presentation_corner_combo)
        self.presentation_corner_label.setBuddy(self.presentation_corner_combo)
        self.presentation_start_view_label = QLabel("Start with")
        self.presentation_start_view_combo = QComboBox()
        self.presentation_start_view_combo.setAccessibleName("Opening recording view")
        self.presentation_start_view_combo.addItem(
            "Screen + camera", ProgramView.SCREEN_WITH_CAMERA
        )
        self.presentation_start_view_combo.addItem("Full camera", ProgramView.FULL_CAMERA)
        self.presentation_start_view_combo.setEnabled(False)
        let_combo_shrink(self.presentation_start_view_combo)
        self.presentation_start_view_label.setBuddy(self.presentation_start_view_combo)
        # Side by side, each of these got half a narrow sidebar and elided a display name
        # down to a few characters. One per line keeps the choice readable.
        presentation_display_choice = QVBoxLayout()
        presentation_display_choice.setContentsMargins(0, 0, 0, 0)
        presentation_display_choice.setSpacing(4)
        presentation_display_choice.addWidget(self.presentation_display_label)
        presentation_display_choice.addWidget(self.presentation_display_combo)
        presentation_corner_choice = QVBoxLayout()
        presentation_corner_choice.setContentsMargins(0, 0, 0, 0)
        presentation_corner_choice.setSpacing(4)
        presentation_corner_choice.addWidget(self.presentation_corner_label)
        presentation_corner_choice.addWidget(self.presentation_corner_combo)
        presentation_start_view_choice = QVBoxLayout()
        presentation_start_view_choice.setContentsMargins(0, 0, 0, 0)
        presentation_start_view_choice.setSpacing(4)
        presentation_start_view_choice.addWidget(self.presentation_start_view_label)
        presentation_start_view_choice.addWidget(self.presentation_start_view_combo)
        presentation_options_layout.addLayout(presentation_display_choice)
        presentation_options_layout.addLayout(presentation_corner_choice)
        presentation_options_layout.addLayout(presentation_start_view_choice)
        self.presentation_status_label = QLabel(
            f"{PICTURE_IN_PICTURE_GUIDANCE} to select a display and camera position."
        )
        self.presentation_status_label.setObjectName("Subtitle")
        self.presentation_status_label.setAccessibleName("Presentation recording status")
        self.presentation_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.presentation_status_label.setWordWrap(True)
        self.recording_name_row = QWidget()
        recording_name_layout = QVBoxLayout(self.recording_name_row)
        recording_name_layout.setContentsMargins(0, 0, 0, 0)
        recording_name_layout.setSpacing(4)
        self.recording_name_label = QLabel("Video name")
        self.recording_name_input = QLineEdit()
        self.recording_name_input.setAccessibleName("Video name")
        self.recording_name_input.setPlaceholderText("Optional, for example Weekly Update")
        self.recording_name_input.setMaxLength(84)
        self.recording_name_input.setEnabled(False)
        self.recording_name_label.setBuddy(self.recording_name_input)
        recording_name_layout.addWidget(self.recording_name_label)
        recording_name_layout.addWidget(self.recording_name_input)
        self.recording_folder_row = QWidget()
        recording_folder_layout = QVBoxLayout(self.recording_folder_row)
        recording_folder_layout.setContentsMargins(0, 0, 0, 0)
        recording_folder_layout.setSpacing(4)
        self.recording_folder_label = QLabel("Save session to")
        self.recording_folder_input = QLineEdit()
        self.recording_folder_input.setAccessibleName("Video session folder location")
        self.recording_folder_input.setReadOnly(True)
        self.recording_folder_label.setBuddy(self.recording_folder_input)
        self.recording_folder_button = QPushButton("Change")
        self.recording_folder_button.setAccessibleName(
            "Choose where the new video session folder will be created"
        )
        self.recording_folder_button.setEnabled(False)
        recording_folder_controls = QHBoxLayout()
        recording_folder_controls.setContentsMargins(0, 0, 0, 0)
        recording_folder_controls.setSpacing(8)
        recording_folder_controls.addWidget(self.recording_folder_input, 1)
        recording_folder_controls.addWidget(self.recording_folder_button)
        recording_folder_layout.addWidget(self.recording_folder_label)
        recording_folder_layout.addLayout(recording_folder_controls)
        self.recording_destination_row = QWidget()
        recording_destination_layout = QVBoxLayout(self.recording_destination_row)
        recording_destination_layout.setContentsMargins(0, 0, 0, 0)
        recording_destination_layout.setSpacing(10)
        recording_destination_layout.addWidget(self.recording_name_row)
        self.recording_name_preview = QLabel(
            "A safe video name will be suggested when this setup is ready."
        )
        self.recording_name_preview.setObjectName("Subtitle")
        self.recording_name_preview.setAccessibleName("Next recording file preview")
        self.recording_name_preview.setWordWrap(True)
        recording_destination_layout.addWidget(self.recording_name_preview)
        self.advanced_recording_button = QPushButton("Advanced options")
        self.advanced_recording_button.setAccessibleName(
            "Show recording details and automatic directing options"
        )
        self.advanced_recording_button.setCheckable(True)
        self.advanced_recording_button.setChecked(False)
        self.recording_technical_details = QLabel()
        self.recording_technical_details.setObjectName("Subtitle")
        self.recording_technical_details.setAccessibleName("Technical recording details")
        self.recording_technical_details.setTextFormat(Qt.TextFormat.PlainText)
        self.recording_technical_details.setWordWrap(True)
        self.recording_technical_details.setMinimumWidth(0)
        self.recording_technical_details.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        directing_preset_layout.insertWidget(0, self.recording_folder_row)
        directing_preset_layout.insertWidget(0, self.recording_technical_details)
        self.directing_preset_row.hide()
        recording_details_layout.addWidget(self.recording_destination_row)
        recording_details_layout.addWidget(self.recording_primary_options_row)
        recording_details_layout.addWidget(self.presentation_options_row)
        recording_details_layout.addWidget(self.presentation_status_label)
        recording_details_layout.addWidget(self.advanced_recording_button)
        recording_details_layout.addWidget(self.directing_preset_row)
        recording_details_layout.addStretch()
        self.recording_details_panel.hide()
        self.recording_details_scroll = QScrollArea()
        self.recording_details_scroll.setAccessibleName("Recording setup choices")
        self.recording_details_scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Never silently clip: an always-off bar hid whole controls at 0x0 when the
        # content outgrew the viewport. A bar that appears on demand keeps the
        # overflow reachable and visible while the layout above keeps it from happening.
        self.recording_details_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.recording_details_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.recording_details_scroll.setWidgetResizable(True)
        self.recording_details_scroll.setWidget(self.recording_details_panel)
        self.recording_details_scroll.setMinimumHeight(0)
        self.recording_details_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        recording_setup_layout.addWidget(self.sync_stage_label)
        recording_setup_layout.addWidget(self.sync_status_label)
        recording_setup_layout.addWidget(self.sync_correction_panel)
        recording_setup_layout.addWidget(self.sync_progress)
        recording_setup_layout.addLayout(recording_setup_actions)
        recording_setup_layout.addWidget(self.recording_details_scroll, 1)
        self.recording_setup_panel.hide()
        self.director_label = QLabel(
            "Director controls unlock when the first recording frame arrives."
        )
        self.director_label.setObjectName("FrameStats")
        self.director_label.setAccessibleName("Automatic director status")
        self.director_label.setWordWrap(True)
        self.mode_button = QPushButton("Lock camera")
        self.mode_button.setAccessibleName("Lock automatic camera directing")
        self.mode_button.setToolTip("Space: lock this view or resume automatic camera changes.")
        self.mode_button.setEnabled(False)
        self.camera_buttons: dict[str, QPushButton] = {}
        for camera_number in range(1, 5):
            camera_id = f"camera_{camera_number}"
            button = QPushButton(f"Camera {camera_number}")
            button.setAccessibleName(f"Cut immediately to camera {camera_number}")
            button.setToolTip(
                f"Press {camera_number} to switch now. Use Lock camera to keep that view."
            )
            button.setEnabled(False)
            self.camera_buttons[camera_id] = button

        self.presentation_program_label = QLabel("LIVE SCENE · Screen + camera")
        self.presentation_program_label.setObjectName("StatusLive")
        self.presentation_program_label.setAccessibleName(
            "The live scene is the selected display with the directed camera"
        )
        self.presentation_scene_group = QButtonGroup(self)
        self.presentation_scene_group.setExclusive(True)
        self.presentation_screen_button = QPushButton("Screen + camera")
        self.presentation_screen_button.setAccessibleName(
            "Select the screen and directed camera scene for the final video"
        )
        self.presentation_camera_button = QPushButton("Full camera")
        self.presentation_camera_button.setAccessibleName(
            "Select the directed camera scene for the final video"
        )
        for scene_button in (
            self.presentation_screen_button,
            self.presentation_camera_button,
        ):
            scene_button.setCheckable(True)
            scene_button.setProperty("sceneChoice", True)
            self.presentation_scene_group.addButton(scene_button)
        self.presentation_screen_button.setChecked(True)

        self._session = session
        self._workflow = workflow
        self._demo_workflow = workflow
        self._executables = executables
        self._screen_capture_backend = (
            screen_capture_backend or screen_capture_backend_for_platform()
        )
        self._uses_default_screen_preview_provider = screen_preview_provider is None
        self._screen_preview_provider = screen_preview_provider or self._grab_screen_preview
        self._screen_sources: tuple[ScreenCaptureSource, ...] = ()
        self._updating_presentation_controls = False
        self._device_discovery = device_discovery or discover_device_inventory
        self._device_selection = device_selection or self._choose_physical_inputs_with_phone
        encoder = getattr(workflow, "encoder", None)
        self._media_input_router: MediaInputRouter | None = None
        self._phone_camera_provider: PhoneCameraProvider | None = None
        self._physical_session_factory = physical_session_factory or (
            lambda selected_executables, selected_inputs: PhysicalPreviewSession(
                selected_executables,
                selected_inputs,
                router=self._selection_input_router(selected_inputs),
                encoder=encoder,
            )
        )
        self._physical_sync_session_factory = physical_sync_session_factory or (
            lambda sync_executables, sync_inputs, sync_collector: PhysicalSyncSession(
                sync_executables,
                sync_inputs,
                sync_collector,
                router=self._selection_input_router(sync_inputs),
            )
        )
        self._sync_measurement_assessor = sync_measurement_assessor or (
            lambda collector: collector.assess()
        )
        self._calibration_factory = calibration_factory or (
            lambda calibration_executables, calibration_inputs: build_physical_calibration(
                calibration_executables,
                calibration_inputs,
                router=self._selection_input_router(calibration_inputs),
            )
        )
        self._profile_observer_factory = profile_observer_factory
        self._calibration_profile_store = calibration_profile_store or CalibrationProfileStore()
        self._compatible_profile_ids: frozenset[str] = frozenset()
        self._camera_link_profile_identity = camera_link_profile_identity
        self._capture_optimization_store = capture_optimization_store or CaptureOptimizationStore()
        self._capture_resource_sampler = capture_resource_sampler or sample_capture_resources
        self._physical_workflow_factory = physical_workflow_factory or (
            lambda demo_workflow, selection, accepted, observer, preset: (
                build_physical_recording_workflow(
                    demo_workflow,
                    selection,
                    accepted,
                    observer,
                    preset,
                    input_router=self._selection_input_router(selection),
                )
            )
        )
        self._recording_confirmation = (
            recording_confirmation or self._show_physical_recording_confirmation
        )
        self._recording_folder_chooser = (
            recording_folder_chooser or self._show_recording_folder_chooser
        )
        workflow_output_root = getattr(workflow, "output_root", None)
        self._recording_output_root = (
            workflow_output_root.expanduser().resolve(strict=False)
            if isinstance(workflow_output_root, Path)
            else default_session_root().resolve(strict=False)
        )
        self.recording_folder_input.setText(str(self._recording_output_root))
        self._recovery_roots = recovery_roots
        self._recovery_scanner = recovery_scanner or scan_recoverable_sessions
        self._recovery_renderer = recovery_renderer or recover_and_render
        self._dismissed_recovery_sessions = {
            path.expanduser().resolve(strict=False) for path in dismissed_recovery_sessions
        }
        self._recovery_dismisser = recovery_dismisser or dismiss_recovery_session
        self._folder_opener = folder_opener or _open_local_folder
        self._video_opener = video_opener or _open_local_video
        self._recovery_candidate: RecoveryCandidate | None = None
        self._active_recovery_candidate: RecoveryCandidate | None = None
        self._recovery_folder: Path | None = None
        self._recovery_session_root: Path | None = None
        self._recovery_scan_thread: threading.Thread | None = None
        self._recovery_signals = RecoverySignals(self)
        self._recovery_signals.completed.connect(self._recovery_scan_completed)
        self._recovery_signals.failed.connect(self._recovery_scan_failed)
        self._device_check_duration_ms = device_check_duration_ms
        self._controller: PreviewController | None = None
        self._session_mode = "idle"
        self._physical_session: PhysicalPreviewSession | None = None
        self._pending_physical_selection: PhysicalInputSelection | None = None
        self._validated_physical_selection: PhysicalInputSelection | None = None
        self._device_inventory: DeviceInventory | None = None
        self._pending_automatic_preset: CapturePreset | None = None
        self._device_check_continuation: _DeviceCheckContinuation | None = None
        self._calibration: CalibrationCoordinator | None = None
        self._calibration_session: PhysicalPreviewSession | None = None
        self.last_calibration_status: CalibrationStatus | None = None
        self._calibration_focus_pending = True
        self._calibration_profile_error_message: str | None = None
        self._calibration_profile_error_blocks_save = False
        self._calibration_timer = QTimer(self)
        self._calibration_timer.setInterval(100)
        self._calibration_timer.timeout.connect(self._refresh_calibration_status)
        self._calibration_start_timer = QTimer(self)
        self._calibration_start_timer.setSingleShot(True)
        self._calibration_start_timer.timeout.connect(self._calibration_first_frame_timeout)
        self._calibration_first_frame_seen = False
        self._calibration_preparation_thread: threading.Thread | None = None
        self._calibration_preparation_cancel = threading.Event()
        self._calibration_signals = CalibrationPreparationSignals(self)
        self._calibration_signals.completed.connect(self._calibration_prepared)
        self._calibration_signals.failed.connect(self._calibration_preparation_failed)
        self._profile_preparation_thread: threading.Thread | None = None
        self._profile_preparation_cancel = threading.Event()
        self._profile_signals = ProfilePreparationSignals(self)
        self._profile_signals.completed.connect(self._saved_profile_prepared)
        self._profile_signals.failed.connect(self._saved_profile_preparation_failed)
        self._sync_session: PhysicalSyncSession | None = None
        self._sync_collector: SyncFeatureCollector | None = None
        self.last_sync_measurement: SyncMeasurement | None = None
        self._sync_first_frame_seen = False
        self._sync_started_at: float | None = None
        self._sync_skipped = False
        self._sync_guide_timer = QTimer(self)
        self._sync_guide_timer.setInterval(100)
        self._sync_guide_timer.timeout.connect(self._refresh_sync_guidance)
        self._sync_first_frame_timer = QTimer(self)
        self._sync_first_frame_timer.setSingleShot(True)
        self._sync_first_frame_timer.timeout.connect(self._sync_first_frame_timeout)
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.timeout.connect(self._begin_sync_analysis)
        self._sync_analysis_timer = QTimer(self)
        self._sync_analysis_timer.setSingleShot(True)
        self._sync_analysis_timer.timeout.connect(self._finish_sync_test)
        self._device_check_pending = False
        self._device_check_started_at: float | None = None
        self._device_check_start_frames = 0
        self._device_check_start_resources: CaptureResourceSample | None = None
        self.last_device_check: DeviceCheckAssessment | None = None
        self._microphone_meter_peak_dbfs: float | None = None
        self._device_check_timer = QTimer(self)
        self._device_check_timer.setSingleShot(True)
        self._device_check_timer.timeout.connect(self._finish_physical_check)
        self._device_start_timer = QTimer(self)
        self._device_start_timer.setSingleShot(True)
        self._device_start_timer.timeout.connect(self._physical_first_frame_timeout)
        self._device_discovery_thread: threading.Thread | None = None
        self._device_discovery_cancelled = False
        self._mac_hardware_enable_pending = False
        self._mac_hardware_enabled_in_window = False
        self._mac_hardware_previous_environment: str | None = None
        self._device_signals = DeviceDiscoverySignals(self)
        self._device_signals.completed.connect(self._device_inventory_ready)
        self._device_signals.failed.connect(self._device_inventory_failed)
        self._recording = False
        self._recording_paused = False
        self._recording_countdown_seconds = recording_countdown_seconds
        self._recording_start_pending = False
        self._recording_microphone_check_started = False
        self._recording_countdown_remaining: int | None = None
        self._recording_countdown_timer = QTimer(self)
        self._recording_countdown_timer.setInterval(1_000)
        self._recording_countdown_timer.timeout.connect(self._advance_recording_countdown)
        self._processing = False
        self._completed_videos: list[Path] = []
        self._fatal_error_handled = False
        self._retry_available = False
        self._new_project_available = False
        self._close_after_processing = False
        self._close_prompt_active = False
        self._cancel_render = threading.Event()
        self._processing_thread: threading.Thread | None = None
        self._workflow_signals = WorkflowSignals(self)
        self._workflow_signals.completed.connect(self._processing_completed)
        self._workflow_signals.failed.connect(self._processing_failed)
        self._describe_signals = DescribeSignals(self)
        self._description_session_settings = None
        self._describe_signals.completed.connect(self._description_completed)
        self._describe_signals.failed.connect(self._description_failed)
        self._describe_signals.progress.connect(self._description_progress)
        self._describe_thread: threading.Thread | None = None
        self._ai_connection_request = 0
        self._ai_connection_closed = False
        self._ai_connection_thread: threading.Thread | None = None
        self._ai_connection_signals = AIConnectionSignals(self)
        self._ai_connection_signals.checked.connect(self._ai_connection_checked)
        QTimer.singleShot(0, self._refresh_ai_connection_status)
        self._disk_check_timer = QTimer(self)
        self._disk_check_timer.setInterval(disk_check_interval_ms)
        self._disk_check_timer.timeout.connect(self._check_recording_disk)
        self._screen_preview_timer = QTimer(self)
        self._screen_preview_timer.setInterval(PRESENTATION_PREVIEW_INTERVAL_MS)
        self._screen_preview_timer.timeout.connect(self._refresh_screen_preview)
        self._screen_preview_timeout_timer = QTimer(self)
        self._screen_preview_timeout_timer.setSingleShot(True)
        self._screen_preview_timeout_timer.timeout.connect(self._screen_preview_timed_out)
        self._screen_preview_process = QProcess(self)
        self._screen_preview_process.setProcessChannelMode(
            QProcess.ProcessChannelMode.SeparateChannels
        )
        self._screen_preview_process.finished.connect(self._screen_preview_process_finished)
        self._screen_preview_process.errorOccurred.connect(self._screen_preview_process_error)
        self._screen_preview_capture_source: ScreenCaptureSource | None = None
        self._presentation_capture_lost = False
        self._shortcuts: list[QShortcut] = []
        self._build_layout()
        self.file_menu = QMenu("&File", self)
        # Retain the menu action when PySide exposes temporary actions() wrappers.
        self.file_menu_action = self.menuBar().addMenu(self.file_menu)
        self.recover_recording_action = self.file_menu.addAction("Recover a recording…")
        self.recover_recording_action.triggered.connect(self._start_recovery_scan)
        self.demonstration_action = self.file_menu.addAction("Open demonstration")
        self.demonstration_action.triggered.connect(self._open_demonstration)
        self.licence_action = self.file_menu.addAction("Licence…")
        self.licence_action.triggered.connect(self._open_licence)
        self.help_menu = QMenu("&Help", self)
        self.help_menu_action = self.menuBar().addMenu(self.help_menu)
        self.support_action = self.help_menu.addAction("Help and diagnostic report…")
        self.support_action.triggered.connect(lambda: self._open_support())
        self.updates_action = self.help_menu.addAction("Check for updates…")
        self.updates_action.triggered.connect(lambda: self._open_support(updates=True))
        self.file_menu.aboutToShow.connect(
            lambda: self.recover_recording_action.setEnabled(self._recovery_available())
        )
        for primary_button in (
            self.device_button,
            self.calibration_button,
            self.profile_use_button,
            self.calibration_start_button,
            self.calibration_retry_button,
            self.calibration_save_button,
            self.sync_button,
        ):
            _set_button_role(primary_button, "primary")
        _set_button_role(self.device_button, "cameraSetupSecondary")
        _set_button_role(self.calibration_button, "cameraSetupSecondary")
        self.recovery_button.clicked.connect(self._start_recovery_render)
        self.recovery_check_button.clicked.connect(self._start_recovery_scan)
        self.recovery_folder_button.clicked.connect(self._open_recovery_folder)
        self.recovery_dismiss_button.clicked.connect(self._dismiss_recovery_forever)
        self.device_button.clicked.connect(self._refresh_physical_devices)
        self.idle_setup_cta_button.clicked.connect(self._refresh_physical_devices)
        self.back_button.clicked.connect(self._back_from_setup)
        self.calibration_button.clicked.connect(self._choose_new_calibration)
        self.first_setup_cta_button.clicked.connect(self._on_first_setup_cta_clicked)
        self.profile_combo.currentIndexChanged.connect(self._saved_profile_selection_changed)
        self.profile_use_button.clicked.connect(self._use_saved_profile)
        self.profile_rename_button.clicked.connect(self._rename_saved_profile)
        self.profile_delete_button.clicked.connect(self._delete_saved_profile)
        self.calibration_start_button.clicked.connect(self._start_current_calibration_target)
        self.calibration_retry_button.clicked.connect(self._retry_current_calibration_target)
        self.calibration_restart_button.clicked.connect(self._restart_calibration)
        self.calibration_finish_button.clicked.connect(self._finish_calibration)
        self.calibration_save_button.clicked.connect(self._save_calibration_profile)
        self.calibration_profile_name_input.textChanged.connect(
            self._calibration_profile_name_changed
        )
        self.recording_name_input.textChanged.connect(self._recording_name_changed)
        self.recording_folder_button.clicked.connect(self._choose_recording_folder)
        self.advanced_recording_button.toggled.connect(self._advanced_recording_options_toggled)
        self.open_completed_video_button.clicked.connect(self._open_completed_video_folder)
        self.play_completed_video_button.clicked.connect(self._open_completed_video)
        self.completed_videos_combo.currentIndexChanged.connect(
            self._refresh_completed_video_selection
        )
        self.describe_button.clicked.connect(self._generate_description)
        self.new_session_button.clicked.connect(self._start_new_session)
        self.pause_button.clicked.connect(self._toggle_recording_pause)
        self.sync_button.clicked.connect(self._reset_camera_timing)
        self.directing_preset_combo.currentIndexChanged.connect(self._directing_preset_changed)
        self.presentation_picture_in_picture_button.toggled.connect(self._presentation_mode_changed)
        self.presentation_display_combo.currentIndexChanged.connect(
            self._presentation_choice_changed
        )
        self.presentation_corner_combo.currentIndexChanged.connect(
            self._presentation_choice_changed
        )
        self.presentation_start_view_combo.currentIndexChanged.connect(
            self._presentation_start_view_changed
        )
        self.presentation_screen_button.clicked.connect(
            lambda: self._set_program_view(ProgramView.SCREEN_WITH_CAMERA)
        )
        self.presentation_camera_button.clicked.connect(
            lambda: self._set_program_view(ProgramView.FULL_CAMERA)
        )
        self.device_button.setEnabled(executables is not None)
        self.idle_setup_cta_button.setEnabled(executables is not None)
        if executables is None:
            self.device_button.setToolTip("Physical testing requires the validated FFmpeg pair.")

        if startup_error is not None or session is None:
            self._set_state(
                "error",
                startup_error or "Preview is unavailable because FFmpeg could not be located.",
            )
            self.action_button.setEnabled(False)
            self.record_button.setEnabled(False)
            return

        self._install_controller(session)
        self._show_standard_workspace()
        self.action_button.clicked.connect(self._toggle_preview)
        self.record_button.clicked.connect(self._handle_record_action)
        self.cancel_button.clicked.connect(self._cancel_processing)
        self.mode_button.clicked.connect(self._toggle_director_mode)
        for camera_id, button in self.camera_buttons.items():
            button.clicked.connect(
                lambda _checked=False, selected=camera_id: self._manual_cut(selected)
            )
        self._install_director_shortcuts()
        self.record_button.setEnabled(workflow is not None)
        if workflow is None:
            self.record_button.setToolTip("Recording requires the validated FFmpeg encoder.")
        if auto_start:
            QTimer.singleShot(0, self._controller.start)
        if auto_open_device_setup and executables is not None:
            QTimer.singleShot(0, self._refresh_physical_devices)

    def _show_camera_working(self, title: str, detail: str) -> None:
        central = self.centralWidget()
        if central is None:
            return
        self.camera_working_overlay.setGeometry(central.rect())
        self.camera_working_overlay.show_working(title, detail)

    def _hide_camera_working(self) -> None:
        self.camera_working_overlay.hide()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        overlay = getattr(self, "camera_working_overlay", None)
        central = self.centralWidget()
        if overlay is not None and central is not None and overlay.isVisible():
            overlay.setGeometry(central.rect())

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._close_prompt_active:
            event.ignore()
            return
        if self._recording:
            self._close_prompt_active = True
            try:
                stop_requested = self._confirm_recording_close()
            finally:
                self._close_prompt_active = False
            if stop_requested:
                self._start_processing(render_only=False)
            event.ignore()
            return
        if self._processing:
            self._close_prompt_active = True
            try:
                self._show_video_creation_close_notice()
            finally:
                self._close_prompt_active = False
            event.ignore()
            return
        self._hide_camera_working()
        self._ai_connection_closed = True
        self._ai_connection_request += 1
        self._clear_recording_start_ui()
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process(wait=True)
        self._device_check_timer.stop()
        self._device_start_timer.stop()
        self._calibration_timer.stop()
        self._calibration_start_timer.stop()
        self._stop_sync_guidance_timers()
        self._disk_check_timer.stop()
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.set()
        self._device_discovery_cancelled = True
        self._device_check_pending = False
        if self._controller is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                event.ignore()
                return
        if self._sync_collector is not None:
            self._sync_collector.clear()
        self._sync_collector = None
        self._close_calibration_observer()
        self._close_physical_workflow()
        self._adopt_phone_camera_provider(None)
        if self._mac_hardware_enabled_in_window:
            from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

            if self._mac_hardware_previous_environment is None:
                os.environ.pop(PHYSICAL_PREVIEW_ENVIRONMENT, None)
            else:
                os.environ[PHYSICAL_PREVIEW_ENVIRONMENT] = self._mac_hardware_previous_environment
        event.accept()

    def _confirm_recording_close(self) -> bool:
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(
            "Stop preparation?" if self._recording_start_pending else "Finish this recording?"
        )
        dialog.setText(
            "The final video has not started. The recovery source is still recording."
            if self._recording_start_pending
            else "The final video is paused. The recovery source is still recording."
            if self._recording_paused
            else "GazeCut is still capturing your recording."
        )
        dialog.setInformativeText(
            "Return to recording keeps checking the inputs. Stop and keep source "
            "ends preparation safely without creating a final video."
            if self._recording_start_pending
            else "Return to recording keeps the current state. Finish and create video "
            "stops capture safely and keeps the recovery source. GazeCut stays open "
            "while it creates your video."
        )
        keep_button = dialog.addButton(
            "Return to recording",
            QMessageBox.ButtonRole.RejectRole,
        )
        stop_button = dialog.addButton(
            "Stop and keep source" if self._recording_start_pending else FINISH_RECORDING_TEXT,
            QMessageBox.ButtonRole.AcceptRole,
        )
        dialog.setDefaultButton(keep_button)
        dialog.exec()
        return dialog.clickedButton() is stop_button

    def _show_video_creation_close_notice(self) -> None:
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Information)
        dialog.setWindowTitle("Creating your video")
        dialog.setText("GazeCut is creating your video.")
        dialog.setInformativeText(
            "Keep GazeCut open so it can finish. Closing it now will not create a finished video."
        )
        keep_button = dialog.addButton(
            "Keep creating video",
            QMessageBox.ButtonRole.AcceptRole,
        )
        dialog.setDefaultButton(keep_button)
        dialog.exec()

    def _recovery_available(self) -> bool:
        return (
            self._executables is not None
            and self._workflow is not None
            and bool(self._recovery_roots)
            and self._session_mode in {"idle", "project_complete"}
            and not self._processing
            and not self._recording
            and self._recovery_scan_thread is None
        )

    @Slot()
    def _open_recovery_review(self) -> None:
        if self._processing or self._recording:
            return
        self.recovery_dialog.open()
        self.recovery_close_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _set_recovery_details(self, message: str) -> None:
        self.recovery_details_button.setChecked(False)
        self.recovery_details_button.setVisible(bool(message))
        self.recovery_details.setPlainText(message)

    @Slot()
    def _start_recovery_scan(self) -> None:
        if not self._recovery_available():
            return
        self._recovery_candidate = None
        self._recovery_folder = None
        self._recovery_session_root = None
        self._set_recovery_details("")
        self.recovery_title.setText("Checking saved recordings…")
        self.recovery_label.setText("Keep the recording folder intact while GazeCut checks it.")
        self.recovery_check_button.setEnabled(False)
        self.recovery_button.setEnabled(False)
        self.recovery_folder_button.setEnabled(False)
        self.recovery_dismiss_button.setEnabled(False)
        self._open_recovery_review()

        def work() -> None:
            try:
                result = self._recovery_scanner(
                    self._recovery_roots,
                    self._executables,
                )
                self._recovery_signals.completed.emit(result)
            except Exception as exc:
                logger.exception("Requested recovery scan failed")
                self._recovery_signals.failed.emit(str(exc))

        self._recovery_scan_thread = threading.Thread(
            target=work,
            name="gazecut-recovery-scan",
            daemon=False,
        )
        self._recovery_scan_thread.start()

    @Slot(object)
    def _recovery_scan_completed(self, result: RecoveryScanResult) -> None:
        self._recovery_scan_thread = None
        candidates = tuple(
            candidate
            for candidate in result.candidates
            if candidate.paths.root.resolve(strict=False) not in self._dismissed_recovery_sessions
        )
        issues = tuple(
            issue
            for issue in result.issues
            if issue.session_root.resolve(strict=False) not in self._dismissed_recovery_sessions
        )
        self._recovery_candidate = candidates[0] if candidates else None
        if self._recovery_candidate is not None:
            self._set_recovery_details("")
            candidate = self._recovery_candidate
            self._recovery_folder = candidate.paths.video_folder
            self._recovery_session_root = candidate.paths.root.resolve(strict=False)
            self.recovery_title.setText("Saved take available")
            try:
                recorded_at = datetime.fromisoformat(candidate.created_at_utc).astimezone()
                recorded_label = recorded_at.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                recorded_label = "Date unavailable"
            self.recovery_label.setText(
                f"{candidate.paths.final_output.name}\n"
                f"{recorded_label} · {candidate.media_info.duration_seconds:.1f} seconds\n"
                "Create a video from this saved take, then review it."
            )
            self.recovery_button.setEnabled(True)
            self.recovery_folder_button.setEnabled(True)
            self.recovery_dismiss_button.setEnabled(True)
        elif issues:
            issue = issues[0]
            self._set_recovery_details(issue.message)
            self._recovery_folder = issue.session_root
            self._recovery_session_root = issue.session_root.resolve(strict=False)
            guidance = {
                "missing_source": (
                    "Recording file missing",
                    "The saved recording could not be found. Reconnect its drive or restore "
                    "the file to its original recording folder, then choose Check again.",
                ),
                "unusable_source": (
                    "Recording cannot be used",
                    "The saved recording is empty, damaged or unsupported. Keep the folder "
                    "for inspection. If you restore a usable backup, choose Check again.",
                ),
                "unavailable": (
                    "Recording folder unavailable",
                    "Check that its drive is connected and you can access the recording "
                    "folder, then choose Check again.",
                ),
                "invalid_session": (
                    "Recording details need attention",
                    "The recording details could not be read safely. Keep the complete "
                    "folder for inspection; restore a complete backup if available, then "
                    "choose Check again.",
                ),
            }
            title, help_text = guidance[issue.kind]
            self.recovery_title.setText(title)
            self.recovery_label.setText(f"{help_text} Existing recording contents are kept.")
            self.recovery_button.setEnabled(False)
            self.recovery_folder_button.setEnabled(True)
            self.recovery_dismiss_button.setEnabled(True)
        else:
            self._recovery_folder = None
            self._recovery_session_root = None
            self._set_recovery_details("")
            self.recovery_title.setText("No recordings need recovery")
            self.recovery_label.setText("No eligible takes were found in your recording folders.")
            self.recovery_button.setEnabled(False)
            self.recovery_folder_button.setEnabled(False)
            self.recovery_dismiss_button.setEnabled(False)

        busy = self._processing or self._recording
        self.recovery_check_button.setEnabled(not busy)
        if busy:
            self.recovery_button.setEnabled(False)
            self.recovery_dialog.hide()

        for issue in issues:
            logger.warning("Recovery issue in %s: %s", issue.session_root, issue.message)

    @Slot(str)
    def _recovery_scan_failed(self, message: str) -> None:
        self._recovery_scan_thread = None
        self._recovery_candidate = None
        self._recovery_folder = None
        self._recovery_session_root = None
        self.recovery_title.setText("Saved recordings could not be checked")
        self.recovery_label.setText(
            "Check that the recording drive is connected and its folders are accessible, "
            "then choose Check again. Existing recording contents are kept."
        )
        self.recovery_button.setEnabled(False)
        self.recovery_folder_button.setEnabled(False)
        self.recovery_dismiss_button.setEnabled(False)
        busy = self._processing or self._recording
        self.recovery_check_button.setEnabled(not busy)
        if busy:
            self.recovery_dialog.hide()
        self._set_recovery_details(message)
        logger.error("Recovery scan could not complete: %s", message)

    @Slot()
    def _start_recovery_render(self) -> None:
        candidate = self._recovery_candidate
        if self._processing or self._recording:
            self.recovery_label.setText(
                "Finish the current recording or video creation before creating "
                "a video from this saved recording."
            )
            return
        if candidate is None or self._workflow is None or self._recovery_scan_thread is not None:
            return
        self._start_processing(render_only=True, recovery_candidate=candidate)

    @Slot()
    def _open_recovery_folder(self) -> None:
        folder = self._recovery_folder
        if folder is None:
            return
        if not self._folder_opener(folder):
            self._set_state(
                "error",
                "The file manager could not open the recording folder. Reconnect its "
                f"drive or open this location manually: {folder}. Recording contents are kept.",
            )

    @Slot()
    def _dismiss_recovery_forever(self) -> None:
        session_root = self._recovery_session_root
        if session_root is None:
            self.recovery_dialog.hide()
            return
        try:
            self._recovery_dismisser(session_root)
        except (OSError, SettingsDataError):
            logger.exception("Could not remember the dismissed recovery session")
            self.recovery_label.setText(
                "The skip preference could not be saved. Recording files are kept. "
                "Check settings-folder access and storage, then try Skip this take again "
                "or choose Close."
            )
            return
        self._dismissed_recovery_sessions.add(session_root)
        self._recovery_candidate = None
        self._recovery_folder = None
        self._recovery_session_root = None
        self._start_recovery_scan()

    @Slot(str)
    def _handle_fatal_error(self, message: str) -> None:
        if self._fatal_error_handled:
            return
        self._fatal_error_handled = True
        QMessageBox.critical(self, "GazeCut needs to close", message)
        self.close()

    @Slot(object)
    def _display_frame(self, frame: PreviewFrame) -> None:
        if self._session is None:
            return
        try:
            image = qimage_from_bgr24(frame, self._session.spec)
        except ValueError as exc:
            self._set_state("error", f"Preview frame was rejected. {exc}")
            return
        self.preview_canvas.set_image(image)
        self.presentation_canvas.set_grid_image(image)
        self._hide_camera_working()
        if self._session_mode == "calibration":
            self._calibration_start_timer.stop()
            if not self._calibration_first_frame_seen:
                self._calibration_first_frame_seen = True
                self._set_state(
                    "live",
                    "Calibration preview is live · each target uses its own camera view",
                )
            self._refresh_calibration_status()
        if (
            self._session_mode == "physical"
            and self._physical_session is self._session
            and self._device_check_pending
            and self._device_check_started_at is None
        ):
            self._device_start_timer.stop()
            self._physical_session.reset_microphone_peak()
            self._device_check_started_at = time.monotonic()
            self._device_check_start_frames = max(
                self._physical_session.snapshot().published_frames - 1,
                0,
            )
            process_id = self._physical_session.snapshot().process_id
            self._device_check_start_resources = (
                self._capture_resource_sampler(process_id) if process_id is not None else None
            )
            self._device_check_timer.start(self._device_check_duration_ms)
            self._set_state(
                "live",
                f"Physical preview is live · checking cadence for "
                f"{self._device_check_duration_ms / 1000:g} seconds",
            )
        if (
            self._session_mode == "physical_sync"
            and self._sync_session is self._session
            and not self._sync_first_frame_seen
        ):
            self._sync_first_frame_seen = True
            self._sync_first_frame_timer.stop()
            self._sync_started_at = time.monotonic()
            self._render_sync_guide_state(sync_guide_state_at(0))
            self._sync_guide_timer.start()
            self._sync_timer.start(SYNC_TEST_DURATION_MS)
            self._set_state(
                "live",
                "Camera/audio timing guide is live · hold still and follow all three clap prompts",
            )
        if self._recording:
            if self._recording_start_pending:
                self._begin_recording_countdown()
                return
            self._refresh_director_controls()
            if self._workflow is not None and self._workflow.director_status is not None:
                self.mode_badge.setText("RECORDING")
                self.mode_badge.setAccessibleName("Final video recording is active")
            self.pause_button.setEnabled(not self._processing)

    @Slot()
    def _toggle_preview(self) -> None:
        if self._controller is None or self._session is None or self._recording:
            return
        if self._session.is_running:
            cancelled_device_check = self._session_mode == "physical" and self._device_check_pending
            selection = self._pending_physical_selection
            self._controller.stop()
            self._device_check_timer.stop()
            self._device_start_timer.stop()
            self._device_check_pending = False
            self._device_check_continuation = None
            if cancelled_device_check and selection is not None:
                self._prepare_selected_hardware(
                    selection,
                    automatic_preset=self._pending_automatic_preset,
                )
                self._set_state(
                    "waiting",
                    "Device check cancelled · choose the profile or calibration route to retry.",
                )
                return
            self.action_button.setText(
                "Restart cameras" if self._session_mode == "physical" else "Restart preview"
            )
        else:
            if self._session_mode == "physical":
                self._device_check_pending = True
                self._device_check_started_at = None
                self._device_check_start_frames = 0
                self._device_check_start_resources = None
                self.last_device_check = None
                self.setup_help_button.hide()
                self._validated_physical_selection = None
                self.calibration_button.setEnabled(False)
                self.device_button.setEnabled(False)
                self._show_camera_working(
                    "Reopening your camera views",
                    "GazeCut is reconnecting every selected camera. Live views will appear here.",
                )
            self._controller.start()
            self.action_button.setText("Stop preview")

    @Slot()
    def _refresh_physical_devices(self) -> None:
        if (
            self._executables is None
            or self._processing
            or self._recording
            or (
                self._device_discovery_thread is not None
                and self._device_discovery_thread.is_alive()
            )
        ):
            return
        if self._mac_hardware_enable_pending:
            from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

            self._mac_hardware_previous_environment = os.environ.get(PHYSICAL_PREVIEW_ENVIRONMENT)
            os.environ[PHYSICAL_PREVIEW_ENVIRONMENT] = "1"
            self._mac_hardware_enabled_in_window = True
            self._mac_hardware_enable_pending = False
            self.idle_setup_cta_button.setText("Test my setup")
            self.idle_setup_cta_button.setAccessibleName(
                "Test my setup: choose cameras and microphone, then check or reuse a saved setup"
            )
            self.device_button.setText("Choose cameras and microphone")
            self.device_button.setAccessibleName(
                "Choose the cameras and microphone for physical recording"
            )
        self._device_discovery_cancelled = False
        self.back_button.show()
        self.device_button.setEnabled(False)
        self.idle_setup_cta_button.setEnabled(False)
        if self._new_project_available:
            self.record_button.setEnabled(False)
        self._set_state(
            "waiting",
            "Finding connected cameras, microphones, and supported modes…",
        )
        self._show_camera_working(
            "Finding your cameras",
            "GazeCut is checking connected cameras, microphones, and supported modes.",
        )

        def work() -> None:
            try:
                inventory = self._device_discovery(self._executables)
            except Exception as exc:
                logger.exception("Physical device discovery failed")
                self._device_signals.failed.emit(exc)
                return
            self._device_signals.completed.emit(inventory)

        self._device_discovery_thread = threading.Thread(
            target=work,
            name="gazecut-device-discovery",
            daemon=True,
        )
        self._device_discovery_thread.start()

    @Slot(object)
    def _device_inventory_ready(self, inventory: DeviceInventory) -> None:
        self._device_discovery_thread = None
        self.device_button.setEnabled(True)
        self.idle_setup_cta_button.setEnabled(True)
        self._hide_camera_working()
        if self._device_discovery_cancelled:
            self._device_discovery_cancelled = False
            self.back_button.setVisible(self._session_mode != "idle")
            self._set_state("waiting", "Hardware scan cancelled · current setup is unchanged.")
            if self._session_mode == "idle":
                self.idle_setup_cta_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        logger.info(
            "Physical inventory ready video=%s audio=%s unavailable=%s",
            len(inventory.video_catalogs),
            len(inventory.audio_catalogs),
            inventory.unavailable_video_devices + inventory.unavailable_audio_devices,
        )
        choice = self._device_selection(inventory, self)
        if choice is None:
            self.back_button.setVisible(self._session_mode != "idle")
            if self._new_project_available:
                self.record_button.setEnabled(True)
            self._set_state("waiting", "Device selection cancelled · current setup is unchanged.")
            if self._session_mode == "idle":
                self.idle_setup_cta_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self._device_inventory = inventory
        if isinstance(choice, PhysicalSetupChoice):
            self._adopt_phone_camera_provider(choice.phone_provider)
            self._prepare_selected_hardware(
                choice.selection,
                automatic_preset=choice.automatic_preset,
            )
            return
        self._adopt_phone_camera_provider(None)
        self._prepare_selected_hardware(choice)

    @Slot(object)
    def _device_inventory_failed(self, error: Exception) -> None:
        self._device_discovery_thread = None
        self.device_button.setEnabled(True)
        self.idle_setup_cta_button.setEnabled(True)
        self._hide_camera_working()
        if self._device_discovery_cancelled:
            self._device_discovery_cancelled = False
            self.back_button.setVisible(self._session_mode != "idle")
            self._set_state("waiting", "Hardware scan cancelled · current setup is unchanged.")
            return
        if self._new_project_available:
            self.record_button.setEnabled(True)
        retry_button = (
            self.idle_setup_cta_button if self._session_mode == "idle" else self.device_button
        )
        if isinstance(error, MacHardwarePreviewDisabled):
            self._mac_hardware_enable_pending = True
            retry_button.setText("Enable camera setup and retry")
            retry_button.setAccessibleName("Enable camera setup and retry")
            self._set_state(
                "error",
                "Camera and microphone setup is disabled in this development session. "
                "Choose Enable camera setup and retry to continue. "
                "Your saved setups are unchanged.",
            )
            retry_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self._set_state(
            "error",
            "GazeCut couldn't finish checking your cameras and microphone. "
            f"{str(error).strip()} Check their "
            "connections, allow camera and microphone access in your system settings, "
            "and close other apps using them. "
            f"Choose {retry_button.text()} to retry. Your saved setups are unchanged.",
        )
        retry_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _selection_input_router(self, selection: PhysicalInputSelection) -> MediaInputRouter:
        """Reuse one input router from device check through recording.

        The same router instance must carry every capture phase of a checked
        selection so a later transient provider cannot lose its session state
        between phases. Choosing new hardware resets it.
        """
        router = self._media_input_router
        if router is None:
            if any(
                camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME
                for camera in selection.cameras
            ):
                provider = self._phone_camera_provider
                if provider is None:
                    raise PhoneCameraError(
                        "The phone camera session has ended. Create a fresh phone "
                        "connection before starting another capture."
                    )
                router = MediaInputRouter(
                    media_backend_for_platform(),
                    {PHONE_CAMERA_BACKEND_NAME: provider},
                )
            else:
                router = media_input_router_for_selection(selection)
            self._media_input_router = router
        return router

    def _first_frame_timeout_ms(self) -> int:
        """Allow the phone camera extra first-frame time for its reconnect."""
        if self._phone_camera_provider is not None:
            return PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS
        return DEVICE_FIRST_FRAME_TIMEOUT_MS

    def _choose_physical_inputs_with_phone(
        self,
        inventory: DeviceInventory,
        parent: QWidget | None,
    ) -> PhysicalSetupChoice | None:
        # The chooser may be opened from an existing setup. Never open a
        # second physical preview over inputs that are still owned there.
        preview_busy = (
            self._session_mode != "idle" and self._session is not None and self._session.is_running
        )

        def preview_factory(
            selection: PhysicalInputSelection,
            phone_provider: PhoneCameraProvider | None,
        ) -> PhysicalPreviewSession:
            assert self._executables is not None
            router = (
                MediaInputRouter(
                    media_backend_for_platform(),
                    {PHONE_CAMERA_BACKEND_NAME: phone_provider},
                )
                if phone_provider is not None
                else media_input_router_for_selection(selection)
            )
            router.validate_selection(selection)
            return PhysicalPreviewSession(
                self._executables,
                selection,
                router=router,
                preview_spec=PreviewSpec(width=640, height=360, fps=10),
            )

        return choose_physical_inputs(
            inventory,
            parent,
            phone_connector=self._connect_phone_camera,
            preview_factory=(
                preview_factory if not preview_busy and self._executables is not None else None
            ),
            preview_unavailable_reason=(
                "A setup preview is already using your equipment. Cancel this window "
                "and use Back to stop it before identifying cameras here."
                if preview_busy
                else None
            ),
        )

    def _connect_phone_camera(self, parent: QWidget | None) -> PhoneCameraProvider | None:
        if self._executables is None:
            return None
        if self._camera_link_profile_identity is None:
            self._set_state(
                "error",
                "The private local settings file is unavailable, so GazeCut cannot "
                "safely preserve phone calibration profiles. Local cameras remain available.",
            )
            return None
        return connect_phone_camera(
            self._executables,
            parent or self,
            camera_link_profile_identity=self._camera_link_profile_identity,
        )

    def _adopt_phone_camera_provider(self, provider: PhoneCameraProvider | None) -> None:
        """Own at most one live phone camera session across hardware choices."""
        previous = self._phone_camera_provider
        if previous is not None and previous is not provider:
            previous.session.close()
        self._phone_camera_provider = provider

    def _prepare_selected_hardware(
        self,
        selection: PhysicalInputSelection,
        *,
        automatic_preset: CapturePreset | None = None,
    ) -> None:
        self._hide_camera_working()
        self._device_check_timer.stop()
        self._device_start_timer.stop()
        self._device_check_pending = False
        self._device_check_continuation = None
        self._close_physical_workflow()
        self._workflow = self._demo_workflow
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.set()
        self._stop_sync_guidance_timers()
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                # A failed stop must not preserve a router built for the
                # previous hardware; a later phase would reuse it against a
                # closed phone session.
                self._media_input_router = None
                return
        if self._sync_collector is not None:
            self._sync_collector.clear()
        self._close_calibration_observer()
        self._media_input_router = None
        self._pending_physical_selection = selection
        self._validated_physical_selection = None
        self._pending_automatic_preset = automatic_preset
        self._physical_session = None
        self._calibration_session = None
        self._sync_session = None
        self._sync_collector = None
        self._session_mode = "hardware_selected"
        self._first_setup_wizard_active = False
        self._new_project_available = False
        self._show_standard_workspace()
        self.calibration_button.show()
        self.output_label.hide()
        self.last_device_check = None
        self.setup_help_button.hide()
        self.last_calibration_status = None
        self.last_sync_measurement = None
        self._sync_skipped = False
        self.calibration_panel.hide()
        self.recording_setup_panel.hide()
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        self.record_button.setText("Continue above to reach screen controls")
        self.record_button.setAccessibleName(
            "Choose or create a calibration profile before choosing screen controls"
        )
        self.record_button.setEnabled(False)
        self.record_button.setToolTip("Complete camera setup and calibration before recording.")
        self.action_button.setEnabled(False)
        self.device_button.setText("Change cameras or microphone")
        self.device_button.setAccessibleName(
            "Change the cameras or microphone selected for physical recording"
        )
        self.device_button.setEnabled(True)
        self.calibration_button.setText("Calibrate new setup")
        self.calibration_button.setEnabled(True)
        self.mode_badge.setText("CAMERAS SELECTED")
        self.mode_badge.setAccessibleName("Physical recording hardware is selected")
        self.device_summary_label.setText(
            f"{_camera_count_text(len(selection.cameras))} selected"
            f"{' · ' + automatic_preset.label + ' preset' if automatic_preset else ''}"
        )
        self.microphone_meter_panel.hide()
        self.recording_workspace.hide()
        self.preview_canvas.set_camera_labels(
            tuple(
                (f"Camera {index + 1}") if index < len(selection.cameras) else "Unused"
                for index in range(4)
            )
        )
        self._refresh_compatible_profiles()
        self._set_state("waiting", "")

    def _start_physical_check(
        self,
        selection: PhysicalInputSelection,
        continuation: _DeviceCheckContinuation | None,
        *,
        starting_message: str = "Opening the selected cameras and microphone…",
    ) -> None:
        if self._executables is None:
            return
        self._close_physical_workflow()
        self._workflow = self._demo_workflow
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.set()
        self._pending_physical_selection = selection
        self._validated_physical_selection = None
        self._device_check_continuation = continuation
        self.calibration_button.setText("Continue to calibration")
        self.calibration_button.setEnabled(False)
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.profile_combo.clear()
        self.calibration_panel.hide()
        self.recording_setup_panel.hide()
        self._stop_sync_guidance_timers()
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        self.last_sync_measurement = None
        self._sync_skipped = False
        self.last_calibration_status = None
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return
        self._close_calibration_observer()
        try:
            session = self._physical_session_factory(self._executables, selection)
        except (OSError, ValueError, PhoneCameraError) as exc:
            self._device_check_continuation = None
            self._session_mode = "hardware_selected"
            self.calibration_button.setEnabled(True)
            self.device_button.setEnabled(True)
            self._refresh_compatible_profiles()
            self._set_state("error", f"The physical preview could not be prepared. {exc}")
            return

        self._session = session
        self._physical_session = session
        logger.info(
            "Physical device check inputs: camera_modes=%s",
            tuple(
                (camera.mode.width, camera.mode.height, camera.mode.fps, camera.mode.format_name)
                for camera in selection.cameras
            ),
        )
        self._session_mode = "physical"
        self._device_check_pending = True
        self._device_check_started_at = None
        self._device_check_start_frames = 0
        self._device_check_start_resources = None
        self.last_device_check = None
        self.setup_help_button.hide()
        self._show_microphone_meter("listening - say a few words so GazeCut can confirm the mic")
        self._install_controller(
            session,
            starting_message=starting_message,
            live_message="Physical preview is live",
        )
        self.preview_canvas.clear_image()
        self.frame_stats_label.setText("Waiting for the first complete device frame")
        self.mode_badge.setText("DEVICE CHECK")
        self.mode_badge.setAccessibleName("Physical device check mode is active")
        self.device_summary_label.setText(
            f"Checking {len(selection.cameras)} camera(s) and microphone - "
            "say a few words · nothing is saved"
        )
        self.preview_canvas.set_camera_labels(
            tuple(
                f"Camera {index + 1}" if index < len(selection.cameras) else "Unused"
                for index in range(4)
            )
        )
        self.output_label.setText(
            "Say a few words during this 10-second check so GazeCut can confirm your microphone. "
            "Nothing is saved."
        )
        self.record_button.setEnabled(False)
        self.record_button.setToolTip(
            "Physical recording stays disabled until the no-media capacity check passes."
        )
        self.device_button.setEnabled(False)
        self.action_button.setEnabled(False)
        self.action_button.setText("Cancel device check")
        self._set_director_controls_ready(False)
        self.recording_workspace.show()
        self.preview_canvas.show()
        self.presentation_canvas.hide()
        self._show_camera_working(
            "Opening your camera views",
            "GazeCut is connecting every selected camera. Live views will appear here.",
        )
        QTimer.singleShot(DEVICE_RELEASE_DELAY_MS, self._start_pending_physical_session)

    @Slot()
    def _start_pending_physical_session(self) -> None:
        if (
            not self._device_check_pending
            or self._session_mode != "physical"
            or self._controller is None
            or self._physical_session is not self._session
        ):
            return
        self.action_button.setEnabled(True)
        self._device_start_timer.start(self._first_frame_timeout_ms())
        self._controller.start()

    @Slot()
    def _physical_first_frame_timeout(self) -> None:
        if (
            not self._device_check_pending
            or self._device_check_started_at is not None
            or self._physical_session is not self._session
        ):
            return
        self._device_check_started_at = time.monotonic()
        self._device_check_start_frames = 0
        selection = self._pending_physical_selection
        phone_selected = selection is not None and any(
            camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME for camera in selection.cameras
        )
        timeout_seconds = self._first_frame_timeout_ms() // 1000
        message = (
            "The selected devices produced no complete preview frame within "
            f"{timeout_seconds} seconds."
        )
        if phone_selected:
            message += (
                " The phone camera may be waiting: keep the USB cable attached and "
                "tap Start camera on the phone, then retry."
            )
        self._set_state("error", message)

    @Slot()
    def _finish_physical_check(self) -> None:
        session = self._physical_session
        started_at = self._device_check_started_at
        if (
            not self._device_check_pending
            or session is None
            or started_at is None
            or self._session is not session
        ):
            return

        self._device_check_pending = False
        self._device_check_timer.stop()
        self._device_start_timer.stop()
        failure_context = (
            self.status_label.text() if self.status_label.objectName() == "StatusError" else None
        )
        elapsed_seconds = max(time.monotonic() - started_at, 0.001)
        cleanup_confirmed = False
        cleanup_error: str | None = None
        capture_load: CaptureLoadAssessment | None = None
        process_id = session.snapshot().process_id
        end_resources = (
            self._capture_resource_sampler(process_id) if process_id is not None else None
        )
        if self._device_check_start_resources is not None and end_resources is not None:
            try:
                capture_load = assess_capture_load(
                    self._device_check_start_resources,
                    end_resources,
                )
            except ValueError:
                logger.warning("Capture resource samples were not comparable", exc_info=True)
        # Judge freshness at the end of the measurement window. Encoder drain
        # and process cleanup may take longer than the audio stale timeout.
        audio_continuity = getattr(session, "audio_continuity", None)
        if self._controller is not None:
            try:
                self._controller.stop()
            except PreviewProcessError as exc:
                cleanup_error = str(exc)
        cleanup_confirmed = not session.is_running
        snapshot = session.snapshot()
        assessment = assess_device_check(
            snapshot,
            elapsed_seconds=elapsed_seconds,
            starting_published_frames=self._device_check_start_frames,
            cleanup_confirmed=cleanup_confirmed,
            microphone_peak_dbfs=getattr(session, "microphone_peak_dbfs", None),
            capture_load=capture_load,
            audio_continuity=audio_continuity,
        )
        if cleanup_error is not None:
            assessment = DeviceCheckAssessment(
                passed=False,
                elapsed_seconds=assessment.elapsed_seconds,
                published_frames=assessment.published_frames,
                average_fps=assessment.average_fps,
                replaced_frames=assessment.replaced_frames,
                microphone_peak_dbfs=assessment.microphone_peak_dbfs,
                cleanup_confirmed=False,
                capture_load=assessment.capture_load,
                optimization_retry_recommended=False,
                issues=(*assessment.issues, f"Preview cleanup failed. {cleanup_error}"),
                audio_continuity=assessment.audio_continuity,
                minimum_fps=assessment.minimum_fps,
            )
        self.last_device_check = assessment
        logger.info(
            "Physical device check result: passed=%s frames=%s elapsed=%.3fs "
            "fps=%.2f microphone_peak_dbfs=%s cleanup=%s load=%s issues=%s",
            assessment.passed,
            assessment.published_frames,
            assessment.elapsed_seconds,
            assessment.average_fps,
            assessment.microphone_peak_dbfs,
            assessment.cleanup_confirmed,
            assessment.capture_load.level.value if assessment.capture_load is not None else None,
            len(assessment.issues),
        )
        if assessment.audio_continuity is not None:
            audio = assessment.audio_continuity
            logger.info(
                "Physical raw-audio evidence: frames=%s samples=%.3fs missing=%.3fs "
                "maximum_gap=%.3fs invalid=%s stale=%s",
                audio.frames,
                audio.sample_seconds,
                audio.missing_seconds,
                audio.maximum_gap_seconds,
                audio.invalid_frames,
                audio.stale,
            )
        self._hold_microphone_meter_result(
            "device-check",
            assessment.microphone_peak_dbfs,
        )
        if assessment.published_frames == 0 and assessment.microphone_peak_dbfs is None:
            self.microphone_meter_label.setText(
                "Microphone readiness could not be checked because the setup did not start."
            )
        self.device_button.setEnabled(True)
        self.action_button.setEnabled(False)
        self.action_button.setText("Device check complete")
        continuation = self._device_check_continuation
        self._device_check_continuation = None
        if assessment.passed:
            self.setup_help_button.hide()
            optimization_remembered = self._remember_capture_optimization(assessment)
            self._validated_physical_selection = self._pending_physical_selection
            self.calibration_button.setEnabled(self._validated_physical_selection is not None)
            self._refresh_compatible_profiles(
                continuation.profile_id
                if continuation is not None and continuation.profile_id is not None
                else None
            )
            self.mode_badge.setText("DEVICE CHECK PASSED")
            remembered_text = " · preset remembered" if optimization_remembered else ""
            self._set_state(
                "live",
                "Cameras and microphone confirmed"
                f"{remembered_text} - choose a saved setup or start a new calibration",
            )
            self.device_summary_label.setText(
                "Cameras confirmed. Pick a saved setup below or start a new calibration."
            )
            if continuation is not None:
                if continuation.profile_id is None:
                    self._start_calibration()
                else:
                    self._use_saved_profile()
        else:
            self._validated_physical_selection = None
            self.calibration_button.setText("Retry for new calibration")
            self.calibration_button.setEnabled(self._pending_physical_selection is not None)
            self._refresh_compatible_profiles(
                continuation.profile_id
                if continuation is not None and continuation.profile_id is not None
                else None
            )
            self.mode_badge.setText("DEVICE CHECK FAILED")
            self.device_summary_label.setText(
                "Setup check didn't pass. Review the diagnostic report for recovery steps and "
                "update help. This result alone does not establish faulty hardware."
            )
            self.setup_help_button.show()
            selection = getattr(session, "selection", None)
            issue = (
                physical_failure_message(
                    snapshot,
                    selection,
                    router=self._selection_input_router(selection),
                )
                if isinstance(selection, PhysicalInputSelection)
                else None
            )
            if issue is None:
                issue = (
                    failure_context
                    or device_check_guidance(assessment).explanation.split("\n\n")[0]
                )
            if assessment.optimization_retry_recommended:
                recommendation = self._lower_preset_recommendation()
                if recommendation is not None:
                    issue = f"{issue} {recommendation}"
            if isinstance(selection, PhysicalInputSelection):
                logger.warning(
                    "Physical device check failure reason: %s",
                    self._selection_input_router(selection).redact_diagnostic(issue, selection),
                )
            self._set_state("error", f"Device check failed. {issue}")

    def _lower_preset_recommendation(self) -> str | None:
        """Name the lighter preset to try; GazeCut never lowers quality on its own."""
        preset = self._pending_automatic_preset
        inventory = self._device_inventory
        selection = self._pending_physical_selection
        if preset is None or inventory is None or selection is None:
            return None
        next_preset = next_lower_preset(preset)
        while next_preset is not None:
            try:
                lowered = selection_for_preset(
                    inventory.video_catalogs,
                    selection,
                    next_preset,
                )
            except CaptureOptimizationError:
                return None
            if lowered != selection:
                return (
                    f"GazeCut does not lower quality automatically: to try the "
                    f"lighter {next_preset.label} modes, choose Change cameras or "
                    f"microphone and pick the {next_preset.label} preset."
                )
            next_preset = next_lower_preset(next_preset)
        return None

    def _remember_capture_optimization(self, assessment: DeviceCheckAssessment) -> bool:
        preset = self._pending_automatic_preset
        inventory = self._device_inventory
        selection = self._pending_physical_selection
        if (
            preset is None
            or inventory is None
            or selection is None
            or assessment.capture_load is None
            or inventory.selected_h264_encoder is None
        ):
            return False
        capacity = detect_machine_capacity(inventory.selected_h264_encoder)
        try:
            self._capture_optimization_store.remember(
                machine_fingerprint(capacity, inventory.ffmpeg_version or "unknown"),
                setup_fingerprint(selection),
                preset,
            )
        except (CaptureOptimizationError, OSError):
            logger.exception("Could not remember the local capture optimization")
            return False
        return True

    def _profile_compatibilities(
        self,
        selection: PhysicalInputSelection,
    ) -> tuple[tuple[int, str], ...]:
        compatibilities = list(
            PhysicalRecordingSetup.from_selection(selection).calibration_compatibilities
        )
        inventory = self._device_inventory
        if self._pending_automatic_preset is None or inventory is None:
            return tuple(compatibilities)
        for preset in CapturePreset:
            try:
                preset_selection = selection_for_preset(
                    inventory.video_catalogs,
                    selection,
                    preset,
                )
            except CaptureOptimizationError:
                continue
            for compatibility in PhysicalRecordingSetup.from_selection(
                preset_selection
            ).calibration_compatibilities:
                if compatibility not in compatibilities:
                    compatibilities.append(compatibility)
        return tuple(compatibilities)

    def _load_compatible_profile_options(
        self,
        selection: PhysicalInputSelection,
    ) -> _CompatibleProfileOptions:
        matched = self._calibration_profile_store.matching_compatibilities(
            self._profile_compatibilities(selection)
        )
        if matched.quarantined_path is not None:
            return _CompatibleProfileOptions((), (), matched.quarantined_path)
        registered = self._calibration_profile_store.load().profiles
        return _CompatibleProfileOptions(
            matched.profiles,
            registered,
        )

    def _refresh_compatible_profiles(self, selected_profile_id: str | None = None) -> None:
        selection = self._validated_physical_selection or self._pending_physical_selection
        previous = self.profile_combo.currentData()
        if selected_profile_id is None and isinstance(previous, CalibrationProfile):
            selected_profile_id = previous.profile_id
        self._compatible_profile_ids = frozenset()
        self.profile_combo.clear()
        if selection is None:
            self.camera_setup_panel.hide()
            self.profile_panel.hide()
            self.first_setup_panel.hide()
            return
        try:
            options = self._load_compatible_profile_options(selection)
        except CalibrationProfileError:
            logger.exception("Could not load the local calibration profile store")
            self.profile_status_label.setText(
                "Saved profiles are unavailable. Start a new calibration; existing "
                "profile data was not overwritten."
            )
            self.profile_combo.setVisible(False)
            self.profile_combo.setEnabled(False)
            self.profile_use_button.setVisible(False)
            self.profile_use_button.setEnabled(False)
            self.profile_rename_button.setVisible(False)
            self.profile_rename_button.setEnabled(False)
            self.profile_delete_button.setVisible(False)
            self.profile_delete_button.setEnabled(False)
            self.calibration_button.setText(
                "Calibrate new setup"
                if self._validated_physical_selection is None
                else "Continue to calibration"
            )
            self.first_setup_panel.hide()
            self.camera_setup_panel.show()
            self.profile_panel.show()
            return

        if options.quarantined_path is not None:
            logger.warning(
                "Corrupt calibration profile data was quarantined at %s",
                options.quarantined_path,
            )
            self.profile_status_label.setText(
                "Some saved setups couldn't be read and were backed up separately. "
                "Set up a new calibration to continue."
            )
        elif not options.registered_profiles:
            self.profile_status_label.setText(
                _profile_mismatch_guidance(
                    None,
                    selected_camera_count=len(selection.cameras),
                    automatic_modes=self._pending_automatic_preset is not None,
                )
            )
            self.first_setup_desc.setText(
                "We'll check your cameras and microphone, then guide you through "
                "teaching each camera view. Save this setup to reuse it next time."
            )

        self._compatible_profile_ids = frozenset(profile.profile_id for profile in options.profiles)
        profiles = sorted(
            options.registered_profiles,
            key=lambda profile: (
                profile.profile_id not in self._compatible_profile_ids,
                profile.name.casefold(),
            ),
        )
        selected_index = 0
        for index, profile in enumerate(profiles):
            self.profile_combo.addItem(profile.name, profile)
            if profile.profile_id == selected_profile_id:
                selected_index = index
        has_profiles = bool(profiles)
        if has_profiles:
            self.profile_combo.setCurrentIndex(selected_index)
        self.profile_combo.setVisible(has_profiles)
        self.profile_combo.setEnabled(has_profiles)
        self.profile_use_button.setVisible(has_profiles)
        self.profile_rename_button.setVisible(has_profiles)
        self.profile_rename_button.setEnabled(has_profiles)
        self.profile_delete_button.setVisible(has_profiles)
        self.profile_delete_button.setEnabled(has_profiles)
        self._saved_profile_selection_changed()
        if self._validated_physical_selection is None:
            self.calibration_button.setText("Calibrate new setup")
        else:
            self.calibration_button.setText(
                "Calibrate new setup" if has_profiles else "Continue to calibration"
            )
        if has_profiles or options.registered_profiles or options.quarantined_path is not None:
            self.first_setup_panel.hide()
            self.calibration_button.show()
            self.camera_setup_panel.show()
            self.profile_panel.show()
            self.device_bar.show()
            self.step_strip.show()
            self._update_step_strip(2)
            if self.profile_use_button.isEnabled():
                next_button = self.profile_use_button
            elif has_profiles:
                next_button = self.profile_combo
            else:
                next_button = self.device_button
            next_button.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.camera_setup_panel.hide()
            self.profile_panel.hide()
            self.calibration_button.hide()
            self.first_setup_panel.show()
            self.device_bar.hide()
            self.step_strip.hide()
            self.first_setup_cta_button.setFocus(Qt.FocusReason.OtherFocusReason)

    @Slot()
    def _saved_profile_selection_changed(self) -> None:
        selected = self.profile_combo.currentData()
        selection = self._validated_physical_selection or self._pending_physical_selection
        can_use = (
            isinstance(selected, CalibrationProfile)
            and selected.profile_id in self._compatible_profile_ids
        )
        self.profile_use_button.setEnabled(can_use)
        if selection is None or not isinstance(selected, CalibrationProfile):
            return
        if can_use:
            message = (
                "Ready to use with these cameras. If you moved a camera or your seat, "
                "choose Calibrate new setup."
            )
        else:
            message = _profile_mismatch_guidance(
                selected,
                selected_camera_count=len(selection.cameras),
                automatic_modes=self._pending_automatic_preset is not None,
            )
        self.profile_status_label.setText(message)

    @Slot()
    def _use_saved_profile(self) -> None:
        selection = self._validated_physical_selection or self._pending_physical_selection
        selected = self.profile_combo.currentData()
        if (
            selection is None
            or not isinstance(selected, CalibrationProfile)
            or self._processing
            or self._recording
            or (
                self._profile_preparation_thread is not None
                and self._profile_preparation_thread.is_alive()
            )
        ):
            return
        try:
            options = self._load_compatible_profile_options(selection)
            profile = next(
                (
                    candidate
                    for candidate in options.profiles
                    if candidate.profile_id == selected.profile_id
                ),
                None,
            )
        except CalibrationProfileError:
            logger.exception("Could not validate the selected calibration profile")
            profile = None
        if profile is None:
            self._set_state(
                "waiting",
                "That saved profile is no longer available for this camera setup. "
                "Choose another profile or calibrate again.",
            )
            self._refresh_compatible_profiles()
            return

        if self._validated_physical_selection is None:
            self._start_physical_check(
                selection,
                _DeviceCheckContinuation(profile_id=profile.profile_id),
            )
            return

        self._close_physical_workflow()
        self._workflow = self._demo_workflow
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.clear()
        self._stop_sync_guidance_timers()
        self.last_sync_measurement = None
        self._sync_skipped = False
        self.recording_setup_panel.hide()
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return
        self._session_mode = "profile_loading"
        self.profile_combo.setEnabled(False)
        self.profile_use_button.setEnabled(False)
        self.profile_rename_button.setEnabled(False)
        self.profile_delete_button.setEnabled(False)
        self.calibration_button.setEnabled(False)
        self.device_button.setEnabled(False)
        self.record_button.setEnabled(False)
        self._set_state(
            "waiting",
            "Loading your saved camera setup…",
        )
        self._show_camera_working(
            "Loading your saved camera setup",
            "GazeCut is matching your taught views to this camera arrangement.",
        )

        def work() -> None:
            try:
                observer = (
                    self._profile_observer_factory()
                    if self._profile_observer_factory is not None
                    else build_physical_observer(len(selection.cameras))
                )
            except (OSError, RuntimeError, ValueError) as exc:
                if not self._profile_preparation_cancel.is_set():
                    logger.exception("Saved calibration profile preparation failed")
                    self._profile_signals.failed.emit(str(exc))
                return
            if self._profile_preparation_cancel.is_set():
                observer.close()
                return
            self._profile_signals.completed.emit(_PreparedCalibrationProfile(profile, observer))

        self._profile_preparation_thread = threading.Thread(
            target=work,
            name="gazecut-profile-prepare",
            daemon=True,
        )
        self._profile_preparation_thread.start()

    @Slot(object)
    def _saved_profile_prepared(self, prepared: _PreparedCalibrationProfile) -> None:
        self._profile_preparation_thread = None
        if self._profile_preparation_cancel.is_set() or self._session_mode != "profile_loading":
            prepared.observer.close()
            return
        self._activate_physical_calibration(
            prepared.profile.accepted_calibration(),
            prepared.observer,
        )

    @Slot(str)
    def _saved_profile_preparation_failed(self, message: str) -> None:
        self._profile_preparation_thread = None
        if self._session_mode != "profile_loading":
            return
        self._session_mode = "physical_ready"
        self.calibration_button.setEnabled(True)
        self.device_button.setEnabled(True)
        self.record_button.setEnabled(False)
        self._refresh_compatible_profiles()
        self._set_state(
            "error",
            f"The saved calibration profile could not be prepared. {message}",
        )

    @Slot()
    def _rename_saved_profile(self) -> None:
        selected = self.profile_combo.currentData()
        if not isinstance(selected, CalibrationProfile):
            return
        name, accepted = QInputDialog.getText(
            self,
            "Rename calibration profile",
            "Unique profile name:",
            QLineEdit.EchoMode.Normal,
            selected.name,
        )
        if not accepted:
            return
        try:
            renamed = self._calibration_profile_store.rename(selected.profile_id, name)
        except CalibrationProfileError as exc:
            self._set_state("waiting", f"Profile was not renamed. {exc}")
            return
        self._refresh_compatible_profiles(renamed.profile_id)
        self._set_state("live", f'Calibration profile renamed to "{renamed.name}".')

    @Slot()
    def _delete_saved_profile(self) -> None:
        selected = self.profile_combo.currentData()
        if not isinstance(selected, CalibrationProfile):
            return
        response = QMessageBox.question(
            self,
            "Delete calibration profile?",
            (f'Delete "{selected.name}" from this computer? Existing recordings are not affected.'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            deleted = self._calibration_profile_store.delete(selected.profile_id)
        except CalibrationProfileError as exc:
            self._set_state("waiting", f"Profile was not deleted. {exc}")
            return
        self._refresh_compatible_profiles()
        self._set_state("live", f'Calibration profile "{deleted.name}" was deleted.')

    @Slot()
    def _on_first_setup_cta_clicked(self) -> None:
        self._first_setup_wizard_active = True
        self._choose_new_calibration()

    @Slot()
    def _choose_new_calibration(self) -> None:
        if self._validated_physical_selection is not None:
            self._start_calibration()
            return
        selection = self._pending_physical_selection
        if selection is None or self._processing or self._recording:
            return
        self._start_physical_check(
            selection,
            _DeviceCheckContinuation(profile_id=None),
        )

    @Slot()
    def _start_calibration(self) -> None:
        selection = self._validated_physical_selection
        if (
            self._executables is None
            or selection is None
            or self.last_device_check is None
            or not self.last_device_check.passed
            or self._processing
            or self._recording
            or (
                self._calibration_preparation_thread is not None
                and self._calibration_preparation_thread.is_alive()
            )
            or (
                self._profile_preparation_thread is not None
                and self._profile_preparation_thread.is_alive()
            )
        ):
            return
        self._close_physical_workflow()
        self._workflow = self._demo_workflow
        self._profile_preparation_cancel.set()
        self._stop_sync_guidance_timers()
        self.recording_setup_panel.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        self.last_sync_measurement = None
        self._sync_skipped = False
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return
        self._close_calibration_observer()
        self._session_mode = "calibration_loading"
        self._calibration_preparation_cancel.clear()
        self.calibration_profile_name_input.clear()
        self.calibration_details_button.setChecked(False)
        self._set_calibration_profile_error(None)
        self.calibration_save_button.setEnabled(False)
        self.calibration_finish_button.setText("Finish calibration")
        self.calibration_button.setEnabled(False)
        self.device_button.setEnabled(False)
        self.action_button.setEnabled(False)
        self.record_button.setEnabled(False)
        self._set_state(
            "waiting",
            "Getting ready - just a few seconds…",
        )
        self._show_camera_working(
            "Preparing guided calibration",
            "GazeCut is loading direction guidance before opening every camera view.",
        )

        def work() -> None:
            try:
                bundle = self._calibration_factory(self._executables, selection)
            except (OSError, RuntimeError, ValueError) as exc:
                if not self._calibration_preparation_cancel.is_set():
                    logger.exception("Guided calibration preparation failed")
                    self._calibration_signals.failed.emit(str(exc))
                return
            if self._calibration_preparation_cancel.is_set():
                bundle.coordinator.close()
                return
            self._calibration_signals.completed.emit(bundle)

        self._calibration_preparation_thread = threading.Thread(
            target=work,
            name="gazecut-calibration-prepare",
            daemon=True,
        )
        self._calibration_preparation_thread.start()

    @Slot(object)
    def _calibration_prepared(self, bundle: PhysicalCalibrationBundle) -> None:
        self._calibration_preparation_thread = None
        if (
            self._calibration_preparation_cancel.is_set()
            or self._session_mode != "calibration_loading"
        ):
            bundle.coordinator.close()
            return
        self._calibration = bundle.coordinator
        self._calibration_session = bundle.session
        self._physical_session = bundle.session
        self._session = bundle.session
        self._session_mode = "calibration"
        self.last_calibration_status = bundle.coordinator.status()
        self._calibration_focus_pending = True
        camera_count = self.last_calibration_status.camera_count
        self._calibration_first_frame_seen = False
        self._install_controller(
            bundle.session,
            starting_message="Opening cameras for guided calibration…",
            live_message="Calibration preview is live",
        )
        self.mode_badge.setText("CALIBRATION")
        self.mode_badge.setAccessibleName("Guided face-direction calibration is active")
        self.device_summary_label.setText(
            f"{camera_count} camera(s) selected · every camera supplies its own directing "
            "view · Camera 1 is the default opening shot"
        )
        self.preview_canvas.set_camera_labels(
            tuple(f"Camera {index + 1}" if index < camera_count else "Unused" for index in range(4))
        )
        self.output_label.setText(
            "Camera lessons run on this computer. No video, audio or raw face samples "
            "are saved. Saving a setup keeps its accepted directions and quality summary."
        )
        self._show_calibration_workspace()
        self._show_camera_working(
            "Opening your calibration views",
            "GazeCut is connecting every selected camera. Calibration begins after "
            "live views appear.",
        )
        self.calibration_button.setEnabled(False)
        self.device_button.setEnabled(False)
        self.action_button.setEnabled(False)
        self.record_button.setEnabled(False)
        self._set_director_controls_ready(False)
        self._refresh_calibration_status()
        self._calibration_timer.start()
        QTimer.singleShot(DEVICE_RELEASE_DELAY_MS, self._start_pending_calibration_session)

    @Slot(str)
    def _calibration_preparation_failed(self, message: str) -> None:
        self._calibration_preparation_thread = None
        if self._session_mode != "calibration_loading":
            return
        self._session_mode = "physical_ready"
        self.calibration_button.setEnabled(True)
        self.device_button.setEnabled(True)
        self._refresh_compatible_profiles()
        self._set_state(
            "error",
            f"Guided calibration could not be prepared. {message}",
        )

    @Slot()
    def _start_pending_calibration_session(self) -> None:
        if (
            self._session_mode != "calibration"
            or self._controller is None
            or self._calibration_session is not self._session
            or self._calibration is None
        ):
            return
        self._calibration_start_timer.start(self._first_frame_timeout_ms())
        self._controller.start()

    @Slot()
    def _calibration_first_frame_timeout(self) -> None:
        if (
            self._session_mode != "calibration"
            or self._calibration_first_frame_seen
            or self._calibration_session is not self._session
        ):
            return
        timeout_seconds = self._first_frame_timeout_ms() // 1000
        self._abort_calibration_after_error(
            "Calibration stopped because the cameras produced no complete preview "
            f"frame within {timeout_seconds} seconds. Run the device check again."
        )

    @Slot()
    def _start_current_calibration_target(self) -> None:
        calibration = self._calibration
        if calibration is None or not self._calibration_first_frame_seen:
            return
        try:
            calibration.start_current_target()
        except RuntimeError as exc:
            self._set_state("waiting", f"Calibration could not start yet. {exc}")
            return
        self._refresh_calibration_status()

    @Slot()
    def _retry_current_calibration_target(self) -> None:
        calibration = self._calibration
        if calibration is None:
            return
        try:
            calibration.retry_current_target()
        except RuntimeError as exc:
            self._set_state("waiting", f"Calibration could not restart yet. {exc}")
            return
        self._refresh_calibration_status()

    @Slot()
    def _restart_calibration(self) -> None:
        calibration = self._calibration
        if calibration is None:
            return
        try:
            calibration.restart()
        except RuntimeError as exc:
            self._set_state("waiting", f"Calibration could not restart. {exc}")
            return
        self._calibration_focus_pending = True
        self._refresh_calibration_status()
        self._calibration_timer.start()

    @Slot()
    def _refresh_calibration_status(self) -> None:
        calibration = self._calibration
        if calibration is None:
            return
        previous_status = self.last_calibration_status
        status = calibration.status()
        self.last_calibration_status = status
        camera_number = status.current_index + 1
        calibration_complete = status.phase is CalibrationPhase.COMPLETE and status.director_ready
        self.calibration_camera_label.setText(
            "Camera views learned"
            if calibration_complete
            else f"Camera {camera_number} of {status.camera_count}"
        )
        completed_count = sum(
            target.complete
            and not (status.phase is CalibrationPhase.FAILED and index == status.current_index)
            for index, target in enumerate(status.targets)
        )
        self.calibration_lesson_progress_label.setText(
            f"{completed_count} of {status.camera_count} camera views learned"
        )
        self.preview_canvas.set_selected_camera(
            None if calibration_complete else status.current_camera_id
        )
        self.calibration_progress.setValue(round(status.progress * 100))
        self.calibration_progress.setVisible(
            status.phase in {CalibrationPhase.PREPARING, CalibrationPhase.COLLECTING}
        )
        self.calibration_progress.setFormat(
            "Getting ready"
            if status.phase is CalibrationPhase.PREPARING
            else "Collecting this camera view"
        )
        self.calibration_face_label.setText(
            f"Camera {camera_number} sees your face. Keep looking into its lens."
            if status.face_detected
            else f"Camera {camera_number} cannot see your face yet. Face its lens, "
            "keep your whole face in view and add light in front of you."
        )
        self.calibration_face_label.setVisible(not calibration_complete)
        target_summaries: list[str] = []
        for index, target in enumerate(status.targets, start=1):
            if target.complete and target.dispersion_degrees is not None:
                target_summaries.append(
                    f"Camera {index}: ready · {target.valid_sample_count} samples · "
                    f"{target.dispersion_degrees:.1f}° spread"
                )
            elif index == camera_number:
                target_summaries.append(
                    f"Camera {index}: current · {status.current_valid_samples} samples"
                )
            else:
                target_summaries.append(f"Camera {index}: waiting")
        self.calibration_targets_label.setText("\n".join(target_summaries))
        self.calibration_diagnostics_label.setText(status.error_message or "")
        self.calibration_diagnostics_label.setVisible(status.error_message is not None)

        active = status.phase in {
            CalibrationPhase.PREPARING,
            CalibrationPhase.COLLECTING,
        }
        self.calibration_start_button.setVisible(
            status.phase
            in {
                CalibrationPhase.READY,
                CalibrationPhase.PREPARING,
                CalibrationPhase.COLLECTING,
            }
        )
        self.calibration_start_button.setEnabled(
            status.phase is CalibrationPhase.READY
            and self._calibration_first_frame_seen
            and status.face_detected
        )
        self.calibration_retry_button.setVisible(status.phase is CalibrationPhase.FAILED)
        self.calibration_retry_button.setText(f"Try Camera {camera_number} again")
        self.calibration_retry_button.setEnabled(
            status.phase is CalibrationPhase.FAILED and status.face_detected
        )
        self.calibration_restart_button.setVisible(not calibration_complete)
        self.calibration_restart_button.setEnabled(not active)
        self.calibration_finish_button.setVisible(calibration_complete)
        self.calibration_finish_button.setEnabled(calibration_complete)
        self.calibration_profile_name_input.setEnabled(calibration_complete)
        self.calibration_profile_name_input.setVisible(calibration_complete)
        self.calibration_save_button.setVisible(calibration_complete)
        self.calibration_reuse_label.setVisible(calibration_complete)
        if self._first_setup_wizard_active:
            step = "STEP 3 OF 3" if calibration_complete else "STEP 2 OF 3"
            self.calibration_step_eyebrow.setText(step)
            self.calibration_step_eyebrow.show()
        else:
            self.calibration_step_eyebrow.hide()
        self.calibration_save_button.setEnabled(
            calibration_complete
            and bool(self.calibration_profile_name_input.text().strip())
            and not self._calibration_profile_error_blocks_save
        )
        self.calibration_finish_button.setText(
            "Continue without saving" if calibration_complete else "Finish calibration"
        )

        if status.phase is CalibrationPhase.READY:
            if status.face_detected:
                self.calibration_instruction_label.setText(
                    f"Select Start Camera {camera_number}, then look into its lens and hold "
                    "still. The other cameras do not need to see your full face."
                )
            else:
                self.calibration_instruction_label.setText(
                    f"Start Camera {camera_number} becomes available when it sees your face. "
                    "Check that its preview shows live video, not a placeholder or "
                    "connection screen."
                )
            self.calibration_start_button.setText(f"Start Camera {camera_number}")
            self._set_state(
                "live",
                f"Teach Camera {camera_number} of {status.camera_count}",
            )
        elif status.phase is CalibrationPhase.PREPARING:
            seconds = max(1, (status.remaining_ms + 999) // 1000)
            self.calibration_instruction_label.setText(
                f"Look directly into Camera {camera_number} · collecting starts in {seconds}"
            )
        elif status.phase is CalibrationPhase.COLLECTING:
            self.calibration_instruction_label.setText(
                f"Keep looking into Camera {camera_number} and hold still. "
                "Wait for the next instruction; this takes a few seconds."
            )
        elif status.phase is CalibrationPhase.FAILED:
            self.calibration_instruction_label.setText(
                f"Camera {camera_number} needs another try. "
                "Face its lens, keep your whole face well lit and hold still through the "
                f"collection. Then select Try Camera {camera_number} again. "
                "Previously learned views are kept."
            )
            self._set_state(
                "waiting",
                f"Calibration needs another try for Camera {camera_number}.",
            )
        elif status.phase is CalibrationPhase.COMPLETE:
            self._calibration_timer.stop()
            if self._calibration_profile_error_message is None:
                self.calibration_instruction_label.setText(
                    "Enter a unique setup name and select Save profile and continue "
                    "to get ready to film. Or continue without saving for this session."
                )
                self._set_state(
                    "live",
                    f"Calibration passed for {status.camera_count} cameras · "
                    "save this profile or continue to physical recording",
                )
            elif self._calibration_profile_error_blocks_save:
                self.calibration_instruction_label.setText(
                    "Calibration passed, but the profile name needs attention. "
                    "Change the name and retry, or continue without saving."
                )
                self._set_state("waiting", "Profile was not saved · correct the name and retry")
            else:
                self.calibration_instruction_label.setText(
                    "Calibration passed, but the profile could not be saved. Try Save "
                    "profile and continue again, or continue without saving."
                )
                self._set_state("waiting", "Profile was not saved · retry or continue")

        # Move focus once when a lesson action becomes available.
        # Repeated preview polling must not pull focus out of details or the name field.
        lesson_changed = previous_status is None or (
            previous_status.phase,
            previous_status.current_index,
        ) != (status.phase, status.current_index)
        if lesson_changed:
            self._calibration_focus_pending = True
        next_control = None
        if calibration_complete:
            next_control = self.calibration_profile_name_input
        elif status.phase is CalibrationPhase.FAILED:
            next_control = self.calibration_retry_button
        elif status.phase is CalibrationPhase.READY:
            next_control = self.calibration_start_button
        if (
            self._calibration_focus_pending
            and next_control is not None
            and next_control.isEnabled()
        ):
            self._calibration_focus_pending = False
            self.calibration_scroll.ensureWidgetVisible(next_control)
            next_control.setFocus(Qt.FocusReason.OtherFocusReason)

    @Slot(str)
    def _calibration_profile_name_changed(self, name: str) -> None:
        status = self.last_calibration_status
        calibration_complete = (
            status is not None
            and status.phase is CalibrationPhase.COMPLETE
            and status.director_ready
        )
        if not calibration_complete or not name.strip():
            self._set_calibration_profile_error(None)
            self.calibration_save_button.setEnabled(False)
            if calibration_complete:
                self.calibration_instruction_label.setText(
                    "Calibration passed. Enter a unique profile name to save it for this "
                    "camera setup, or continue without saving."
                )
            return
        try:
            self._calibration_profile_store.validate_new_name(name)
        except CalibrationProfileError as exc:
            self._set_calibration_profile_error(str(exc), blocks_save=True)
            self.calibration_save_button.setEnabled(False)
            self.calibration_instruction_label.setText(
                "Calibration passed, but the profile name needs attention. "
                "Change the name and retry, or continue without saving."
            )
            return
        self._set_calibration_profile_error(None)
        self.calibration_save_button.setEnabled(True)
        self.calibration_instruction_label.setText(
            "Calibration passed. Save it under a unique profile name, or continue without saving."
        )

    def _set_calibration_profile_error(
        self,
        message: str | None,
        *,
        blocks_save: bool = False,
    ) -> None:
        self._calibration_profile_error_message = message
        self._calibration_profile_error_blocks_save = message is not None and blocks_save
        self.calibration_profile_error_label.setText(message or "")
        self.calibration_profile_error_label.setVisible(message is not None)

    @Slot()
    def _finish_calibration(self) -> None:
        status = self.last_calibration_status
        if (
            status is None
            or status.phase is not CalibrationPhase.COMPLETE
            or not status.director_ready
        ):
            return
        try:
            accepted = accepted_calibration_from_status(status)
        except CalibrationProfileError as exc:
            self._set_state("waiting", f"Calibration cannot continue. {exc}")
            return
        self._complete_live_calibration(accepted)

    @Slot()
    def _save_calibration_profile(self) -> None:
        status = self.last_calibration_status
        selection = self._validated_physical_selection
        if status is None or selection is None:
            return
        try:
            accepted = accepted_calibration_from_status(status)
            compatibility_key = PhysicalRecordingSetup.from_selection(
                selection
            ).calibration_compatibility_key
            profile = self._calibration_profile_store.create(
                self.calibration_profile_name_input.text(),
                compatibility_key,
                accepted,
            )
        except CalibrationProfileError as exc:
            logger.warning(
                "Calibration profile save rejected category=%s",
                type(exc).__name__,
            )
            duplicate_name = isinstance(exc, DuplicateCalibrationProfileNameError)
            self._set_calibration_profile_error(str(exc), blocks_save=duplicate_name)
            self.calibration_save_button.setEnabled(not duplicate_name)
            self._set_state("waiting", f"Profile was not saved. {exc}")
            if duplicate_name:
                self.calibration_instruction_label.setText(
                    "Calibration passed, but the profile name needs attention. Change "
                    "the name and retry, or continue without saving."
                )
            else:
                self.calibration_instruction_label.setText(
                    "Calibration passed, but the profile could not be saved. Try Save "
                    "profile and continue again, or continue without saving."
                )
            return
        self._complete_live_calibration(profile.accepted_calibration())

    def _complete_live_calibration(self, accepted: AcceptedCalibration) -> None:
        calibration = self._calibration
        if (
            calibration is None
            or self._validated_physical_selection is None
            or self._demo_workflow is None
        ):
            return
        self._calibration_timer.stop()
        self._calibration_start_timer.stop()
        if self._controller is not None:
            with suppress(PreviewProcessError):
                self._controller.stop()
        try:
            observer = calibration.release_observer()
        except RuntimeError as exc:
            self._set_state("error", f"Calibration could not be prepared for recording. {exc}")
            return
        self._calibration = None
        self._activate_physical_calibration(accepted, observer)

    def _microphone_display_label(self) -> str:
        selection = self._validated_physical_selection or self._pending_physical_selection
        if selection is None:
            return "Selected microphone"
        microphone = selection.microphone.device
        duplicate = f" ({microphone.duplicate_index + 1})" if microphone.duplicate_index else ""
        system_default = "System default · " if microphone.is_system_default else ""
        return f"{system_default}{microphone.display_label}{duplicate}"

    def _selected_microphone_context(self) -> str:
        context = self._microphone_display_label()
        assessment = self.last_device_check
        if assessment is not None and assessment.microphone_peak_dbfs is not None:
            context += f" · device-check peak {assessment.microphone_peak_dbfs:.1f} dBFS"
        return context

    def _set_microphone_meter_state(self, state: str) -> None:
        self.microphone_meter.setProperty("micState", state)
        self.microphone_meter.style().unpolish(self.microphone_meter)
        self.microphone_meter.style().polish(self.microphone_meter)

    def _show_microphone_meter(self, message: str) -> None:
        self._microphone_meter_peak_dbfs = None
        self.microphone_meter.setValue(0)
        self._set_microphone_meter_state("waiting")
        self.microphone_meter_label.setText(
            f"{self._microphone_display_label()} activity · {message}"
        )
        self.microphone_meter_panel.show()

    @Slot(object)
    def _update_microphone_meter(self, level: object) -> None:
        if not self.microphone_meter_panel.isVisible():
            return
        if not isinstance(level, (int, float)) or not math.isfinite(level):
            self.microphone_meter.setValue(0)
            self._set_microphone_meter_state("waiting")
            self.microphone_meter_label.setText(
                f"{self._microphone_display_label()} activity · no current reading. "
                + (
                    "If you are speaking, pause the final video, then stop and check "
                    "or change the microphone."
                    if self._recording
                    else "Speak, check the connection, or choose another microphone."
                )
            )
            if (
                self._recording_start_pending
                and self._recording_microphone_check_started
                and self._recording_countdown_timer.isActive()
                # A reading that is merely late is not a lost input: the check itself judges
                # whether the audio is still continuous and recent.
                and not getattr(self._session, "microphone_signal_confirmed", False)
            ):
                self._recording_countdown_timer.stop()
                self._recording_countdown_remaining = None
                self._recording_microphone_check_started = False
                self._begin_recording_countdown()
            return
        dbfs = float(level)
        peak = self._microphone_meter_peak_dbfs
        if peak is None or dbfs > peak:
            peak = dbfs
            self._microphone_meter_peak_dbfs = peak
        bounded = max(MICROPHONE_METER_FLOOR_DBFS, min(0.0, dbfs))
        self.microphone_meter.setValue(round(bounded - MICROPHONE_METER_FLOOR_DBFS))
        if dbfs >= MINIMUM_MICROPHONE_PEAK_DBFS:
            meter_state = "ready"
        elif dbfs > MICROPHONE_METER_FLOOR_DBFS:
            meter_state = "quiet"
        else:
            meter_state = "waiting"
        self._set_microphone_meter_state(meter_state)
        reception = (
            "audio signal detected now"
            if dbfs >= MINIMUM_MICROPHONE_PEAK_DBFS
            else "signal is still too quiet"
        )
        if self._recording and dbfs < MINIMUM_MICROPHONE_PEAK_DBFS:
            reception = (
                "quiet now. If you are speaking, pause the final video and check the microphone"
            )
        self.microphone_meter_label.setText(
            f"{self._microphone_display_label()} activity · current {dbfs:.1f} dBFS · "
            f"peak {peak:.1f} dBFS · {reception}"
        )
        if self._recording_start_pending and self._recording_microphone_check_started:
            self._begin_recording_countdown()

    def _hold_microphone_meter_result(self, phase: str, peak_dbfs: float | None) -> None:
        self.microphone_meter_panel.show()
        if peak_dbfs is None:
            self.microphone_meter.setValue(0)
            self._set_microphone_meter_state("waiting")
            self.microphone_meter_label.setText(
                f"{self._microphone_display_label()} activity · {phase} found no measurable signal"
            )
            return
        self._microphone_meter_peak_dbfs = None
        self.microphone_meter.setValue(0)
        self._set_microphone_meter_state("waiting")
        self.microphone_meter_label.setText(
            f"{self._microphone_display_label()} · completed {phase} peak {peak_dbfs:.1f} dBFS. "
            "No longer listening. Recording checks the microphone again."
        )

    def _activate_physical_calibration(
        self,
        accepted: AcceptedCalibration,
        observer: DirectionObserver,
    ) -> None:
        selection = self._validated_physical_selection
        demo_workflow = self._demo_workflow
        if selection is None or demo_workflow is None:
            observer.close()
            self._hide_camera_working()
            return
        try:
            physical_workflow = self._physical_workflow_factory(
                demo_workflow,
                selection,
                accepted,
                observer,
                self._selected_director_preset(),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            observer.close()
            self._session_mode = "physical_ready"
            self.calibration_button.setEnabled(True)
            self.device_button.setEnabled(True)
            self._refresh_compatible_profiles()
            self._set_state("error", f"Physical recording could not be prepared. {exc}")
            return
        self._workflow = physical_workflow
        self._hide_camera_working()
        self._session_mode = "calibration_ready"
        self.mode_badge.setText("READY TO FILM")
        self.mode_badge.setAccessibleName("Ready to film with the selected setup")
        self.calibration_start_button.setEnabled(False)
        self.calibration_retry_button.hide()
        self.calibration_restart_button.setEnabled(False)
        self.calibration_finish_button.setEnabled(False)
        self.calibration_save_button.setEnabled(False)
        self.calibration_profile_name_input.setEnabled(False)
        self.calibration_panel.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self._first_setup_wizard_active = False
        self.calibration_button.setText("Recalibrate directions")
        self.calibration_button.setEnabled(True)
        self.device_button.setEnabled(True)
        self.action_button.setEnabled(False)
        self.record_button.setText(CAMERA_ONLY_START_TEXT)
        self.record_button.setAccessibleName(
            "Start a confirmed camera and microphone recording without screen capture"
        )
        self.record_button.setEnabled(True)
        self.record_button.setToolTip("")
        self.recording_setup_panel.show()
        self._set_recording_output_controls_enabled(True)
        self._recording_name_changed(self.recording_name_input.text())
        self.directing_preset_combo.setEnabled(True)
        self._sync_skipped = False
        self._set_sync_stage("READY TO FILM", "ready")
        self.sync_stage_label.setAccessibleName("Recording setup is ready")
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(0)
        self.sync_progress.hide()
        self.sync_button.setText("Reset timing adjustments")
        self.sync_skip_button.hide()
        self.sync_status_label.setText(
            "Ready to film. Use the safe name below or rename the video, then start recording."
        )
        self.output_label.setText(
            "Physical recordings stay on this computer in your GazeCut folder. "
            "The source master is retained for recovery."
        )
        profile = accepted.profile_reference
        ready_source = (
            f'Saved profile "{profile.name}"' if profile is not None else "New calibration"
        )
        self.device_summary_label.setText(
            f"{ready_source} · {len(accepted.calibrations)} cameras and microphone ready"
        )
        self.calibration_button.setText("Recalibrate")
        self.device_button.setText("Change hardware")
        self.microphone_meter_panel.hide()
        self._refresh_camera_timing_controls()
        self._show_timing_workspace()
        self._refresh_recording_setup_presentation()
        self._set_state(
            "live",
            f"Ready to film · {ready_source} confirmed · "
            f"{len(accepted.calibrations)} camera(s) ready",
        )

    def _selected_director_preset(self) -> DirectorPreset:
        preset = self.directing_preset_combo.currentData()
        if not isinstance(preset, DirectorPreset):
            raise RuntimeError("The selected directing response is unavailable.")
        return preset

    @Slot(int)
    def _directing_preset_changed(self, _index: int) -> None:
        workflow = self._workflow
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or self._recording
            or self._processing
        ):
            return
        try:
            preset = self._selected_director_preset()
            workflow.set_director_preset(preset)
        except (RecordingWorkflowError, RuntimeError, ValueError) as exc:
            self._set_state("error", f"Directing response could not change. {exc}")
            return
        self._set_state(
            "live",
            f"Ready to film · {preset.name} directing selected",
        )

    @Slot(bool)
    def _presentation_mode_changed(self, picture_in_picture_selected: bool) -> None:
        if self._updating_presentation_controls:
            return
        workflow = self._workflow
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or self._recording
            or self._processing
        ):
            return
        if not picture_in_picture_selected:
            self._disable_presentation()
            self._set_state(
                "live",
                "Camera only selected · no screen will be captured and no picture-in-picture "
                "scenes will appear",
            )
            return
        if self._executables is None:
            self._reject_presentation("Picture-in-picture requires the validated FFmpeg recorder.")
            return

        try:
            capability = self._screen_capture_backend.capability(self._executables.ffmpeg)
            if not capability.available:
                self._reject_presentation(capability.message)
                return
            if self._screen_capture_backend.name == "linux-wayland-portal":
                self.presentation_status_label.setObjectName("StatusWaiting")
                self.presentation_status_label.setText(
                    "Choose one display tile in the system sharing window, then choose Share. "
                    "Cancel returns to camera-only recording."
                )
                self.presentation_status_label.style().unpolish(self.presentation_status_label)
                self.presentation_status_label.style().polish(self.presentation_status_label)
                self.presentation_status_label.show()
            sources = self._screen_capture_backend.enumerate_sources()
        except (OSError, RuntimeError, ScreenCaptureError) as exc:
            if self._workflow is not workflow or self._session_mode != "calibration_ready":
                return
            self._reject_presentation(str(exc))
            return
        if not sources:
            self._reject_presentation("No displays are currently available to record.")
            return

        self._screen_sources = sources
        self._updating_presentation_controls = True
        try:
            self.presentation_display_combo.clear()
            for source in sources:
                label = f"{source.label} · Primary" if source.primary else source.label
                self.presentation_display_combo.addItem(label, source)
            self.presentation_display_combo.setCurrentIndex(0)
            self.presentation_corner_combo.clear()
            for label, layout in PRESENTATION_LAYOUT_CHOICES:
                self.presentation_corner_combo.addItem(label, layout)
            self.presentation_corner_combo.setCurrentIndex(0)
        finally:
            self._updating_presentation_controls = False
        self.presentation_display_combo.setEnabled(True)
        self.presentation_corner_combo.setEnabled(True)
        self.presentation_options_row.show()
        self.presentation_status_label.setObjectName("StatusLive")
        self.presentation_status_label.setText(
            f"{capability.message} Everything visible on the selected display, including "
            "the cursor and notifications, will be recorded locally even during Full camera."
        )
        self.presentation_status_label.style().unpolish(self.presentation_status_label)
        self.presentation_status_label.style().polish(self.presentation_status_label)
        self.presentation_status_label.show()
        self._presentation_choice_changed()

    @Slot()
    def _presentation_choice_changed(self, _index: int = -1) -> None:
        del _index
        if self._updating_presentation_controls:
            return
        workflow = self._workflow
        source = self.presentation_display_combo.currentData()
        layout = self.presentation_corner_combo.currentData()
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or not self.presentation_picture_in_picture_button.isChecked()
            or not isinstance(source, ScreenCaptureSource)
            or not isinstance(layout, OverlayLayout)
            or self._recording
            or self._processing
        ):
            return
        self._stop_screen_preview_process()
        try:
            workflow.configure_presentation(source, self._screen_capture_backend, layout)
        except (RecordingWorkflowError, ValueError) as exc:
            self._reject_presentation(f"Picture-in-picture choices could not be applied. {exc}")
            return
        self.presentation_canvas.set_layout(layout)
        self._presentation_capture_lost = False
        self.presentation_canvas.set_display_label(source.label)
        self.presentation_start_view_combo.setEnabled(True)
        self.presentation_options_row.show()
        self.presentation_status_label.show()
        self._screen_preview_timer.start()
        self._refresh_screen_preview()
        if not workflow.presentation_enabled:
            return
        self._show_active_preview()
        self._recording_name_changed(self.recording_name_input.text())
        self._refresh_recording_start_action()
        self._refresh_recording_technical_details()
        self._set_state(
            "live",
            f"Live picture-in-picture ready · {source.label} · camera "
            f"{self.presentation_corner_combo.currentText().lower()}",
        )

    @Slot()
    def _presentation_start_view_changed(self) -> None:
        workflow = self._workflow
        if (
            self._updating_presentation_controls
            or self._recording
            or self._processing
            or not isinstance(workflow, PhysicalRecordingWorkflow)
            or not workflow.presentation_enabled
        ):
            return
        view = ProgramView(self.presentation_start_view_combo.currentData())
        workflow.set_presentation_start_view(view)
        self.presentation_canvas.set_program_view(view)

    def _reject_presentation(self, message: str) -> None:
        self._disable_presentation(reset_mode=True)
        self.presentation_status_label.setObjectName("StatusError")
        self.presentation_status_label.setText(
            f"{message} Physical camera recording is still available."
        )
        self.presentation_status_label.show()
        self.presentation_status_label.style().unpolish(self.presentation_status_label)
        self.presentation_status_label.style().polish(self.presentation_status_label)
        self._set_state("error", message)

    def _disable_presentation(self, *, reset_mode: bool = False) -> None:
        workflow = self._workflow
        capture_active = bool(self._screen_sources) or bool(
            getattr(self._screen_capture_backend, "selection_pending", False)
        )
        if isinstance(workflow, PhysicalRecordingWorkflow) and not self._recording:
            capture_active = capture_active or workflow.presentation_enabled
            with suppress(RecordingWorkflowError):
                workflow.configure_presentation(None, None, None)
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process()
        if capture_active:
            self._screen_capture_backend.close()
        self._screen_sources = ()
        self.presentation_canvas.clear_screen_image()
        self.presentation_canvas.hide()
        self.presentation_program_bar.hide()
        self.preview_canvas.show()
        if reset_mode:
            self._updating_presentation_controls = True
            try:
                self.presentation_camera_only_button.setChecked(True)
            finally:
                self._updating_presentation_controls = False
        self._show_camera_only_presentation_guidance()
        self._refresh_recording_start_action()
        self._refresh_recording_technical_details()

    def _show_camera_only_presentation_guidance(self) -> None:
        self._updating_presentation_controls = True
        try:
            self.presentation_display_combo.clear()
            self.presentation_display_combo.addItem(PICTURE_IN_PICTURE_GUIDANCE)
            self.presentation_corner_combo.clear()
            self.presentation_corner_combo.addItem(PICTURE_IN_PICTURE_GUIDANCE)
            self.presentation_start_view_combo.setCurrentIndex(0)
        finally:
            self._updating_presentation_controls = False
        self.presentation_display_combo.setEnabled(False)
        self.presentation_corner_combo.setEnabled(False)
        self.presentation_start_view_combo.setEnabled(False)
        self.presentation_options_row.hide()
        self.presentation_status_label.setObjectName("Subtitle")
        self.presentation_status_label.setText(
            f"{PICTURE_IN_PICTURE_GUIDANCE} to choose the display and camera position "
            "before recording."
        )
        self.presentation_status_label.hide()
        self.presentation_status_label.style().unpolish(self.presentation_status_label)
        self.presentation_status_label.style().polish(self.presentation_status_label)

    @Slot(bool)
    def _advanced_recording_options_toggled(self, visible: bool) -> None:
        self.advanced_recording_button.setText(
            "Hide advanced options" if visible else "Advanced options"
        )
        self.advanced_recording_button.setAccessibleName(
            "Hide recording details and automatic directing options"
            if visible
            else "Show recording details and automatic directing options"
        )
        if visible:
            self._refresh_recording_technical_details()
        self.directing_preset_row.setVisible(visible)

    def _refresh_recording_technical_details(self) -> None:
        workflow = self._workflow
        if isinstance(workflow, PhysicalRecordingWorkflow):
            if workflow.setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD:
                timing = "Audio and video timing is automatic."
            elif self._sync_skipped:
                timing = "Audio and video timing correction is off."
            else:
                timing = "Audio and video timing uses the accepted setup."
            hourly_storage_gib = 25 if workflow.presentation_enabled else 20
        else:
            timing = "Audio and video timing follows the selected setup."
            hourly_storage_gib = 20
        self.recording_technical_details.setText(
            f"{timing} GazeCut keeps a recoverable source copy on this computer. "
            f"Allow about {hourly_storage_gib} GB per hour. The save location is shown below."
        )

    def _refresh_recording_start_action(self) -> None:
        workflow = self._workflow
        if (
            self._session_mode != "calibration_ready"
            or self._recording
            or self._processing
            or not isinstance(workflow, PhysicalRecordingWorkflow)
        ):
            return
        if workflow.presentation_enabled:
            self.record_button.setText("Start recording")
            self.record_button.setAccessibleName(
                "Start a confirmed local screen, camera, and microphone recording with "
                "picture-in-picture controls available while filming"
            )
        else:
            self.record_button.setText(CAMERA_ONLY_START_TEXT)
            self.record_button.setAccessibleName(
                "Start a confirmed camera and microphone recording without screen capture"
            )

    def _show_active_preview(self) -> None:
        workflow = self._workflow
        presentation = (
            isinstance(workflow, PhysicalRecordingWorkflow) and workflow.presentation_enabled
        )
        camera_take = self._recording and isinstance(workflow, PhysicalRecordingWorkflow)
        show_program = presentation or camera_take
        self.preview_canvas.setVisible(not show_program)
        self.presentation_canvas.setVisible(show_program)
        if presentation and not self._recording:
            self.presentation_canvas.set_program_view(workflow.presentation_start_view)
        elif camera_take and not presentation:
            self.presentation_canvas.setAccessibleName("Live camera preview")
            self.presentation_canvas.set_program_view(ProgramView.FULL_CAMERA)

    def _grab_screen_preview(self, source: ScreenCaptureSource) -> QImage:
        selected = _matching_qt_screen(QApplication.screens(), source)
        if selected is None:
            return QImage()
        preview = selected.grabWindow(0)
        if preview.width() > 1280 or preview.height() > 720:
            preview = preview.scaled(
                1280,
                720,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return preview.toImage()

    @Slot()
    def _refresh_screen_preview(self) -> None:
        workflow = self._workflow
        if not isinstance(workflow, PhysicalRecordingWorkflow) or not workflow.presentation_enabled:
            self._screen_preview_timer.stop()
            return
        source = workflow.screen_capture_source
        if source is None:
            self._screen_preview_timer.stop()
            return
        provider = self._screen_preview_provider
        if self._uses_default_screen_preview_provider:
            native_provider = getattr(self._screen_capture_backend, "preview_image", None)
            if callable(native_provider):
                provider = native_provider
        try:
            image = provider(source)
        except ScreenCaptureError as exc:
            self._presentation_capture_lost = True
            self._screen_preview_timer.stop()
            self.presentation_canvas.clear_screen_image()
            if self._recording:
                self.presentation_status_label.setObjectName("StatusError")
                self.presentation_status_label.setText(str(exc))
                self._set_state(
                    "error",
                    f"{exc} Recording stopped. GazeCut is preserving the captured video.",
                )
            else:
                self._reject_presentation(str(exc))
            return
        except (OSError, RuntimeError):
            image = QImage()
        if image.isNull() and self._start_screen_preview_process(source):
            return
        self._apply_screen_preview_image(source, image)

    def _start_screen_preview_process(self, source: ScreenCaptureSource) -> bool:
        if (
            not self._uses_default_screen_preview_provider
            or self._executables is None
            or self._screen_capture_backend.name not in {"linux-x11grab", "windows-gdigrab"}
        ):
            return False
        if self._screen_preview_process.state() != QProcess.ProcessState.NotRunning:
            return True
        try:
            arguments = self._screen_preview_arguments(source)
        except (ScreenCaptureError, ValueError):
            return False
        self._screen_preview_process.readAllStandardOutput()
        self._screen_preview_process.readAllStandardError()
        self._screen_preview_capture_source = source
        self._screen_preview_process.start(
            str(self._executables.ffmpeg),
            list(arguments),
        )
        self._screen_preview_timeout_timer.start(PRESENTATION_PREVIEW_TIMEOUT_MS)
        return True

    def _screen_preview_arguments(self, source: ScreenCaptureSource) -> tuple[str, ...]:
        input_arguments = self._screen_capture_backend.input_arguments(
            source,
            # A one-frame process otherwise waits one full low-rate input interval.
            # The UI timer still bounds publication to PRESENTATION_PREVIEW_FPS.
            fps=PRESENTATION_PREVIEW_GRAB_FPS,
        )
        return (
            "-hide_banner",
            "-loglevel",
            "error",
            *input_arguments,
            "-frames:v",
            "1",
            "-vf",
            "scale=1280:720:force_original_aspect_ratio=decrease",
            "-an",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        )

    @Slot(int, QProcess.ExitStatus)
    def _screen_preview_process_finished(
        self,
        exit_code: int,
        _exit_status: QProcess.ExitStatus,
    ) -> None:
        self._screen_preview_timeout_timer.stop()
        source = self._screen_preview_capture_source
        self._screen_preview_capture_source = None
        payload = bytes(self._screen_preview_process.readAllStandardOutput())
        self._screen_preview_process.readAllStandardError()
        if source is None:
            return
        image = QImage.fromData(payload, "PNG") if exit_code == 0 else QImage()
        self._apply_screen_preview_image(source, image)

    @Slot(QProcess.ProcessError)
    def _screen_preview_process_error(self, error: QProcess.ProcessError) -> None:
        if error != QProcess.ProcessError.FailedToStart:
            return
        self._screen_preview_timeout_timer.stop()
        source = self._screen_preview_capture_source
        self._screen_preview_capture_source = None
        if source is not None:
            self._apply_screen_preview_image(source, QImage())

    @Slot()
    def _screen_preview_timed_out(self) -> None:
        source = self._screen_preview_capture_source
        self._screen_preview_capture_source = None
        self._screen_preview_process.kill()
        if source is not None:
            self._apply_screen_preview_image(source, QImage())

    def _stop_screen_preview_process(self, *, wait: bool = False) -> None:
        self._screen_preview_timeout_timer.stop()
        self._screen_preview_capture_source = None
        if self._screen_preview_process.state() == QProcess.ProcessState.NotRunning:
            return
        self._screen_preview_process.kill()
        if wait:
            self._screen_preview_process.waitForFinished(1_000)

    def _apply_screen_preview_image(
        self,
        source: ScreenCaptureSource,
        image: QImage,
    ) -> None:
        workflow = self._workflow
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or not workflow.presentation_enabled
            or workflow.screen_capture_source != source
        ):
            return
        if image.isNull():
            self.presentation_canvas.clear_screen_image()
            if not self._recording:
                self.presentation_status_label.setObjectName("StatusError")
                self.presentation_status_label.setText(
                    "The selected display preview is unavailable. Reconnect or wake the "
                    "display, then choose it again."
                )
                self.presentation_status_label.style().unpolish(self.presentation_status_label)
                self.presentation_status_label.style().polish(self.presentation_status_label)
            return
        self.presentation_canvas.set_screen_image(image)
        if self.presentation_status_label.objectName() == "StatusError":
            self.presentation_status_label.setObjectName("StatusLive")
            self.presentation_status_label.setText(
                f"{source.label} preview restored. Everything visible there, including "
                "the cursor and notifications, will be recorded locally."
            )
            self.presentation_status_label.style().unpolish(self.presentation_status_label)
            self.presentation_status_label.style().polish(self.presentation_status_label)

    @Slot()
    def _set_program_view(self, view: ProgramView) -> None:
        workflow = self._workflow
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or not self._recording
            or self._recording_paused
            or self._recording_start_pending
        ):
            return
        try:
            workflow.set_program_view(view)
        except (RecordingWorkflowError, ValueError) as exc:
            self._set_state("waiting", f"Presentation view could not change yet. {exc}")
            return
        self._refresh_program_controls()

    def _refresh_program_controls(self) -> None:
        workflow = self._workflow
        if (
            not self._recording
            or not isinstance(workflow, PhysicalRecordingWorkflow)
            or not workflow.presentation_enabled
        ):
            self.presentation_program_bar.hide()
            return
        view = workflow.current_program_view
        self.presentation_canvas.set_program_view(view)
        screen_with_camera = view is ProgramView.SCREEN_WITH_CAMERA
        self.presentation_program_label.setText(
            "LIVE SCENE · Screen + camera" if screen_with_camera else "LIVE SCENE · Full camera"
        )
        self.presentation_program_label.setAccessibleName(
            "The live scene is the selected display with the directed camera"
            if screen_with_camera
            else "The live scene is the directed camera full screen"
        )
        self.presentation_screen_button.setChecked(screen_with_camera)
        self.presentation_camera_button.setChecked(not screen_with_camera)
        ready = (
            self._recording
            and not self._recording_paused
            and not self._recording_start_pending
            and workflow.director_status is not None
        )
        self.presentation_screen_button.setEnabled(ready)
        self.presentation_camera_button.setEnabled(ready)
        self.presentation_program_bar.show()

    @Slot()
    def _reset_camera_timing(self) -> None:
        workflow = self._workflow
        if not isinstance(workflow, PhysicalRecordingWorkflow):
            return
        self._apply_camera_timing_corrections(
            tuple((camera.camera_id, 0) for camera in workflow.setup.cameras),
            action="All manual timing adjustments were reset",
        )

    def _adjust_camera_timing(self, camera_id: str, delta_frames: int) -> None:
        workflow = self._workflow
        if not isinstance(workflow, PhysicalRecordingWorkflow):
            return
        camera = next(
            (candidate for candidate in workflow.setup.cameras if candidate.camera_id == camera_id),
            None,
        )
        if camera is None:
            return
        correction_frames = camera.sync_correction_frames + delta_frames
        direction = "earlier" if delta_frames < 0 else "later"
        corrections = tuple(
            (
                candidate.camera_id,
                correction_frames
                if candidate.camera_id == camera_id
                else candidate.sync_correction_frames,
            )
            for candidate in workflow.setup.cameras
        )
        self._apply_camera_timing_corrections(
            corrections,
            action=f"{_camera_label(camera_id)} moved one frame {direction}",
        )

    def _apply_camera_timing_corrections(
        self,
        corrections: tuple[tuple[str, int], ...],
        *,
        action: str,
    ) -> None:
        workflow = self._workflow
        if (
            not isinstance(workflow, PhysicalRecordingWorkflow)
            or self._recording
            or self._processing
        ):
            return
        previous_corrections = workflow.setup.frame_corrections
        try:
            workflow.apply_frame_corrections(corrections)
            profile_reference = workflow.calibration_profile
            if profile_reference is not None:
                updated = self._calibration_profile_store.update_sync_corrections(
                    profile_reference.profile_id,
                    corrections,
                )
                workflow.calibration_profile = updated.reference
        except (CalibrationProfileError, RecordingWorkflowError, ValueError) as exc:
            if workflow.setup.frame_corrections != previous_corrections:
                workflow.apply_frame_corrections(previous_corrections)
            self._refresh_camera_timing_controls()
            self._set_state("error", f"Camera timing did not change. {exc}")
            return
        self._refresh_camera_timing_controls()
        profile_note = (
            " and saved with this profile"
            if workflow.calibration_profile is not None
            else " for this open setup"
        )
        self._set_state("live", f"{action}{profile_note} · timestamp sync remains active")

    def _refresh_camera_timing_controls(self) -> None:
        workflow = self._workflow
        if not isinstance(workflow, PhysicalRecordingWorkflow):
            self.sync_correction_panel.hide()
            self.sync_button.setEnabled(False)
            return
        active_cameras = {camera.camera_id: camera for camera in workflow.setup.cameras}
        for camera_id, widgets in self.sync_correction_rows.items():
            camera_label, earlier_button, correction_label, later_button = widgets
            camera = active_cameras.get(camera_id)
            for widget in widgets:
                widget.setVisible(camera is not None)
            if camera is None:
                continue
            frames = camera.sync_correction_frames
            milliseconds = round(abs(frames) * 1_000 / SOURCE_SYNC_FPS)
            if frames == 0:
                timing_text = "0 frames · timestamp only"
            else:
                direction = "earlier" if frames < 0 else "later"
                unit = "frame" if abs(frames) == 1 else "frames"
                timing_text = f"{abs(frames)} {unit} {direction} · about {milliseconds} ms"
            correction_label.setText(timing_text)
            camera_label.setText(camera.label)
            earlier_button.setEnabled(
                not self._recording
                and not self._processing
                and frames > -MAX_CAMERA_SYNC_CORRECTION_FRAMES
            )
            later_button.setEnabled(
                not self._recording
                and not self._processing
                and frames < MAX_CAMERA_SYNC_CORRECTION_FRAMES
            )
        # Exact frame corrections remain readable for compatible saved profiles,
        # but diagnosing camera latency is not part of the normal filming workflow.
        self.sync_correction_panel.hide()
        self.sync_button.setEnabled(
            not self._recording
            and not self._processing
            and any(camera.sync_correction_frames for camera in workflow.setup.cameras)
        )
        if workflow.setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD:
            self.sync_button.hide()

    @Slot()
    def _start_sync_test(self) -> None:
        if self._session_mode == "physical_sync":
            self._cancel_sync_test()
            return
        workflow = self._workflow
        selection = self._validated_physical_selection
        if (
            self._executables is None
            or selection is None
            or not isinstance(workflow, PhysicalRecordingWorkflow)
            or self._session_mode != "calibration_ready"
            or self._recording
            or self._processing
        ):
            return
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return

        camera_ids = tuple(camera.camera_id for camera in workflow.setup.cameras)
        collector = SyncFeatureCollector(camera_ids)
        try:
            session = self._physical_sync_session_factory(
                self._executables,
                selection,
                collector,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self._set_state("error", f"The A/V sync test could not be prepared. {exc}")
            return

        self._sync_collector = collector
        self._sync_session = session
        self._session = session
        self._session_mode = "physical_sync"
        self._sync_skipped = False
        self._show_timing_workspace()
        self._sync_first_frame_seen = False
        self._sync_started_at = None
        self._install_controller(
            session,
            starting_message="Opening cameras and microphone for the timing guide…",
            live_message="Camera/audio timing preview is live",
        )
        self._show_microphone_meter("listening · clap activity will appear here live")
        self.mode_badge.setText("A/V SYNC TEST")
        self.mode_badge.setAccessibleName("Local camera and microphone synchronization test")
        self._set_sync_stage("GET READY", "preparing")
        self.sync_status_label.setText(
            f"Listening through {self._selected_microphone_context()}. Opening the live preview. "
            "Move into a position where both hands are visible in every camera; the countdown "
            "starts only when the picture appears."
        )
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(0)
        self.sync_progress.show()
        self.sync_button.setText("Cancel sync test")
        self.sync_button.setAccessibleName(
            "Cancel the active synchronization test and keep the prior correction"
        )
        self.sync_button.setEnabled(True)
        self.sync_skip_button.setText("Skip A/V sync")
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        self.record_button.setEnabled(False)
        self._set_recording_output_controls_enabled(False)
        self.calibration_button.setEnabled(False)
        self.device_button.setEnabled(False)
        self.output_label.setText(
            "The sync test uses one rolling preview frame plus bounded three-clap numeric features "
            "in memory; nothing is written to disk."
        )
        self._show_camera_working(
            "Opening your timing views",
            "GazeCut is preparing the cameras and microphone for the guided sync.",
        )
        self._controller.start()
        if not session.is_running:
            self._hide_camera_working()
            collector.clear()
            self._session = None
            self._sync_session = None
            self._sync_collector = None
            self._set_sync_stage("SYNC DIDN'T START", "error")
            self.sync_progress.hide()
            if self.last_sync_measurement is None:
                self.sync_status_label.setText(
                    "The timing preview did not open, so no correction was applied. "
                    "Check the cameras and microphone, then retry."
                )
            else:
                self.sync_status_label.setText(
                    "The timing preview did not open. Your previous correction remains active."
                )
            self._restore_after_sync_test()
            return
        self._sync_first_frame_timer.start(self._first_frame_timeout_ms())

    @Slot()
    def _skip_sync_test(self) -> None:
        if (
            self._session_mode != "calibration_ready"
            or not isinstance(self._workflow, PhysicalRecordingWorkflow)
            or self.last_sync_measurement is not None
            or self._recording
            or self._processing
        ):
            return
        self._sync_skipped = True
        self._set_sync_stage("READY TO FILM", "ready")
        self.sync_status_label.setText(
            "Ready to film without timing correction. You can still run guided A/V sync "
            "before recording."
        )
        self.sync_skip_button.setText("A/V sync skipped")
        self.sync_skip_button.setEnabled(False)
        self._recording_name_changed(self.recording_name_input.text())
        self.microphone_meter_panel.hide()
        self._refresh_recording_setup_presentation()
        self._set_state("live", "Ready to film · A/V sync skipped")

    def _set_sync_stage(self, text: str, phase: str) -> None:
        self.sync_stage_label.setText(text)
        self.sync_stage_label.setAccessibleName(f"A/V sync guide: {text}")
        self.sync_stage_label.setProperty("syncPhase", phase)
        self.sync_stage_label.style().unpolish(self.sync_stage_label)
        self.sync_stage_label.style().polish(self.sync_stage_label)

    def _render_sync_guide_state(self, guide: SyncGuideState) -> None:
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(guide.progress_percent)
        self.sync_progress.show()
        if guide.phase is SyncGuidePhase.HOLD_STILL:
            self._set_sync_stage(f"HOLD STILL · {guide.countdown_seconds}", "hold_still")
            self.sync_status_label.setText(
                "Keep both hands visible in every camera. Stay silent and motionless; "
                "GazeCut will tell you exactly when to clap."
            )
        elif guide.phase is SyncGuidePhase.CLAP_NOW:
            clap_number = guide.clap_number or 1
            self._set_sync_stage(f"CLAP {clap_number} OF 3 · HOLD", "clap_now")
            if clap_number < 3:
                self.sync_status_label.setText(
                    "Clap once: sharp, clear, and visible in every camera. Keep your hands "
                    "together until RESET HANDS appears."
                )
            else:
                self.sync_status_label.setText(
                    "Make the third sharp, clear clap, visible in every camera. Keep your hands "
                    "together, freeze, and stay quiet."
                )
        elif guide.phase is SyncGuidePhase.RESET_HANDS:
            clap_number = guide.clap_number or 2
            self._set_sync_stage(
                f"RESET HANDS · NEXT CLAP {clap_number} OF 3",
                "reset_hands",
            )
            self.sync_status_label.setText(
                "Open your hands again, keep them visible, and stay quiet until the next clap "
                "prompt appears."
            )
        elif guide.phase is SyncGuidePhase.FINISHING:
            self._set_sync_stage("THREE CLAPS CAPTURED - HOLD STILL", "finishing")
            self.sync_status_label.setText(
                "Stay silent and motionless while every camera finishes seeing the third clap."
            )
        else:
            self._show_sync_analyzing_state()

    @Slot()
    def _refresh_sync_guidance(self) -> None:
        if self._session_mode != "physical_sync" or self._sync_started_at is None:
            return
        elapsed_ms = round((time.monotonic() - self._sync_started_at) * 1_000)
        self._render_sync_guide_state(sync_guide_state_at(elapsed_ms))

    def _show_sync_analyzing_state(self) -> None:
        self._set_sync_stage("ANALYZING", "analyzing")
        self.sync_status_label.setText(
            "Comparing all three claps across the microphone and every camera. Nothing is saved."
        )
        self.sync_progress.setRange(0, 0)
        self.sync_progress.show()
        self.sync_button.setText("Analyzing…")
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)

    @Slot()
    def _begin_sync_analysis(self) -> None:
        if self._session_mode != "physical_sync" or not self._sync_first_frame_seen:
            return
        self._sync_guide_timer.stop()
        self._sync_first_frame_timer.stop()
        self._sync_timer.stop()
        self._sync_started_at = None
        self._show_sync_analyzing_state()
        self._set_state("processing", "Analyzing the local camera/audio timing measurement…")
        self._sync_analysis_timer.start(100)

    @Slot()
    def _sync_first_frame_timeout(self) -> None:
        if self._session_mode != "physical_sync" or self._sync_first_frame_seen:
            return
        self._abort_sync_after_error(
            "No camera picture appeared within eight seconds. Check that another app is not "
            "using the cameras, then retry the guided sync."
        )

    def _stop_sync_guidance_timers(self) -> None:
        self._sync_first_frame_timer.stop()
        self._sync_guide_timer.stop()
        self._sync_timer.stop()
        self._sync_analysis_timer.stop()
        self._sync_first_frame_seen = False
        self._sync_started_at = None

    def _cancel_sync_test(self) -> None:
        self._stop_sync_guidance_timers()
        collector = self._sync_collector
        microphone_peak_dbfs = getattr(self._sync_session, "microphone_peak_dbfs", None)
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                self._session_mode = "sync_cleanup_error"
                self._set_state(
                    "error",
                    "The A/V sync process did not clean up. Recording remains disabled.",
                )
                return
        if collector is not None:
            collector.clear()
        self._session = None
        self._sync_session = None
        self._sync_collector = None
        self._hold_microphone_meter_result("cancelled sync", microphone_peak_dbfs)
        self.sync_progress.setRange(0, 100)
        self.sync_progress.hide()
        if self.last_sync_measurement is None:
            self._set_sync_stage("SYNC CANCELLED", "idle")
            self.sync_status_label.setText(
                "The guide was cancelled. Retry the guided sync or continue without timing "
                "correction before recording."
            )
        else:
            self._set_sync_stage("SYNC READY", "ready")
            self.sync_status_label.setText(
                "The remeasurement was cancelled. Your previous timing correction remains active."
            )
        self._set_state("live", "A/V sync test cancelled · physical recording remains ready")
        self._restore_after_sync_test()

    def _abort_sync_after_error(self, message: str) -> None:
        if self._session_mode != "physical_sync":
            return
        self._stop_sync_guidance_timers()
        collector = self._sync_collector
        microphone_peak_dbfs = getattr(self._sync_session, "microphone_peak_dbfs", None)
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                self._session_mode = "sync_cleanup_error"
                self._set_state(
                    "error",
                    "The A/V sync process did not clean up. Recording remains disabled.",
                )
                return
        if collector is not None:
            collector.clear()
        self._session = None
        self._sync_session = None
        self._sync_collector = None
        self._hold_microphone_meter_result("interrupted sync", microphone_peak_dbfs)
        self.sync_progress.setRange(0, 100)
        self.sync_progress.hide()
        self._set_sync_stage("SYNC INTERRUPTED", "error")
        if self.last_sync_measurement is None:
            self.sync_status_label.setText(f"No correction was applied. {message}")
        else:
            self.sync_status_label.setText(f"Your previous correction remains active. {message}")
        self._restore_after_sync_test()
        self._set_state("error", message)

    @Slot()
    def _finish_sync_test(self) -> None:
        if self._session_mode != "physical_sync":
            return
        self._stop_sync_guidance_timers()
        self._show_sync_analyzing_state()
        collector = self._sync_collector
        workflow = self._workflow
        microphone_peak_dbfs = getattr(self._sync_session, "microphone_peak_dbfs", None)
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                self._session_mode = "sync_cleanup_error"
                self._set_state(
                    "error",
                    "The A/V sync process did not clean up. Recording remains disabled.",
                )
                return

        self._session = None
        self._sync_session = None
        self._sync_collector = None
        self._hold_microphone_meter_result("sync", microphone_peak_dbfs)
        if collector is None or not isinstance(workflow, PhysicalRecordingWorkflow):
            self.sync_progress.setRange(0, 100)
            self.sync_progress.hide()
            self._set_sync_stage("TRY AGAIN", "error")
            self.sync_status_label.setText(
                "The timing result was unavailable. Nothing changed; retry the guided sync."
            )
            self._restore_after_sync_test()
            self._set_state("error", "The A/V sync result was unavailable. Retry the test.")
            return

        try:
            measurement = self._sync_measurement_assessor(collector)
            workflow.apply_sync_measurement(measurement)
        except (RecordingWorkflowError, SyncMeasurementError, ValueError) as exc:
            if isinstance(exc, SyncMeasurementError):
                logger.warning(
                    "A/V sync measurement rejected: %s · %s",
                    exc.operator_heading,
                    exc,
                )
                operator_heading = exc.operator_heading
            else:
                logger.warning(
                    "A/V sync measurement could not be applied: %s",
                    type(exc).__name__,
                )
                operator_heading = "SYNC RESULT COULD NOT BE APPLIED"
            collector.clear()
            self.sync_progress.setRange(0, 100)
            self.sync_progress.hide()
            self._set_sync_stage(operator_heading, "error")
            microphone_context = self._selected_microphone_context()
            if self.last_sync_measurement is None:
                self.sync_status_label.setText(
                    f"Microphone in use: {microphone_context}. Nothing changed. {exc}"
                )
            else:
                self.sync_status_label.setText(
                    f"Microphone in use: {microphone_context}. Your previous correction remains. "
                    f"{exc}"
                )
            self._restore_after_sync_test()
            if self.last_sync_measurement is None:
                self.sync_button.setText("Retry guided sync")
                self.sync_button.setAccessibleName(
                    "Retry guided camera and microphone timing with three visible claps"
                )
            self._set_state("error", f"A/V sync was not measured. {exc}")
            return

        collector.clear()
        self.last_sync_measurement = measurement
        plan = measurement.delay_plan
        logger.info(
            "A/V sync measurement accepted camera_lag_ms=%s audio_delay_ms=%d camera_delay_ms=%s",
            tuple(camera.video_lag_ms for camera in measurement.cameras),
            plan.audio_delay_ms,
            tuple(delay_ms for _camera_id, delay_ms in plan.camera_delay_ms),
        )
        measured = " · ".join(
            f"{_camera_label(camera.camera_id)} video {camera.video_lag_ms:+d} ms"
            for camera in measurement.cameras
        )
        applied = " · ".join(
            f"{_camera_label(camera_id)} {delay_ms} ms"
            for camera_id, delay_ms in plan.camera_delay_ms
        )
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(100)
        self.sync_progress.hide()
        self._set_sync_stage("SYNC READY", "ready")
        self.sync_status_label.setText(
            "Camera and microphone timing is corrected. "
            f"Measured camera timing: {measured}. Applied buffers: "
            f"Audio {plan.audio_delay_ms} ms · {applied}."
        )
        self.mode_badge.setText("SYNC READY")
        self.mode_badge.setAccessibleName("Measured A/V synchronization correction is ready")
        self._set_state(
            "live",
            "A/V timing measured locally · correction will apply to source and preview",
        )
        self._restore_after_sync_test()

    def _restore_after_sync_test(self) -> None:
        self._hide_camera_working()
        self._session_mode = "calibration_ready"
        self.mode_badge.setText("READY TO FILM")
        self.mode_badge.setAccessibleName("Ready to film with the selected setup")
        self.sync_button.setText(
            "Remeasure guided sync"
            if self.last_sync_measurement is not None
            else "Start guided A/V sync"
        )
        self.sync_button.setAccessibleName(
            "Remeasure guided camera and microphone timing with three visible claps"
            if self.last_sync_measurement is not None
            else "Start guided camera and microphone timing with three visible claps"
        )
        self.sync_button.setEnabled(True)
        self.sync_skip_button.setVisible(self.last_sync_measurement is None)
        self.sync_skip_button.setText("A/V sync skipped" if self._sync_skipped else "Skip A/V sync")
        self.sync_skip_button.setEnabled(
            self.last_sync_measurement is None and not self._sync_skipped
        )
        self.directing_preset_combo.setEnabled(True)
        self._set_recording_output_controls_enabled(True)
        self.microphone_meter_panel.hide()
        if self.last_sync_measurement is not None:
            detailed_timing = self.sync_status_label.text()
            self._set_sync_stage("READY TO FILM", "ready")
            if "Measured camera timing:" in detailed_timing:
                self.sync_status_label.setToolTip(detailed_timing)
                self.sync_status_label.setAccessibleDescription(detailed_timing)
                self.sync_status_label.setText(
                    "Ready to film. Audio and video are aligned; the technical result is "
                    "available in this message's details."
                )
        self._refresh_recording_setup_presentation()
        self._recording_name_changed(self.recording_name_input.text())
        self.calibration_button.setEnabled(True)
        self.device_button.setEnabled(True)
        self.output_label.setText(
            "Physical recordings stay on this computer in your GazeCut folder. "
            "The source master is retained for recovery."
        )

    def _abort_calibration_after_error(self, message: str | None = None) -> None:
        self._calibration_timer.stop()
        self._calibration_start_timer.stop()
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.set()
        self._session_mode = "calibration_failed"
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return
        if self._sync_collector is not None:
            self._sync_collector.clear()
        self._close_calibration_observer()
        self.calibration_button.setEnabled(self._validated_physical_selection is not None)
        self._refresh_compatible_profiles()
        self.device_button.setEnabled(True)
        self.action_button.setEnabled(False)
        if message is not None:
            self._set_state("error", message)

    def _close_calibration_observer(self) -> None:
        calibration = self._calibration
        self._calibration = None
        if calibration is not None:
            calibration.close()

    def _close_physical_workflow(self) -> None:
        workflow = self._workflow
        if isinstance(workflow, PhysicalRecordingWorkflow):
            self._disable_presentation(reset_mode=True)
            workflow.close()

    def _show_physical_recording_confirmation(self, message: str) -> bool:
        response = QMessageBox.question(
            self,
            "Start local physical recording?",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return response == QMessageBox.StandardButton.Yes

    def _show_recording_folder_chooser(self, current: Path) -> Path | None:
        selected = QFileDialog.getExistingDirectory(
            self,
            "Choose where GazeCut saves recordings",
            str(current),
            QFileDialog.Option.ShowDirsOnly,
        )
        return Path(selected) if selected else None

    @Slot()
    def _choose_recording_folder(self) -> None:
        if self._recording or self._processing:
            return
        session_folder = getattr(self._workflow, "session_folder", None)
        if isinstance(session_folder, Path):
            self.recording_folder_input.setText(str(session_folder))
            self._set_state(
                "live",
                "This application session already has one shared video folder.",
            )
            return
        try:
            selected = self._recording_folder_chooser(self._recording_output_root)
        except OSError as exc:
            self._set_state("error", f"The recording folder could not be opened. {exc}")
            return
        if selected is None:
            return
        try:
            candidate = selected.expanduser().resolve(strict=True)
        except OSError as exc:
            self._set_state("error", f"The selected recording folder is unavailable. {exc}")
            return
        if not candidate.is_dir():
            self._set_state("error", "Choose an existing folder for the recording.")
            return
        if str(candidate).startswith("\\\\"):
            self._set_state(
                "error",
                "Choose a folder on this computer so recordings remain local and recoverable.",
            )
            return
        self._recording_output_root = candidate
        self.recording_folder_input.setText(str(candidate))
        self._recording_name_changed(self.recording_name_input.text())
        self._refresh_recording_technical_details()
        self._set_state("live", "Ready to film · save location updated")

    def _next_default_recording_name(self) -> str:
        used_names = {video.stem.casefold() for video in self._completed_videos}
        session_folder = getattr(self._workflow, "session_folder", None)
        index = len(self._completed_videos) + 1
        while True:
            candidate = f"Video {index}"
            existing_file = (
                isinstance(session_folder, Path) and (session_folder / f"{candidate}.mp4").is_file()
            )
            if candidate.casefold() not in used_names and not existing_file:
                return candidate
            index += 1

    @Slot(str)
    def _recording_name_changed(self, _text: str) -> None:
        try:
            recording_name = normalize_recording_name(self.recording_name_input.text())
        except RecordingNameError as exc:
            self.recording_name_preview.setObjectName("StatusError")
            self.recording_name_preview.setText(str(exc))
            if self._session_mode in {"calibration_ready", "project_complete"}:
                self.record_button.setEnabled(False)
                self.record_button.setToolTip(str(exc))
                if self._session_mode == "project_complete":
                    self.record_button.setText("Choose a different video name above")
        else:
            self.recording_name_preview.setObjectName("Subtitle")
            physical = isinstance(self._workflow, PhysicalRecordingWorkflow)
            if physical and recording_name is None:
                message = "Enter a video name or use the suggested name."
                self.recording_name_preview.setObjectName("StatusError")
                self.recording_name_preview.setText(message)
                if self._session_mode in {"calibration_ready", "project_complete"}:
                    self.record_button.setEnabled(False)
                    self.record_button.setToolTip(message)
                    if self._session_mode == "project_complete":
                        self.record_button.setText("Enter a new video name above")
            elif recording_name is None:
                self.recording_name_preview.setText(
                    "Automatic name: final_gazecut.mp4 in a unique timestamped session folder."
                )
            else:
                session_folder = getattr(self._workflow, "session_folder", None)
                duplicate = any(
                    completed.name.casefold() == f"{recording_name}.mp4".casefold()
                    for completed in self._completed_videos
                    if not isinstance(session_folder, Path) or completed.parent == session_folder
                )
                if duplicate:
                    message = (
                        f'A video named "{recording_name}.mp4" already exists in this session. '
                        "Choose a different name."
                    )
                    self.recording_name_preview.setObjectName("StatusError")
                    self.recording_name_preview.setText(message)
                    if self._session_mode in {"calibration_ready", "project_complete"}:
                        self.record_button.setEnabled(False)
                        self.record_button.setToolTip(message)
                        if self._session_mode == "project_complete":
                            self.record_button.setText("Choose a different video name above")
                else:
                    if self._physical_sync_decision_pending():
                        message = (
                            f"{recording_name}.mp4 is named. Complete guided A/V sync or choose "
                            "Skip A/V sync before recording."
                        )
                        self.recording_name_preview.setObjectName("StatusError")
                        self.recording_name_preview.setText(message)
                        self.record_button.setEnabled(False)
                        self.record_button.setToolTip(message)
                    else:
                        if isinstance(session_folder, Path):
                            self.recording_name_preview.setText(
                                f"Will save {recording_name}.mp4 in this session folder."
                            )
                        else:
                            self.recording_name_preview.setText(
                                "Will create one session folder here and save "
                                f"{recording_name}.mp4."
                            )
                        if (
                            self._session_mode in {"calibration_ready", "project_complete"}
                            and not self._recording
                            and not self._processing
                        ):
                            self.record_button.setEnabled(True)
                            self.record_button.setToolTip("")
                            if self._session_mode == "project_complete":
                                self.record_button.setText("Start recording")
        self.recording_name_preview.style().unpolish(self.recording_name_preview)
        self.recording_name_preview.style().polish(self.recording_name_preview)

    def _physical_sync_decision_pending(self) -> bool:
        workflow = self._workflow
        return (
            isinstance(workflow, PhysicalRecordingWorkflow)
            and self._session_mode == "calibration_ready"
            and workflow.setup.sync_method is None
            and not self._sync_skipped
        )

    def _set_recording_details_visible(self, visible: bool) -> None:
        self.recording_details_panel.setVisible(visible)
        self.recording_details_scroll.setVisible(visible)

    def _show_standard_workspace(self) -> None:
        """Restore the normal setup/demo shell after a focused workflow state."""
        self.creation_failure_panel.hide()
        self.director_controls_button.setChecked(False)
        self.director_controls_button.hide()
        creator_landing = self._session_mode in {"idle", "hardware_selected"}
        self.status_bar.setVisible(
            self._session_mode not in {"idle", "hardware_selected"}
            or bool(self.status_label.text())
        )
        self.header_llm_settings_button.setVisible(self._session_mode == "calibration_ready")
        self.header_subtitle.show()
        self.device_bar.setVisible(self._session_mode != "idle")
        self.recording_workspace.setVisible(not creator_landing)
        self.preview_canvas.setVisible(not creator_landing)
        self.presentation_canvas.hide()
        self.presentation_program_bar.hide()
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process()
        self.back_button.setVisible(
            self._session_mode
            not in {"idle", "synthetic_recording", "physical_recording", "project_complete"}
            and not self._processing
            and not self._recording
        )
        self.action_button.setVisible(not creator_landing)
        self.frame_stats_label.setVisible(not creator_landing)
        self.record_button.setVisible(not creator_landing)
        self.new_session_button.hide()
        self.completed_videos_panel.hide()
        self.idle_welcome_panel.setVisible(self._session_mode == "idle")
        if self._session_mode != "hardware_selected":
            self.camera_setup_panel.hide()
        self.output_label.setVisible(not creator_landing)
        self.step_strip.setVisible(self._session_mode != "idle")
        self._update_step_strip(1 if self._session_mode == "idle" else 2)
        if self._session_mode == "idle":
            self.idle_setup_cta_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _show_calibration_workspace(self) -> None:
        """Keep guided controls readable beside the live camera preview."""
        self.header_llm_settings_button.hide()
        self.header_subtitle.hide()
        self.device_bar.show()
        self.microphone_meter_panel.hide()
        self.recovery_dialog.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.idle_welcome_panel.hide()
        self.recording_setup_panel.hide()
        self.completed_videos_panel.hide()
        self.recording_workspace.show()
        self.calibration_panel.show()
        self.preview_canvas.show()
        self.presentation_canvas.hide()
        self.presentation_program_bar.hide()
        self.director_bar.hide()
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process()
        self.back_button.show()
        self.output_label.show()
        self.action_button.hide()
        self.frame_stats_label.show()
        self.record_button.hide()
        self.new_session_button.hide()
        self.step_strip.show()
        self._update_step_strip(2)

    def _show_timing_workspace(self) -> None:
        """Focus the shell on the recording-ready setup."""
        self.header_llm_settings_button.show()
        self.director_controls_button.hide()
        self._set_record_button_emphasis(True)
        self.step_strip.hide()
        self.header_subtitle.hide()
        self.first_setup_panel.hide()
        self.idle_welcome_panel.hide()
        self.back_button.show()
        self.device_bar.hide()
        self.completed_videos_panel.hide()
        self.output_label.hide()
        self.recording_workspace.show()
        self._show_active_preview()
        if (
            isinstance(self._workflow, PhysicalRecordingWorkflow)
            and self._workflow.presentation_enabled
        ):
            self._screen_preview_timer.start()
            self._refresh_screen_preview()
        self.director_bar.hide()
        self.recording_setup_panel.show()
        self._set_recording_details_visible(False)
        self.action_button.hide()
        self.frame_stats_label.hide()
        self.record_button.hide()
        self.new_session_button.hide()
        timestamp_sync = (
            isinstance(self._workflow, PhysicalRecordingWorkflow)
            and self._workflow.setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD
        )
        self.sync_button.setVisible(not timestamp_sync)
        if not timestamp_sync:
            _set_button_role(self.sync_button, "primary")

    def _refresh_recording_setup_presentation(self) -> None:
        if self._session_mode != "calibration_ready":
            return
        workflow = self._workflow
        timestamp_sync = (
            isinstance(workflow, PhysicalRecordingWorkflow)
            and workflow.setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD
        )
        timing_decided = (
            timestamp_sync or self.last_sync_measurement is not None or self._sync_skipped
        )
        self._set_recording_details_visible(timing_decided)
        self.advanced_recording_button.setVisible(timing_decided)
        advanced_visible = timing_decided and self.advanced_recording_button.isChecked()
        self.directing_preset_row.setVisible(advanced_visible)
        presentation_selected = (
            timing_decided and self.presentation_picture_in_picture_button.isChecked()
        )
        self.presentation_options_row.setVisible(presentation_selected)
        self.presentation_status_label.setVisible(presentation_selected)
        self.recording_folder_row.setVisible(timing_decided)
        self.record_button.setVisible(timing_decided)
        self.sync_button.setVisible(not timestamp_sync)
        self.sync_skip_button.setVisible(not timing_decided and not timestamp_sync)
        if not timestamp_sync:
            _set_button_role(self.sync_button, "secondary" if timing_decided else "primary")
        if timing_decided and not timestamp_sync:
            self.sync_button.setText(
                "Remeasure sync" if self.last_sync_measurement is not None else "Run sync instead"
            )
        if timing_decided:
            self._refresh_recording_start_action()
            self.recording_name_input.setFocus()

    def _active_director_camera_ids(self) -> tuple[str, ...]:
        if isinstance(self._workflow, PhysicalRecordingWorkflow):
            return tuple(camera.camera_id for camera in self._workflow.setup.cameras)
        return ("camera_1", "camera_2", "camera_3")

    def _show_recording_workspace(self) -> None:
        """Leave only live preview and recording controls in view."""
        self._set_record_button_emphasis(True)
        self.header_llm_settings_button.hide()
        self.step_strip.hide()
        self.header_subtitle.hide()
        self.back_button.hide()
        self.device_bar.hide()
        self.microphone_meter_panel.setVisible(self._session_mode == "physical_recording")
        self.recovery_dialog.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.idle_welcome_panel.hide()
        self.calibration_panel.hide()
        self.recording_setup_panel.hide()
        self.completed_videos_panel.hide()
        self.output_label.hide()
        self.recording_workspace.show()
        self._show_active_preview()
        if (
            isinstance(self._workflow, PhysicalRecordingWorkflow)
            and self._workflow.presentation_enabled
        ):
            self._screen_preview_timer.start()
            self._refresh_screen_preview()
        self.action_button.hide()
        self.frame_stats_label.hide()
        self.record_button.show()
        self.new_session_button.hide()
        active_camera_ids = self._active_director_camera_ids()
        show_director_controls = len(active_camera_ids) > 1
        self.director_controls_button.setChecked(False)
        self.director_controls_button.setVisible(show_director_controls)
        self.director_bar.hide()
        self.mode_button.setVisible(show_director_controls)
        for camera_id, button in self.camera_buttons.items():
            button.setVisible(show_director_controls and camera_id in active_camera_ids)
        self._refresh_program_controls()

    def _show_processing_workspace(self) -> None:
        """Focus the shell on final-video creation after capture stops."""
        self.creation_failure_panel.hide()
        self.header_llm_settings_button.hide()
        self.director_controls_button.hide()
        self.recovery_dialog.hide()
        self.step_strip.hide()
        self.header_subtitle.hide()
        self.back_button.hide()
        self.device_bar.hide()
        self.microphone_meter_panel.hide()
        self.recording_setup_panel.hide()
        self.completed_videos_panel.hide()
        self.output_label.hide()
        self.director_bar.hide()
        self.presentation_program_bar.hide()
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process()
        self.action_button.hide()
        self.frame_stats_label.hide()
        self.record_button.hide()
        self.new_session_button.hide()

    def _show_completed_workspace(self, *, reuse_setup: bool) -> None:
        """Show saved-video and next-action controls without stale recording UI."""
        self.creation_failure_panel.hide()
        self.header_llm_settings_button.hide()
        self.director_controls_button.hide()
        self.step_strip.hide()
        self.header_subtitle.hide()
        self.back_button.hide()
        self.device_bar.hide()
        self.microphone_meter_panel.hide()
        self.recovery_dialog.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.idle_welcome_panel.hide()
        self.calibration_panel.hide()
        self.recording_workspace.hide()
        self.recording_setup_panel.hide()
        self.preview_canvas.hide()
        self.presentation_canvas.hide()
        self.presentation_program_bar.hide()
        self._screen_preview_timer.stop()
        self._stop_screen_preview_process()
        self.director_bar.hide()
        self.output_label.hide()
        self.action_button.hide()
        self.frame_stats_label.hide()
        self.pause_button.hide()
        self.record_button.show()
        self.new_session_button.hide()
        self.completed_videos_panel.show()
        if self.play_completed_video_button.isEnabled():
            self.play_completed_video_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _set_recording_output_controls_enabled(self, enabled: bool) -> None:
        self.recording_name_input.setEnabled(enabled)
        self.presentation_camera_only_button.setEnabled(enabled)
        self.presentation_picture_in_picture_button.setEnabled(enabled)
        presentation_enabled = enabled and self.presentation_picture_in_picture_button.isChecked()
        self.presentation_display_combo.setEnabled(presentation_enabled)
        self.presentation_corner_combo.setEnabled(presentation_enabled)
        self.presentation_start_view_combo.setEnabled(presentation_enabled)
        session_folder = getattr(self._workflow, "session_folder", None)
        if isinstance(session_folder, Path):
            self.recording_folder_input.setText(str(session_folder))
        else:
            self.recording_folder_input.setText(str(self._recording_output_root))
        self.recording_folder_button.setEnabled(enabled and not isinstance(session_folder, Path))
        if (
            enabled
            and isinstance(self._workflow, PhysicalRecordingWorkflow)
            and not self.recording_name_input.text().strip()
        ):
            self.recording_name_input.setText(self._next_default_recording_name())
        self._refresh_recording_technical_details()
        self._refresh_recording_start_action()

    def _set_record_button_emphasis(self, emphasized: bool) -> None:
        self.record_button.setObjectName("RecordButton" if emphasized else "NextButton")
        self.record_button.style().unpolish(self.record_button)
        self.record_button.style().polish(self.record_button)

    @Slot()
    def _check_recording_disk(self) -> None:
        workflow = self._workflow
        if (
            not self._recording
            or not isinstance(workflow, PhysicalRecordingWorkflow)
            or self._processing
        ):
            return
        try:
            storage = workflow.storage_assessment()
        except RecordingWorkflowError as exc:
            self._disk_check_timer.stop()
            self._set_state(
                "error",
                f"Disk monitoring failed; GazeCut is preserving the recording. {exc}",
            )
            return
        if storage.critical:
            self._disk_check_timer.stop()
            self._set_state(
                "error",
                f"Only {storage.free_gib:.1f} GB remains. GazeCut is safely stopping "
                "and preserving the source master.",
            )
        elif storage.blocked:
            self._set_state(
                "waiting",
                f"REC · Low disk space: {storage.free_gib:.1f} GB remains. "
                "Recording will stop at 5 GB.",
            )

    @Slot()
    def _back_from_setup(self) -> None:
        if self._processing or self._recording:
            return
        if self._device_discovery_thread is not None and self._device_discovery_thread.is_alive():
            self._device_discovery_cancelled = True
            self.back_button.setVisible(self._session_mode != "idle")
            self._set_state(
                "waiting",
                "Cancelling the hardware scan · the current screen remains available",
            )
            return
        selection = self._pending_physical_selection
        if self._session_mode == "idle" or selection is None:
            self.back_button.hide()
            return
        if self._session_mode == "hardware_selected":
            self._cancel_to_device_selection()
            return
        self._prepare_selected_hardware(
            selection,
            automatic_preset=self._pending_automatic_preset,
        )
        if self._session_mode == "hardware_selected":
            self._set_state(
                "waiting",
                "Setup cancelled - pick a saved profile, set up new cameras, "
                "or go back to change hardware",
            )

    @Slot()
    def _cancel_to_device_selection(self) -> None:
        if self._executables is None or self._processing or self._recording:
            return
        self._hide_camera_working()
        self._device_check_timer.stop()
        self._device_start_timer.stop()
        self._calibration_timer.stop()
        self._calibration_start_timer.stop()
        self._stop_sync_guidance_timers()
        self._disk_check_timer.stop()
        self._calibration_preparation_cancel.set()
        self._profile_preparation_cancel.set()
        self._device_discovery_cancelled = True
        self._device_check_pending = False
        if self._controller is not None and self._session is not None:
            try:
                self._controller.stop()
            except PreviewProcessError:
                return
        if self._sync_collector is not None:
            self._sync_collector.clear()
        self._close_calibration_observer()
        self._close_physical_workflow()
        self._workflow = self._demo_workflow
        self._session = None
        self._physical_session = None
        self._calibration_session = None
        self._sync_session = None
        self._sync_collector = None
        self._session_mode = "idle"
        self._new_project_available = False
        self._device_check_continuation = None
        self.last_device_check = None
        self.last_calibration_status = None
        self.setup_help_button.hide()
        self.last_sync_measurement = None
        self._sync_skipped = False
        self._media_input_router = None
        self._adopt_phone_camera_provider(None)
        self._pending_physical_selection = None
        self._validated_physical_selection = None
        self._pending_automatic_preset = None
        self._device_check_start_resources = None
        self._show_standard_workspace()
        self.mode_badge.setText("Ready to set up")
        self.mode_badge.setAccessibleName("Ready to choose cameras")
        self.device_summary_label.setText(
            "Choose the cameras and microphone you want to use. "
            "GazeCut will show matching calibration profiles next."
        )
        self.output_label.setText(
            "Your footage stays private on this computer in your GazeCut folder."
        )
        self.output_label.show()
        self.device_button.setText("Choose cameras and microphone")
        self.device_button.setAccessibleName(
            "Choose the cameras and microphone for physical recording"
        )
        self.device_button.setEnabled(True)
        self.calibration_button.setText("Continue to calibration")
        self.calibration_button.setEnabled(False)
        self.calibration_button.show()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.idle_welcome_panel.show()
        self.profile_combo.clear()
        self.calibration_panel.hide()
        self.recording_setup_panel.hide()
        self.microphone_meter_panel.hide()
        self._set_recording_output_controls_enabled(False)
        self.sync_button.setEnabled(False)
        self.sync_skip_button.setEnabled(False)
        self.directing_preset_combo.setEnabled(False)
        self.record_button.setText("Start recording")
        self.record_button.setEnabled(self._workflow is not None)
        self.record_button.setToolTip("")
        self.action_button.setText("Stop preview")
        self.preview_canvas.set_selected_camera(None)
        self._refresh_physical_devices()

    @Slot()
    def _open_support(self, *, updates: bool = False, report_tab: bool = False) -> None:
        from gazecut.ui.support_dialog import SupportDialog

        assessment = self.last_device_check
        guidance = (
            device_check_guidance(assessment).explanation
            if assessment is not None
            else "No setup check has completed for this selection yet. Use Test my setup to "
            "select your cameras and microphone. If a device is missing, check its connection "
            "and system permissions. The setup guide explains each step. You can review a "
            "report or check for updates without starting a recording."
        )
        dialog = SupportDialog(
            diagnostic_report(self._pending_physical_selection, assessment), guidance, self
        )
        if updates:
            dialog.tabs.setCurrentIndex(2)
        elif report_tab:
            dialog.tabs.setCurrentIndex(1)
        dialog.exec()

    @Slot()
    def _open_licence(self) -> None:
        from gazecut.ui.licence_dialog import LicenceDialog

        LicenceDialog(self).exec()

    @Slot()
    def _open_demonstration(self) -> None:
        arguments = ["demo"] if getattr(sys, "frozen", False) else ["-m", "gazecut", "demo"]
        started, _pid = QProcess.startDetached(sys.executable, arguments)
        if not started:
            QMessageBox.warning(
                self, "GazeCut Demo", "The demonstration could not open. Please try again."
            )

    @Slot()
    def _handle_record_action(self) -> None:
        if self._processing or self._workflow is None:
            return
        if self._new_project_available:
            if isinstance(self._workflow, PhysicalRecordingWorkflow):
                if (
                    self._session_mode == "project_complete"
                    and not self.recording_setup_panel.isVisible()
                ):
                    self._show_repeat_recording_setup()
                else:
                    self._start_recording()
            else:
                self._refresh_physical_devices()
        elif self._recording:
            if self._recording_start_pending:
                self._go_back_from_recording_preparation()
            else:
                self._start_processing(render_only=False)
        elif self._retry_available:
            self._start_processing(render_only=True)
        else:
            self._start_recording()

    def _start_recording(self) -> None:
        if self._workflow is None or self._processing or self._recording:
            return
        physical = getattr(self._workflow, "recording_kind", "synthetic") == "physical"
        if physical and self._physical_sync_decision_pending():
            self._set_state(
                "waiting",
                "Complete guided A/V sync or explicitly choose Skip A/V sync before recording.",
            )
            return
        try:
            if physical and normalize_recording_name(self.recording_name_input.text()) is None:
                raise RecordingNameError("Enter a name for this video before recording.")
            self._workflow.configure_output(
                self._recording_output_root,
                self.recording_name_input.text(),
            )
        except (OSError, RecordingNameError, RecordingWorkflowError) as exc:
            self._set_state("error", f"Recording name or folder is not ready. {exc}")
            return
        if physical:
            assert isinstance(self._workflow, PhysicalRecordingWorkflow)
            presentation = self._workflow.presentation_enabled
            try:
                storage = self._workflow.storage_assessment()
            except RecordingWorkflowError as exc:
                self._set_state("error", f"Recording capacity could not be checked. {exc}")
                return
            if storage.blocked:
                self._set_state(
                    "error",
                    f"Physical recording is blocked: {storage.free_gib:.1f} GB free; "
                    "at least 10 GB is required.",
                )
                return
            if presentation or storage.warning:
                final_video_name = f"{self._workflow.recording_name}.mp4"
                opening_view_name = self.presentation_start_view_combo.currentText()
                recording_scope = (
                    f"The final video starts with {opening_view_name}. "
                    "GazeCut will record the selected display, cameras, and microphone. "
                    "Anything visible on that display, including notifications, is captured "
                    "locally even during Full camera."
                    if presentation
                    else "GazeCut will record the selected cameras and microphone. "
                    "Your screen will not be captured."
                )
                storage_note = (
                    f" Storage is running low with {storage.free_gib:.1f} GB free."
                    if storage.warning
                    else ""
                )
                confirmation = (
                    f'Start recording "{final_video_name}"? {recording_scope} '
                    "A recoverable source copy stays on this computer until you delete it."
                    f"{storage_note}"
                )
                if not self._recording_confirmation(confirmation):
                    self._set_state("live", "Physical recording was not started.")
                    return
            self.microphone_meter_panel.hide()
        output_root = getattr(self._workflow, "output_root", None)
        if isinstance(output_root, Path):
            try:
                remember_output_root(output_root)
            except (OSError, ValueError):
                logger.exception("Could not remember the recording output folder")
        if self._controller is not None and self._session is not None:
            self._controller.stop()
        try:
            recording_session = self._workflow.start_recording()
        except (
            OSError,
            PreviewProcessError,
            PhoneCameraError,
            RecordingNameError,
            RecordingWorkflowError,
            ScreenCaptureError,
        ) as exc:
            self._set_state("error", f"Recording could not start. {exc}")
            return

        session_folder = getattr(self._workflow, "session_folder", None)
        if isinstance(session_folder, Path):
            self.recording_folder_input.setText(str(session_folder))

        self._session = recording_session
        self._install_controller(
            recording_session,
            starting_message=(
                "Starting screen capture, physical cameras, and live picture-in-picture controls…"
                if physical
                and isinstance(self._workflow, PhysicalRecordingWorkflow)
                and self._workflow.presentation_enabled
                else "Starting the physical cameras and local source recording…"
                if physical
                else "Starting the synthetic source recording…"
            ),
            live_message=(
                "Recording cameras, microphone and the shared screen. "
                "Choose Finish and create video when you're done."
                if physical
                and isinstance(self._workflow, PhysicalRecordingWorkflow)
                and self._workflow.presentation_enabled
                else "Recording cameras and microphone. No screen captured. "
                "Choose Finish and create video when you're done."
                if physical
                else "REC · Synthetic source master is recording"
            ),
        )
        self._controller.monitor_started_session()
        self._recording = True
        self._recording_paused = False
        self._recording_start_pending = physical
        self._recording_microphone_check_started = False
        self._recording_countdown_remaining = None
        self._recording_countdown_timer.stop()
        preparation_text = "PREPARING CAMERAS" if self._recording_start_pending else None
        self.preview_canvas.set_recording_start_text(preparation_text)
        self.presentation_canvas.set_recording_start_text(preparation_text)
        self._new_project_available = False
        self._session_mode = "physical_recording" if physical else "synthetic_recording"
        self._retry_available = False
        self._show_recording_workspace()
        if physical:
            self._show_microphone_meter("checking the recording input · say a few words")
            self._show_camera_working(
                "Preparing your recording views",
                "GazeCut is opening every approved camera before the final cut begins.",
            )
        self._set_director_controls_ready(False)
        self.pause_button.setText("Pause final video")
        self.pause_button.setAccessibleName(
            "Pause the final video while the recoverable source continues recording"
        )
        self.pause_button.setEnabled(False)
        self.pause_button.show()
        self.record_button.setText(PREPARATION_GO_BACK_TEXT if physical else FINISH_RECORDING_TEXT)
        self.record_button.setAccessibleName(self.record_button.text())
        self.record_button.setToolTip(
            "Stops preparing and goes back to camera setup. The source is kept and no "
            "final video is created."
            if physical
            else "Stops capture, keeps the recovery source and creates your video."
        )
        self.action_button.setEnabled(False)
        self.device_button.setEnabled(False)
        self.calibration_button.setEnabled(False)
        self._set_recording_output_controls_enabled(False)
        if physical:
            assert isinstance(self._workflow, PhysicalRecordingWorkflow)
            self.mode_badge.setText(
                "PREPARING CAMERAS" if self._recording_start_pending else "STARTING RECORDING"
            )
            self.mode_badge.setAccessibleName(
                "GazeCut is preparing every approved input before the final video starts"
                if self._recording_start_pending
                else (
                    "Source recording is active while GazeCut waits for the first analyzed "
                    "camera frame"
                )
            )
            self.sync_button.setEnabled(False)
            self.sync_skip_button.setEnabled(False)
            self.directing_preset_combo.setEnabled(False)
            self._disk_check_timer.start()
            if self._recording_start_pending:
                self._set_state(
                    "waiting",
                    "Wait for the countdown before you begin. Say a few words to check "
                    "this recording's microphone. Preparation stays in the recovery source "
                    "and is left out of the final video.",
                )
        self.output_label.setText(f"Saving source master in {self._workflow.current_paths.root}")

    def _begin_recording_countdown(self) -> None:
        if (
            not self._recording
            or not self._recording_start_pending
            or self._recording_countdown_timer.isActive()
        ):
            return
        session = self._session
        if not self._recording_microphone_check_started:
            self._recording_microphone_check_started = True
            session.begin_microphone_check()
            self._show_microphone_meter("checking the recording input · say a few words")
        if not session.microphone_signal_confirmed:
            if self.mode_badge.text() == "CHECKING MICROPHONE":
                return
            self.preview_canvas.set_recording_start_text("SAY A FEW WORDS")
            self.presentation_canvas.set_recording_start_text("SAY A FEW WORDS")
            self.mode_badge.setText("CHECKING MICROPHONE")
            self.mode_badge.setAccessibleName("Waiting for sound from the recording microphone")
            self._set_state(
                "waiting",
                "Say a few words. The final video waits for this recording's microphone. "
                "If the meter stays quiet, stop and check or change the microphone. "
                "The source is kept.",
            )
            return
        self._log_recording_gate_outcome("confirmed")
        if self._recording_countdown_seconds == 0:
            self._finish_recording_countdown()
            return
        self._recording_countdown_remaining = self._recording_countdown_seconds
        self._show_recording_countdown_step()
        self._recording_countdown_timer.start()

    def _show_recording_countdown_step(self) -> None:
        remaining = self._recording_countdown_remaining
        if remaining is None or remaining <= 0:
            return
        text = str(remaining)
        self.preview_canvas.set_recording_start_text(text)
        self.presentation_canvas.set_recording_start_text(text)
        self.mode_badge.setText(f"REC STARTS IN {remaining}")
        self.mode_badge.setAccessibleName(
            f"Cameras are ready; final video recording starts in {remaining} seconds"
        )
        self.pause_button.setEnabled(False)
        self._set_director_controls_ready(False)
        self._refresh_program_controls()
        self._set_state(
            "waiting",
            f"Cameras and microphone ready · final video starts in {remaining}",
        )

    @Slot()
    def _advance_recording_countdown(self) -> None:
        remaining = self._recording_countdown_remaining
        if not self._recording or not self._recording_start_pending:
            self._clear_recording_start_ui()
            return
        if remaining is None:
            return
        remaining -= 1
        self._recording_countdown_remaining = remaining
        if remaining > 0:
            self._show_recording_countdown_step()
            return
        self._finish_recording_countdown()

    def _finish_recording_countdown(self) -> None:
        workflow = self._workflow
        if not self._recording or workflow is None:
            self._clear_recording_start_ui()
            return
        if not self._session.microphone_signal_confirmed:
            self._recording_countdown_timer.stop()
            self._recording_countdown_remaining = None
            self._recording_microphone_check_started = False
            self._begin_recording_countdown()
            return
        try:
            workflow.mark_final_video_start()
        except (OSError, RecordingWorkflowError, ValueError) as exc:
            self._clear_recording_start_ui()
            self._set_state("error", f"Final-video recording could not start. {exc}")
            return
        self._clear_recording_start_ui()
        self.record_button.setText(FINISH_RECORDING_TEXT)
        self.record_button.setAccessibleName(FINISH_RECORDING_TEXT)
        self.record_button.setToolTip(
            "Stops capture, keeps the recovery source and creates your video."
        )
        self._refresh_director_controls()
        self.mode_badge.setText("RECORDING")
        self.mode_badge.setAccessibleName("Final video recording is active")
        self.pause_button.setEnabled(not self._processing)
        self._refresh_program_controls()
        self._set_state(
            "live",
            "Recording now. Preparation and countdown are left out of the final video. "
            "Choose Finish and create video when you're done.",
        )

    def _clear_recording_start_ui(self) -> None:
        self._recording_countdown_timer.stop()
        self._recording_countdown_remaining = None
        self._recording_start_pending = False
        self._recording_microphone_check_started = False
        self.preview_canvas.set_recording_start_text(None)
        self.presentation_canvas.set_recording_start_text(None)

    def _log_recording_gate_outcome(self, outcome: str) -> None:
        """Record why the pre-recording microphone check ended, using counts and times only."""
        summary = getattr(self._session, "microphone_gate_summary", None)
        handling = getattr(self._session, "stderr_longest_handling_seconds", None)
        detail = "" if handling is None else f" longest_diagnostic_line_handling={handling:.2f}s"
        logger.info("Recording microphone check %s: %s%s", outcome, summary or "no summary", detail)

    def _go_back_from_recording_preparation(self) -> None:
        """Leave a stuck pre-recording check for camera setup, without a failure screen.

        The recovery source is kept and no video is created. The selected cameras and
        microphone stay selected, exactly as with the setup Back button. When the selection
        cannot be restored, the earlier stop-and-report behaviour applies.
        """
        selection = self._pending_physical_selection or self._validated_physical_selection
        if selection is None or self._workflow is None or not self._recording:
            self._cancel_recording_preparation()
            return
        self._log_recording_gate_outcome("left unconfirmed by Go back")
        if self._controller is not None:
            self._controller.pause_polling()
        self._disk_check_timer.stop()
        self._workflow.stop_recording()
        if self._presentation_capture_lost and self._workflow.presentation_enabled:
            self._workflow.configure_presentation(None, None, None)
        self._recording = False
        self._recording_paused = False
        self._clear_recording_start_ui()
        self.pause_button.hide()
        self.director_bar.hide()
        self._set_recording_output_controls_enabled(False)
        self._prepare_selected_hardware(selection, automatic_preset=self._pending_automatic_preset)
        if self._session_mode == "hardware_selected":
            self._set_state("waiting", PREPARATION_GO_BACK_STATUS)

    def _cancel_recording_preparation(
        self,
        message: str = (
            "Preparation stopped before the final video began. Check or change the "
            "microphone before starting another recording. Existing videos are kept."
        ),
    ) -> None:
        if self._workflow is None or not self._recording:
            return
        self._log_recording_gate_outcome("ended without confirmation")
        if self._controller is not None:
            self._controller.pause_polling()
        self._disk_check_timer.stop()
        self._workflow.stop_recording()
        if self._presentation_capture_lost and self._workflow.presentation_enabled:
            self._workflow.configure_presentation(None, None, None)
        self._recording = False
        self._processing_failed(
            message,
            preparation_cancelled=True,
        )

    @Slot()
    def _toggle_recording_pause(self) -> None:
        workflow = self._workflow
        if (
            not self._recording
            or workflow is None
            or self._processing
            or self._recording_start_pending
        ):
            return
        try:
            if self._recording_paused:
                interval = workflow.resume_recording()
                self._recording_paused = False
                if self._controller is not None:
                    self._controller.monitor_started_session()
                self.pause_button.setText("Pause final video")
                self.pause_button.setAccessibleName(
                    "Pause the final video while the recoverable source continues recording"
                )
                self._set_director_controls_ready(False)
                self.director_label.setText(
                    "Recording resumed · direction analysis will restart on the next frame."
                )
                self.mode_badge.setText("RESUMING FINAL VIDEO")
                self.mode_badge.setAccessibleName(
                    "Source recording is active while camera directing resumes"
                )
                self._refresh_program_controls()
                pause_seconds = (
                    (interval.end_ms - interval.start_ms) / 1000
                    if interval.end_ms is not None
                    else 0.0
                )
                self._set_state(
                    "live",
                    f"Recording resumed. {pause_seconds:.1f} paused seconds will be removed "
                    "from the final video. Choose Finish and create video when you're done.",
                )
            else:
                workflow.pause_recording()
                self._recording_paused = True
                if self._controller is not None:
                    self._controller.monitor_microphone_only()
                self.pause_button.setText("Resume final video")
                self.pause_button.setAccessibleName("Resume the final video and directing")
                self._set_director_controls_ready(False)
                self.director_label.setText(
                    "Final video paused · director controls resume with the recording."
                )
                self.mode_badge.setText("FINAL VIDEO PAUSED")
                self.mode_badge.setAccessibleName(
                    "Final video is paused; recoverable source recording continues"
                )
                self._refresh_program_controls()
                self._set_state(
                    "waiting",
                    "Paused time is left out of the final video. Cameras and microphone "
                    "keep recording into the recovery source. Resume final video or "
                    "Finish and create video.",
                )
        except (OSError, RecordingWorkflowError, ValueError) as exc:
            self._set_state("error", f"Recording pause could not change. {exc}")

    def _start_processing(
        self,
        *,
        render_only: bool,
        recovery_candidate: RecoveryCandidate | None = None,
    ) -> None:
        if self._workflow is None or self._processing:
            return
        if not render_only and self._recording_start_pending:
            self._cancel_recording_preparation()
            return
        self._clear_recording_start_ui()
        if self._controller is not None:
            if recovery_candidate is None:
                self._controller.pause_polling()
            else:
                try:
                    self._controller.stop()
                except PreviewProcessError as exc:
                    self._set_state("error", f"Preview cleanup failed before recovery. {exc}")
                    return
        self._disk_check_timer.stop()
        if not render_only:
            self._set_state("processing", "Finishing capture and keeping the recovery source…")
            self._workflow.stop_recording()
        self._active_recovery_candidate = recovery_candidate
        self._processing = True
        self._recording = False
        self._recording_paused = False
        self._show_processing_workspace()
        presentation_still_live = (
            isinstance(self._workflow, PhysicalRecordingWorkflow)
            and self._workflow.presentation_enabled
            and not self._presentation_capture_lost
        )
        self.mode_badge.setText(
            "CREATING VIDEO · SCREEN SHARING READY" if presentation_still_live else "CREATING VIDEO"
        )
        self.mode_badge.setAccessibleName(
            "Creating the final video; the approved display remains shared for another video"
            if presentation_still_live
            else "The recording has stopped and the final video is being created"
        )
        self.pause_button.setEnabled(False)
        self.pause_button.hide()
        self.director_bar.hide()
        self._set_director_controls_ready(False)
        self._retry_available = False
        self._cancel_render.clear()
        self.record_button.setEnabled(False)
        self.recovery_button.setEnabled(False)
        self.recovery_folder_button.setEnabled(False)
        self.recovery_dismiss_button.setEnabled(False)
        self.recovery_check_button.setEnabled(False)
        self.action_button.setEnabled(False)
        self.cancel_button.show()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self._set_state(
            "processing",
            "Creating your final video. Keep GazeCut open until it finishes. "
            "The recovery source is kept.",
        )

        def work() -> None:
            try:
                if recovery_candidate is not None:
                    result = self._recovery_renderer(
                        self._workflow,
                        recovery_candidate,
                        cancel_event=self._cancel_render,
                    )
                elif render_only:
                    rendered = self._workflow.render_current(cancel_event=self._cancel_render)
                    source = self._workflow.last_source
                    if source is None:
                        raise RecordingWorkflowError("The source result was unavailable.")
                    result = CompletedSession(source=source, render=rendered)
                else:
                    result = self._workflow.finish_and_render(cancel_event=self._cancel_render)
                self._workflow_signals.completed.emit(result)
            except Exception as exc:
                logger.exception("Recording workflow failed")
                self._workflow_signals.failed.emit(exc)

        self._processing_thread = threading.Thread(
            target=work,
            name="gazecut-render",
            daemon=False,
        )
        self._processing_thread.start()

    @Slot()
    def _cancel_processing(self) -> None:
        if not self._processing:
            return
        self._cancel_render.set()
        self.cancel_button.setEnabled(False)
        self._set_state(
            "processing",
            "Cancelling video creation. The recovery source will be kept.",
        )

    @Slot(object)
    def _processing_completed(self, result: CompletedSession) -> None:
        # The renderer validates media before returning. Recheck availability in
        # case the file disappeared before the queued UI completion arrived.
        if not _saved_video_available(Path(result.render.output_path)):
            self._processing_failed(
                "The finished file is missing, empty or inaccessible. Check the output "
                "folder and available storage, then retry video creation."
            )
            return
        active_physical_workflow = isinstance(self._workflow, PhysicalRecordingWorkflow)
        physical_result = active_physical_workflow or (
            self._active_recovery_candidate is not None
            and self._active_recovery_candidate.source_kind == "physical"
        )
        self._active_recovery_candidate = None
        self._processing = False
        self._processing_thread = None
        self._retry_available = False
        self._recovery_candidate = None
        self._recovery_folder = None
        self._recovery_session_root = None
        self.recovery_dialog.hide()
        self.cancel_button.hide()
        self.cancel_button.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.hide()
        self.recording_name_input.clear()
        self.pause_button.hide()
        self.record_button.setText("Record another take")
        self.record_button.setEnabled(True)
        saved_video_summary = self._remember_completed_video(result)
        self.output_label.setText(
            f"{saved_video_summary}\n"
            f"Final video: {result.render.output_path} (latest)\n"
            f"Source master retained: {result.source.paths.source_master}"
        )
        self._set_state(
            "live",
            (
                f"Physical final video created · {result.render.duration_seconds:.1f} seconds"
                if physical_result
                else f"Final video created · {result.render.duration_seconds:.1f} seconds"
            ),
        )
        logger.info(
            "Project completed source_kind=%s duration_seconds=%.3f",
            "physical" if physical_result else "synthetic",
            result.render.duration_seconds,
        )
        if physical_result and active_physical_workflow:
            self._show_completed_physical_project(reuse_setup=True)
        else:
            self._reset_to_idle_preview()
            if physical_result:
                self._show_completed_physical_project(reuse_setup=False)
        if self._close_after_processing:
            self._close_after_processing = False
            QTimer.singleShot(0, self.close)

    def _remember_completed_video(self, result: CompletedSession) -> str:
        """Retain every distinct final video completed while this window is open."""
        output_path = Path(result.render.output_path)
        try:
            selected_index = self._completed_videos.index(output_path)
        except ValueError:
            self._completed_videos.append(output_path)
            selected_index = len(self._completed_videos) - 1
            self.completed_videos_combo.addItem(
                (
                    f"Video {selected_index + 1} · {output_path.name} · "
                    f"{result.render.duration_seconds:.1f} s"
                ),
                str(output_path),
            )
        self.completed_videos_combo.setCurrentIndex(selected_index)
        count = len(self._completed_videos)
        if count == 1:
            summary = "1 video saved this session."
        else:
            summary = f"{count} separate videos saved this session."
        self.completed_videos_label.setText(summary)
        self.completed_videos_panel.show()
        self.open_completed_video_button.setEnabled(True)
        self._refresh_completed_video_selection()
        logger.info("Completed-video history updated count=%d", count)
        return summary

    @Slot()
    def _refresh_completed_video_selection(self) -> None:
        selected = self.completed_videos_combo.currentData()
        if not isinstance(selected, str) or not selected:
            return
        path = Path(selected)
        available = _saved_video_available(path)
        self.completed_videos_combo.setToolTip(str(path))
        self.completed_video_title.setText(
            "Your video is ready" if available else "Video unavailable"
        )
        self.completed_video_title.setAccessibleName(self.completed_video_title.text())
        self.completion_eyebrow.setText(
            "SAVED ON THIS COMPUTER" if available else "CHECK THE SAVED FILE"
        )
        self.completion_promise.setText(
            "Ready to review. Nothing has been uploaded."
            if available
            else "Recovery files are unchanged. Nothing has been uploaded."
        )
        if self._session_mode == "project_complete":
            self.mode_badge.setText("VIDEO SAVED" if available else "VIDEO UNAVAILABLE")
            self.mode_badge.setAccessibleName(
                "The selected video is saved locally" if available else "Check the selected video"
            )
        self.completion_description.setText(
            "Open your video to check the picture, sound and camera changes before uploading. "
            "Open folder shows where the selected video is saved."
            if available
            else "File missing, empty or inaccessible. Choose Open folder or reconnect "
            "its drive, then try Open video again."
        )
        self._refresh_completion_text_heights()
        # Leave Open video available so a restored file can be retried immediately.
        self.play_completed_video_button.setEnabled(True)
        self.publishing_files_button.setEnabled(True)
        self.describe_button.setEnabled(available and not getattr(self, "_describe_pending", False))

    def _refresh_completion_text_heights(self) -> None:
        # This card has a fixed width. Reserve wrapped text height when its
        # status changes, even if the outer layout retains an earlier size hint.
        margins = self.completion_controls.layout().contentsMargins()
        text_width = (
            self.completion_controls.contentsRect().width() - margins.left() - margins.right()
        )
        for label in (
            self.completion_promise,
            self.completion_description,
            self.ai_connection_status_label,
            self.completion_extras_label,
        ):
            label.ensurePolished()
            label.setMinimumHeight(max(0, label.heightForWidth(text_width)))
        layout = self.completion_controls.layout()
        layout.invalidate()
        self.completion_controls.setMinimumHeight(layout.minimumSize().height())

    @Slot()
    def _open_completed_video(self) -> None:
        selected_path = self.completed_videos_combo.currentData()
        if not isinstance(selected_path, str) or not selected_path:
            return
        video_path = Path(selected_path)
        self._refresh_completed_video_selection()
        if not _saved_video_available(video_path):
            self.mode_badge.setText("VIDEO UNAVAILABLE")
            self.mode_badge.setAccessibleName("The selected video cannot be opened")
            self._set_state("error", f"Check the saved video and its drive: {video_path}")
            return
        if not self._video_opener(video_path):
            self._set_state(
                "error",
                "The default video player could not open the selected video. "
                "Choose Open folder and open it with a compatible player. "
                "Your saved video has not been changed.",
            )
        else:
            self.mode_badge.setText("VIDEO SAVED")
            self.mode_badge.setAccessibleName("The selected video is saved locally")
            self._set_state("live", "Video sent to your player. Review it before uploading.")

    @Slot()
    def _open_completed_video_folder(self) -> None:
        selected_path = self.completed_videos_combo.currentData()
        if not isinstance(selected_path, str) or not selected_path:
            return
        video_folder = Path(selected_path).parent
        if not self._folder_opener(video_folder):
            self._set_state(
                "error",
                "The file manager could not open the selected video folder. "
                f"Open this location manually or reconnect its drive: {video_folder}. "
                "Your saved video has not been changed.",
            )

    @Slot()
    def _open_publishing_files(self) -> None:
        from gazecut.ui.publishing_dialog import PublishingDialog

        selected_path = self.completed_videos_combo.currentData()
        if isinstance(selected_path, str) and selected_path:
            PublishingDialog(Path(selected_path), self).exec()

    @Slot()
    def _refresh_ai_connection_status(self) -> None:
        from gazecut.subscriptions import SUBSCRIPTION_ROUTES

        if self._ai_connection_closed:
            return
        self._ai_connection_request += 1
        request = self._ai_connection_request
        try:
            selected = self._description_session_settings or load_settings().settings
        except Exception:
            self._show_ai_connection_status("", "unavailable")
            return
        preset = selected.llm_preset or "auto"
        if preset not in SUBSCRIPTION_ROUTES:
            self._show_ai_connection_status(preset, "selected")
            return
        self._show_ai_connection_status(preset, "checking")
        signals = self._ai_connection_signals

        def check() -> None:
            from gazecut.subscriptions import subscription_connected

            try:
                state = "connected" if subscription_connected(preset) else "signed_out"
            except Exception:
                state = "unavailable"
            # The provider-owned status command is bounded to ten seconds. A
            # closed window may already have destroyed its Qt signal receiver.
            with suppress(RuntimeError):
                signals.checked.emit(request, preset, state)

        self._ai_connection_thread = threading.Thread(
            target=check, name="gazecut-ai-login-status", daemon=True
        )
        self._ai_connection_thread.start()

    @Slot(int, str, str)
    def _ai_connection_checked(self, request: int, preset: str, state: str) -> None:
        if not self._ai_connection_closed and request == self._ai_connection_request:
            self._show_ai_connection_status(preset, state)

    def _show_ai_connection_status(self, preset: str, state: str) -> None:
        from gazecut.subscriptions import SUBSCRIPTION_ROUTES

        service = SUBSCRIPTION_ROUTES.get(preset, ("AI",))[0].removesuffix(" subscription")
        detail = "Choose an AI connection for descriptions and titles."
        button = "Connect AI…"
        summary = "AI for descriptions: not connected."
        if state == "checking":
            button = f"Checking {service}…"
            summary = f"{service} subscription: checking saved sign-in…"
            detail = "Checking login only. No transcript text is being sent."
        elif state == "connected":
            button = f"{service} connected…"
            checked = datetime.now().strftime("%I:%M %p").lstrip("0")
            summary = f"{service} subscription connected · login checked {checked}."
            detail = (
                "Your saved subscription login was checked. Service availability is checked "
                "when you generate. Open to check or change AI."
            )
        elif state == "signed_out":
            button = f"Sign in to {service}…"
            summary = f"{service} subscription: sign-in needed."
            detail = "Open AI connection to sign in again. Your video and transcript are kept."
        elif state == "unavailable":
            button = "Check AI connection…"
            summary = f"{service} connection could not be verified."
            detail = (
                "Open AI connection to check setup or retry. Your video and transcript are kept."
            )
        elif preset == "none":
            summary = "AI descriptions are turned off."
        elif preset == "ollama":
            button = "Local AI selected…"
            summary = "Local AI selected for descriptions · availability not checked."
        elif preset not in ("auto", "none"):
            button = "API AI selected…"
            summary = "API connection selected for descriptions · availability not checked."
        for control in (self.header_llm_settings_button, self.llm_settings_button):
            control.setText(button)
            control.setToolTip(summary + "\n" + detail)
            control.setAccessibleName(summary + " Open AI connection settings.")
        self.ai_connection_status_label.setText(summary)
        self.ai_connection_status_label.setToolTip(detail)
        self.ai_connection_status_label.setStyleSheet(
            "color: #83e2b7; font-weight: 600;"
            if state == "connected"
            else "color: #ffd38a;"
            if state in ("signed_out", "unavailable")
            else ""
        )
        self._refresh_completion_text_heights()

    @Slot()
    def _open_llm_settings(self) -> None:
        from gazecut.ui.llm_settings_dialog import LLMSettingsDialog

        dlg = LLMSettingsDialog(parent=self, session_settings=self._description_session_settings)
        accepted = dlg.exec()
        if accepted or dlg.session_cleared:
            self._description_session_settings = dlg.session_settings
        self._refresh_ai_connection_status()

    def _generate_description(self) -> None:
        if getattr(self, "_describe_pending", False):
            return
        if self._describe_thread is not None and self._describe_thread.is_alive():
            return
        selected_path = self.completed_videos_combo.currentData()
        if not isinstance(selected_path, str) or not selected_path:
            return
        mp4_path = Path(selected_path)
        if not _saved_video_available(mp4_path):
            self._refresh_completed_video_selection()
            self._set_state("error", f"Check the saved video and its drive: {mp4_path}")
            return
        self._describe_pending = True
        self.describe_button.setEnabled(False)
        from gazecut.ui.transcription_options_dialog import choose_transcription_options

        speech_options = choose_transcription_options(mp4_path, self)
        if speech_options is None:
            self._describe_pending = False
            self._refresh_completed_video_selection()
            return

        self.describe_button.setText("Converting speech to text…")
        self.completion_extras_label.setText(
            "Speech-to-text runs on this computer, separate from your AI subscription. "
            "No transcript text is being sent. Review it before using AI for descriptions "
            "and titles."
        )
        self._refresh_ai_connection_status()
        signals = self._describe_signals

        def work() -> None:
            from gazecut.describe import DescribeError
            from gazecut.publishing_review import open_review

            stage = "review"

            def progress(message: str) -> None:
                nonlocal stage
                stage = {
                    "Extracting audio…": "audio_extraction",
                    "Checking local transcription…": "runtime_check",
                    "Preparing local transcription model…": "model_load",
                    "Transcribing locally…": "transcription",
                }.get(message, "review")
                signals.progress.emit(message)

            try:
                result = open_review(mp4_path, progress=progress, speech_options=speech_options)
                signals.completed.emit(result)
            except Exception as exc:
                logger.warning(
                    "Local transcript preparation failed stage=%s error=%s cause=%s",
                    stage,
                    type(exc).__name__,
                    type(exc.__cause__).__name__ if exc.__cause__ is not None else "none",
                )
                signals.failed.emit(
                    str(exc)
                    if isinstance(exc, DescribeError)
                    else "Could not prepare this video's local transcript. "
                    "Your saved video can still be played or uploaded. "
                    "Open Help > Help and diagnostic report for support. "
                    "Your video has not been changed."
                )

        self._describe_thread = threading.Thread(target=work, name="gazecut-describe", daemon=True)
        self._describe_thread.start()

    @Slot(str)
    def _description_progress(self, message: str) -> None:
        self.describe_button.setText(
            {
                "Transcribing locally…": "Converting speech to text…",
                "Preparing local transcription model…": "Preparing speech recognition…",
                "Checking local transcription…": "Checking speech recognition…",
            }.get(message, message)
        )

    @Slot(object)
    def _description_completed(self, result: object) -> None:
        from gazecut.ui.describe_dialog import DescribeDialog

        self._describe_pending = False
        self.describe_button.setText("Prepare for YouTube…")
        self.completion_extras_label.setText(
            "Transcript ready. Prepare for YouTube reopens your review. "
            "Your selected AI writes descriptions and titles only after you choose to send text."
        )
        self._refresh_completed_video_selection()
        dlg = DescribeDialog(
            result, parent=self, session_settings=self._description_session_settings
        )  # type: ignore[arg-type]
        dlg.exec()
        self._description_session_settings = dlg.session_settings
        self._refresh_ai_connection_status()

    @Slot(str)
    def _description_failed(self, message: str) -> None:
        self._describe_pending = False
        self.describe_button.setText("Prepare for YouTube…")
        self.completion_extras_label.setText(message)
        self._refresh_completed_video_selection()
        QMessageBox.critical(self, "Transcript unavailable", message)

    @Slot()
    def _show_repeat_recording_setup(self) -> None:
        workflow = self._workflow
        if (
            self._recording
            or self._processing
            or self._session_mode != "project_complete"
            or not isinstance(workflow, PhysicalRecordingWorkflow)
        ):
            return
        self.mode_badge.setText("READY TO FILM")
        self.mode_badge.setAccessibleName("Ready to record another video with the current setup")
        self.header_llm_settings_button.show()
        self._set_sync_stage("READY TO FILM", "ready")
        self.sync_stage_label.setAccessibleName("Record another video in this session")
        self.sync_status_label.setText(
            "Keep the same camera positions and filming seat to reuse this setup. "
            "Use the suggested name or rename it; earlier videos stay saved. "
            "If equipment moved, choose Change cameras or microphone."
        )
        self.completed_videos_panel.hide()
        self.recording_workspace.show()
        self._show_active_preview()
        if workflow.presentation_enabled:
            self._screen_preview_timer.start()
            self._refresh_screen_preview()
        self.recording_setup_panel.show()
        self._set_recording_details_visible(True)
        self.advanced_recording_button.show()
        self.advanced_recording_button.setChecked(False)
        self.directing_preset_row.hide()
        self.sync_correction_panel.hide()
        self.sync_progress.hide()
        self.sync_button.hide()
        self.sync_skip_button.hide()
        self.presentation_options_row.setVisible(workflow.presentation_enabled)
        self.presentation_status_label.setVisible(workflow.presentation_enabled)
        self._set_record_button_emphasis(True)
        self.record_button.show()
        self.new_session_button.setText("Start in a new folder")
        self.new_session_button.setVisible(True)
        self.new_session_button.setEnabled(True)
        self.recording_name_input.clear()
        self._set_recording_output_controls_enabled(True)
        self._recording_name_changed(self.recording_name_input.text())
        self.device_button.setText("Change cameras or microphone")
        self.device_button.setAccessibleName("Change equipment or teach the camera views again")
        self.device_button.setEnabled(self._executables is not None)
        self.device_button.show()
        self.device_bar.show()
        self._set_state("live", "Ready for another video. Earlier videos stay saved.")
        self.record_button.setFocus(Qt.FocusReason.OtherFocusReason)

    @Slot()
    def _start_new_session(self) -> None:
        workflow = self._workflow
        if (
            self._recording
            or self._processing
            or self._session_mode != "project_complete"
            or not isinstance(workflow, PhysicalRecordingWorkflow)
        ):
            return
        try:
            workflow.begin_new_session()
        except RecordingWorkflowError as exc:
            self._set_state("error", f"A new session could not start. {exc}")
            return
        logger.info(
            "New physical session prepared presentation=%s initial_view=%s",
            workflow.presentation_enabled,
            (
                workflow.presentation_start_view.value
                if workflow.presentation_enabled
                else "camera-only"
            ),
        )

        self._completed_videos.clear()
        self.completed_videos_combo.clear()
        self.completed_videos_label.setText("No videos saved in this session yet.")
        self.play_completed_video_button.setEnabled(False)
        self.open_completed_video_button.setEnabled(False)
        self.completed_videos_panel.hide()
        self.recording_name_input.clear()
        self._new_project_available = False
        self._session_mode = "calibration_ready"
        self.mode_badge.setText("READY TO FILM")
        self.mode_badge.setAccessibleName("A new physical recording session is ready")
        self.device_summary_label.setText(
            "New session ready · the same cameras, microphone, calibration, and automatic "
            "timing remain active."
        )
        self._set_sync_stage("READY TO FILM", "ready")
        self.sync_stage_label.setAccessibleName("New recording session is ready")
        self.sync_status_label.setText(
            "Ready to film in a new session. Use the safe name below or rename the video."
        )
        self.record_button.setText(CAMERA_ONLY_START_TEXT)
        self.record_button.setAccessibleName(
            "Start a confirmed camera and microphone recording without screen capture"
        )
        self.record_button.setToolTip("")
        self.directing_preset_combo.setEnabled(True)
        self._set_recording_output_controls_enabled(True)
        self._refresh_camera_timing_controls()
        self._show_timing_workspace()
        self._refresh_recording_setup_presentation()
        self._recording_name_changed(self.recording_name_input.text())
        self._set_state(
            "live",
            "New session ready · previous videos remain safely saved in their completed "
            "session folder",
        )

    @Slot(object)
    def _processing_failed(self, error: object, *, preparation_cancelled: bool = False) -> None:
        from gazecut.media.renderer import RecordingAudioError

        audio_failure = isinstance(error, RecordingAudioError) or preparation_cancelled
        message = str(error)
        self._processing = False
        self._processing_thread = None
        self.cancel_button.hide()
        self.cancel_button.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        self.pause_button.hide()
        candidate = self._active_recovery_candidate
        self._active_recovery_candidate = None
        if candidate is not None:
            self._retry_available = False
            self._reset_to_idle_preview()
            self.record_button.hide()
            self.recovery_title.setText(
                "Video creation cancelled" if self._cancel_render.is_set() else "Video not created"
            )
            self.recovery_label.setText(
                message
                if audio_failure
                else "Your saved recording is kept. You can try creating the video again. "
                "If files have moved or changed, choose Check again. "
                "Finish any other work using this recording first."
            )
            for button in (
                self.recovery_button,
                self.recovery_folder_button,
                self.recovery_check_button,
                self.recovery_dismiss_button,
            ):
                button.setEnabled(True)
            if audio_failure:
                self.recovery_button.setEnabled(False)
            self._set_recovery_details(message)
            self._set_state(
                "waiting", "Your saved recording is kept. Review it or start a new video."
            )
            self._open_recovery_review()
            if self._close_after_processing:
                self._close_after_processing = False
                QTimer.singleShot(0, self.close)
            return
        self._retry_available = (
            not audio_failure
            and self._workflow is not None
            and self._workflow.last_source is not None
        )
        self.record_button.setText(
            "Retry video creation" if self._retry_available else "Start a new recording"
        )
        self.record_button.setAccessibleName(self.record_button.text())
        self.record_button.setEnabled(True)
        source_retention = "No usable source video was created; diagnostic files were preserved."
        workflow = self._workflow
        paths = getattr(workflow, "current_paths", None)
        source_master = getattr(paths, "source_master", None)
        try:
            if (
                isinstance(source_master, Path)
                and source_master.is_file()
                and source_master.stat().st_size > 0
            ):
                source_retention = "The captured source was preserved for recovery."
        except OSError:
            pass
        if self._retry_available:
            source_retention = "The recovery source is kept. Choose Retry video creation."
        self._set_state(
            "error",
            f"Final video was not created. {source_retention} {message}",
        )
        self._reset_to_idle_preview()
        self.mode_badge.setText("VIDEO NOT CREATED")
        self.mode_badge.setAccessibleName("No finished video was created")
        self.idle_welcome_panel.hide()
        self.creation_failure_help.setText(
            message
            if audio_failure
            else f"{source_retention} Keep the session folder intact. "
            "Check available storage and folder access before trying again."
        )
        self.creation_failure_panel.show()
        self.record_button.show()
        self.record_button.setFocus(Qt.FocusReason.OtherFocusReason)
        if self._close_after_processing:
            self._close_after_processing = False
            QTimer.singleShot(0, self.close)

    def _reset_to_idle_preview(self) -> None:
        if self._workflow is None:
            return
        self._clear_recording_start_ui()
        self._new_project_available = False
        self._session = SyntheticPreviewSession(self._workflow.executables)
        self._physical_session = None
        self._session_mode = "idle"
        self._install_controller(self._session)
        self._show_standard_workspace()
        self.mode_badge.setText("Ready to set up")
        self.mode_badge.setAccessibleName("Ready to choose cameras")
        self.device_summary_label.setText(
            "Choose the cameras and microphone you want to use. "
            "GazeCut will show matching calibration profiles next."
        )
        self.device_button.setText("Choose cameras and microphone")
        self.device_button.setAccessibleName(
            "Choose the cameras and microphone for physical recording"
        )
        self.device_button.setEnabled(self._executables is not None)
        self.recording_setup_panel.hide()
        self.microphone_meter_panel.hide()
        self.director_bar.hide()
        self.pause_button.hide()
        self._recording_paused = False
        self._set_recording_output_controls_enabled(False)
        self.action_button.setText("Resume preview")
        self.action_button.setEnabled(True)
        self.preview_canvas.set_selected_camera(None)
        self.idle_welcome_panel.show()

    def _show_completed_physical_project(self, *, reuse_setup: bool) -> None:
        """Leave a finalized physical project and offer a clean next-video path."""
        self._new_project_available = True
        self._session_mode = "project_complete"
        self.mode_badge.setText("VIDEO SAVED")
        self.mode_badge.setAccessibleName("The physical recording was saved")
        if reuse_setup:
            self.device_summary_label.setText(
                "This video is safely finalized. The same cameras, microphone, calibration, "
                "and automatic timing remain ready for the next video."
            )
        else:
            self.device_summary_label.setText(
                "This recovered video is safely finalized. Choose a recording setup before "
                "creating another video."
            )
        self.calibration_button.hide()
        self.camera_setup_panel.hide()
        self.profile_panel.hide()
        self.first_setup_panel.hide()
        self.calibration_panel.hide()
        self.microphone_meter_panel.hide()
        if reuse_setup:
            self.device_button.hide()
            if self._workflow.presentation_enabled and not self._presentation_capture_lost:
                self._refresh_screen_preview()
            if self._presentation_capture_lost and self._workflow.presentation_enabled:
                self._reject_presentation(
                    "Screen sharing stopped during the recording. Choose Screen + camera "
                    "again and approve a display before recording another video."
                )
            elif self._workflow.presentation_enabled:
                source = self._workflow.screen_capture_source
                display = source.label if source is not None else "Selected display"
                self.presentation_status_label.setObjectName("StatusLive")
                self.presentation_status_label.setText(
                    f"{display} sharing remains live for the next video. Choose Camera only "
                    "to stop sharing, or keep picture-in-picture enabled to reuse it."
                )
                self.presentation_status_label.style().unpolish(self.presentation_status_label)
                self.presentation_status_label.style().polish(self.presentation_status_label)
                self.presentation_status_label.show()
                self.mode_badge.setAccessibleName(
                    "The physical recording was saved and screen sharing remains ready for "
                    "another video"
                )
        else:
            self.recording_setup_panel.hide()
            self._set_recording_output_controls_enabled(False)
            self.device_button.setText("Choose cameras and microphone")
            self.device_button.setAccessibleName(
                "Choose cameras and a microphone for a new physical recording project"
            )
            self.device_button.setEnabled(self._executables is not None)
            self.device_button.show()
        self.action_button.setText("Project finalized")
        self.action_button.setEnabled(False)
        self._set_record_button_emphasis(False)
        self.record_button.setText(
            "Record another video" if reuse_setup else "Choose recording setup"
        )
        self.record_button.setAccessibleName(
            "Create a separate physical video with the current locked setup"
            if reuse_setup
            else "Choose a physical recording setup for another video"
        )
        self.record_button.setToolTip(
            "The completed video and source stay saved; this starts a separate recording."
            if reuse_setup
            else "The completed video and source stay saved while a new setup is selected."
        )
        self.record_button.setEnabled(self._executables is not None)
        self.frame_stats_label.setText(
            "Video saved · current setup ready for another recording"
            if reuse_setup
            else "Video saved · ready for a new setup"
        )
        self.preview_canvas.clear_image()
        self._show_completed_workspace(reuse_setup=reuse_setup)

    @Slot()
    def _toggle_director_mode(self) -> None:
        if (
            not self._recording
            or self._recording_paused
            or self._workflow is None
            or not self.mode_button.isEnabled()
        ):
            return
        status = self._workflow.director_status
        if status is None:
            return
        try:
            self._workflow.set_director_auto(not status.auto_enabled)
        except RecordingWorkflowError as exc:
            self._set_state("error", f"Director mode could not change. {exc}")
            return
        self._refresh_director_controls()

    def _manual_cut(self, camera_id: str) -> None:
        button = self.camera_buttons.get(camera_id)
        if (
            not self._recording
            or self._recording_paused
            or self._workflow is None
            or button is None
            or not button.isEnabled()
        ):
            return
        try:
            self._workflow.manual_cut(camera_id)
        except (OSError, RecordingWorkflowError, ValueError) as exc:
            self._set_state("error", f"Camera cut could not be saved. {exc}")
            return
        self._refresh_director_controls()

    def _refresh_director_controls(self) -> None:
        if self._workflow is None:
            return
        if self._recording_start_pending:
            self._set_director_controls_ready(False)
            self.director_label.setText(
                "Director controls unlock when the recording countdown finishes."
            )
            return
        if self._recording_paused:
            self._set_director_controls_ready(False)
            self.director_label.setText(
                "Final video paused · director controls resume with the recording."
            )
            return
        status = self._workflow.director_status
        if status is None:
            return
        self._set_director_controls_ready(self._recording)
        self.mode_button.setText("Lock camera" if status.auto_enabled else "Resume automatic")
        self.mode_button.setAccessibleName(
            "Lock automatic camera directing"
            if status.auto_enabled
            else "Resume automatic camera directing"
        )
        self.preview_canvas.set_selected_camera(status.current_camera_id)
        self.presentation_canvas.set_selected_camera(status.current_camera_id)
        mode = "Automatic camera changes" if status.auto_enabled else "Camera locked"
        current = _camera_label(status.current_camera_id)
        pending = _director_activity_text(status)
        self.director_label.setText(f"{mode} · {current} live. {pending}")
        self._refresh_program_controls()

    def _set_director_controls_ready(self, ready: bool) -> None:
        self.mode_button.setEnabled(ready)
        # Let Space and number keys work normally during setup.
        for shortcut in self._shortcuts:
            shortcut.setEnabled(ready)
        active_camera_ids = {"camera_1", "camera_2", "camera_3"}
        if isinstance(self._workflow, PhysicalRecordingWorkflow):
            active_camera_ids = {camera.camera_id for camera in self._workflow.setup.cameras}
        for camera_id, button in self.camera_buttons.items():
            button.setEnabled(ready and camera_id in active_camera_ids)
            button.setToolTip(
                f"Press {camera_id.removeprefix('camera_')} to switch now. "
                "Use Lock camera to keep that view."
                if camera_id in active_camera_ids
                else "This camera is not part of the current setup."
            )
        if not ready:
            self.director_label.setText(
                "Director controls unlock when the first recording frame arrives."
            )

    def _install_director_shortcuts(self) -> None:
        shortcut_actions = {
            "Space": self._toggle_director_mode,
            "1": lambda: self._manual_cut("camera_1"),
            "2": lambda: self._manual_cut("camera_2"),
            "3": lambda: self._manual_cut("camera_3"),
            "4": lambda: self._manual_cut("camera_4"),
        }
        for key, action in shortcut_actions.items():
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(action)
            self._shortcuts.append(shortcut)

    def _install_controller(
        self,
        session: PreviewSession,
        *,
        starting_message: str = "",
        live_message: str = "",
    ) -> None:
        if self._controller is not None:
            self._controller.pause_polling()
            self._controller.deleteLater()
        # The +2 s keeps the device-check first-frame timer (which carries the
        # phone-specific guidance and cancels the check) firing first; outside
        # a device check this watchdog is the only pre-first-frame timeout.
        self._controller = PreviewController(
            session,
            self,
            starting_message=starting_message,
            live_message=live_message,
            startup_timeout_seconds=(self._first_frame_timeout_ms() + 2000) / 1000,
        )
        self._controller.frame_ready.connect(self._display_frame)
        self._controller.state_changed.connect(self._set_state)
        self._controller.frame_stats_changed.connect(self.frame_stats_label.setText)
        self._controller.microphone_level_changed.connect(self._update_microphone_meter)

    @Slot(str, str)
    def _set_state(self, state: str, message: str) -> None:
        preparation_failed = state == "error" and self._recording_start_pending
        if state == "error":
            self._hide_camera_working()
        if state == "live" and self._recording_start_pending:
            state = "waiting"
            remaining = self._recording_countdown_remaining
            if remaining is not None:
                message = f"Cameras and microphone ready · final video starts in {remaining}"
            elif self._recording_microphone_check_started:
                message = (
                    "Say a few words to check this recording's microphone. "
                    "The final video has not started."
                )
            else:
                message = "Preparing every approved camera and microphone…"
        if state == "error" and self._recording_start_pending:
            self._clear_recording_start_ui()
        if state == "error" and self._recording and self._session is not None:
            screen_failure = getattr(self._session, "screen_failure_message", None)
            if callable(screen_failure):
                attributed_message = screen_failure()
                if attributed_message is not None:
                    message = attributed_message
        object_name = {
            "live": "StatusLive",
            "waiting": "StatusWaiting",
            "error": "StatusError",
            "processing": "StatusProcessing",
        }.get(state, "StatusWaiting")
        self.status_label.setObjectName(object_name)
        self.status_label.setWordWrap(
            state == "error"
            or self._recording
            or self._processing
            or self._session_mode == "project_complete"
            or self._session_mode in {"idle", "hardware_selected"}
        )
        self.status_label.setText(message)
        self.status_bar.setVisible(
            bool(message) or self._session_mode not in {"idle", "hardware_selected"}
        )
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        logger.info("Preview state changed: %s", state)
        if state == "error" and self._recording:
            self.pause_button.setEnabled(False)
            self._set_director_controls_ready(False)
            if isinstance(self._workflow, PhysicalRecordingWorkflow) and not self._processing:
                self._disk_check_timer.stop()
                if preparation_failed:
                    QTimer.singleShot(
                        0, lambda detail=message: self._cancel_recording_preparation(detail)
                    )
                else:
                    QTimer.singleShot(0, lambda: self._start_processing(render_only=False))
        if state == "error" and self._session is not None and not self._session.is_running:
            self.action_button.setText(
                "Restart cameras" if self._session_mode == "physical" else "Restart preview"
            )
        if state == "error" and self._session_mode == "calibration":
            QTimer.singleShot(
                0,
                lambda detail=message: self._abort_calibration_after_error(detail),
            )
        if state == "error" and self._session_mode == "physical_sync":
            QTimer.singleShot(
                0,
                lambda detail=message: self._abort_sync_after_error(detail),
            )
        if state == "error" and self._session_mode == "physical" and self._device_check_pending:
            self._device_check_timer.stop()
            if self._device_check_started_at is None:
                self._device_check_started_at = time.monotonic()
                self._device_check_start_frames = 0
            QTimer.singleShot(0, self._finish_physical_check)

    def _build_step_strip(self) -> QFrame:
        strip = QFrame()
        strip.setObjectName("StepStrip")
        layout = QHBoxLayout(strip)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(0)
        layout.addStretch()
        self._step_dots: list[QLabel] = []
        self._step_labels: list[QLabel] = []
        for i, name in enumerate(("Cameras", "Calibrate", "Record")):
            if i > 0:
                connector = QFrame()
                connector.setObjectName("StepConnector")
                connector.setFixedWidth(48)
                connector.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                layout.addWidget(connector, 0, Qt.AlignmentFlag.AlignVCenter)
            node = QWidget()
            node_layout = QVBoxLayout(node)
            node_layout.setSpacing(4)
            node_layout.setContentsMargins(8, 0, 8, 0)
            node_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            dot = QLabel(str(i + 1))
            dot.setObjectName("StepDot")
            dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
            dot.setProperty("stepState", "pending")
            lbl = QLabel(name)
            lbl.setObjectName("StepLabel")
            lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            lbl.setProperty("stepState", "pending")
            node_layout.addWidget(dot, 0, Qt.AlignmentFlag.AlignHCenter)
            node_layout.addWidget(lbl, 0, Qt.AlignmentFlag.AlignHCenter)
            self._step_dots.append(dot)
            self._step_labels.append(lbl)
            layout.addWidget(node)
        layout.addStretch()
        return strip

    def _update_step_strip(self, active_step: int) -> None:
        for i, (dot, lbl) in enumerate(zip(self._step_dots, self._step_labels, strict=True)):
            step_num = i + 1
            if step_num < active_step:
                state = "done"
            elif step_num == active_step:
                state = "active"
            else:
                state = "pending"
            for widget in (dot, lbl):
                widget.setProperty("stepState", state)
                widget.style().unpolish(widget)
                widget.style().polish(widget)

    def _build_layout(self) -> None:
        central = QWidget()
        page = QVBoxLayout(central)
        page.setContentsMargins(18, 16, 18, 16)
        page.setSpacing(12)

        self.header = QFrame()
        self.header.setObjectName("Header")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(18, 8, 18, 8)

        title_stack = QVBoxLayout()
        title = QLabel("GazeCut")
        title.setObjectName("Title")
        self.header_subtitle = QLabel(
            "by Guided AI Labs · Your camera crew for clearer, more dynamic content"
        )
        self.header_subtitle.setObjectName("Subtitle")
        title_stack.addWidget(title)
        title_stack.addWidget(self.header_subtitle)
        header_layout.addWidget(self.back_button)
        header_layout.addLayout(title_stack)
        header_layout.addStretch()
        header_layout.addWidget(self.header_llm_settings_button)
        self.director_controls_button = QPushButton("Camera controls")
        self.director_controls_button.setCheckable(True)
        self.director_controls_button.setToolTip(
            "Show manual camera controls. Press 1-4 to switch or Space to lock and resume."
        )
        self.director_controls_button.hide()
        header_layout.addWidget(self.director_controls_button)

        self.mode_badge = QLabel("Ready to set up")
        self.mode_badge.setObjectName("SessionStatus")
        self.mode_badge.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.mode_badge.setAccessibleName("Ready to choose cameras")
        header_layout.addWidget(self.mode_badge)

        self.device_bar = QFrame()
        self.device_bar.setObjectName("DeviceBar")
        device_layout = QHBoxLayout(self.device_bar)
        device_layout.setContentsMargins(18, 12, 18, 12)
        device_layout.addWidget(self.device_summary_label, 1)
        device_layout.addWidget(self.setup_help_button)
        device_layout.addWidget(self.calibration_button)
        device_layout.addWidget(self.device_button)

        self.status_bar = QFrame()
        self.status_bar.setObjectName("StatusBar")
        self.status_bar.hide()
        status_layout = QHBoxLayout(self.status_bar)
        status_layout.setContentsMargins(18, 12, 18, 12)
        status_layout.addWidget(self.status_label, 1)
        status_layout.addWidget(self.frame_stats_label)
        status_layout.addWidget(self.progress_bar)
        status_layout.addWidget(self.cancel_button)
        status_layout.addWidget(self.action_button)
        status_layout.addWidget(self.pause_button)
        status_layout.addWidget(self.new_session_button)
        status_layout.addWidget(self.record_button)

        self.director_bar = QFrame()
        self.director_bar.setObjectName("StatusBar")
        self.director_controls_button.toggled.connect(self.director_bar.setVisible)
        director_layout = QHBoxLayout(self.director_bar)
        director_layout.setContentsMargins(18, 7, 18, 7)
        director_layout.addWidget(self.director_label, 1)
        director_layout.addWidget(self.mode_button)
        for button in self.camera_buttons.values():
            director_layout.addWidget(button)

        self.presentation_program_bar = QFrame()
        self.presentation_program_bar.setObjectName("StatusBar")
        presentation_program_layout = QHBoxLayout(self.presentation_program_bar)
        presentation_program_layout.setContentsMargins(18, 7, 18, 7)
        presentation_program_layout.addWidget(self.presentation_program_label, 1)
        presentation_program_layout.addWidget(self.presentation_screen_button)
        presentation_program_layout.addWidget(self.presentation_camera_button)

        self.recording_workspace = QWidget()
        recording_workspace_layout = QHBoxLayout(self.recording_workspace)
        recording_workspace_layout.setContentsMargins(0, 0, 0, 0)
        recording_workspace_layout.setSpacing(12)
        self.recording_setup_panel.setMinimumWidth(420)
        self.recording_setup_panel.setMaximumWidth(560)
        self.recording_setup_panel.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Expanding,
        )
        self.calibration_panel.setMinimumWidth(560)
        self.calibration_panel.setMaximumWidth(600)
        self.calibration_panel.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Expanding,
        )
        recording_workspace_layout.addWidget(self.calibration_panel)
        recording_workspace_layout.addWidget(self.recording_setup_panel)
        recording_workspace_layout.addWidget(self.preview_canvas, 1)
        recording_workspace_layout.addWidget(self.presentation_canvas, 1)

        self.step_strip = self._build_step_strip()

        for creator_panel in (self.first_setup_panel, self.idle_welcome_panel):
            creator_panel.setMinimumWidth(760)
            creator_panel.setMaximumWidth(1180)
            creator_panel.setMinimumHeight(380)
            creator_panel.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Expanding,
            )

        page.addWidget(self.header)
        page.addWidget(self.step_strip)
        page.addWidget(self.device_bar)
        page.addWidget(self.microphone_meter_panel)
        page.addWidget(self.camera_setup_panel, 1)
        page.addWidget(self.first_setup_panel, 1, Qt.AlignmentFlag.AlignHCenter)
        page.addWidget(self.idle_welcome_panel, 1, Qt.AlignmentFlag.AlignHCenter)
        page.addWidget(self.recording_workspace, 1)
        page.addWidget(self.presentation_program_bar)
        page.addWidget(self.director_bar)
        page.addWidget(self.completed_videos_panel, 1)
        page.addWidget(self.creation_failure_panel, 1)
        page.addWidget(self.output_label)
        page.addWidget(self.status_bar)
        self.setCentralWidget(central)
        self.camera_working_overlay = CameraWorkingOverlay(central)
        self.camera_working_overlay.hide()
        QWidget.setTabOrder(self.recording_name_input, self.presentation_camera_only_button)
        QWidget.setTabOrder(
            self.presentation_camera_only_button,
            self.presentation_picture_in_picture_button,
        )
        QWidget.setTabOrder(
            self.presentation_picture_in_picture_button,
            self.presentation_display_combo,
        )
        QWidget.setTabOrder(self.presentation_display_combo, self.presentation_corner_combo)
        QWidget.setTabOrder(self.presentation_corner_combo, self.presentation_start_view_combo)
        QWidget.setTabOrder(self.presentation_start_view_combo, self.advanced_recording_button)
        QWidget.setTabOrder(self.advanced_recording_button, self.recording_folder_button)
        QWidget.setTabOrder(self.recording_folder_button, self.directing_preset_combo)
        QWidget.setTabOrder(self.directing_preset_combo, self.record_button)
        QWidget.setTabOrder(self.mode_button, self.camera_buttons["camera_1"])
        for current, following in zip(
            tuple(self.camera_buttons.values()),
            tuple(self.camera_buttons.values())[1:],
            strict=False,
        ):
            QWidget.setTabOrder(current, following)
        QWidget.setTabOrder(self.camera_buttons["camera_4"], self.pause_button)
        QWidget.setTabOrder(self.pause_button, self.record_button)
        self.director_bar.hide()
        self.presentation_program_bar.hide()


def launch_desktop(
    argv: Sequence[str] | None = None,
    *,
    smoke_test: bool = False,
) -> int:
    log_path = configure_application_logging()
    logger.info(
        "Starting GazeCut %s on %s with Python %s; log=%s",
        __version__,
        platform.platform(),
        platform.python_version(),
        log_path,
    )
    app = QApplication.instance()
    owns_application = app is None
    if app is None:
        app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("GazeCut")
    app.setOrganizationName("Guided AI Labs")
    if sys.platform.startswith("linux"):
        app.setDesktopFileName(LINUX_DESKTOP_ID)
    app.setWindowIcon(application_icon())
    app.setStyle("Fusion")
    app.setStyleSheet(APPLICATION_STYLE)
    app.aboutToQuit.connect(close_application_logging)

    startup_error: str | None = None
    session: SyntheticPreviewSession | None = None
    workflow: SyntheticDemoWorkflow | None = None
    executables: FfmpegExecutables | None = None
    roots: tuple[Path, ...] = ()
    dismissed_recovery_sessions: tuple[Path, ...] = ()
    camera_link_profile_identity: str | None = None
    try:
        executables = locate_ffmpeg()
        logger.info(
            "Using FFmpeg=%s FFprobe=%s source=%s",
            executables.ffmpeg,
            executables.ffprobe,
            executables.source,
        )
        report = probe_ffmpeg(executables)
        if not report.synthetic_ready or report.capabilities.selected_h264_encoder is None:
            problems = "; ".join(report.synthetic_problems)
            raise FfmpegNotFoundError(f"The validated recording toolchain is not ready. {problems}")
        session = SyntheticPreviewSession(executables)
        workflow = SyntheticDemoWorkflow(
            executables,
            ffmpeg_version=report.ffmpeg_version,
            encoder=report.capabilities.selected_h264_encoder,
        )
        try:
            settings_result = load_settings()
            if settings_result.quarantined_path is not None:
                logger.warning(
                    "Corrupt settings were preserved as %s",
                    settings_result.quarantined_path,
                )
            roots = recovery_output_roots(workflow.output_root, settings_result.settings)
            dismissed_recovery_sessions = settings_result.settings.dismissed_recovery_session_roots
            camera_link_profile_identity = get_or_create_camera_link_profile_identity()
        except (OSError, SettingsDataError):
            logger.exception("Private local settings are unavailable")
    except FfmpegNotFoundError as exc:
        logger.error("FFmpeg prerequisite missing: %s", exc)
        startup_error = f"FFmpeg is required. {exc}"
        executables = None

    window = GazeCutWindow(
        session,
        startup_error=startup_error,
        workflow=workflow,
        executables=executables,
        recovery_roots=roots,
        dismissed_recovery_sessions=dismissed_recovery_sessions,
        camera_link_profile_identity=camera_link_profile_identity,
        auto_open_device_setup=False,
    )
    fatal_signals = FatalErrorSignals(window)
    fatal_signals.reported.connect(window._handle_fatal_error)
    exception_hooks = install_exception_hooks(fatal_signals.reported.emit)
    app.aboutToQuit.connect(exception_hooks.restore)
    window.show()
    if not owns_application:
        return 0
    smoke_failed = {"value": False}
    if smoke_test:
        deadline = time.monotonic() + 12.0
        smoke_timer = QTimer(window)
        smoke_timer.setInterval(100)

        def poll_smoke() -> None:
            if window.preview_canvas.has_frame:
                smoke_timer.stop()
                window.close()
                return
            if window.status_label.objectName() == "StatusError" or time.monotonic() >= deadline:
                smoke_failed["value"] = True
                smoke_timer.stop()
                window.close()

        smoke_timer.timeout.connect(poll_smoke)
        smoke_timer.start()
    exit_code = app.exec()
    return 1 if smoke_failed["value"] else exit_code


def application_icon() -> QIcon:
    icon = QIcon(str(APPLICATION_ICON_PATH))
    if icon.isNull():
        logger.warning("Application icon could not be loaded from %s", APPLICATION_ICON_PATH)
    return icon


def _profile_mismatch_guidance(
    profile: CalibrationProfile | None,
    *,
    selected_camera_count: int,
    automatic_modes: bool,
) -> str:
    if profile is None:
        return "No saved profile yet. Choose Calibrate new setup to create one."
    if profile.compatibility_version != CALIBRATION_COMPATIBILITY_VERSION:
        return (
            "This profile uses an older calibration method. "
            "Choose Calibrate new setup to save a profile for this version of GazeCut."
        )
    saved_camera_count = len(profile.calibrations)
    if saved_camera_count != selected_camera_count:
        return (
            f"This profile uses {_camera_count_text(saved_camera_count)}; "
            f"you selected {_camera_count_text(selected_camera_count)}. "
            "Choose Change cameras or microphone to select the matching cameras."
        )
    camera_settings = (
        "cameras and their order" if automatic_modes else "cameras, order and capture modes"
    )
    return (
        "GazeCut couldn't match this profile to the selected cameras. "
        f"Choose Change cameras or microphone to check the {camera_settings}."
    )


def _matching_qt_screen(
    screens: Sequence[QScreen],
    source: ScreenCaptureSource,
) -> QScreen | None:
    """Match one ephemeral capture source to Qt without persisting display identity."""
    preview_reference = source.preview_reference or source.platform_reference
    selected = next(
        (screen for screen in screens if screen.name() == preview_reference),
        None,
    )
    if selected is None:
        selected = next(
            (
                screen
                for screen in screens
                if screen.geometry().x() == source.x and screen.geometry().y() == source.y
            ),
            None,
        )
    # Qt geometry is logical pixels; platform enumerators may report physical pixels.
    if selected is None:
        selected = next(
            (
                screen
                for screen in screens
                if (
                    round(screen.geometry().x() * screen.devicePixelRatio()) == source.x
                    and round(screen.geometry().y() * screen.devicePixelRatio()) == source.y
                )
            ),
            None,
        )
    if selected is None and 0 < source.ordinal <= len(screens):
        return screens[source.ordinal - 1]
    return selected


def _camera_count_text(camera_count: int) -> str:
    return f"{camera_count} camera" if camera_count == 1 else f"{camera_count} cameras"


def _aspect_fit_rect(container, aspect_ratio: float) -> QRectF:
    width = float(container.width())
    height = width / aspect_ratio
    if height > container.height():
        height = float(container.height())
        width = height * aspect_ratio
    left = container.left() + (container.width() - width) / 2
    top = container.top() + (container.height() - height) / 2
    return QRectF(left, top, width, height)


def _draw_fitted_image(painter: QPainter, target: QRectF, image: QImage) -> None:
    """Draw an image without stretching it, letterboxing any unused space."""
    painter.fillRect(target, QColor("#000000"))
    if image.isNull():
        return
    fitted = _aspect_fit_rect(target, image.width() / image.height())
    painter.drawImage(fitted, image)


def _aspect_fill_source_rect(source: QRectF, target_aspect_ratio: float) -> QRectF:
    """Center-crop a source rectangle to fill a target without stretching it."""
    source_aspect_ratio = source.width() / source.height()
    if source_aspect_ratio > target_aspect_ratio:
        width = source.height() * target_aspect_ratio
        return QRectF(
            source.left() + (source.width() - width) / 2,
            source.top(),
            width,
            source.height(),
        )
    height = source.width() / target_aspect_ratio
    return QRectF(
        source.left(),
        source.top() + (source.height() - height) / 2,
        source.width(),
        height,
    )


def _fifties_screen_path(rect: QRectF) -> QPainterPath:
    """Return a curved mid-century CRT silhouette, without a TV cabinet."""
    if rect.isEmpty():
        return QPainterPath()
    inset_x = max(1.0, rect.width() * 0.025)
    inset_y = max(1.0, rect.height() * 0.035)
    corner_radius = max(3.0, rect.height() * 0.164)
    radius_x = corner_radius
    radius_y = corner_radius
    left = rect.left() + inset_x
    right = rect.right() - inset_x
    top = rect.top() + inset_y
    bottom = rect.bottom() - inset_y
    mid_y = rect.center().y()

    path = QPainterPath()
    path.moveTo(left + radius_x, top)
    path.cubicTo(
        rect.center().x() - rect.width() * 0.22,
        top - inset_y * (4 / 3),
        rect.center().x() + rect.width() * 0.22,
        top - inset_y * (4 / 3),
        right - radius_x,
        top,
    )
    path.cubicTo(right, top, rect.right(), mid_y - radius_y, rect.right(), mid_y)
    path.cubicTo(rect.right(), mid_y + radius_y, right, bottom, right - radius_x, bottom)
    path.cubicTo(
        rect.center().x() + rect.width() * 0.22,
        bottom + inset_y * (4 / 3),
        rect.center().x() - rect.width() * 0.22,
        bottom + inset_y * (4 / 3),
        left + radius_x,
        bottom,
    )
    path.cubicTo(left, bottom, rect.left(), mid_y + radius_y, rect.left(), mid_y)
    path.cubicTo(rect.left(), mid_y - radius_y, left, top, left + radius_x, top)
    path.closeSubpath()
    return path


def _camera_label(camera_id: str) -> str:
    return {
        "camera_1": "Camera 1",
        "camera_2": "Camera 2",
        "camera_3": "Camera 3",
        "camera_4": "Camera 4",
    }.get(camera_id, camera_id)


def _director_activity_text(status: DirectorStatus) -> str:
    """Explain the live directing state without exposing calibration math."""
    if not status.auto_enabled:
        return "Choose a camera or Resume automatic."
    if status.pending_camera_id is not None:
        return f"Keep looking toward {_camera_label(status.pending_camera_id)} to switch."
    if not status.face_detected:
        return "No face detected; keeping this view."
    if status.ambiguous:
        return "No clear camera target; keeping this view."
    return "Look toward a camera to switch."


def _set_button_role(button: QPushButton, role: str) -> None:
    button.setProperty("buttonRole", role)
    button.style().unpolish(button)
    button.style().polish(button)


def _open_local_folder(path: Path) -> bool:
    if not path.is_dir():
        return False
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))


def _open_local_video(path: Path) -> bool:
    if not path.is_file():
        return False
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))


def _saved_video_available(path: Path) -> bool:
    """Check local availability; media validity belongs to the renderer."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False
