from __future__ import annotations

import json

from owner_only_modes import (
    assert_owner_only_directory_on_posix,
    assert_owner_only_file_on_posix,
)

from gazecut.settings import (
    ApplicationSettings,
    dismiss_recovery_session,
    get_or_create_camera_link_profile_identity,
    load_settings,
    recovery_output_roots,
    remember_output_root,
)


def test_settings_remember_unique_recent_output_roots(tmp_path) -> None:
    settings_path = tmp_path / "settings.json"
    first = tmp_path / "first"
    second = tmp_path / "second"

    remember_output_root(first, settings_path)
    settings = remember_output_root(second, settings_path)
    settings = remember_output_root(first, settings_path)

    assert settings.recent_output_roots == (first.resolve(), second.resolve())
    payload = json.loads(settings_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 5
    assert_owner_only_directory_on_posix(settings_path.parent)
    assert_owner_only_file_on_posix(settings_path)


def test_corrupt_settings_are_quarantined_and_defaults_continue(tmp_path) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{not-json", encoding="utf-8")

    loaded = load_settings(settings_path)

    assert loaded.settings == ApplicationSettings()
    assert loaded.quarantined_path is not None
    assert loaded.quarantined_path.is_file()
    assert_owner_only_file_on_posix(loaded.quarantined_path)
    assert not settings_path.exists()


def test_recovery_roots_keep_default_first_and_remove_duplicates(tmp_path) -> None:
    default = tmp_path / "default"
    other = tmp_path / "other"

    roots = recovery_output_roots(
        default,
        ApplicationSettings((other.resolve(), default.resolve())),
    )

    assert roots == (default.resolve(), other.resolve())


def test_camera_link_profile_identity_is_private_stable_and_preserves_settings(
    tmp_path,
) -> None:
    settings_path = tmp_path / "settings.json"
    output_root = tmp_path / "recordings"
    remember_output_root(output_root, settings_path)

    first = get_or_create_camera_link_profile_identity(settings_path)
    second = get_or_create_camera_link_profile_identity(settings_path)
    loaded = load_settings(settings_path)

    assert first == second
    assert len(first) == 64
    assert all(character in "0123456789abcdef" for character in first)
    assert loaded.settings.camera_link_profile_identity == first
    assert loaded.settings.recent_output_roots == (output_root.resolve(),)
    payload = json.loads(settings_path.read_text(encoding="utf-8"))
    assert payload == {
        "camera_link_profile_identity": first,
        "recent_output_roots": [str(output_root.resolve())],
        "schema_version": 5,
    }


def test_camera_link_profile_identity_upgrades_legacy_settings_without_losing_roots(
    tmp_path,
) -> None:
    settings_path = tmp_path / "settings.json"
    output_root = (tmp_path / "legacy-recordings").resolve()
    settings_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "recent_output_roots": [str(output_root)],
            }
        ),
        encoding="utf-8",
    )

    identity = get_or_create_camera_link_profile_identity(settings_path)
    loaded = load_settings(settings_path)

    assert loaded.quarantined_path is None
    assert loaded.settings.recent_output_roots == (output_root,)
    assert loaded.settings.camera_link_profile_identity == identity
    assert json.loads(settings_path.read_text(encoding="utf-8"))["schema_version"] == 5


def test_dismiss_recovery_session_is_private_stable_and_session_specific(tmp_path) -> None:
    settings_path = tmp_path / "settings.json"
    first = (tmp_path / "GazeCut_first").resolve()
    second = (tmp_path / "GazeCut_second").resolve()

    dismiss_recovery_session(first, settings_path)
    dismiss_recovery_session(second, settings_path)
    settings = dismiss_recovery_session(first, settings_path)

    assert settings.dismissed_recovery_session_roots == (first, second)
    assert load_settings(settings_path).settings.dismissed_recovery_session_roots == (
        first,
        second,
    )
    assert_owner_only_directory_on_posix(settings_path.parent)
    assert_owner_only_file_on_posix(settings_path)
