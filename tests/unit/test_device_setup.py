import json
from dataclasses import replace
from pathlib import Path

import pytest

from gazecut.capture_optimization import (
    CaptureOptimizationStore,
    CapturePreset,
    MachineCapacity,
    machine_fingerprint,
    setup_fingerprint,
)
from gazecut.device_setup import DeviceInventory, PhysicalSetupDialog
from gazecut.media.devices import (
    AudioMode,
    DeviceModeCatalog,
    MediaDevice,
    MediaModeError,
    VideoMode,
    recording_device_inventory,
)
from gazecut.media.windows_media import DirectShowDevice, parse_video_modes


def _inventory() -> DeviceInventory:
    cameras = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(
                VideoMode(1280, 720, 30, codec="mjpeg"),
                VideoMode(640, 480, 30, pixel_format="yuyv422"),
            ),
        )
        for index in range(1, 4)
    )
    microphones = (
        DeviceModeCatalog(
            DirectShowDevice("audio", "Desk Microphone", "@microphone", 0),
            audio_modes=(
                AudioMode(1, 16, 44100),
                AudioMode(2, 16, 48000),
            ),
        ),
    )
    return DeviceInventory(
        cameras,
        microphones,
        unavailable_audio_devices=1,
        selected_h264_encoder="h264_qsv",
        ffmpeg_version="ffmpeg version test",
    )


def _quality_and_efficiency_inventory() -> DeviceInventory:
    cameras = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(
                VideoMode(1920, 1080, 30, codec="mjpeg"),
                VideoMode(1280, 720, 30, codec="mjpeg"),
                VideoMode(1280, 720, 30, pixel_format="yuyv422"),
                VideoMode(3840, 2160, 30, codec="mjpeg"),
            ),
        )
        for index in range(1, 4)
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


def _dialog(inventory: DeviceInventory, tmp_path) -> PhysicalSetupDialog:
    return PhysicalSetupDialog(
        inventory,
        machine_capacity=MachineCapacity(8, 16 * 1024**3, "h264_qsv"),
        optimization_store=CaptureOptimizationStore(tmp_path / "capture-optimization.json"),
    )


def _choose_director(dialog: PhysicalSetupDialog, camera_index: int = 0) -> None:
    dialog.director_combo.setCurrentIndex(dialog.director_combo.findData(camera_index))


def test_setup_defaults_to_unique_devices_and_preferred_modes(qtbot, tmp_path) -> None:
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)

    assert dialog.camera_count.value() == 3
    assert [row[1].currentText() for row in dialog.camera_rows] == [
        "Camera 1",
        "Camera 2",
        "Camera 3",
    ]
    assert all("1280 x 720" in row[2].currentText() for row in dialog.camera_rows)
    assert "48 kHz" in dialog.audio_mode_combo.currentText()
    assert "1 device(s) could not be used" in dialog.unavailable_label.text()
    assert not dialog.unavailable_label.isHidden()
    assert not dialog.error_label.text()
    assert dialog.windowTitle() == "Choose cameras and microphone"
    assert dialog.continue_button.text() == "Continue"
    assert dialog.continue_button.property("buttonRole") == "primary"
    assert dialog.director_combo.count() == 4
    assert dialog.director_combo.currentText().startswith("Camera 1 · ")
    assert dialog.continue_button.isEnabled()
    assert all(not row[2].isHidden() for row in dialog.camera_rows)
    assert dialog.audio_mode_combo.isHidden()

    dialog.advanced_capture_button.click()

    assert all(not row[2].isHidden() for row in dialog.camera_rows)
    assert not dialog.audio_mode_combo.isHidden()
    assert "manual choice" in dialog.mode_guidance.text()
    assert not dialog.unavailable_label.isHidden()

    dialog._accept_selection()

    assert dialog.selection is not None
    assert len(dialog.selection.cameras) == 3
    assert dialog.selection.director_camera_index == 0


def test_recorded_c920_choices_hide_unusable_slow_mode_and_keep_1080p(qtbot, tmp_path) -> None:
    evidence = json.loads(
        (Path(__file__).parents[1] / "fixtures/device-compatibility/windows-c920.json").read_text()
    )
    inventory = _inventory()
    camera = replace(
        inventory.video_catalogs[0], video_modes=parse_video_modes(evidence["advertised_modes"])
    )
    dialog = _dialog(replace(inventory, video_catalogs=(camera,)), tmp_path)
    qtbot.addWidget(dialog)

    for advanced in (False, True):
        dialog.advanced_capture_button.setChecked(advanced)
        modes = dialog.camera_rows[0][2]
        assert modes.count() == 1
        assert "1080p" in modes.currentText()
        assert modes.currentData() == VideoMode(**evidence["accepted_mode"])
    dialog._accept_selection()
    assert dialog.selection.cameras[0].mode.fps == 30


@pytest.mark.parametrize("backend_name", ["directshow", "v4l2-pulse", "avfoundation"])
def test_recording_choices_exclude_only_modes_below_live_preview_rate(backend_name) -> None:
    inventory = _inventory()
    modes = tuple(VideoMode(1280, 720, fps, codec="mjpeg") for fps in (2, 5, 7.5, 10, 15, 24, 30))
    camera = replace(
        inventory.video_catalogs[0],
        device=MediaDevice("video", "Camera", backend_name, "@camera"),
        video_modes=modes,
    )
    filtered = recording_device_inventory(replace(inventory, video_catalogs=(camera,)))
    assert tuple(mode.fps for mode in filtered.video_catalogs[0].video_modes) == (10, 15, 24, 30)
    assert camera.video_modes == modes
    assert recording_device_inventory(filtered) == filtered


def test_slow_only_camera_is_skipped_and_no_remaining_camera_explains_why() -> None:
    inventory = _inventory()
    camera = replace(
        inventory.video_catalogs[0], video_modes=(VideoMode(2304, 1296, 2, pixel_format="yuyv422"),)
    )
    filtered = recording_device_inventory(
        replace(inventory, video_catalogs=(camera, inventory.video_catalogs[1]))
    )
    assert filtered.video_catalogs == (inventory.video_catalogs[1],)
    assert filtered.unavailable_video_devices == 1
    with pytest.raises(MediaModeError, match="No camera reported a recording mode at 10 fps"):
        recording_device_inventory(replace(inventory, video_catalogs=(camera,)))


@pytest.mark.parametrize("slow_only", [False, True])
def test_discovery_filters_recording_modes_before_offering_cameras(slow_only) -> None:
    from types import SimpleNamespace

    from gazecut.device_setup import DeviceDiscoveryError, discover_device_inventory
    from gazecut.media.ffmpeg import FfmpegExecutables

    inventory = _inventory()
    modes = (VideoMode(2304, 1296, 2, pixel_format="yuyv422"),)
    if not slow_only:
        modes += (VideoMode(1920, 1080, 30, codec="mjpeg"),)
    catalogs = (
        replace(inventory.video_catalogs[0], video_modes=modes),
        inventory.audio_catalogs[0],
    )
    backend = SimpleNamespace(
        capability_diagnostic=lambda *_args, **_kwargs: SimpleNamespace(
            ready=True,
            devices=tuple(c.device for c in catalogs),
            selected_h264_encoder="h264_qsv",
            ffmpeg_version="fixture",
        ),
        probe_modes=lambda _ffmpeg, device: next(c for c in catalogs if c.device == device),
    )
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test")
    if slow_only:
        with pytest.raises(DeviceDiscoveryError, match="10 fps or faster"):
            discover_device_inventory(executables, backend)
    else:
        discovered = discover_device_inventory(executables, backend)
        assert discovered.video_catalogs[0].video_modes == (modes[1],)


def test_four_camera_setup_scrolls_while_actions_stay_visible(qtbot, tmp_path) -> None:
    inventory = _inventory()
    fourth_camera = DeviceModeCatalog(
        DirectShowDevice("video", "Camera 4", "@camera-4", 0),
        video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),),
    )
    dialog = _dialog(
        replace(inventory, video_catalogs=(*inventory.video_catalogs, fourth_camera)),
        tmp_path,
    )
    qtbot.addWidget(dialog)
    dialog.camera_count.setValue(4)
    dialog.advanced_capture_button.click()
    dialog.resize(720, 520)
    dialog.show()

    qtbot.waitUntil(lambda: dialog.selection_scroll.viewport().height() > 0)

    assert dialog.selection_scroll.verticalScrollBar().maximum() > 0
    for button in (dialog.cancel_button, dialog.continue_button):
        assert button.isVisible()
        assert button.visibleRegion().boundingRect().height() == button.height()


def test_setup_preserves_an_explicit_reference_camera_separately_from_camera_order(
    qtbot,
    tmp_path,
) -> None:
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    _choose_director(dialog, 1)

    dialog._accept_selection()

    assert dialog.selection is not None
    assert [camera.device.display_label for camera in dialog.selection.cameras] == [
        "Camera 1",
        "Camera 2",
        "Camera 3",
    ]
    assert dialog.selection.director_camera_index == 1


def test_setup_uses_camera_one_as_the_visible_default_reference(qtbot, tmp_path) -> None:
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)

    dialog._accept_selection()

    assert dialog.selection is not None
    assert dialog.selection.director_camera_index == 0
    assert dialog.director_combo.currentText().startswith("Camera 1 · ")


def test_setup_labels_and_preselects_system_default_microphone(qtbot, tmp_path) -> None:
    inventory = _inventory()
    secondary = DeviceModeCatalog(
        DirectShowDevice("audio", "Secondary Microphone", "@secondary", 0),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    system_default = DeviceModeCatalog(
        MediaDevice(
            "audio",
            "Preferred Microphone",
            "fixture",
            "preferred",
            "fixture:preferred",
            is_system_default=True,
        ),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    inventory = replace(inventory, audio_catalogs=(system_default, secondary))

    dialog = _dialog(inventory, tmp_path)
    qtbot.addWidget(dialog)

    assert dialog.microphone_combo.currentData().device.is_system_default
    assert dialog.microphone_combo.currentText().startswith("System default · ")


def test_setup_rejects_same_camera_in_two_slots(qtbot, tmp_path) -> None:
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    dialog.camera_count.setValue(2)
    dialog.camera_rows[1][1].setCurrentIndex(0)
    _choose_director(dialog)

    dialog._accept_selection()

    assert dialog.selection is None
    assert "same physical camera" in dialog.error_label.text()


def test_removing_builtin_camera_preserves_external_mac_inputs(qtbot, tmp_path) -> None:
    from gazecut.media.backend import CaptureInputPurpose
    from gazecut.media.macos_media import MacMediaBackend

    mode = VideoMode(1280, 720, 30, pixel_format="yuv420p")
    cameras = tuple(
        DeviceModeCatalog(
            MediaDevice("video", label, "avfoundation", f"fixture:{index}", label),
            video_modes=(mode,),
        )
        for index, label in enumerate(("Built-in camera", "EMEET", "Logitech"))
    )
    microphone = DeviceModeCatalog(
        MediaDevice("audio", "Microphone", "avfoundation", "fixture:mic", "Microphone"),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    dialog = _dialog(DeviceInventory(cameras, (microphone,)), tmp_path)
    qtbot.addWidget(dialog)

    dialog._camera_remove_btns[0].click()
    dialog.continue_button.click()

    assert dialog.selection is not None
    assert [camera.device.display_label for camera in dialog.selection.cameras] == [
        "EMEET",
        "Logitech",
    ]
    backend = MacMediaBackend(physical_operations_enabled=True)
    assert [
        backend.input_arguments(camera, purpose=CaptureInputPurpose.DEVICE_CHECK)[-1]
        for camera in dialog.selection.cameras
    ] == ["EMEET:none", "Logitech:none"]


def test_three_camera_setup_uses_lower_load_modes_without_changing_two_camera_default(
    qtbot,
    tmp_path,
) -> None:
    dialog = _dialog(_quality_and_efficiency_inventory(), tmp_path)
    qtbot.addWidget(dialog)

    efficient_mode = VideoMode(1280, 720, 30, codec="mjpeg")
    quality_mode = VideoMode(1920, 1080, 30, codec="mjpeg")
    assert dialog.camera_count.value() == 3
    assert all(row[2].currentData() == efficient_mode for row in dialog.camera_rows)
    assert all("AUTO BALANCED" in row[2].currentText() for row in dialog.camera_rows)
    assert "automatic balanced" in dialog.mode_guidance.text().lower()
    assert all(row[2].count() == 4 for row in dialog.camera_rows)

    dialog.camera_count.setValue(2)

    assert all(row[2].currentData() == quality_mode for row in dialog.camera_rows)
    assert all("AUTO BALANCED" in row[2].currentText() for row in dialog.camera_rows)
    assert dialog.director_combo.count() == 3

    dialog.camera_count.setValue(3)

    assert all(row[2].currentData() == efficient_mode for row in dialog.camera_rows)
    assert dialog.director_combo.count() == 4


def test_setup_reuses_verified_preset_and_preserves_manual_override(qtbot, tmp_path) -> None:
    inventory = _quality_and_efficiency_inventory()
    capacity = MachineCapacity(8, 16 * 1024**3, "h264_qsv")
    store = CaptureOptimizationStore(tmp_path / "capture-optimization.json")
    initial = PhysicalSetupDialog(
        inventory,
        machine_capacity=capacity,
        optimization_store=store,
    )
    qtbot.addWidget(initial)
    _choose_director(initial)
    initial._accept_selection()
    assert initial.selection is not None
    store.remember(
        machine_fingerprint(capacity, inventory.ffmpeg_version),
        setup_fingerprint(initial.selection),
        CapturePreset.QUALITY,
    )

    remembered = PhysicalSetupDialog(
        inventory,
        machine_capacity=capacity,
        optimization_store=store,
    )
    qtbot.addWidget(remembered)

    assert all(row[2].currentData().width == 1920 for row in remembered.camera_rows)
    assert "remembered for this pc and setup" in remembered.mode_guidance.text().lower()

    remembered.camera_rows[0][2].setCurrentIndex(1)
    _choose_director(remembered)
    remembered._accept_selection()

    assert remembered.choice is not None
    assert remembered.choice.automatic_preset is None


def test_identification_follows_selected_device_and_mic_after_reordering(qtbot, tmp_path):
    from PySide6.QtCore import Qt, QTimer
    from test_desktop import FakePreviewSession

    inventory = _inventory()
    cameras = tuple(
        replace(catalog, device=DirectShowDevice("video", "Same model", f"@unit-{i}", i))
        for i, catalog in enumerate(inventory.video_catalogs[:2])
    )
    extra_mic = replace(
        inventory.audio_catalogs[0],
        device=DirectShowDevice("audio", "Second microphone", "@second-mic", 0),
    )
    seen = []
    sessions = []

    def factory(selection, provider):
        assert provider is None
        assert not any(s.is_running for s in sessions)
        seen.append(selection)
        session = FakePreviewSession()
        sessions.append(session)
        return session

    def identify(dialog, button):
        def interact():
            preview = dialog._preview_dialog
            try:
                qtbot.waitUntil(lambda: bool(sessions) and sessions[-1].is_running)
                dialog._accept_selection()
                assert dialog.choice is None
            finally:
                preview.reject()

        QTimer.singleShot(0, interact)
        button.setFocus()
        qtbot.keyClick(button, Qt.Key.Key_Space)
        assert dialog._preview_dialog is None
        assert not sessions[-1].is_running

    for catalogs in (cameras, tuple(reversed(cameras))):
        dialog = PhysicalSetupDialog(
            replace(
                inventory,
                video_catalogs=catalogs,
                audio_catalogs=(*inventory.audio_catalogs, extra_mic),
            ),
            optimization_store=CaptureOptimizationStore(tmp_path / "optimization.json"),
            machine_capacity=MachineCapacity(8, 16 * 1024**3, "h264_qsv"),
            preview_factory=factory,
        )
        qtbot.addWidget(dialog)
        dialog.show()
        # Explicitly reselect the intended physical unit, independent of inventory order.
        index = next(
            i for i, c in enumerate(catalogs) if c.device.stable_id == cameras[1].device.stable_id
        )
        dialog.camera_rows[0][1].setCurrentIndex(index)
        dialog.camera_rows[1][1].setCurrentIndex(1 - index)
        dialog.microphone_combo.setCurrentIndex(1)
        identify(dialog, dialog.identify_buttons[0])
        identify(dialog, dialog.check_sound_button)
        assert seen[-1].cameras[0].device == cameras[1].device
        assert seen[-1].microphone.device == extra_mic.device
        dialog.continue_button.click()
        assert dialog.selection.cameras[0] == seen[-1].cameras[0]
        assert dialog.selection.microphone == seen[-1].microphone
    assert not (tmp_path / "optimization.json").exists()
    assert all(session.stop_calls == 1 for session in sessions)


def test_single_camera_hides_reference_override_but_keeps_identification(qtbot, tmp_path):
    inventory = _inventory()
    dialog = _dialog(replace(inventory, video_catalogs=inventory.video_catalogs[:1]), tmp_path)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.advanced_capture_button.click()
    assert dialog.director_row.isHidden()
    assert dialog.director_guidance.isHidden()
    assert dialog.identify_buttons[0].isVisible()
    dialog.continue_button.click()
    assert dialog.selection.director_camera_index == 0


def test_reference_override_is_available_under_advanced_settings(qtbot, tmp_path):
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    assert dialog.director_row.isHidden()
    dialog.advanced_capture_button.click()
    assert not dialog.director_row.isHidden()
    _choose_director(dialog, 1)
    dialog.advanced_capture_button.click()
    dialog.continue_button.click()
    assert dialog.selection.director_camera_index == 1


def test_scaled_advanced_modes_keep_device_actions_inside_the_scrolling_card(qtbot, tmp_path):
    from gazecut.desktop import APPLICATION_STYLE

    inventory = _inventory()
    inventory = replace(
        inventory,
        video_catalogs=tuple(
            replace(
                catalog,
                device=DirectShowDevice("video", "Long device name " * 12, f"@long-{index}", 0),
            )
            for index, catalog in enumerate(inventory.video_catalogs)
        ),
    )
    dialog = _dialog(inventory, tmp_path)
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(APPLICATION_STYLE)
    dialog.resize(720, 520)
    dialog.advanced_capture_button.click()
    dialog.show()
    qtbot.waitUntil(lambda: dialog.selection_scroll.viewport().height() > 0)
    for index, (row, device_combo, mode_combo) in enumerate(dialog.camera_rows):
        dialog.selection_scroll.ensureWidgetVisible(row)
        qtbot.wait(10)
        for control in (
            device_combo,
            mode_combo,
            dialog.identify_buttons[index],
            dialog._camera_remove_btns[index],
        ):
            assert control.visibleRegion().boundingRect() == control.rect()
    dialog.selection_scroll.ensureWidgetVisible(dialog.check_sound_button)
    qtbot.wait(10)
    assert (
        dialog.check_sound_button.visibleRegion().boundingRect() == dialog.check_sound_button.rect()
    )
    dialog.close()


def test_uhd_choice_sets_three_then_two_cameras_and_reports_output(qtbot, tmp_path):
    dialog = _dialog(_quality_and_efficiency_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    assert "1080p" in dialog.output_resolution_label.text()
    dialog.uhd_button.click()
    assert "3 of 3 cameras in 4K" in dialog.output_resolution_label.text()
    assert not dialog._automatic_modes
    for _row, _device, combo in dialog.camera_rows:
        assert combo.currentData() == VideoMode(3840, 2160, 30, codec="mjpeg")
    dialog.camera_count.setValue(2)
    assert "2 of 2 cameras in 4K" in dialog.output_resolution_label.text()
    dialog.camera_rows[1][2].setCurrentIndex(0)
    assert "1 of 2 cameras in 4K" in dialog.output_resolution_label.text()
    assert "enlarged" in dialog.output_resolution_label.text()
    dialog.camera_rows[0][2].setCurrentIndex(0)
    assert "1080p" in dialog.output_resolution_label.text()


def test_uhd_choice_unavailable_for_hd_cameras(qtbot, tmp_path):
    dialog = _dialog(_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    assert not dialog.uhd_button.isEnabled()
    assert "1080p" in dialog.output_resolution_label.text()


def test_visible_camera_resolutions_allow_mixed_4k_and_hd(qtbot, tmp_path):
    inventory = _quality_and_efficiency_inventory()
    inventory = replace(
        inventory,
        video_catalogs=(inventory.video_catalogs[0], _inventory().video_catalogs[1]),
    )
    dialog = _dialog(inventory, tmp_path)
    qtbot.addWidget(dialog)
    dialog.show()
    assert not dialog.advanced_capture_button.isChecked()
    first_mode = dialog.camera_rows[0][2]
    second_mode = dialog.camera_rows[1][2]
    assert first_mode.isVisible() and second_mode.isVisible()
    original_hd_mode = second_mode.currentData()
    uhd_index = next(
        i for i in range(first_mode.count()) if first_mode.itemText(i).startswith("4K (")
    )
    assert not any("4K" in second_mode.itemText(i) for i in range(second_mode.count()))
    first_mode.setCurrentIndex(uhd_index)
    assert second_mode.currentData() == original_hd_mode
    assert "1 of 2 cameras in 4K" in dialog.output_resolution_label.text()
    assert "enlarged" in dialog.output_resolution_label.text()
    dialog.advanced_capture_button.click()
    dialog.advanced_capture_button.click()
    assert first_mode.isVisible() and second_mode.isVisible()
    dialog.continue_button.click()
    assert dialog.choice is not None
    assert dialog.choice.automatic_preset is None
    assert dialog.selection.cameras[0].mode == VideoMode(3840, 2160, 30, codec="mjpeg")
    assert dialog.selection.cameras[1].mode == original_hd_mode


@pytest.mark.parametrize("use_uhd_button", [True, False])
@pytest.mark.parametrize("camera_count", [2, 3])
def test_explicit_4k_survives_microphone_change_and_acceptance(
    qtbot, tmp_path, use_uhd_button, camera_count
):
    from pathlib import Path

    from gazecut.director import CameraCalibration
    from gazecut.media.ffmpeg import FfmpegExecutables
    from gazecut.media.physical import source_spec_for_selection
    from gazecut.physical_setup import PhysicalCalibrationQuality, PhysicalRecordingSetup
    from gazecut.workflow import PhysicalRecordingWorkflow

    inventory = _quality_and_efficiency_inventory()
    second_mic = replace(
        inventory.audio_catalogs[0],
        device=DirectShowDevice("audio", "Second microphone", "@second-mic", 0),
    )
    dialog = _dialog(
        replace(inventory, audio_catalogs=(*inventory.audio_catalogs, second_mic)), tmp_path
    )
    qtbot.addWidget(dialog)
    dialog.camera_count.setValue(camera_count)
    uhd = VideoMode(3840, 2160, 30, codec="mjpeg")
    if use_uhd_button:
        dialog.uhd_button.click()
    else:
        dialog.advanced_capture_button.click()
        for _row, _device, modes in dialog.camera_rows:
            modes.setCurrentIndex(next(i for i in range(modes.count()) if modes.itemData(i) == uhd))

    dialog.microphone_combo.setCurrentIndex(1)

    assert (
        f"{camera_count} of {camera_count} cameras in 4K" in dialog.output_resolution_label.text()
    )
    dialog.continue_button.click()
    assert dialog.choice is not None
    assert dialog.choice.automatic_preset is None
    assert dialog.selection.microphone.device == second_mic.device
    assert all(camera.mode == uhd for camera in dialog.selection.cameras)
    source_spec = source_spec_for_selection(dialog.selection)
    assert (source_spec.tile_width, source_spec.tile_height) == (3840, 2160)
    setup = PhysicalRecordingSetup.from_selection(dialog.selection)
    workflow = PhysicalRecordingWorkflow(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        ffmpeg_version="test",
        encoder="h264_nvenc",
        setup=setup,
        calibrations=tuple(
            CameraCalibration(camera.camera_id, (0, 0, 1), 14) for camera in setup.cameras
        ),
        calibration_quality=tuple(
            PhysicalCalibrationQuality(camera.camera_id, 16, 16, 1) for camera in setup.cameras
        ),
        output_root=tmp_path,
    )
    assert (workflow.final_spec.width, workflow.final_spec.height) == (3840, 2160)
    assert (workflow.source_spec.width, workflow.source_spec.height) == (
        7680,
        2160 if camera_count == 2 else 4320,
    )
    workflow.close()


def test_manual_modes_follow_devices_through_reordering_and_removal(qtbot, tmp_path):
    dialog = _dialog(_quality_and_efficiency_inventory(), tmp_path)
    qtbot.addWidget(dialog)
    expected = [
        VideoMode(3840, 2160, 30, codec="mjpeg"),
        VideoMode(1920, 1080, 30, codec="mjpeg"),
        VideoMode(1280, 720, 30, pixel_format="yuyv422"),
    ]
    for (_row, _device, modes), mode in zip(dialog.camera_rows, expected, strict=True):
        modes.setCurrentIndex(next(i for i in range(modes.count()) if modes.itemData(i) == mode))

    dialog.camera_rows[0][1].setCurrentIndex(2)
    dialog.camera_rows[2][1].setCurrentIndex(0)
    assert [row[2].currentData() for row in dialog.camera_rows] == expected[::-1]
    dialog._camera_remove_btns[1].click()
    dialog.continue_button.click()

    assert dialog.choice is not None
    assert dialog.choice.automatic_preset is None
    assert [camera.mode for camera in dialog.selection.cameras] == [expected[2], expected[0]]
    assert "1 of 2 cameras in 4K" in dialog.output_resolution_label.text()


def test_replacing_4k_camera_with_hd_camera_uses_only_supported_modes(qtbot, tmp_path):
    inventory = _quality_and_efficiency_inventory()
    hd_camera = replace(
        inventory.video_catalogs[2], video_modes=(VideoMode(1280, 720, 30, codec="mjpeg"),)
    )
    dialog = _dialog(
        replace(inventory, video_catalogs=(*inventory.video_catalogs[:2], hd_camera)), tmp_path
    )
    qtbot.addWidget(dialog)
    dialog.camera_count.setValue(2)
    dialog.uhd_button.click()
    dialog.camera_rows[1][1].setCurrentIndex(2)
    dialog.continue_button.click()

    assert dialog.choice is not None
    assert dialog.choice.automatic_preset is None
    assert dialog.selection.cameras[0].mode.width == 3840
    assert dialog.selection.cameras[1].mode == hd_camera.video_modes[0]
    assert "1 of 2 cameras in 4K" in dialog.output_resolution_label.text()
    assert "enlarged" in dialog.output_resolution_label.text()


def test_hidden_phone_slot_cannot_overwrite_active_camera_resolution(qtbot, tmp_path):
    dialog = PhysicalSetupDialog(
        _quality_and_efficiency_inventory(),
        machine_capacity=MachineCapacity(8, 16 * 1024**3, "h264_qsv"),
        optimization_store=CaptureOptimizationStore(tmp_path / "capture-optimization.json"),
        phone_connector=lambda _parent: None,
    )
    qtbot.addWidget(dialog)
    assert len(dialog.camera_rows) == 4
    dialog.uhd_button.click()
    dialog.camera_count.setValue(2)
    dialog.continue_button.click()

    assert dialog.choice is not None
    assert dialog.choice.automatic_preset is None
    assert all(camera.mode.width == 3840 for camera in dialog.selection.cameras)
