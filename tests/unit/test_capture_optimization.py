from __future__ import annotations

import json
import sys

import pytest
from owner_only_modes import (
    assert_owner_only_directory_on_posix,
    assert_owner_only_file_on_posix,
)

import gazecut.capture_optimization as capture_optimization
from gazecut.capture_optimization import (
    CaptureLoadLevel,
    CaptureOptimizationStore,
    CapturePreset,
    CaptureResourceSample,
    MachineCapacity,
    assess_capture_load,
    machine_fingerprint,
    recommended_capture_preset,
    sample_capture_resources,
    selection_for_preset,
    setup_fingerprint,
)
from gazecut.device_setup import DeviceInventory
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    DeviceModeCatalog,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.windows_media import DirectShowDevice


def _inventory_and_selection() -> tuple[DeviceInventory, PhysicalInputSelection]:
    camera_catalogs = tuple(
        DeviceModeCatalog(
            DirectShowDevice("video", f"Camera {index}", f"@camera-{index}", 0),
            video_modes=(
                VideoMode(1920, 1080, 30, codec="mjpeg"),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
        )
        for index in range(1, 4)
    )
    microphone = DeviceModeCatalog(
        DirectShowDevice("audio", "Microphone", "@microphone", 0),
        audio_modes=(AudioMode(2, 16, 48000),),
    )
    inventory = DeviceInventory(
        camera_catalogs,
        (microphone,),
        selected_h264_encoder="h264_qsv",
        ffmpeg_version="ffmpeg version test",
    )
    selection = PhysicalInputSelection(
        tuple(CameraInput(catalog.device, catalog.video_modes[0]) for catalog in camera_catalogs),
        MicrophoneInput(microphone.device, microphone.audio_modes[0]),
    )
    return inventory, selection


def _sample(
    at: float,
    *,
    total_cpu: float,
    idle_cpu: float,
    gazecut_cpu: float,
    ffmpeg_cpu: float,
) -> CaptureResourceSample:
    return CaptureResourceSample(
        captured_at_monotonic=at,
        logical_processors=8,
        system_total_cpu_seconds=total_cpu,
        system_idle_cpu_seconds=idle_cpu,
        gazecut_cpu_seconds=gazecut_cpu,
        ffmpeg_cpu_seconds=ffmpeg_cpu,
        gazecut_working_set_bytes=200 * 1024**2,
        ffmpeg_working_set_bytes=250 * 1024**2,
    )


def test_machine_recommendation_uses_conservative_bounded_tiers() -> None:
    assert (
        recommended_capture_preset(MachineCapacity(4, 8 * 1024**3, "libx264"), camera_count=2)
        is CapturePreset.RELIABLE
    )
    assert (
        recommended_capture_preset(MachineCapacity(8, 16 * 1024**3, "h264_qsv"), camera_count=3)
        is CapturePreset.BALANCED
    )
    assert (
        recommended_capture_preset(MachineCapacity(16, 32 * 1024**3, "h264_nvenc"), camera_count=4)
        is CapturePreset.QUALITY
    )


def test_capture_presets_choose_quality_or_lower_load_modes() -> None:
    inventory, selection = _inventory_and_selection()
    selection = PhysicalInputSelection(selection.cameras, selection.microphone, 1)

    quality = selection_for_preset(
        inventory.video_catalogs,
        selection,
        CapturePreset.QUALITY,
    )
    balanced = selection_for_preset(
        inventory.video_catalogs,
        selection,
        CapturePreset.BALANCED,
    )
    reliable = selection_for_preset(
        inventory.video_catalogs,
        selection,
        CapturePreset.RELIABLE,
    )

    assert all(camera.mode.width == 1920 for camera in quality.cameras)
    assert all(camera.mode.width == 1280 for camera in balanced.cameras)
    assert reliable == balanced
    assert quality.director_camera_index == 1
    assert balanced.director_camera_index == 1


def test_presets_pass_the_phone_camera_slot_through_unchanged() -> None:
    from gazecut.phone_camera import PhoneCameraProvider, PhoneCameraSession

    inventory, selection = _inventory_and_selection()
    phone_camera = PhoneCameraProvider(PhoneCameraSession()).camera_input()
    with_phone = PhysicalInputSelection(
        (*selection.cameras, phone_camera),
        selection.microphone,
    )

    adjusted = selection_for_preset(
        inventory.video_catalogs,
        with_phone,
        CapturePreset.RELIABLE,
    )

    assert adjusted.cameras[-1] == phone_camera
    assert all(camera.mode.width == 1280 for camera in adjusted.cameras[:-1])


def test_capture_load_assessment_distinguishes_headroom_and_constraint() -> None:
    start = _sample(0, total_cpu=100, idle_cpu=40, gazecut_cpu=1, ffmpeg_cpu=1)
    headroom = assess_capture_load(
        start,
        _sample(10, total_cpu=180, idle_cpu=80, gazecut_cpu=2, ffmpeg_cpu=4),
    )
    constrained = assess_capture_load(
        start,
        _sample(10, total_cpu=180, idle_cpu=42, gazecut_cpu=20, ffmpeg_cpu=40),
    )

    assert headroom.level is CaptureLoadLevel.HEADROOM
    assert headroom.system_cpu_percent == 50
    assert constrained.level is CaptureLoadLevel.CONSTRAINED
    assert constrained.system_cpu_percent == 97.5


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc sampler contract")
def test_capture_resource_sampler_dispatches_to_linux_owned_process_reader(monkeypatch) -> None:
    expected = _sample(5, total_cpu=10, idle_cpu=4, gazecut_cpu=1, ffmpeg_cpu=2)
    calls: list[int] = []

    def fake_linux_sampler(process_id: int) -> CaptureResourceSample:
        calls.append(process_id)
        return expected

    monkeypatch.setattr(
        "gazecut.linux_capture_resources.sample_capture_resources",
        fake_linux_sampler,
    )
    monkeypatch.setattr(capture_optimization.sys, "platform", "linux")

    assert sample_capture_resources(42) is expected
    assert calls == [42]


def test_capture_resource_sampler_returns_no_unreviewed_macos_evidence(monkeypatch) -> None:
    monkeypatch.setattr(capture_optimization.sys, "platform", "darwin")

    assert sample_capture_resources(42) is None


def test_optimization_store_persists_only_hashed_keys_and_preset(tmp_path) -> None:
    inventory, selection = _inventory_and_selection()
    store_path = tmp_path / "capture-optimization.json"
    store = CaptureOptimizationStore(store_path)
    machine_key = machine_fingerprint(
        MachineCapacity(8, 16 * 1024**3, "h264_qsv"),
        inventory.ffmpeg_version,
    )
    setup_key = setup_fingerprint(selection)

    stored = store.remember(machine_key, setup_key, CapturePreset.BALANCED)
    matched = store.matching(machine_key, setup_key)
    payload = store_path.read_text(encoding="utf-8")

    assert matched == stored
    assert json.loads(payload)["schema_version"] == 1
    assert "Camera 1" not in payload
    assert "@camera" not in payload
    assert "Microphone" not in payload
    assert_owner_only_directory_on_posix(store_path.parent)
    assert_owner_only_file_on_posix(store_path)


def test_corrupt_optimization_store_is_quarantined(tmp_path) -> None:
    store_path = tmp_path / "capture-optimization.json"
    store_path.write_text("{not-json", encoding="utf-8")

    loaded = CaptureOptimizationStore(store_path).load()

    assert loaded.records == ()
    assert loaded.quarantined_path is not None
    assert loaded.quarantined_path.is_file()
    assert_owner_only_file_on_posix(loaded.quarantined_path)
    assert not store_path.exists()
