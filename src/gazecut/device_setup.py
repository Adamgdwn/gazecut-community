from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from gazecut.capture_optimization import (
    CaptureOptimizationError,
    CaptureOptimizationStore,
    CapturePreset,
    MachineCapacity,
    detect_machine_capacity,
    machine_fingerprint,
    recommended_capture_preset,
    select_video_mode_for_preset,
    setup_fingerprint,
)
from gazecut.media.backend import PlatformMediaBackend, media_backend_for_platform
from gazecut.media.devices import (
    CameraInput,
    DeviceInventory,
    DeviceModeCatalog,
    MediaDevice,
    MediaModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
    recording_device_inventory,
    select_preferred_audio_mode,
    select_uhd_video_mode,
)
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.phone_camera import (
    PHONE_CAMERA_BACKEND_NAME,
    PHONE_CAMERA_DISPLAY_LABEL,
    PROOF_PREVIEW_HEIGHT,
    PROOF_PREVIEW_WIDTH,
    RELIABLE_720P30,
    PhoneCameraError,
    PhoneCameraFrameProof,
    PhoneCameraProfile,
    PhoneCameraProofSnapshot,
    PhoneCameraProofState,
    PhoneCameraProvider,
    PhoneCameraSession,
    PhoneCameraState,
)
from gazecut.phone_link import (
    PhoneLinkPreparer,
    PhoneLinkResult,
    PhoneLinkState,
    prepare_phone_link,
)
from gazecut.ui.equipment_preview import EquipmentPreviewDialog
from gazecut.ui.preview import PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS, PreviewSession

PhoneConnector = Callable[[QWidget | None], "PhoneCameraProvider | None"]
EquipmentPreviewFactory = Callable[
    [PhysicalInputSelection, PhoneCameraProvider | None], PreviewSession
]


class DeviceDiscoveryError(RuntimeError):
    """Raised when a usable local camera-and-microphone inventory cannot be built."""


class MacHardwarePreviewDisabled(DeviceDiscoveryError):
    """The development session has not enabled Mac hardware setup yet."""


def discover_device_inventory(
    executables: FfmpegExecutables,
    backend: PlatformMediaBackend | None = None,
) -> DeviceInventory:
    """Refresh one platform inventory without retaining or logging device identities."""
    backend = backend or media_backend_for_platform()
    if getattr(backend, "name", None) == "avfoundation":
        from gazecut.media.macos_media import MacMediaBackend

        if isinstance(backend, MacMediaBackend) and not backend.physical_operations_enabled:
            raise MacHardwarePreviewDisabled("Mac hardware setup is disabled for this session.")
    diagnostic = backend.capability_diagnostic(executables, include_devices=True)
    if not diagnostic.ready:
        detail = "; ".join(diagnostic.problems)
        raise DeviceDiscoveryError(f"The platform media toolchain is not ready. {detail}")

    video_catalogs: list[DeviceModeCatalog] = []
    audio_catalogs: list[DeviceModeCatalog] = []
    video_probe_errors: list[str] = []
    audio_probe_errors: list[str] = []
    unavailable_video_devices = 0
    unavailable_audio_devices = 0
    for device in diagnostic.devices:
        try:
            catalog = backend.probe_modes(executables.ffmpeg, device)
        except MediaModeError as exc:
            if device.kind == "video":
                unavailable_video_devices += 1
                video_probe_errors.append(str(exc))
            else:
                unavailable_audio_devices += 1
                audio_probe_errors.append(str(exc))
            continue
        if device.kind == "video":
            video_catalogs.append(catalog)
        else:
            audio_catalogs.append(catalog)

    if not video_catalogs:
        detail = f" {video_probe_errors[0]}" if video_probe_errors else ""
        raise DeviceDiscoveryError(f"No camera exposed an explicitly supported video mode.{detail}")
    if not audio_catalogs:
        detail = f" {audio_probe_errors[0]}" if audio_probe_errors else ""
        raise DeviceDiscoveryError(
            f"No microphone exposed an explicitly supported audio mode.{detail}"
        )
    inventory = DeviceInventory(
        tuple(video_catalogs),
        tuple(audio_catalogs),
        unavailable_video_devices,
        unavailable_audio_devices,
        diagnostic.selected_h264_encoder,
        diagnostic.ffmpeg_version,
    )
    try:
        return recording_device_inventory(inventory)
    except MediaModeError as exc:
        raise DeviceDiscoveryError(str(exc)) from exc


class _PhoneProofSignals(QObject):
    frame_ready = Signal(bytes)
    snapshot_ready = Signal(object)
    link_result = Signal(object)


PhoneProofFactory = Callable[
    [PhoneCameraSession, Callable[[bytes], None], Callable[[PhoneCameraProofSnapshot], None]],
    PhoneCameraFrameProof,
]

PHONE_CONNECTION_TIMEOUT_MS = 120_000
PHONE_WAITING_MESSAGE = (
    "GazeCut is waiting for the phone camera. If a request appeared on the phone, "
    "accept it - or open GazeCut Camera and tap Start camera."
)
PHONE_TIMEOUT_MESSAGE = (
    "The phone did not connect in time. Keep the USB cable attached. Choose "
    "Try again to reopen GazeCut's receiver and send a fresh request to the phone."
)
PHONE_RETRY_MESSAGE = (
    "The phone camera connection ended. Keep the USB cable attached. Choose "
    "Try again to reopen GazeCut's receiver and send a fresh request to the phone."
)
PHONE_CONNECTED_MESSAGE = "Phone camera connected · live moving frames verified."
PHONE_CONNECTED_PORTRAIT_MESSAGE = (
    "Phone camera connected · portrait frame · live moving frames verified."
)


class PhoneConnectionDialog(QDialog):
    """Connect the one transient phone camera with proven frames and no fields.

    The already-authorized USB development link is the trust boundary, so this
    dialog never shows or asks for an address, port, passphrase, or code. It
    proves decoded moving frames at the chosen quality before the phone camera
    may join the normal camera chooser. Cancelling or closing the dialog stops
    the listener and ends the phone camera session.
    """

    def __init__(
        self,
        executables: FfmpegExecutables | None,
        parent: QWidget | None = None,
        *,
        proof_factory: PhoneProofFactory | None = None,
        link_preparer: PhoneLinkPreparer | None = None,
        connection_timeout_ms: int = PHONE_CONNECTION_TIMEOUT_MS,
        camera_link_profile_identity: str | None = None,
    ) -> None:
        super().__init__(parent)
        if executables is None and proof_factory is None:
            raise ValueError("Phone connection needs the FFmpeg pair or an injected proof.")
        self._proof_factory = proof_factory or (
            lambda session, on_frame, on_snapshot: PhoneCameraFrameProof(
                executables.ffmpeg,
                session,
                on_frame=on_frame,
                on_snapshot=on_snapshot,
            )
        )
        self._link_preparer = link_preparer
        self._session: PhoneCameraSession | None = None
        self._proof: PhoneCameraFrameProof | None = None
        self._proof_generation = 0
        self._provider: PhoneCameraProvider | None = None
        self._camera_link_profile_identity = camera_link_profile_identity
        self._proven = False
        self._proven_snapshot: PhoneCameraProofSnapshot | None = None
        self._signals = _PhoneProofSignals()
        self._signals.frame_ready.connect(self._show_frame)
        self._signals.snapshot_ready.connect(self._apply_snapshot)
        self._signals.link_result.connect(self._apply_link_result)
        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.setInterval(connection_timeout_ms)
        self._timeout_timer.timeout.connect(self._connection_timed_out)

        self.setWindowTitle("Connect phone camera")
        self.setMinimumWidth(720)
        page = QVBoxLayout(self)

        title = QLabel("Connect phone camera")
        title.setObjectName("Title")
        page.addWidget(title)
        if sys.platform == "win32":
            _link_setup = (
                "Technical preview: prepare the USB development link once per phone "
                "connection with scripts\\prepare-phone-camera-link.ps1 before opening this window."
            )
        else:
            _link_setup = (
                "Technical preview: enable USB debugging in Developer Options on the phone "
                "before connecting."
            )
        guidance = QLabel(
            "Attach the phone to this computer with its USB cable. GazeCut will ask "
            "the phone to start its camera - accept the prompt on the phone. If no "
            f"prompt appears, open GazeCut Camera and tap Start camera. {_link_setup}"
        )
        guidance.setObjectName("Subtitle")
        guidance.setWordWrap(True)
        page.addWidget(guidance)

        quality_row = QHBoxLayout()
        quality_row.addWidget(QLabel("Quality"))
        self.quality_combo = QComboBox()
        self.quality_combo.setAccessibleName("Phone camera quality profile")
        for profile in self._offered_profiles():
            self.quality_combo.addItem(
                f"{profile.operator_label} · {profile.width} x {profile.height} · "
                f"{profile.frame_rate} fps",
                profile,
            )
        quality_row.addWidget(self.quality_combo, 1)
        page.addLayout(quality_row)
        quality_note = QLabel(
            "Higher qualities unlock only after this connection proves the phone "
            "sustains them. Choose the same quality on the phone."
        )
        quality_note.setObjectName("Subtitle")
        quality_note.setWordWrap(True)
        page.addWidget(quality_note)

        self.status_label = QLabel(PHONE_WAITING_MESSAGE)
        self.status_label.setObjectName("StatusBar")
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName("Phone camera connection status")
        page.addWidget(self.status_label)

        self.preview_label = QLabel("The live phone preview appears here.")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(PROOF_PREVIEW_WIDTH, PROOF_PREVIEW_HEIGHT)
        self.preview_label.setFrameShape(QFrame.Shape.StyledPanel)
        self.preview_label.setAccessibleName("Live phone camera preview")
        page.addWidget(self.preview_label, 1)

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setAccessibleName("Cancel the phone camera connection")
        self.cancel_button.clicked.connect(self.reject)
        self.retry_button = QPushButton("Try again")
        self.retry_button.setAccessibleName("Try the phone camera connection again")
        self.retry_button.setEnabled(False)
        self.retry_button.clicked.connect(self._start_waiting)
        self.use_button = QPushButton("Use phone camera")
        self.use_button.setAccessibleName("Add the verified phone camera to the camera chooser")
        self.use_button.setEnabled(False)
        self.use_button.setDefault(True)
        self.use_button.clicked.connect(self._accept_phone_camera)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.retry_button)
        actions.addWidget(self.use_button)
        page.addLayout(actions)

        QTimer.singleShot(0, self._start_waiting)
        self.quality_combo.currentIndexChanged.connect(self._start_waiting)

    @staticmethod
    def _offered_profiles() -> tuple[PhoneCameraProfile, ...]:
        return (RELIABLE_720P30,)

    @property
    def provider(self) -> PhoneCameraProvider | None:
        return self._provider

    def selected_profile(self) -> PhoneCameraProfile:
        profile = self.quality_combo.currentData()
        return profile if isinstance(profile, PhoneCameraProfile) else RELIABLE_720P30

    def _start_waiting(self) -> None:
        self._stop_proof()
        self._close_session()
        self._proven = False
        self._proven_snapshot = None
        self.retry_button.setEnabled(False)
        self.use_button.setEnabled(False)
        self.preview_label.clear()
        self.preview_label.setText("Waiting for the phone camera…")
        # Bind proof callbacks to this attempt: a straggler thread from a
        # stopped proof must not feed frames or snapshots into a retry.
        self._proof_generation += 1
        generation = self._proof_generation

        preparer = self._link_preparer
        if sys.platform != "win32" and preparer is not None:
            self.status_label.setText("Preparing the USB connection…")
            # Capture profile_id on the main thread before spawning.
            profile_id = self.selected_profile().profile_id

            def _run_preparer() -> None:
                result = preparer(profile_id)
                self._signals.link_result.emit((result, generation))

            threading.Thread(target=_run_preparer, daemon=True).start()
            return

        self._begin_proof(generation)

    def _apply_link_result(self, value: object) -> None:
        if not isinstance(value, tuple) or len(value) != 2:
            return
        result, generation = value
        if not isinstance(result, PhoneLinkResult) or generation != self._proof_generation:
            return
        if result.state is not PhoneLinkState.READY:
            self._show_failure(result.message)
            return
        self._begin_proof(generation)

    def _begin_proof(self, generation: int) -> None:
        def on_frame(frame: bytes) -> None:
            if generation == self._proof_generation:
                self._signals.frame_ready.emit(frame)

        def on_snapshot(snapshot: PhoneCameraProofSnapshot) -> None:
            if generation == self._proof_generation:
                self._signals.snapshot_ready.emit(snapshot)

        try:
            session = PhoneCameraSession(profile_id=self.selected_profile().profile_id)
            proof = self._proof_factory(session, on_frame, on_snapshot)
            proof.start()
        except PhoneCameraError as exc:
            self._show_failure(str(exc))
            return
        self._session = session
        self._proof = proof
        self.status_label.setText(PHONE_WAITING_MESSAGE)
        self._timeout_timer.start()

    def _apply_snapshot(self, value: object) -> None:
        if not isinstance(value, PhoneCameraProofSnapshot) or self._proof is None:
            return
        profile = self.selected_profile()
        if value.state is PhoneCameraProofState.FAILED:
            self._show_failure(PHONE_RETRY_MESSAGE)
            return
        if value.state is not PhoneCameraProofState.RECEIVING:
            return
        mismatch = value.mismatch_reason(profile)
        if mismatch is not None:
            recovery = (
                f"Choose the {profile.operator_label} quality on the phone, choose "
                "Try again, then tap Start camera while GazeCut is waiting."
            )
            self._show_failure(f"The phone camera cannot be used because {mismatch}. {recovery}")
            return
        if not self._proven and value.proves_profile(profile):
            self._proven = True
            self._proven_snapshot = value
            self._timeout_timer.stop()
            self.use_button.setEnabled(True)
            self.use_button.setFocus()
            status = (
                PHONE_CONNECTED_PORTRAIT_MESSAGE
                if value.has_transposed_profile_frame(profile)
                else PHONE_CONNECTED_MESSAGE
            )
            self.status_label.setText(status)

    def _show_frame(self, frame: bytes) -> None:
        if self._proof is None:
            return
        image = QImage(
            frame,
            PROOF_PREVIEW_WIDTH,
            PROOF_PREVIEW_HEIGHT,
            PROOF_PREVIEW_WIDTH * 3,
            QImage.Format.Format_RGB888,
        ).copy()
        self.preview_label.setPixmap(QPixmap.fromImage(image))

    def _connection_timed_out(self) -> None:
        if not self._proven:
            self._show_failure(PHONE_TIMEOUT_MESSAGE)

    def _show_failure(self, message: str) -> None:
        self._timeout_timer.stop()
        self._stop_proof()
        self._close_session()
        self._proven = False
        self.status_label.setText(message)
        self.preview_label.clear()
        self.preview_label.setText("The live phone preview appears here.")
        self.use_button.setEnabled(False)
        self.retry_button.setEnabled(True)
        self.retry_button.setFocus()

    def _accept_phone_camera(self) -> None:
        session = self._session
        if session is None or not self._proven:
            return
        self._timeout_timer.stop()
        self._stop_proof()
        if session.state is PhoneCameraState.READY:
            session.mark_streaming()
        snapshot = self._proven_snapshot
        self._provider = PhoneCameraProvider(
            session,
            calibration_identity=self._camera_link_profile_identity,
            proven_width=snapshot.input_width if snapshot else None,
            proven_height=snapshot.input_height if snapshot else None,
        )
        self._session = None
        self.accept()

    def _stop_proof(self) -> None:
        # Invalidate the stopped proof's callback binding immediately so its
        # reader threads cannot emit into whatever comes next.
        self._proof_generation += 1
        proof = self._proof
        self._proof = None
        if proof is not None:
            proof.stop()

    def _close_session(self) -> None:
        session = self._session
        self._session = None
        if session is not None:
            session.close()

    def reject(self) -> None:
        self._timeout_timer.stop()
        self._stop_proof()
        self._close_session()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._timeout_timer.stop()
        self._stop_proof()
        if self._provider is None:
            self._close_session()
        event.accept()


def connect_phone_camera(
    executables: FfmpegExecutables | None,
    parent: QWidget | None = None,
    *,
    proof_factory: PhoneProofFactory | None = None,
    camera_link_profile_identity: str | None = None,
) -> PhoneCameraProvider | None:
    link_preparer = prepare_phone_link if sys.platform != "win32" else None
    dialog = PhoneConnectionDialog(
        executables,
        parent,
        proof_factory=proof_factory,
        link_preparer=link_preparer,
        camera_link_profile_identity=camera_link_profile_identity,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.provider


@dataclass(frozen=True)
class PhysicalSetupChoice:
    selection: PhysicalInputSelection
    automatic_preset: CapturePreset | None
    phone_provider: PhoneCameraProvider | None = None


class PhysicalSetupDialog(QDialog):
    """Select unique local devices from an already-probed platform inventory."""

    def __init__(
        self,
        inventory: DeviceInventory,
        parent: QWidget | None = None,
        *,
        machine_capacity: MachineCapacity | None = None,
        optimization_store: CaptureOptimizationStore | None = None,
        phone_connector: PhoneConnector | None = None,
        preview_factory: EquipmentPreviewFactory | None = None,
        preview_unavailable_reason: str | None = None,
    ) -> None:
        super().__init__(parent)
        if not inventory.video_catalogs or not inventory.audio_catalogs:
            raise ValueError("Physical setup needs at least one usable camera and microphone.")
        inventory = recording_device_inventory(inventory)
        self.inventory = inventory
        self._selection: PhysicalInputSelection | None = None
        self._choice: PhysicalSetupChoice | None = None
        self._phone_connector = phone_connector
        self._phone_provider: PhoneCameraProvider | None = None
        self._preview_factory = preview_factory
        self._preview_dialog: EquipmentPreviewDialog | None = None
        self.disconnect_phone_button: QPushButton | None = None
        encoder = inventory.selected_h264_encoder or "libx264"
        self.machine_capacity = machine_capacity or detect_machine_capacity(encoder)
        self.optimization_store = optimization_store or CaptureOptimizationStore()
        self._machine_key = machine_fingerprint(
            self.machine_capacity,
            inventory.ffmpeg_version or "unknown",
        )
        self._automatic_modes = True
        self._chosen_video_modes: dict[MediaDevice, VideoMode] = {}
        self._updating_modes = False
        self._active_automatic_preset = recommended_capture_preset(
            self.machine_capacity,
            camera_count=min(3, len(inventory.video_catalogs)),
        )
        self._cached_recommendation = False
        self.setWindowTitle("Choose cameras and microphone")
        self.setMinimumSize(720, 520)
        self.resize(820, 650)

        page = QVBoxLayout(self)
        title = QLabel("Set up cameras and microphone")
        title.setObjectName("Title")
        explanation = QLabel(
            "Use Identify to see each camera's view and check your sound. "
            "Check again after reconnecting or changing camera order. "
            "The full setup is checked before filming."
            " Modes below 10 fps are not offered because they are too slow for live recording."
        )
        explanation.setObjectName("Subtitle")
        explanation.setWordWrap(True)
        page.addWidget(title)
        page.addWidget(explanation)
        if preview_unavailable_reason:
            preview_notice = QLabel(preview_unavailable_reason)
            preview_notice.setWordWrap(True)
            page.addWidget(preview_notice)
        self.selection_scroll = QScrollArea()
        self.selection_scroll.setAccessibleName("Camera and microphone choices")
        self.selection_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.selection_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.selection_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.selection_scroll.setWidgetResizable(True)
        self.selection_content = QWidget()
        selection_layout = QVBoxLayout(self.selection_content)
        selection_layout.setContentsMargins(0, 0, 8, 0)
        selection_layout.setSpacing(10)
        self.selection_scroll.setWidget(self.selection_content)
        page.addWidget(self.selection_scroll, 1)

        self.connect_phone_button = QPushButton("Connect phone camera")
        self.connect_phone_button.setAccessibleName(
            "Connect a phone camera over USB before choosing cameras"
        )
        self.phone_status_label = QLabel()
        self.phone_status_label.setObjectName("Subtitle")
        self.phone_status_label.setWordWrap(True)
        if phone_connector is None:
            self.connect_phone_button.hide()
            self.phone_status_label.hide()
        else:
            self.disconnect_phone_button = QPushButton("Disconnect phone")
            self.disconnect_phone_button.setAccessibleName("Remove the connected phone camera")
            self.disconnect_phone_button.setVisible(False)
            phone_row = QHBoxLayout()
            phone_row.addWidget(self.connect_phone_button)
            phone_row.addWidget(self.disconnect_phone_button)
            phone_row.addWidget(self.phone_status_label, 1)
            selection_layout.addLayout(phone_row)
            self.connect_phone_button.clicked.connect(self._connect_phone_camera)
            self.disconnect_phone_button.clicked.connect(self._disconnect_phone_camera)

        count_row = QHBoxLayout()
        count_label = QLabel("Camera count")
        self.camera_count = QSpinBox()
        self.camera_count.setRange(1, min(4, len(inventory.video_catalogs)))
        self.camera_count.setValue(min(3, len(inventory.video_catalogs)))
        self.camera_count.setAccessibleName("Number of cameras to use")
        count_row.addWidget(count_label)
        count_row.addWidget(self.camera_count)
        count_row.addStretch()
        selection_layout.addLayout(count_row)

        self.mode_guidance = QLabel()
        self.mode_guidance.setObjectName("Subtitle")
        self.mode_guidance.setWordWrap(True)
        self.mode_guidance.setAccessibleName("Camera resource guidance")
        self.mode_guidance.hide()
        self.advanced_capture_button = QPushButton("Advanced capture settings")
        self.advanced_capture_button.setAccessibleName(
            "Show microphone modes and reference camera settings"
        )
        self.advanced_capture_button.setCheckable(True)
        self.advanced_capture_button.setChecked(False)
        self.uhd_button = QPushButton("Set all supported cameras to 4K")
        self.uhd_button.setAccessibleName("Select 4K for cameras that support it")
        self.uhd_button.clicked.connect(self._select_uhd_modes)
        self.output_resolution_label = QLabel()
        self.output_resolution_label.setWordWrap(True)
        self.output_resolution_label.setAccessibleName("Final video resolution")
        selection_layout.addWidget(self.output_resolution_label)

        self.camera_rows: list[tuple[QFrame, QComboBox, QComboBox]] = []
        self._camera_remove_btns: list[QPushButton] = []
        self.identify_buttons: list[QPushButton] = []
        buildable_slots = len(inventory.video_catalogs) + (1 if phone_connector else 0)
        for slot_index in range(min(4, buildable_slots)):
            row = QFrame()
            row.setObjectName("StatusBar")
            row_layout = QVBoxLayout(row)
            layout = QHBoxLayout()
            row_layout.addLayout(layout)
            slot_label = QLabel(f"Camera {slot_index + 1}")
            device_combo = QComboBox()
            device_combo.setAccessibleName(f"Camera {slot_index + 1} device")
            device_combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            device_combo.setMinimumContentsLength(12)
            mode_combo = QComboBox()
            mode_combo.setAccessibleName(f"Camera {slot_index + 1} resolution and frame rate")
            mode_combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            mode_combo.setMinimumContentsLength(18)
            identify_button = QPushButton("Identify")
            identify_button.setAccessibleName(
                f"Identify camera {slot_index + 1} and check microphone"
            )
            identify_button.setEnabled(preview_factory is not None)
            identify_button.clicked.connect(
                lambda checked=False, i=slot_index: self._identify_camera(i)
            )
            remove_btn = QPushButton("Remove")
            remove_btn.setAccessibleName(f"Remove camera {slot_index + 1} from the setup")
            remove_btn.clicked.connect(
                lambda checked=False, i=slot_index: self._remove_camera_row(i)
            )
            for catalog in inventory.video_catalogs:
                device_combo.addItem(_device_label(catalog), catalog)
            device_combo.setCurrentIndex(slot_index % len(inventory.video_catalogs))
            device_combo.currentIndexChanged.connect(self._devices_were_changed)
            mode_combo.currentIndexChanged.connect(self._mode_was_changed)
            layout.addWidget(slot_label)
            layout.addWidget(device_combo, 1)
            layout.addWidget(identify_button)
            layout.addWidget(remove_btn)
            row_layout.addWidget(mode_combo)
            selection_layout.addWidget(row)
            self.camera_rows.append((row, device_combo, mode_combo))
            self._camera_remove_btns.append(remove_btn)
            self.identify_buttons.append(identify_button)

        selection_layout.addWidget(self.uhd_button)

        self.director_row = director_row = QFrame()
        director_row.setObjectName("StatusBar")
        director_layout = QHBoxLayout(director_row)
        director_label = QLabel("Reference camera")
        self.director_combo = QComboBox()
        self.director_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.director_combo.setMinimumContentsLength(12)
        self.director_combo.setAccessibleName(
            "Camera label retained with the setup; every camera observes its own face view"
        )
        self.director_combo.setToolTip(
            "Optional camera label retained in this saved setup. Every camera observes "
            "its own face view. This does not change the initial shot."
        )
        self.director_combo.currentIndexChanged.connect(self._director_choice_changed)
        director_layout.addWidget(director_label)
        director_layout.addWidget(self.director_combo, 1)
        self.director_guidance = director_guidance = QLabel(
            "Camera 1 is the default reference and opening shot. You may change the saved "
            "reference label here. Every camera observes its own face view; changing "
            "this label does not change the opening shot."
        )
        director_guidance.setObjectName("Subtitle")
        director_guidance.setWordWrap(True)

        microphone_row = QFrame()
        microphone_row.setObjectName("StatusBar")
        microphone_details_layout = QVBoxLayout(microphone_row)
        microphone_layout = QHBoxLayout()
        microphone_details_layout.addLayout(microphone_layout)
        microphone_layout.addWidget(QLabel("Microphone"))
        self.microphone_combo = QComboBox()
        self.microphone_combo.setAccessibleName("Microphone device")
        self.microphone_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.microphone_combo.setMinimumContentsLength(12)
        self.audio_mode_combo = QComboBox()
        self.audio_mode_combo.setAccessibleName("Microphone audio mode")
        self.audio_mode_combo.hide()
        for catalog in inventory.audio_catalogs:
            self.microphone_combo.addItem(_device_label(catalog), catalog)
        self.microphone_combo.currentIndexChanged.connect(self._populate_audio_modes)
        self.microphone_combo.currentIndexChanged.connect(self._devices_were_changed)
        self._populate_audio_modes()
        microphone_layout.addWidget(self.microphone_combo, 1)
        self.check_sound_button = QPushButton("Check sound")
        self.check_sound_button.setAccessibleName("Check the selected microphone with Camera 1")
        self.check_sound_button.setToolTip(
            "Opens Camera 1 and the selected microphone for a short preview."
        )
        self.check_sound_button.setEnabled(preview_factory is not None)
        self.check_sound_button.clicked.connect(lambda: self._identify_camera(0))
        microphone_layout.addWidget(self.check_sound_button)
        microphone_details_layout.addWidget(self.audio_mode_combo)
        selection_layout.addWidget(microphone_row)
        selection_layout.addWidget(self.advanced_capture_button)
        selection_layout.addWidget(self.mode_guidance)
        selection_layout.addWidget(director_row)
        selection_layout.addWidget(director_guidance)

        unavailable_count = (
            inventory.unavailable_video_devices + inventory.unavailable_audio_devices
        )
        self.error_label = QLabel()
        self.error_label.setObjectName("StatusWaiting")
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.unavailable_label = QLabel()
        self.unavailable_label.setWordWrap(True)
        if unavailable_count:
            self.unavailable_label.setText(
                f"{unavailable_count} device(s) could not be used. Check their connections, "
                "disconnect any devices with the same or similar names, then cancel and "
                "choose Test my setup to check again. The listed devices remain available."
            )
        else:
            self.unavailable_label.hide()
        selection_layout.addWidget(self.error_label)
        selection_layout.addWidget(self.unavailable_label)
        selection_layout.addStretch()

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)
        self.continue_button = QPushButton("Continue")
        self.continue_button.setAccessibleName("Continue to matching saved calibration profiles")
        self.continue_button.setProperty("buttonRole", "primary")
        self.continue_button.clicked.connect(self._accept_selection)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.continue_button)
        page.addLayout(actions)

        self.advanced_capture_button.toggled.connect(self._advanced_capture_toggled)
        self.camera_count.valueChanged.connect(self._devices_were_changed)
        self._refresh_camera_rows()

    @property
    def selection(self) -> PhysicalInputSelection | None:
        return self._selection

    @property
    def choice(self) -> PhysicalSetupChoice | None:
        return self._choice

    def _populate_video_modes(self, device_combo: QComboBox, mode_combo: QComboBox) -> None:
        catalog = device_combo.currentData()
        if not isinstance(catalog, DeviceModeCatalog):
            return
        preferred = select_video_mode_for_preset(
            catalog.video_modes,
            preset=self._active_automatic_preset,
            camera_count=self.camera_count.value(),
        )
        ordered_modes = (preferred, *(mode for mode in catalog.video_modes if mode != preferred))
        mode_combo.clear()
        for mode in ordered_modes:
            resolution = {(3840, 2160): "4K", (1920, 1080): "1080p", (1280, 720): "720p"}.get(
                (mode.width, mode.height)
            )
            dimensions = f"{mode.width} x {mode.height}"
            mode_label = (
                mode.label.replace(dimensions, f"{resolution} ({dimensions})", 1)
                if resolution
                else mode.label
            )
            label = (
                f"{mode_label} · AUTO {self._active_automatic_preset.label.upper()}"
                if mode == preferred
                else mode_label
            )
            mode_combo.addItem(label, mode)
        chosen = self._chosen_video_modes.get(catalog.device)
        if not self._automatic_modes and chosen in catalog.video_modes:
            mode_combo.setCurrentIndex(ordered_modes.index(chosen))

    def _populate_audio_modes(self) -> None:
        catalog = self.microphone_combo.currentData()
        if not isinstance(catalog, DeviceModeCatalog):
            return
        preferred = select_preferred_audio_mode(catalog.audio_modes)
        ordered_modes = (preferred, *(mode for mode in catalog.audio_modes if mode != preferred))
        self.audio_mode_combo.clear()
        for mode in ordered_modes:
            self.audio_mode_combo.addItem(mode.label, mode)

    def _refresh_camera_rows(self) -> None:
        active_count = self.camera_count.value()
        self._active_automatic_preset, self._cached_recommendation = (
            self._recommended_preset_for_current_devices()
        )
        self._updating_modes = True
        for index, (row, device_combo, mode_combo) in enumerate(self.camera_rows):
            row.setVisible(index < active_count)
            self._populate_video_modes(device_combo, mode_combo)
            if index < len(self._camera_remove_btns):
                self._camera_remove_btns[index].setEnabled(active_count > 1)
        self._updating_modes = False
        self._update_mode_guidance()
        self._refresh_director_choices()

    def _update_mode_guidance(self) -> None:
        self._update_output_resolution()
        source = (
            "from a successful check remembered for this PC and setup"
            if self._cached_recommendation
            else "for this PC"
        )
        guidance = (
            f"Recommended automatic {self._active_automatic_preset.label} settings are "
            f"selected {source}. GazeCut verifies the full load for 10 seconds before "
            "calibration."
        )
        if not self._automatic_modes:
            guidance = (
                "Your chosen camera modes are selected. GazeCut verifies the full load "
                "for 10 seconds before calibration."
            )
        if self.advanced_capture_button.isChecked():
            guidance += (
                " You can override each technical mode; a manual choice disables "
                "automatic mode changes for this check."
            )
        self.mode_guidance.setText(guidance)

    def _select_uhd_modes(self) -> None:
        self._updating_modes = True
        for _row, device_combo, mode_combo in self.camera_rows[: self.camera_count.value()]:
            catalog = device_combo.currentData()
            if isinstance(catalog, DeviceModeCatalog):
                mode = select_uhd_video_mode(catalog.video_modes)
                if mode is not None:
                    mode_combo.setCurrentIndex(mode_combo.findData(mode))
        self._updating_modes = False
        self._mode_was_changed()

    def _update_output_resolution(self) -> None:
        rows = self.camera_rows[: self.camera_count.value()]
        self.uhd_button.setEnabled(
            any(
                isinstance(combo.currentData(), DeviceModeCatalog)
                and select_uhd_video_mode(combo.currentData().video_modes) is not None
                for _row, combo, _mode in rows
            )
        )
        modes = [combo.currentData() for _row, _device, combo in rows]
        uhd_count = sum(
            isinstance(mode, VideoMode) and mode.width >= 3840 and mode.height >= 2160
            for mode in modes
        )
        if uhd_count:
            text = (
                f"Final video: 4K (3840 x 2160), 30 fps. {uhd_count} of {len(rows)} cameras in 4K."
            )
            if uhd_count < len(rows):
                text += " Lower-resolution camera views are enlarged in the final video."
            text += " The setup check verifies whether this computer can record these settings."
        else:
            text = "Final video: 1080p (1920 x 1080), 30 fps."
        self.output_resolution_label.setText(text)

    def _advanced_capture_toggled(self, visible: bool) -> None:
        self.advanced_capture_button.setText(
            "Hide advanced capture settings" if visible else "Advanced capture settings"
        )
        self.advanced_capture_button.setAccessibleName(
            "Hide microphone modes and reference camera settings"
            if visible
            else "Show microphone modes and reference camera settings"
        )
        self.audio_mode_combo.setVisible(visible)
        self.mode_guidance.setVisible(visible)
        self.unavailable_label.setVisible(bool(self.unavailable_label.text()))
        self.director_row.setVisible(visible and self.camera_count.value() > 1)
        self.director_guidance.setVisible(visible and self.camera_count.value() > 1)
        self._update_mode_guidance()

    def _refresh_director_choices(self) -> None:
        active_count = self.camera_count.value()
        show_reference = active_count > 1 and self.advanced_capture_button.isChecked()
        self.director_row.setVisible(show_reference)
        self.director_guidance.setVisible(show_reference)
        selected_index = self.director_combo.currentData()
        self.director_combo.blockSignals(True)
        self.director_combo.clear()
        if active_count > 1:
            self.director_combo.addItem("Choose a reference camera…", None)
        for index, (_row, device_combo, _mode_combo) in enumerate(self.camera_rows[:active_count]):
            catalog = device_combo.currentData()
            device_name = (
                _device_label(catalog)
                if isinstance(catalog, DeviceModeCatalog)
                else "camera not selected"
            )
            self.director_combo.addItem(f"Camera {index + 1} · {device_name}", index)
        if isinstance(selected_index, int) and selected_index < active_count:
            self.director_combo.setCurrentIndex(self.director_combo.findData(selected_index))
        else:
            self.director_combo.setCurrentIndex(self.director_combo.findData(0))
        self.director_combo.blockSignals(False)
        self._director_choice_changed()

    def _director_choice_changed(self) -> None:
        director_selected = isinstance(self.director_combo.currentData(), int)
        self.continue_button.setEnabled(director_selected)
        if director_selected and self.error_label.text().startswith("Choose a reference camera"):
            self.error_label.clear()

    def _connect_phone_camera(self) -> None:
        if self._phone_connector is None or self._phone_provider is not None:
            return
        provider = self._phone_connector(self)
        if provider is None:
            return
        self._phone_provider = provider
        camera = provider.camera_input()
        phone_catalog = DeviceModeCatalog(camera.device, video_modes=(camera.mode,))
        for _row, device_combo, _mode_combo in self.camera_rows:
            device_combo.addItem(_device_label(phone_catalog), phone_catalog)
        maximum = min(4, len(self.inventory.video_catalogs) + 1)
        self.camera_count.setRange(1, maximum)
        if self.camera_count.value() < maximum:
            self.camera_count.setValue(self.camera_count.value() + 1)
            slot_combo = self.camera_rows[self.camera_count.value() - 1][1]
            slot_combo.setCurrentIndex(slot_combo.count() - 1)
        self.connect_phone_button.setEnabled(False)
        self.connect_phone_button.setText("Phone camera connected")
        if self.disconnect_phone_button is not None:
            self.disconnect_phone_button.setVisible(True)
        profile = provider.session.profile
        mode = camera.mode
        self.phone_status_label.setText(
            f"{PHONE_CAMERA_DISPLAY_LABEL} connected · {profile.operator_label} · "
            f"{mode.width} x {mode.height} · {profile.frame_rate} fps · "
            "it can fill any camera slot and direct. Cancelling this window ends "
            "the phone connection."
        )
        self._refresh_camera_rows()

    def _disconnect_phone_camera(self) -> None:
        provider = self._phone_provider
        self._phone_provider = None
        if provider is not None:
            provider.session.close()
        for _row, device_combo, _mode_combo in self.camera_rows:
            for i in range(device_combo.count() - 1, -1, -1):
                catalog = device_combo.itemData(i)
                if (
                    isinstance(catalog, DeviceModeCatalog)
                    and catalog.device.backend_name == PHONE_CAMERA_BACKEND_NAME
                ):
                    device_combo.removeItem(i)
                    break
        maximum = min(4, len(self.inventory.video_catalogs))
        self.camera_count.setRange(1, maximum)
        if self.camera_count.value() > maximum:
            self.camera_count.setValue(maximum)
        self.connect_phone_button.setEnabled(True)
        self.connect_phone_button.setText("Connect phone camera")
        self.phone_status_label.clear()
        if self.disconnect_phone_button is not None:
            self.disconnect_phone_button.setVisible(False)
        self._refresh_camera_rows()

    def _remove_camera_row(self, index: int) -> None:
        active_count = self.camera_count.value()
        if active_count <= 1:
            return
        # Shift device selections up so the gap is always at the end
        for i in range(index, active_count - 1):
            src_combo = self.camera_rows[i + 1][1]
            dst_combo = self.camera_rows[i][1]
            dst_combo.blockSignals(True)
            dst_combo.setCurrentIndex(src_combo.currentIndex())
            dst_combo.blockSignals(False)
        # Decrement count - hides the last row and triggers a full refresh
        self.camera_count.setValue(active_count - 1)

    def _recommended_preset_for_current_devices(self) -> tuple[CapturePreset, bool]:
        baseline = recommended_capture_preset(
            self.machine_capacity,
            camera_count=self.camera_count.value(),
        )
        selection = self._selection_for_fingerprint()
        if selection is None:
            return baseline, False
        try:
            record = self.optimization_store.matching(
                self._machine_key,
                setup_fingerprint(selection),
            )
        except CaptureOptimizationError:
            return baseline, False
        return (record.preset, True) if record is not None else (baseline, False)

    def _selection_for_fingerprint(self) -> PhysicalInputSelection | None:
        cameras: list[CameraInput] = []
        for _row, device_combo, _mode_combo in self.camera_rows[: self.camera_count.value()]:
            catalog = device_combo.currentData()
            if not isinstance(catalog, DeviceModeCatalog):
                return None
            cameras.append(CameraInput(catalog.device, catalog.video_modes[0]))
        microphone_catalog = self.microphone_combo.currentData()
        if not isinstance(microphone_catalog, DeviceModeCatalog):
            return None
        director_index = self.director_combo.currentData()
        if not isinstance(director_index, int):
            director_index = 0
        try:
            return PhysicalInputSelection(
                tuple(cameras),
                MicrophoneInput(
                    microphone_catalog.device,
                    microphone_catalog.audio_modes[0],
                ),
                director_index,
            )
        except ValueError:
            return None

    def _devices_were_changed(self) -> None:
        if self._updating_modes:
            return
        self._refresh_camera_rows()

    def _mode_was_changed(self) -> None:
        if not self._updating_modes:
            self._automatic_modes = False
            # Bind choices to devices so microphone changes and camera moves
            # cannot silently replace an explicit resolution with a preset.
            for _row, device_combo, mode_combo in self.camera_rows[: self.camera_count.value()]:
                catalog = device_combo.currentData()
                mode = mode_combo.currentData()
                if isinstance(catalog, DeviceModeCatalog) and isinstance(mode, VideoMode):
                    self._chosen_video_modes[catalog.device] = mode
            self._update_mode_guidance()

    def _identify_camera(self, slot_index: int) -> None:
        factory = self._preview_factory
        if factory is None or self._preview_dialog is not None:
            return
        _row, device_combo, mode_combo = self.camera_rows[slot_index]
        catalog = device_combo.currentData()
        microphone = self.microphone_combo.currentData()
        if not isinstance(catalog, DeviceModeCatalog) or not isinstance(
            microphone, DeviceModeCatalog
        ):
            self.error_label.setText("Choose a camera and microphone first.")
            return
        selection = PhysicalInputSelection(
            (CameraInput(catalog.device, mode_combo.currentData()),),
            MicrophoneInput(microphone.device, self.audio_mode_combo.currentData()),
        )
        options = (
            {"startup_timeout_ms": PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS}
            if catalog.device.backend_name == PHONE_CAMERA_BACKEND_NAME
            else {}
        )
        dialog = EquipmentPreviewDialog(
            lambda: factory(selection, self._phone_provider),
            f"Camera {slot_index + 1}",
            _device_label(microphone),
            self,
            **options,
        )
        self._preview_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._preview_dialog = None
            dialog.deleteLater()
        self.identify_buttons[slot_index].setFocus()

    def _accept_selection(self) -> None:
        if self._preview_dialog is not None:
            return
        cameras: list[CameraInput] = []
        for _row, device_combo, mode_combo in self.camera_rows[: self.camera_count.value()]:
            catalog = device_combo.currentData()
            mode = mode_combo.currentData()
            if not isinstance(catalog, DeviceModeCatalog) or mode is None:
                self.error_label.setText("Every camera needs a supported video mode.")
                return
            cameras.append(CameraInput(catalog.device, mode))

        microphone_catalog = self.microphone_combo.currentData()
        audio_mode = self.audio_mode_combo.currentData()
        if not isinstance(microphone_catalog, DeviceModeCatalog) or audio_mode is None:
            self.error_label.setText("Select a microphone and supported audio mode.")
            return
        director_index = self.director_combo.currentData()
        if not isinstance(director_index, int):
            self.error_label.setText(
                "Choose a reference camera for this saved setup. Every selected camera will "
                "still analyze its own face view."
            )
            return
        try:
            selection = PhysicalInputSelection(
                tuple(cameras),
                MicrophoneInput(microphone_catalog.device, audio_mode),
                director_index,
            )
        except ValueError as exc:
            self.error_label.setText(str(exc))
            return
        provider = self._phone_provider
        if provider is not None and not any(
            camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME for camera in cameras
        ):
            provider.session.close()
            provider = None
            self._phone_provider = None
        self._selection = selection
        self._choice = PhysicalSetupChoice(
            selection,
            self._active_automatic_preset if self._automatic_modes else None,
            provider,
        )
        self.accept()

    def reject(self) -> None:
        if self._preview_dialog is not None:
            self._preview_dialog.reject()
            return
        provider = self._phone_provider
        self._phone_provider = None
        if provider is not None:
            provider.session.close()
        super().reject()


def choose_physical_inputs(
    inventory: DeviceInventory,
    parent: QWidget | None = None,
    *,
    phone_connector: PhoneConnector | None = None,
    preview_factory: EquipmentPreviewFactory | None = None,
    preview_unavailable_reason: str | None = None,
) -> PhysicalSetupChoice | None:
    dialog = PhysicalSetupDialog(
        inventory,
        parent,
        phone_connector=phone_connector,
        preview_factory=preview_factory,
        preview_unavailable_reason=preview_unavailable_reason,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.choice


def _device_label(catalog: DeviceModeCatalog) -> str:
    device = catalog.device
    duplicate = f" ({device.duplicate_index + 1})" if device.duplicate_index else ""
    system_default = "System default · " if device.is_system_default else ""
    return f"{system_default}{device.display_label}{duplicate}"
