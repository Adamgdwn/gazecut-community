from dataclasses import replace

import pytest

from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.windows_media import DirectShowDevice
from gazecut.physical_setup import (
    CALIBRATION_COMPATIBILITY_VERSION,
    CAPTURE_TIMESTAMP_SYNC_METHOD,
    PhysicalRecordingSetup,
)


def _selection() -> PhysicalInputSelection:
    return PhysicalInputSelection(
        (
            CameraInput(
                DirectShowDevice("video", "Front Camera", "@device-front", 0),
                VideoMode(1920, 1080, 30, codec="mjpeg"),
            ),
            CameraInput(
                DirectShowDevice("video", "Side Camera", "@device-side", 0),
                VideoMode(1280, 720, 30, pixel_format="yuyv422"),
            ),
        ),
        MicrophoneInput(
            DirectShowDevice("audio", "Desk Microphone", "@device-mic", 0),
            AudioMode(2, 16, 48000),
        ),
    )


def test_physical_setup_hashes_identity_but_manifest_omits_it() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())

    payload = {
        "setup_key": setup.setup_key,
        "cameras": setup.manifest_cameras(),
        "audio": setup.manifest_audio(),
    }
    rendered = repr(payload)

    assert len(setup.setup_key) == 64
    expected_setup_key = "".join(
        (
            "8ddd964c8ee09bac",  # pragma: allowlist secret
            "579cffa697d4e00a",  # pragma: allowlist secret
            "b7b4745cf4462fb4",  # pragma: allowlist secret
            "bc4def7841408f54",  # pragma: allowlist secret
        )
    )
    expected_calibration_key = "".join(
        (
            "8c962a9022159d7d",  # pragma: allowlist secret
            "0cfebb5cea22a056",  # pragma: allowlist secret
            "877cf58973a0c037",  # pragma: allowlist secret
            "51a22f47987b9d9c",  # pragma: allowlist secret
        )
    )
    assert setup.setup_key == expected_setup_key
    assert setup.calibration_compatibility_key == expected_calibration_key
    assert setup.calibration_compatibilities == (
        (CALIBRATION_COMPATIBILITY_VERSION, expected_calibration_key),
    )
    assert setup.legacy_calibration_compatibility_key == "".join(
        (
            "95b4796a80871cd1",  # pragma: allowlist secret
            "9b1353eb3be283d4",  # pragma: allowlist secret
            "2320ce364014a7cc",  # pragma: allowlist secret
            "787da20f48445c73",  # pragma: allowlist secret
        )
    )
    assert setup.director_camera_id == "camera_1"
    assert setup.default_camera_id == "camera_1"
    assert "Front Camera" not in rendered
    assert "@device-front" not in rendered
    assert "Desk Microphone" not in rendered
    assert payload["cameras"][0]["mode"]["width"] == 1920


def test_physical_setup_key_changes_with_render_relevant_configuration() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    changed_camera = replace(setup.cameras[1], mirror_horizontal=True)
    changed = replace(setup, cameras=(setup.cameras[0], changed_camera))

    assert changed.setup_key != setup.setup_key


def test_physical_setup_uses_selected_director_without_changing_default_camera() -> None:
    original = _selection()
    selection = replace(original, director_camera_index=1)

    setup = PhysicalRecordingSetup.from_selection(selection)

    assert setup.director_camera_id == "camera_2"
    assert setup.default_camera_id == "camera_1"
    assert setup.input_selection == selection
    assert setup.calibration_compatibility_key != (
        PhysicalRecordingSetup.from_selection(original).calibration_compatibility_key
    )


def test_physical_setup_applies_identity_safe_frame_corrections_and_changes_hash() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    calibration_key = setup.calibration_compatibility_key
    corrected = setup.with_frame_corrections((("camera_1", -2), ("camera_2", 1)))

    assert setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD
    assert corrected.setup_key != setup.setup_key
    assert corrected.calibration_compatibility_key == calibration_key
    assert [camera.sync_correction_frames for camera in corrected.cameras] == [-2, 1]
    assert [camera.sync_delay_frames for camera in corrected.cameras] == [0, 3]
    assert corrected.audio_sync_delay_frames == 2
    assert corrected.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD
    assert corrected.manifest_cameras()[1]["sync_delay_frames"] == 3
    assert corrected.manifest_audio()["sync_delay_frames"] == 2
    assert "@device" not in repr(corrected.manifest_cameras())


def test_physical_setup_rejects_unbounded_or_misordered_frame_corrections() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())

    with pytest.raises(ValueError, match="ordered camera slots"):
        setup.with_frame_corrections((("camera_2", 0), ("camera_1", 0)))
    with pytest.raises(ValueError, match="within one second"):
        setup.with_camera_frame_correction("camera_1", -31)


def test_calibration_compatibility_ignores_microphone_but_tracks_camera_contract() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())
    different_microphone = replace(
        setup,
        microphone=MicrophoneInput(
            DirectShowDevice("audio", "Portable Microphone", "@portable-mic", 0),
            AudioMode(1, 16, 44100),
        ),
    )
    mirrored_camera = replace(setup.cameras[1], mirror_horizontal=True)
    changed_camera = replace(
        setup,
        cameras=(setup.cameras[0], mirrored_camera),
    )

    assert different_microphone.calibration_compatibility_key == (
        setup.calibration_compatibility_key
    )
    assert changed_camera.calibration_compatibility_key != (setup.calibration_compatibility_key)
    assert "@device-front" not in setup.calibration_compatibility_key


def test_physical_setup_rejects_missing_reference_camera() -> None:
    setup = PhysicalRecordingSetup.from_selection(_selection())

    with pytest.raises(ValueError, match="exactly one reference camera"):
        replace(
            setup,
            cameras=tuple(replace(camera, is_director=False) for camera in setup.cameras),
        )
