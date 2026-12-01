from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gazecut.beta_release import (
    SIGNED_CLOSED_BETA_CHANNEL,
    UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL,
    BetaReleaseError,
    artifact_label_for_application_version,
    expected_artifact_filename,
    load_release_candidate,
    prepare_release_bundle,
    required_gate_ids,
)
from gazecut.package_spec_contract import package_spec_contract_sha256
from gazecut.runtime_contract import APPLICATION_ENTRYPOINT, runtime_contract_sha256

COMMIT = "a" * 40
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TEST_ARTIFACT_BYTES = b"test application package"
TEST_ARTIFACT_SHA256 = hashlib.sha256(TEST_ARTIFACT_BYTES).hexdigest()


def _candidate(
    target: str = "windows-x64",
    release_channel: str = SIGNED_CLOSED_BETA_CHANNEL,
) -> dict[str, object]:
    gates = {
        gate_id: {
            "status": "passed",
            "evidence_ref": (
                f"release-review:{gate_id}"
                if gate_id in {"human-release-approval", "windows-unsigned-beta-approval"}
                else f"local-evidence:{gate_id}"
            ),
            "source_commit": COMMIT,
            "artifact_sha256": TEST_ARTIFACT_SHA256,
        }
        for gate_id in required_gate_ids(target, release_channel)
    }
    return {
        "schema_version": 3,
        "application_version": "0.1.0b1",
        "release_tag": "v0.1.0-beta.1",
        "release_channel": release_channel,
        "source_commit": COMMIT,
        "target": target,
        "artifact_filename": expected_artifact_filename("0.1.0-beta.1", target),
        "artifact_sha256": TEST_ARTIFACT_SHA256,
        "gates": gates,
    }


def _build_manifest(
    target: str = "windows-x64",
    release_channel: str = SIGNED_CLOSED_BETA_CHANNEL,
) -> dict[str, object]:
    manifest: dict[str, object] = {
        "schema_version": 2,
        "application": {
            "name": "GazeCut",
            "version": "0.1.0b1",
            "platform": target,
            "package_format": "PyInstaller one-folder",
            "distribution_status": "package candidate; release held",
            "source_commit": COMMIT,
            "entrypoint": APPLICATION_ENTRYPOINT,
            "runtime_contract_sha256": runtime_contract_sha256(),
        },
        "build": {
            "timestamp_utc": "2026-08-01T23:00:00Z",
            "python_version": "3.12.10",
            "pyinstaller_version": "6.21.0",
        },
        "transcription": {
            "engine": "openai-whisper",
            "engine_version": "20250625",
            "model": "base",
            "backend": "pytorch",
            "backend_version": "2.14.0+cpu",
            "inference_verified": True,
        },
        "assets": {
            "gazecut_exe_sha256": "b" * 64,
            "ffmpeg_sha256": "c" * 64,
            "ffprobe_sha256": "d" * 64,
            "face_landmarker_sha256": "e" * 64,
            "package_spec_contract_sha256": package_spec_contract_sha256(),
            "windows_installer_sha256": "f" * 64,
            "windows_signature_report_sha256": "1" * 64,
            "windows_uninstaller_sha256": "a" * 64,
        },
        "provenance": {
            "ffmpeg_manifest": "third_party/ffmpeg/windows-x64.json",
            "mediapipe_manifest": "third_party/mediapipe/windows-x64.json",
            "face_model_manifest": "third_party/mediapipe/face-landmarker.json",
            "pyinstaller_manifest": "third_party/pyinstaller/windows-x64.json",
            "notices": "licenses/THIRD_PARTY_NOTICES.md",
        },
        "validation": {
            "repository_checks": True,
            "development_self_test": True,
            "packaged_self_test": True,
            "packaged_vision_runtime": True,
            "packaged_transcription_runtime": True,
            "packaged_transcription_inference": True,
            "packaged_sampled_shots": 3,
            "packaged_desktop_smoke": True,
            "packaged_lifecycle": True,
            "packaged_runtime_contract": True,
            "retained_user_media_scan": "pass",
            "windows_authenticode_trust": "passed-public-trust",
            "windows_authenticode_files": 46,
        },
    }
    if target == "linux-x86_64":
        assets = manifest["assets"]
        assert isinstance(assets, dict)
        assets["linux_installer_sha256"] = "1" * 64
        assets["linux_launcher_template_sha256"] = "3" * 64
        assets["linux_uninstaller_sha256"] = "2" * 64
    elif release_channel == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL:
        assets = manifest["assets"]
        validation = manifest["validation"]
        assert isinstance(assets, dict)
        assert isinstance(validation, dict)
        assets.pop("windows_signature_report_sha256")
        validation.pop("windows_authenticode_trust")
        validation.pop("windows_authenticode_files")
    return manifest


def _sigstore_bundle() -> dict[str, object]:
    return {
        "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
        "verificationMaterial": {
            "certificate": {"rawBytes": "Y2VydGlmaWNhdGU="},
            "tlogEntries": [{"logIndex": "1"}],
        },
        "messageSignature": {
            "messageDigest": {
                "algorithm": "SHA2_256",
                "digest": base64.b64encode(hashlib.sha256(TEST_ARTIFACT_BYTES).digest()).decode(),
            },
            "signature": "c2lnbmF0dXJl",
        },
    }


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def test_required_gates_add_target_specific_release_controls() -> None:
    assert "windows-code-signing" in required_gate_ids("windows-x64")
    assert "linux-artifact-signing" in required_gate_ids("linux-x86_64")
    assert "linux-package-portability" in required_gate_ids("linux-x86_64")
    assert "developer-id-signing" in required_gate_ids("macos-arm64")
    assert "apple-notarization" in required_gate_ids("macos-arm64")
    assert "human-release-approval" in required_gate_ids("windows-x64")


def test_unsigned_windows_channel_replaces_signing_with_explicit_approval() -> None:
    gates = required_gate_ids("windows-x64", UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)

    assert "windows-unsigned-beta-approval" in gates
    assert "windows-code-signing" not in gates

    with pytest.raises(BetaReleaseError, match="only for Windows x64"):
        required_gate_ids("macos-arm64", UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)


@pytest.mark.parametrize(
    "filename", ["candidate.example.json", "candidate.unsigned-windows.example.json"]
)
def test_descriptor_templates_are_held_until_real_evidence_is_recorded(filename: str) -> None:
    path = REPOSITORY_ROOT / "packaging" / "beta" / filename
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 3
    assert set(raw["gates"]) == required_gate_ids(raw["target"], raw["release_channel"])
    assert all(gate["status"] == "held" for gate in raw["gates"].values())
    with pytest.raises(BetaReleaseError, match="not passed"):
        load_release_candidate(path)


@pytest.mark.parametrize(
    ("application_version", "artifact_label"),
    (("0.1.0b1", "0.1.0-beta.1"), ("0.1.0.dev0", "0.1.0.dev0")),
)
def test_artifact_label_translates_beta_without_renaming_development_builds(
    application_version: str,
    artifact_label: str,
) -> None:
    assert artifact_label_for_application_version(application_version) == artifact_label


def test_artifact_label_rejects_path_like_version() -> None:
    with pytest.raises(BetaReleaseError, match="safe artifact label"):
        artifact_label_for_application_version("0.1.0/../../private")


def test_candidate_rejects_development_version(tmp_path: Path) -> None:
    candidate = _candidate()
    candidate["application_version"] = "0.1.0.dev0"
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)

    with pytest.raises(BetaReleaseError, match="development versions"):
        load_release_candidate(path)


def test_candidate_rejects_missing_or_failed_gate(tmp_path: Path) -> None:
    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    gates.pop("windows-code-signing")
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)

    with pytest.raises(BetaReleaseError, match="windows-code-signing"):
        load_release_candidate(path)

    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    gate = gates["human-release-approval"]
    assert isinstance(gate, dict)
    gate["status"] = "held"
    _write_json(path, candidate)

    with pytest.raises(BetaReleaseError, match="not passed"):
        load_release_candidate(path)


def test_candidate_rejects_unsafe_evidence_reference(tmp_path: Path) -> None:
    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    gate = gates["physical-recording-workflow"]
    assert isinstance(gate, dict)
    gate["evidence_ref"] = "Camera Name and /home/person/private/video.mp4"
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)

    with pytest.raises(BetaReleaseError, match="privacy-safe evidence"):
        load_release_candidate(path)


@pytest.mark.parametrize("gate_id", sorted(required_gate_ids("windows-x64")))
@pytest.mark.parametrize(
    ("field", "value"),
    [("source_commit", "b" * 40), ("artifact_sha256", "f" * 64)],
)
def test_assembly_rejects_stale_gate_evidence_before_writing(
    tmp_path: Path, gate_id: str, field: str, value: str
) -> None:
    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    gates[gate_id][field] = value
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)
    output = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64"

    with pytest.raises(BetaReleaseError, match="evidence is for a different"):
        prepare_release_bundle(
            candidate_path=path,
            artifact_path=tmp_path / "absent.zip",
            build_manifest_path=tmp_path / "absent.json",
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )
    assert not output.exists()
    assert not list(tmp_path.glob("*.partial-*"))


@pytest.mark.parametrize("status", [None, "held", "failed", "", True])
def test_human_approval_cannot_be_missing_or_open(tmp_path: Path, status: object) -> None:
    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    if status is None:
        gates.pop("human-release-approval")
    else:
        gates["human-release-approval"]["status"] = status
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)
    with pytest.raises(BetaReleaseError, match="human-release-approval"):
        load_release_candidate(path)


@pytest.mark.parametrize("reference", ["github-actions:123", "local-evidence:123"])
def test_automated_evidence_cannot_stand_in_for_human_approval(
    tmp_path: Path, reference: str
) -> None:
    candidate = _candidate()
    gates = candidate["gates"]
    assert isinstance(gates, dict)
    gates["human-release-approval"]["evidence_ref"] = reference
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)
    with pytest.raises(BetaReleaseError, match="release-review"):
        load_release_candidate(path)


def test_legacy_unbound_gate_evidence_requires_review(tmp_path: Path) -> None:
    candidate = _candidate()
    candidate["schema_version"] = 2
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)
    with pytest.raises(BetaReleaseError, match="schema_version must be 3"):
        load_release_candidate(path)


def test_candidate_error_does_not_echo_untrusted_field_name(tmp_path: Path) -> None:
    candidate = _candidate()
    private_field = "private_camera_label"
    candidate[private_field] = "value"
    path = tmp_path / "candidate.json"
    _write_json(path, candidate)

    with pytest.raises(BetaReleaseError) as raised:
        load_release_candidate(path)

    assert private_field not in str(raised.value)


def test_prepare_release_bundle_writes_normalized_evidence(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64"
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, _build_manifest())

    result = prepare_release_bundle(
        candidate_path=candidate_path,
        artifact_path=artifact_path,
        build_manifest_path=build_manifest_path,
        output_directory=output,
        checkout_commit=COMMIT,
        checkout_is_clean=True,
        prepared_at=datetime(2026, 8, 1, 23, 30, tzinfo=UTC),
    )

    assert result == output
    manifest = json.loads((output / "RELEASE_MANIFEST.json").read_text())
    assert manifest["schema_version"] == 3
    assert manifest["release"]["publication_status"].startswith("draft")
    assert manifest["release"]["source_commit"] == COMMIT
    assert manifest["privacy"] == {
        "automatic_telemetry": False,
        "raw_endpoint_identity_in_release": False,
        "raw_media_in_release": False,
        "recording_and_rendering": "local",
        "optional_description_processing": (
            "may use local or hosted providers; privacy review required"
        ),
    }
    assert manifest["artifacts"][0]["filename"] == artifact_path.name
    assert (output / "SHA256SUMS.txt").read_text().count("\n") == 4
    assert str(tmp_path) not in (output / "RELEASE_MANIFEST.json").read_text()
    assert manifest["gates"]["human-release-approval"]["source_commit"] == COMMIT
    assert manifest["gates"]["human-release-approval"]["artifact_sha256"] == TEST_ARTIFACT_SHA256
    assert load_release_candidate(output / "CANDIDATE.json").source_commit == COMMIT


def test_prepare_release_bundle_rejects_same_named_artifact_with_wrong_digest(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(b"substituted package bytes")
    _write_json(build_manifest_path, _build_manifest())

    with pytest.raises(BetaReleaseError, match="artifact_sha256"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_unsigned_windows_beta_records_incompatible_trust_boundary(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64"
    _write_json(
        candidate_path,
        _candidate(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL),
    )
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(
        build_manifest_path,
        _build_manifest(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL),
    )

    prepare_release_bundle(
        candidate_path=candidate_path,
        artifact_path=artifact_path,
        build_manifest_path=build_manifest_path,
        output_directory=output,
        checkout_commit=COMMIT,
        checkout_is_clean=True,
    )

    manifest = json.loads((output / "RELEASE_MANIFEST.json").read_text())
    assert manifest["release"]["channel"] == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL
    assert manifest["windows_trust"] == {
        "security_policy_bypass_authorized": False,
        "smart_app_control_compatible": False,
        "status": "unsigned-technical-beta",
    }


def test_unsigned_windows_beta_rejects_signature_trust_claims(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    candidate = _candidate(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)
    manifest = _build_manifest(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)
    manifest["validation"]["windows_authenticode_trust"] = "passed-public-trust"  # type: ignore[index]
    _write_json(candidate_path, candidate)
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="must not claim Authenticode"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_unsigned_windows_beta_rejects_signature_report_claim(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    candidate = _candidate(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)
    manifest = _build_manifest(release_channel=UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL)
    manifest["assets"]["windows_signature_report_sha256"] = "1" * 64  # type: ignore[index]
    _write_json(candidate_path, candidate)
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="must not claim a signature report"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


@pytest.mark.parametrize(
    ("checkout_commit", "checkout_is_clean", "message"),
    (("b" * 40, True, "does not match"), (COMMIT, False, "Tracked checkout")),
)
def test_prepare_release_bundle_requires_exact_clean_source(
    tmp_path: Path,
    checkout_commit: str,
    checkout_is_clean: bool,
    message: str,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, _build_manifest())

    with pytest.raises(BetaReleaseError, match=message):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=checkout_commit,
            checkout_is_clean=checkout_is_clean,
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("source_commit", "b" * 40, "Build manifest source commit"),
        ("entrypoint", "gazecut.other", "entrypoint"),
        ("runtime_contract_sha256", "b" * 64, "runtime contract"),
    ),
)
def test_prepare_release_bundle_requires_exact_runtime_identity(
    tmp_path: Path,
    field: str,
    value: str,
    message: str,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    application = manifest["application"]
    assert isinstance(application, dict)
    application[field] = value
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match=message):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_release_bundle_requires_current_package_spec_contract(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    assets = manifest["assets"]
    assert isinstance(assets, dict)
    assets["package_spec_contract_sha256"] = "8" * 64
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="package-spec contract"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_release_bundle_requires_verified_transcription_inference(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    transcription = manifest["transcription"]
    assert isinstance(transcription, dict)
    transcription["inference_verified"] = False
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="transcription inference"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_release_bundle_rejects_sensitive_manifest_keys(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    manifest["validation"]["camera_selector"] = True  # type: ignore[index]
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="privacy boundary") as raised:
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )

    assert "camera_selector" not in str(raised.value)


def test_windows_bundle_requires_package_lifecycle_or_signing_hashes(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    manifest["assets"].pop("windows_uninstaller_sha256")  # type: ignore[union-attr]
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="lifecycle or trust asset hashes"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


@pytest.mark.parametrize(
    ("key", "value", "message"),
    (
        ("windows_authenticode_trust", "not-requested", "windows_authenticode_trust"),
        ("windows_authenticode_files", 0, "Authenticode file coverage"),
    ),
)
def test_windows_bundle_requires_public_trust_authenticode_evidence(
    tmp_path: Path,
    key: str,
    value: object,
    message: str,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    manifest["validation"][key] = value  # type: ignore[index]
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match=message):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_windows_bundle_requires_passed_package_lifecycle(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    manifest["validation"]["packaged_lifecycle"] = False  # type: ignore[index]
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="packaged_lifecycle"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_linux_bundle_requires_lifecycle_hashes_and_sigstore_bundle(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64.tar.gz"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64"
    manifest = _build_manifest("linux-x86_64")
    assets = manifest["assets"]
    assert isinstance(assets, dict)
    assets.pop("linux_uninstaller_sha256")
    _write_json(candidate_path, _candidate("linux-x86_64"))
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="Sigstore signature bundle"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )

    trust_bundle_path = tmp_path / f"{artifact_path.name}.sigstore.json"
    _write_json(trust_bundle_path, _sigstore_bundle())
    with pytest.raises(BetaReleaseError, match="lifecycle asset hashes"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            trust_bundle_path=trust_bundle_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_linux_bundle_carries_verified_signature_contract(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64.tar.gz"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    trust_bundle_path = tmp_path / f"{artifact_path.name}.sigstore.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64"
    _write_json(candidate_path, _candidate("linux-x86_64"))
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, _build_manifest("linux-x86_64"))
    _write_json(trust_bundle_path, _sigstore_bundle())

    prepare_release_bundle(
        candidate_path=candidate_path,
        artifact_path=artifact_path,
        build_manifest_path=build_manifest_path,
        trust_bundle_path=trust_bundle_path,
        output_directory=output,
        checkout_commit=COMMIT,
        checkout_is_clean=True,
    )

    release_manifest = json.loads((output / "RELEASE_MANIFEST.json").read_text())
    assert release_manifest["trust"] == {
        "bundle_media_type": "application/vnd.dev.sigstore.bundle.v0.3+json",
        "certificate_identity": (
            "https://github.com/Adamgdwn/gazecut/.github/workflows/"
            "linux-package-candidate.yml@refs/heads/main"
        ),
        "model": "Sigstore keyless artifact signature",
        "oidc_issuer": "https://token.actions.githubusercontent.com",
        "os_store_trust_claimed": False,
        "verification_required": True,
    }
    assert trust_bundle_path.name in {
        artifact["filename"] for artifact in release_manifest["artifacts"]
    }
    assert trust_bundle_path.name in (output / "SHA256SUMS.txt").read_text()


def test_linux_bundle_rejects_malformed_or_linked_signature_bundle(tmp_path: Path) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64.tar.gz"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    trust_bundle_path = tmp_path / f"{artifact_path.name}.sigstore.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-linux-x86_64"
    _write_json(candidate_path, _candidate("linux-x86_64"))
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, _build_manifest("linux-x86_64"))
    malformed = _sigstore_bundle()
    malformed["mediaType"] = "unreviewed"
    _write_json(trust_bundle_path, malformed)

    with pytest.raises(BetaReleaseError, match="media type"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            trust_bundle_path=trust_bundle_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )

    wrong_digest = _sigstore_bundle()
    message_signature = wrong_digest["messageSignature"]
    assert isinstance(message_signature, dict)
    message_digest = message_signature["messageDigest"]
    assert isinstance(message_digest, dict)
    message_digest["digest"] = base64.b64encode(
        hashlib.sha256(b"different package").digest()
    ).decode()
    _write_json(trust_bundle_path, wrong_digest)
    with pytest.raises(BetaReleaseError, match="does not match the artifact"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            trust_bundle_path=trust_bundle_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )

    trust_bundle_path.unlink()
    actual_bundle = tmp_path / "actual.json"
    _write_json(actual_bundle, _sigstore_bundle())
    try:
        trust_bundle_path.symlink_to(actual_bundle)
    except OSError:
        pytest.skip("Windows developer mode does not permit this symlink test")
    with pytest.raises(BetaReleaseError, match="regular, non-symlink"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            trust_bundle_path=trust_bundle_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_release_bundle_rejects_arbitrary_manifest_text(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    manifest = _build_manifest()
    manifest["provenance"]["notices"] = (  # type: ignore[index]
        "Unreviewed private hardware label"
    )
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, manifest)

    with pytest.raises(BetaReleaseError, match="reviewed relative paths"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=tmp_path / "GazeCut-0.1.0-beta.1-windows-x64",
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )


def test_prepare_release_bundle_never_overwrites_existing_output(
    tmp_path: Path,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    artifact_path = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64.zip"
    build_manifest_path = tmp_path / "BUILD_MANIFEST.json"
    output = tmp_path / "GazeCut-0.1.0-beta.1-windows-x64"
    _write_json(candidate_path, _candidate())
    artifact_path.write_bytes(TEST_ARTIFACT_BYTES)
    _write_json(build_manifest_path, _build_manifest())
    output.mkdir()
    marker = output / "keep.txt"
    marker.write_text("preserve", encoding="utf-8")

    with pytest.raises(BetaReleaseError, match="never overwrites"):
        prepare_release_bundle(
            candidate_path=candidate_path,
            artifact_path=artifact_path,
            build_manifest_path=build_manifest_path,
            output_directory=output,
            checkout_commit=COMMIT,
            checkout_is_clean=True,
        )

    assert marker.read_text(encoding="utf-8") == "preserve"
