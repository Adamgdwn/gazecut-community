from __future__ import annotations

import sys
from dataclasses import dataclass, field

import pytest
from test_desktop import FakePreviewSession, FakeWorkflow

from gazecut.capture_optimization import CaptureOptimizationStore, MachineCapacity
from gazecut.desktop import (
    DEVICE_FIRST_FRAME_TIMEOUT_MS,
    PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS,
    GazeCutWindow,
)
from gazecut.device_setup import (
    PHONE_CONNECTED_MESSAGE,
    PHONE_RETRY_MESSAGE,
    PHONE_TIMEOUT_MESSAGE,
    PHONE_WAITING_MESSAGE,
    PhoneConnectionDialog,
    PhysicalSetupDialog,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceInventory,
    DeviceModeCatalog,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.windows_media import DirectShowDevice
from gazecut.phone_camera import (
    PHONE_CAMERA_BACKEND_NAME,
    RELIABLE_720P30,
    PhoneCameraError,
    PhoneCameraProofSnapshot,
    PhoneCameraProofState,
    PhoneCameraProvider,
    PhoneCameraSession,
    PhoneCameraState,
)

ENDPOINT_FRAGMENTS = ("rtmp://", "127.0.0.1", "41931", "live/gazecut")


@dataclass
class FakeProof:
    session: PhoneCameraSession
    on_frame: object
    on_snapshot: object
    started: bool = False
    stopped: bool = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> PhoneCameraProofSnapshot:
        self.stopped = True
        return _snapshot(state=PhoneCameraProofState.STOPPED)


class FakeProofFactory:
    def __init__(self) -> None:
        self.proofs: list[FakeProof] = []

    def __call__(self, session, on_frame, on_snapshot) -> FakeProof:
        proof = FakeProof(session, on_frame, on_snapshot)
        self.proofs.append(proof)
        return proof

    @property
    def active(self) -> FakeProof:
        return self.proofs[-1]


def _snapshot(
    *,
    state: PhoneCameraProofState = PhoneCameraProofState.RECEIVING,
    frames_received: int = 30,
    input_codec: str | None = "h264",
    input_width: int | None = 1280,
    input_height: int | None = 720,
    input_frame_rate: float | None = 30.0,
    input_has_audio: bool = False,
) -> PhoneCameraProofSnapshot:
    return PhoneCameraProofSnapshot(
        state=state,
        frames_received=frames_received,
        input_codec=input_codec,
        input_width=input_width,
        input_height=input_height,
        input_frame_rate=input_frame_rate,
        input_has_audio=input_has_audio,
        first_frame_seconds=0.4,
    )


def _dialog(qtbot, factory: FakeProofFactory, **kwargs) -> PhoneConnectionDialog:
    dialog = PhoneConnectionDialog(None, proof_factory=factory, **kwargs)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: bool(factory.proofs), timeout=2000)
    return dialog


def test_dialog_waits_then_proves_frames_and_returns_streaming_provider(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)

    assert dialog.status_label.text() == PHONE_WAITING_MESSAGE
    assert not dialog.use_button.isEnabled()
    assert factory.active.started

    factory.active.on_snapshot(_snapshot())

    assert dialog.status_label.text() == PHONE_CONNECTED_MESSAGE
    assert dialog.use_button.isEnabled()

    dialog.use_button.click()

    provider = dialog.provider
    assert provider is not None
    assert factory.active.stopped
    assert provider.session.state is PhoneCameraState.STREAMING
    assert provider.camera_input().device.backend_name == PHONE_CAMERA_BACKEND_NAME


def test_dialog_threads_private_calibration_identity_without_rendering_it(qtbot) -> None:
    factory = FakeProofFactory()
    identity = "a" * 64
    dialog = _dialog(
        qtbot,
        factory,
        camera_link_profile_identity=identity,
    )

    factory.active.on_snapshot(_snapshot())
    dialog.use_button.click()

    provider = dialog.provider
    assert provider is not None
    assert provider.camera_input().device.calibration_stable_id == identity
    assert identity not in repr(provider.camera_input())


def test_dialog_never_shows_connected_before_enough_decoded_frames(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)

    factory.active.on_snapshot(_snapshot(frames_received=3))

    assert dialog.status_label.text() == PHONE_WAITING_MESSAGE
    assert not dialog.use_button.isEnabled()


def test_dialog_rejects_a_mismatched_stream_without_entering_the_chooser(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)
    session = factory.active.session

    factory.active.on_snapshot(_snapshot(input_width=1920, input_height=1080))

    assert "instead of the Reliable quality" in dialog.status_label.text()
    assert "1280 x 720" in dialog.status_label.text()
    assert not dialog.use_button.isEnabled()
    assert dialog.retry_button.isEnabled()
    assert factory.active.stopped
    assert session.state is PhoneCameraState.CLOSED
    assert dialog.provider is None


def test_dialog_accepts_a_verified_portrait_phone_frame(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)

    factory.active.on_snapshot(_snapshot(input_width=720, input_height=1280))

    message = dialog.status_label.text()
    assert "portrait frame" in message
    assert "live moving frames verified" in message
    assert not dialog.retry_button.isEnabled()
    assert dialog.use_button.isEnabled()


def test_dialog_reports_a_dropped_stream_with_recovery_guidance(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)

    factory.active.on_snapshot(_snapshot(state=PhoneCameraProofState.FAILED))

    assert dialog.status_label.text() == PHONE_RETRY_MESSAGE
    assert dialog.retry_button.isEnabled()


def test_dialog_retry_reopens_receiver_and_sends_a_fresh_phone_request() -> None:
    for message in (PHONE_RETRY_MESSAGE, PHONE_TIMEOUT_MESSAGE):
        assert "Try again" in message
        assert "reopen GazeCut's receiver" in message
        assert "send a fresh request to the phone" in message


def test_dialog_times_out_and_retry_starts_a_fresh_session(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory, connection_timeout_ms=1)

    qtbot.waitUntil(
        lambda: dialog.status_label.text() == PHONE_TIMEOUT_MESSAGE,
        timeout=2000,
    )
    first_session = factory.active.session
    assert factory.active.stopped
    assert first_session.state is PhoneCameraState.CLOSED
    assert dialog.retry_button.isEnabled()

    dialog.retry_button.click()

    assert len(factory.proofs) == 2
    assert factory.active.session is not first_session
    assert dialog.status_label.text() == PHONE_WAITING_MESSAGE


def test_dialog_cancel_stops_the_listener_and_ends_the_session(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)
    session = factory.active.session

    dialog.reject()

    assert factory.active.stopped
    assert session.state is PhoneCameraState.CLOSED
    assert dialog.provider is None


def test_dialog_text_never_carries_endpoint_identity(qtbot) -> None:
    factory = FakeProofFactory()
    dialog = _dialog(qtbot, factory)

    factory.active.on_snapshot(_snapshot(input_width=1920, input_height=1080))
    rendered = " ".join(
        (
            dialog.windowTitle(),
            dialog.status_label.text(),
            PHONE_WAITING_MESSAGE,
            PHONE_TIMEOUT_MESSAGE,
            PHONE_CONNECTED_MESSAGE,
        )
    )

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in rendered


def _inventory(camera_count: int = 3) -> DeviceInventory:
    cameras = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),),
        )
        for index in range(1, camera_count + 1)
    )
    microphones = (
        DeviceModeCatalog(
            DirectShowDevice("audio", "Desk Microphone", "@microphone", 0),
            audio_modes=(AudioMode(2, 16, 48000),),
        ),
    )
    return DeviceInventory(
        cameras,
        microphones,
        selected_h264_encoder="h264_qsv",
        ffmpeg_version="ffmpeg version test",
    )


@dataclass
class FakePhoneConnector:
    provider: PhoneCameraProvider | None
    calls: list[object] = field(default_factory=list)

    def __call__(self, parent) -> PhoneCameraProvider | None:
        self.calls.append(parent)
        return self.provider


def _setup_dialog(qtbot, tmp_path, connector, camera_count: int = 1) -> PhysicalSetupDialog:
    dialog = PhysicalSetupDialog(
        _inventory(camera_count),
        machine_capacity=MachineCapacity(8, 16 * 1024**3, "h264_qsv"),
        optimization_store=CaptureOptimizationStore(tmp_path / "capture-optimization.json"),
        phone_connector=connector,
    )
    qtbot.addWidget(dialog)
    return dialog


def _streaming_provider() -> PhoneCameraProvider:
    session = PhoneCameraSession()
    session.mark_streaming()
    return PhoneCameraProvider(session)


def test_setup_dialog_hides_phone_action_without_a_connector(qtbot, tmp_path) -> None:
    dialog = _setup_dialog(qtbot, tmp_path, connector=None)

    assert dialog.connect_phone_button.isHidden()
    assert len(dialog.camera_rows) == 1


def test_connected_phone_fills_a_new_slot_and_reaches_the_choice(qtbot, tmp_path) -> None:
    provider = _streaming_provider()
    connector = FakePhoneConnector(provider)
    dialog = _setup_dialog(qtbot, tmp_path, connector)

    assert dialog.camera_count.maximum() == 1
    assert len(dialog.camera_rows) == 2

    dialog.connect_phone_button.click()

    assert connector.calls == [dialog]
    assert dialog.camera_count.maximum() == 2
    assert dialog.camera_count.value() == 2
    phone_combo = dialog.camera_rows[1][1]
    selected = phone_combo.currentData()
    assert selected.device.backend_name == PHONE_CAMERA_BACKEND_NAME
    assert selected.device.display_label == "GazeCut Camera"
    assert not dialog.connect_phone_button.isEnabled()
    assert "GazeCut Camera connected" in dialog.phone_status_label.text()

    dialog.director_combo.setCurrentIndex(dialog.director_combo.findData(1))
    dialog._accept_selection()

    choice = dialog.choice
    assert choice is not None
    assert choice.phone_provider is provider
    backends = [camera.device.backend_name for camera in choice.selection.cameras]
    assert backends == ["directshow", PHONE_CAMERA_BACKEND_NAME]
    assert choice.selection.director_camera_index == 1
    assert provider.session.state is PhoneCameraState.STREAMING


def test_phone_can_direct_and_shows_in_director_choices(qtbot, tmp_path) -> None:
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(_streaming_provider()))

    dialog.connect_phone_button.click()

    director_labels = [
        dialog.director_combo.itemText(index) for index in range(dialog.director_combo.count())
    ]
    assert any("GazeCut Camera" in label for label in director_labels)


def test_accepting_without_the_phone_selected_ends_the_session(qtbot, tmp_path) -> None:
    provider = _streaming_provider()
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(provider), camera_count=3)

    dialog.connect_phone_button.click()
    assert dialog.camera_count.value() == 4

    dialog.camera_count.setValue(3)
    dialog.director_combo.setCurrentIndex(dialog.director_combo.findData(0))
    dialog._accept_selection()

    choice = dialog.choice
    assert choice is not None
    assert choice.phone_provider is None
    assert provider.session.state is PhoneCameraState.CLOSED
    assert all(
        camera.device.backend_name != PHONE_CAMERA_BACKEND_NAME
        for camera in choice.selection.cameras
    )


def test_cancelling_the_chooser_ends_a_connected_phone_session(qtbot, tmp_path) -> None:
    provider = _streaming_provider()
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(provider))

    dialog.connect_phone_button.click()
    dialog.reject()

    assert provider.session.state is PhoneCameraState.CLOSED


def test_declined_phone_connection_changes_nothing(qtbot, tmp_path) -> None:
    connector = FakePhoneConnector(None)
    dialog = _setup_dialog(qtbot, tmp_path, connector)

    dialog.connect_phone_button.click()

    assert connector.calls == [dialog]
    assert dialog.camera_count.maximum() == 1
    assert dialog.connect_phone_button.isEnabled()
    assert dialog.phone_status_label.text() == ""


def test_one_local_camera_plus_phone_offers_two_slots(qtbot, tmp_path) -> None:
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(_streaming_provider()))

    dialog.connect_phone_button.click()
    dialog.director_combo.setCurrentIndex(dialog.director_combo.findData(0))
    dialog._accept_selection()

    assert dialog.selection is not None
    assert len(dialog.selection.cameras) == 2


def test_second_phone_slot_is_rejected_as_the_same_camera(qtbot, tmp_path) -> None:
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(_streaming_provider()), 2)

    dialog.connect_phone_button.click()
    assert dialog.camera_count.value() == 3
    for row_index in (1, 2):
        combo = dialog.camera_rows[row_index][1]
        combo.setCurrentIndex(combo.count() - 1)
    dialog.director_combo.setCurrentIndex(dialog.director_combo.findData(0))

    dialog._accept_selection()

    assert dialog.selection is None
    assert "same physical camera" in dialog.error_label.text()


def test_phone_pseudonym_is_used_verbatim_and_carries_no_endpoint(qtbot, tmp_path) -> None:
    provider = _streaming_provider()
    dialog = _setup_dialog(qtbot, tmp_path, FakePhoneConnector(provider))

    dialog.connect_phone_button.click()
    rendered = f"{dialog.phone_status_label.text()} {provider.camera_input()!r}"

    for fragment in ENDPOINT_FRAGMENTS:
        assert fragment not in rendered
    assert RELIABLE_720P30.operator_label in dialog.phone_status_label.text()


def _window(qtbot) -> GazeCutWindow:
    workflow = FakeWorkflow()
    window = GazeCutWindow(
        FakePreviewSession(),
        workflow=workflow,
        executables=workflow.executables,
        auto_start=False,
    )
    qtbot.addWidget(window)
    return window


def _mixed_selection(provider: PhoneCameraProvider) -> PhysicalInputSelection:
    camera = CameraInput(
        DirectShowDevice("video", "Camera 1", "@camera-1", 0),
        VideoMode(1920, 1080, 30, codec="mjpeg"),
    )
    microphone = MicrophoneInput(
        DirectShowDevice("audio", "Desk Microphone", "@microphone", 0),
        AudioMode(2, 16, 48000),
    )
    return PhysicalInputSelection((camera, provider.camera_input()), microphone)


@pytest.mark.skipif(
    not sys.platform.startswith("win"),
    reason="the mixed phone router keeps the Windows DirectShow host backend",
)
def test_desktop_router_registers_the_adopted_phone_provider(qtbot) -> None:
    window = _window(qtbot)
    provider = _streaming_provider()
    window._adopt_phone_camera_provider(provider)
    selection = _mixed_selection(provider)

    router = window._selection_input_router(selection)

    assert set(router.provider_names) == {"directshow", PHONE_CAMERA_BACKEND_NAME}
    assert window._selection_input_router(selection) is router
    router.validate_selection(selection)
    window.close()


def test_desktop_refuses_a_phone_selection_without_a_live_session(qtbot) -> None:
    window = _window(qtbot)
    provider = _streaming_provider()

    with pytest.raises(PhoneCameraError, match="fresh phone connection"):
        window._selection_input_router(_mixed_selection(provider))
    window.close()


def test_desktop_adopting_new_hardware_closes_the_previous_phone_session(qtbot) -> None:
    window = _window(qtbot)
    first = _streaming_provider()
    second = _streaming_provider()

    window._adopt_phone_camera_provider(first)
    window._adopt_phone_camera_provider(second)

    assert first.session.state is PhoneCameraState.CLOSED
    assert second.session.state is PhoneCameraState.STREAMING

    window._adopt_phone_camera_provider(None)

    assert second.session.state is PhoneCameraState.CLOSED
    window.close()


def test_desktop_extends_first_frame_timeout_while_a_phone_is_adopted(qtbot) -> None:
    window = _window(qtbot)
    provider = _streaming_provider()

    assert window._first_frame_timeout_ms() == DEVICE_FIRST_FRAME_TIMEOUT_MS
    window._adopt_phone_camera_provider(provider)
    assert window._first_frame_timeout_ms() == PHONE_DEVICE_FIRST_FRAME_TIMEOUT_MS
    window._adopt_phone_camera_provider(None)
    assert window._first_frame_timeout_ms() == DEVICE_FIRST_FRAME_TIMEOUT_MS
    window.close()


def test_desktop_close_ends_the_phone_session(qtbot) -> None:
    window = _window(qtbot)
    provider = _streaming_provider()
    window._adopt_phone_camera_provider(provider)

    window.close()

    assert provider.session.state is PhoneCameraState.CLOSED
