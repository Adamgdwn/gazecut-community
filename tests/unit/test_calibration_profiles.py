from __future__ import annotations

import json

import pytest
from owner_only_modes import (
    assert_owner_only_directory_on_posix,
    assert_owner_only_file_on_posix,
)

from gazecut.calibration_profiles import (
    MAXIMUM_PROFILE_STORE_BYTES,
    AcceptedCalibration,
    CalibrationProfileError,
    CalibrationProfileStore,
    DuplicateCalibrationProfileNameError,
)
from gazecut.director import CameraCalibration
from gazecut.physical_setup import (
    CALIBRATION_COMPATIBILITY_VERSION,
    PhysicalCalibrationQuality,
)


def _accepted_calibration() -> AcceptedCalibration:
    return AcceptedCalibration(
        calibrations=(
            CameraCalibration("camera_1", (0.0, 0.0, 1.0), 14.0),
            CameraCalibration("camera_2", (0.5, 0.0, 0.866), 14.0),
        ),
        quality=(
            PhysicalCalibrationQuality("camera_1", 16, 14, 0.9),
            PhysicalCalibrationQuality("camera_2", 17, 15, 1.1),
        ),
    )


def test_profile_store_round_trips_typed_local_calibration(tmp_path) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store = CalibrationProfileStore(store_path)

    created = store.create(
        "  Adam's Home Office  ",
        "a" * 64,
        _accepted_calibration(),
    )
    loaded = store.load()

    assert created.name == "Adam's Home Office"
    assert created.revision == 1
    assert loaded.profiles == (created,)
    assert created.accepted_calibration().profile_reference == created.reference
    assert created.sync_correction_frames == (("camera_1", 0), ("camera_2", 0))
    payload = json.loads(store_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 2
    assert payload["profiles"][0]["calibrations"][1]["camera_id"] == "camera_2"
    assert payload["profiles"][0]["sync_correction_frames"][1] == {
        "camera_id": "camera_2",
        "frames": 0,
    }
    assert_owner_only_directory_on_posix(store_path.parent)
    assert_owner_only_file_on_posix(store_path)


def test_profile_names_are_case_insensitively_unique_and_never_overwritten(
    tmp_path,
) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    first = store.create("Portable Setup", "a" * 64, _accepted_calibration())

    with pytest.raises(DuplicateCalibrationProfileNameError, match="already exists"):
        store.create(" portable setup ", "b" * 64, _accepted_calibration())

    assert store.load().profiles == (first,)


def test_profile_store_validates_a_new_name_without_writing(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    existing = store.create("Portable Setup", "a" * 64, _accepted_calibration())

    assert store.validate_new_name("  Home Office  ") == "Home Office"
    with pytest.raises(DuplicateCalibrationProfileNameError, match="already exists"):
        store.validate_new_name(" portable setup ")

    assert store.load().profiles == (existing,)


def test_profile_store_renames_with_revision_and_deletes_explicitly(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    first = store.create("Home", "a" * 64, _accepted_calibration())
    second = store.create("Portable", "b" * 64, _accepted_calibration())

    with pytest.raises(DuplicateCalibrationProfileNameError):
        store.rename(second.profile_id, "HOME")

    renamed = store.rename(first.profile_id, "Adam's Home Office")
    deleted = store.delete(second.profile_id)

    assert renamed.revision == 2
    assert renamed.created_at_utc == first.created_at_utc
    assert deleted == second
    assert store.load().profiles == (renamed,)


def test_profile_store_updates_bounded_frame_corrections_with_revision(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    created = store.create("Home", "a" * 64, _accepted_calibration())

    updated = store.update_sync_corrections(
        created.profile_id,
        (("camera_1", -2), ("camera_2", 1)),
    )

    assert updated.revision == 2
    assert updated.sync_correction_frames == (("camera_1", -2), ("camera_2", 1))
    assert updated.accepted_calibration().sync_correction_frames == (
        ("camera_1", -2),
        ("camera_2", 1),
    )
    assert store.load().profiles == (updated,)

    with pytest.raises(CalibrationProfileError, match="ordered calibrated cameras"):
        store.update_sync_corrections(
            created.profile_id,
            (("camera_2", 0), ("camera_1", 0)),
        )


def test_profile_store_migrates_schema_one_profiles_to_zero_frame_corrections(
    tmp_path,
) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store = CalibrationProfileStore(store_path)
    created = store.create("Legacy", "a" * 64, _accepted_calibration())
    payload = json.loads(store_path.read_text(encoding="utf-8"))
    payload["schema_version"] = 1
    payload["profiles"][0].pop("sync_correction_frames")
    store_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = store.load()

    assert loaded.quarantined_path is None
    assert loaded.profiles[0].profile_id == created.profile_id
    assert loaded.profiles[0].sync_correction_frames == (
        ("camera_1", 0),
        ("camera_2", 0),
    )


def test_profile_matching_is_exact_and_sorted_without_rewriting_store(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    second = store.create("Zulu", "a" * 64, _accepted_calibration())
    first = store.create("Alpha", "a" * 64, _accepted_calibration())
    store.create("Different cameras", "b" * 64, _accepted_calibration())

    matching = store.matching("a" * 64)

    assert matching.profiles == (first, second)
    assert len(store.load().profiles) == 3


def test_profile_matching_accepts_a_bounded_set_of_exact_compatibility_keys(
    tmp_path,
) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    balanced = store.create("Balanced setup", "a" * 64, _accepted_calibration())
    reliable = store.create("Reliable setup", "b" * 64, _accepted_calibration())
    store.create("Other cameras", "c" * 64, _accepted_calibration())

    matching = store.matching_any(("b" * 64, "a" * 64, "b" * 64))

    assert matching.profiles == (balanced, reliable)
    assert len(store.load().profiles) == 3


def test_profile_matching_accepts_explicit_versioned_compatibilities(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    current = store.create("Current", "a" * 64, _accepted_calibration())
    store.create("Legacy", "b" * 64, _accepted_calibration())
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    payload["profiles"][1]["compatibility_version"] = 1
    store.path.write_text(json.dumps(payload), encoding="utf-8")

    matching = store.matching_compatibilities(
        ((CALIBRATION_COMPATIBILITY_VERSION, "a" * 64), (1, "b" * 64))
    )

    assert matching.profiles == (current, store.load().profiles[1])


def test_profile_store_refuses_to_relabel_legacy_vectors_as_multiview(
    tmp_path,
) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")
    chosen = store.create("Chosen", "a" * 64, _accepted_calibration())
    untouched = store.create("Untouched", "b" * 64, _accepted_calibration())
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    for profile in payload["profiles"]:
        profile["compatibility_version"] = 1
    store.path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(CalibrationProfileError, match="cannot be relabeled"):
        store.migrate_compatibility(chosen.profile_id, "c" * 64)
    loaded = store.load().profiles

    assert loaded[0].profile_id == chosen.profile_id
    assert loaded[0].compatibility_version == 1
    assert loaded[0].revision == chosen.revision
    assert loaded[1].profile_id == untouched.profile_id
    assert loaded[1].compatibility_version == 1
    assert loaded[1].revision == untouched.revision


def test_profile_matching_rejects_an_empty_compatibility_set(tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")

    with pytest.raises(CalibrationProfileError, match="At least one"):
        store.matching_any(())


def test_corrupt_profile_store_is_quarantined_and_live_calibration_can_continue(
    tmp_path,
) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store_path.write_text("{not-json", encoding="utf-8")
    store = CalibrationProfileStore(store_path)

    loaded = store.load()

    assert loaded.profiles == ()
    assert loaded.quarantined_path is not None
    assert loaded.quarantined_path.is_file()
    assert_owner_only_file_on_posix(loaded.quarantined_path)
    assert not store_path.exists()


def test_invalid_nonfinite_profile_data_is_quarantined(tmp_path) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store = CalibrationProfileStore(store_path)
    store.create("Home", "a" * 64, _accepted_calibration())
    payload = json.loads(store_path.read_text(encoding="utf-8"))
    payload["profiles"][0]["calibrations"][0]["direction_vector"][0] = float("nan")
    store_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = store.load()

    assert loaded.profiles == ()
    assert loaded.quarantined_path is not None


def test_oversized_profile_store_is_quarantined_before_json_parsing(tmp_path) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store_path.write_bytes(b" " * (MAXIMUM_PROFILE_STORE_BYTES + 1))
    store = CalibrationProfileStore(store_path)

    loaded = store.load()

    assert loaded.profiles == ()
    assert loaded.quarantined_path is not None
    assert loaded.quarantined_path.stat().st_size == MAXIMUM_PROFILE_STORE_BYTES + 1


def test_failed_atomic_write_preserves_prior_valid_profiles(
    tmp_path,
    monkeypatch,
) -> None:
    store_path = tmp_path / "calibration-profiles.json"
    store = CalibrationProfileStore(store_path)
    first = store.create("Home", "a" * 64, _accepted_calibration())

    def fail_replace(_source, _destination) -> None:
        raise OSError("forced replace failure")

    monkeypatch.setattr("gazecut.calibration_profiles.os.replace", fail_replace)

    with pytest.raises(CalibrationProfileError, match="could not be saved"):
        store.create("Portable", "b" * 64, _accepted_calibration())

    payload = json.loads(store_path.read_text(encoding="utf-8"))
    assert [profile["profile_id"] for profile in payload["profiles"]] == [first.profile_id]


@pytest.mark.parametrize(
    "name",
    ["", "   ", "bad\nname", "x" * 81],
)
def test_profile_names_have_bounded_safe_text(name, tmp_path) -> None:
    store = CalibrationProfileStore(tmp_path / "calibration-profiles.json")

    with pytest.raises(CalibrationProfileError):
        store.create(name, "a" * 64, _accepted_calibration())
