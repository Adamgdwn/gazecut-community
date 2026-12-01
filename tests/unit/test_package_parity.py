from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from gazecut.package_parity import (
    PackageParityError,
    verify_three_platform_parity,
    verify_windows_linux_parity,
)
from gazecut.package_spec_contract import package_spec_contract_sha256
from gazecut.release_set import verify_release_set
from gazecut.runtime_contract import APPLICATION_ENTRYPOINT, runtime_contract_sha256

COMMIT = "a" * 40


def _manifest(platform: str) -> dict[str, object]:
    return {
        "schema_version": 2,
        "application": {
            "name": "GazeCut",
            "version": "0.1.0b1",
            "platform": platform,
            "package_format": "PyInstaller one-folder",
            "distribution_status": "package candidate; release held",
            "source_commit": COMMIT,
            "entrypoint": APPLICATION_ENTRYPOINT,
            "runtime_contract_sha256": runtime_contract_sha256(),
        },
        "assets": {"package_spec_contract_sha256": package_spec_contract_sha256()},
        "transcription": {
            "engine": "openai-whisper",
            "engine_version": "20250625",
            "model": "base",
            "backend": "pytorch",
            "backend_version": "2.14.0+cpu",
            "inference_verified": True,
        },
        "validation": {
            "packaged_self_test": True,
            "packaged_vision_runtime": True,
            "packaged_transcription_runtime": True,
            "packaged_transcription_inference": True,
            "packaged_desktop_smoke": True,
            "packaged_lifecycle": True,
            "packaged_runtime_contract": True,
        },
    }


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_matching_windows_and_linux_manifests_share_one_runtime_identity(tmp_path: Path) -> None:
    windows = _write(tmp_path / "windows.json", _manifest("windows-x64"))
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))

    identity = verify_windows_linux_parity(
        windows,
        linux,
        expected_source_commit=COMMIT,
    )

    assert identity.version == "0.1.0b1"
    assert identity.source_commit == COMMIT
    assert identity.entrypoint == APPLICATION_ENTRYPOINT
    assert identity.runtime_contract_sha256 == runtime_contract_sha256()
    assert identity.package_spec_contract_sha256 == package_spec_contract_sha256()
    assert identity.transcription_engine == "openai-whisper"
    assert identity.transcription_model == "base"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("version", "0.1.0b2", "version"),
        ("source_commit", "b" * 40, "source_commit"),
        ("entrypoint", "gazecut.other", "entrypoint"),
        ("runtime_contract_sha256", "b" * 64, "runtime contract"),
    ),
)
def test_parity_rejects_different_or_unreviewed_runtime_identity(
    tmp_path: Path,
    field: str,
    value: str,
    message: str,
) -> None:
    windows_manifest = _manifest("windows-x64")
    windows_application = windows_manifest["application"]
    assert isinstance(windows_application, dict)
    windows_application[field] = value
    windows = _write(tmp_path / "windows.json", windows_manifest)
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))

    with pytest.raises(PackageParityError, match=message):
        verify_windows_linux_parity(windows, linux)


def test_parity_requires_both_packaged_validation_paths(tmp_path: Path) -> None:
    windows_manifest = _manifest("windows-x64")
    validation = windows_manifest["validation"]
    assert isinstance(validation, dict)
    validation["packaged_runtime_contract"] = False
    windows = _write(tmp_path / "windows.json", windows_manifest)
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))

    with pytest.raises(PackageParityError, match="packaged_runtime_contract"):
        verify_windows_linux_parity(windows, linux)


def test_matching_but_stale_native_manifests_cannot_qualify_for_current_release(
    tmp_path: Path,
) -> None:
    windows = _write(tmp_path / "windows.json", _manifest("windows-x64"))
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))
    with pytest.raises(PackageParityError, match="expected release commit"):
        verify_windows_linux_parity(windows, linux, expected_source_commit="b" * 40)


def test_parity_rejects_unverified_or_different_transcription_capability(
    tmp_path: Path,
) -> None:
    windows_manifest = _manifest("windows-x64")
    linux_manifest = _manifest("linux-x86_64")
    windows_transcription = windows_manifest["transcription"]
    linux_transcription = linux_manifest["transcription"]
    assert isinstance(windows_transcription, dict)
    assert isinstance(linux_transcription, dict)
    windows_transcription["inference_verified"] = False
    windows = _write(tmp_path / "windows-unverified.json", windows_manifest)
    linux = _write(tmp_path / "linux.json", linux_manifest)

    with pytest.raises(PackageParityError, match="inference is not verified"):
        verify_windows_linux_parity(windows, linux)

    windows_transcription["inference_verified"] = True
    linux_transcription["model"] = "another-local-model"
    windows = _write(tmp_path / "windows.json", windows_manifest)
    linux = _write(tmp_path / "linux-different.json", linux_manifest)

    with pytest.raises(PackageParityError, match="transcription_model"):
        verify_windows_linux_parity(windows, linux)


def test_parity_rejects_different_package_spec_contracts(tmp_path: Path) -> None:
    windows_manifest = _manifest("windows-x64")
    windows_assets = windows_manifest["assets"]
    assert isinstance(windows_assets, dict)
    windows_assets["package_spec_contract_sha256"] = "8" * 64
    windows = _write(tmp_path / "windows.json", windows_manifest)
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))

    with pytest.raises(PackageParityError, match="package-spec contract"):
        verify_windows_linux_parity(windows, linux)


def test_parity_rejects_matching_but_unreviewed_package_spec_contracts(tmp_path: Path) -> None:
    windows_manifest = _manifest("windows-x64")
    linux_manifest = _manifest("linux-x86_64")
    for manifest in (windows_manifest, linux_manifest):
        assets = manifest["assets"]
        assert isinstance(assets, dict)
        assets["package_spec_contract_sha256"] = "8" * 64

    windows = _write(tmp_path / "windows.json", windows_manifest)
    linux = _write(tmp_path / "linux.json", linux_manifest)

    with pytest.raises(PackageParityError, match="does not match this release checkout"):
        verify_windows_linux_parity(windows, linux)


def _macos_manifest() -> dict:
    manifest = _manifest("macos-arm64")
    manifest["schema_version"] = 1
    manifest["application"]["package_format"] = "PyInstaller app bundle in Developer ID signed DMG"
    manifest["application"]["distribution_status"] = (
        "Developer ID candidate; notarization and exact release review pending"
    )
    manifest["transcription"]["backend_version"] = "2.11.0"
    manifest["validation"].pop("packaged_lifecycle")
    manifest["validation"].pop("packaged_desktop_smoke")
    manifest["build"] = {
        "source_worktree_dirty": False,
        "signed_with_developer_id": True,
        "hardened_runtime_verified": True,
        "secure_timestamps_verified": True,
        "nested_code_executable_memory_exception": False,
    }
    return manifest


def test_three_platform_parity_accepts_only_the_declared_mac_native_backend(tmp_path: Path) -> None:
    windows = _write(tmp_path / "windows.json", _manifest("windows-x64"))
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))
    macos = _write(tmp_path / "macos.json", _macos_manifest())
    identity = verify_three_platform_parity(
        windows,
        linux,
        macos,
        expected_source_commit=COMMIT,
        reviewed_macos_backend_version="2.11.0",
    )
    assert identity.source_commit == COMMIT
    with pytest.raises(PackageParityError, match="reviewed native pin"):
        verify_three_platform_parity(
            windows,
            linux,
            macos,
            expected_source_commit=COMMIT,
            reviewed_macos_backend_version="2.14.0+cpu",
        )


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        ("application", "source_commit", "b" * 40, "source_commit"),
        ("application", "version", "0.1.0b2", "version"),
        ("application", "runtime_contract_sha256", "b" * 64, "runtime contract"),
        ("transcription", "inference_verified", False, "inference"),
        ("transcription", "model", "another", "transcription_model"),
        ("validation", "packaged_vision_runtime", False, "packaged_vision_runtime"),
        ("build", "source_worktree_dirty", True, "clean build source"),
        ("build", "signed_with_developer_id", False, "signature evidence"),
        ("build", "nested_code_executable_memory_exception", True, "nested code"),
    ],
)
def test_three_platform_parity_holds_mixed_or_unverified_mac_packages(
    tmp_path,
    section,
    field,
    value,
    message,
) -> None:
    windows = _write(tmp_path / "windows.json", _manifest("windows-x64"))
    linux = _write(tmp_path / "linux.json", _manifest("linux-x86_64"))
    manifest = _macos_manifest()
    manifest[section][field] = value
    macos = _write(tmp_path / "macos.json", manifest)
    with pytest.raises(PackageParityError, match=message):
        verify_three_platform_parity(
            windows,
            linux,
            macos,
            expected_source_commit=COMMIT,
            reviewed_macos_backend_version="2.11.0",
        )


def _release_set(tmp_path: Path) -> tuple[Path, dict]:
    def reference(name: str, payload: bytes) -> dict:
        path = tmp_path / name
        path.write_bytes(payload)
        return {
            "path": name,
            "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    record = {
        "schema_version": 1,
        "publication_state": "held",
        "source_commit": COMMIT,
        "application_version": "0.1.0b1",
        "reviewed_macos_backend_version": "2.11.0",
        "platforms": {},
    }
    for platform in ("windows-x64", "linux-x86_64", "macos-arm64"):
        manifest = _macos_manifest() if platform == "macos-arm64" else _manifest(platform)
        record["platforms"][platform] = {
            "artifact": reference(platform + ".bin", b"candidate package"),
            "source_packet": reference(platform + "-source.zip", b"corresponding source"),
            "build_manifest": reference(platform + ".json", json.dumps(manifest).encode()),
            "evidence": [reference(platform + "-evidence.txt", b"retained candidate evidence")],
        }
    return _write(tmp_path / "release-set.json", record), record


def test_held_release_set_checks_all_retained_files_and_native_identity(tmp_path):
    path, record = _release_set(tmp_path)
    assert verify_release_set(path) == record


@pytest.mark.parametrize("kind", ["artifact", "source_packet", "build_manifest", "evidence"])
def test_release_set_rejects_changed_retained_bytes(tmp_path, kind):
    path, record = _release_set(tmp_path)
    reference = record["platforms"]["macos-arm64"][kind]
    if kind == "evidence":
        reference = reference[0]
    target = tmp_path / reference["path"]
    target.write_bytes(b"x" * target.stat().st_size)
    with pytest.raises(PackageParityError, match="SHA-256 changed"):
        verify_release_set(path)


@pytest.mark.parametrize("issue", ["platform", "evidence", "publish", "version", "traversal"])
def test_release_set_cannot_omit_evidence_or_promote_a_candidate(tmp_path, issue):
    path, record = _release_set(tmp_path)
    if issue == "platform":
        record["platforms"].pop("linux-x86_64")
    elif issue == "evidence":
        record["platforms"]["macos-arm64"]["evidence"] = []
    elif issue == "publish":
        record["publication_state"] = "published"
    elif issue == "version":
        record["application_version"] = "0.1.0b2"
    else:
        record["platforms"]["macos-arm64"]["artifact"]["path"] = "../outside.bin"
    _write(path, record)
    with pytest.raises(PackageParityError):
        verify_release_set(path)
