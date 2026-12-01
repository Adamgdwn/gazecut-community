from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gazecut.package_spec_contract import package_spec_contract_sha256
from gazecut.runtime_contract import (
    APPLICATION_ENTRYPOINT,
    BUILD_MANIFEST_SCHEMA_VERSION,
    runtime_contract_sha256,
)

DESCRIPTOR_SCHEMA_VERSION = 3
RELEASE_MANIFEST_SCHEMA_VERSION = 3
MAX_METADATA_BYTES = 128 * 1024
LINUX_SIGSTORE_BUNDLE_MEDIA_TYPE = "application/vnd.dev.sigstore.bundle.v0.3+json"
LINUX_SIGSTORE_CERTIFICATE_IDENTITY = (
    "https://github.com/Adamgdwn/gazecut/.github/workflows/"
    "linux-package-candidate.yml@refs/heads/main"
)
LINUX_SIGSTORE_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
SIGNED_CLOSED_BETA_CHANNEL = "closed-beta"
UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL = "windows-unsigned-technical-beta"
SUPPORTED_TARGETS = (
    "windows-x64",
    "linux-x86_64",
    "macos-arm64",
)
ARTIFACT_SUFFIXES = {
    "windows-x64": ".zip",
    "linux-x86_64": ".tar.gz",
    "macos-arm64": ".dmg",
}
PACKAGE_FORMATS = {
    "windows-x64": "PyInstaller one-folder",
    "linux-x86_64": "PyInstaller one-folder",
    "macos-arm64": "PyInstaller app bundle",
}
ALLOWED_BUILD_DISTRIBUTION_STATUSES = frozenset(
    {
        "internal release candidate; clean-machine and human approval held",
        "package candidate; release held",
    }
)

COMMON_RELEASE_GATES = frozenset(
    {
        "automated-checks",
        "clean-machine-install",
        "dependency-integrity",
        "human-release-approval",
        "package-self-test",
        "physical-recording-workflow",
        "privacy-scan",
        "secret-scan",
        "third-party-redistribution-review",
        "upgrade-rollback-uninstall",
        "zero-owned-helper-cleanup",
    }
)
PLATFORM_RELEASE_GATES = {
    "windows-x64": frozenset({"windows-code-signing"}),
    "linux-x86_64": frozenset(
        {
            "linux-artifact-signing",
            "linux-desktop-integration",
            "linux-package-portability",
        }
    ),
    "macos-arm64": frozenset(
        {
            "apple-notarization",
            "developer-id-signing",
            "gatekeeper-assessment",
            "macos-permission-ownership",
        }
    ),
}
UNSIGNED_WINDOWS_RELEASE_GATES = frozenset({"windows-unsigned-beta-approval"})

_DESCRIPTOR_KEYS = frozenset(
    {
        "schema_version",
        "application_version",
        "release_tag",
        "release_channel",
        "source_commit",
        "target",
        "artifact_filename",
        "artifact_sha256",
        "gates",
    }
)
_GATE_KEYS = frozenset({"status", "evidence_ref", "source_commit", "artifact_sha256"})
_RELEASE_TAG = re.compile(r"^v(?P<base>[0-9]+\.[0-9]+\.[0-9]+)-beta\.(?P<number>[1-9][0-9]*)$")
_APPLICATION_VERSION = re.compile(r"^(?P<base>[0-9]+\.[0-9]+\.[0-9]+)b(?P<number>[1-9][0-9]*)$")
_SAFE_DEVELOPMENT_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:\.[a-z0-9]+)*$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TOOL_VERSION = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?$")
_TRANSCRIPTION_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+ -]{0,99}$")
_UTC_TIMESTAMP = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|\+00:00)$"
)
_PROVENANCE_PATH = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_EVIDENCE_REFERENCE = re.compile(
    r"^(github-actions|local-evidence|release-review):"
    r"[A-Za-z0-9][A-Za-z0-9._:/#-]{0,159}$"
)
_SAFE_MANIFEST_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_FORBIDDEN_MANIFEST_KEY_TERMS = frozenset(
    {
        "camera",
        "device",
        "endpoint",
        "microphone",
        "media_path",
        "profile",
        "selector",
        "session",
    }
)


class BetaReleaseError(ValueError):
    """The candidate cannot safely cross the closed-beta release boundary."""


@dataclass(frozen=True)
class GateEvidence:
    status: str
    evidence_ref: str
    source_commit: str
    artifact_sha256: str


@dataclass(frozen=True)
class ReleaseCandidate:
    application_version: str
    release_tag: str
    release_label: str
    release_channel: str
    source_commit: str
    target: str
    artifact_filename: str
    artifact_sha256: str
    gates: Mapping[str, GateEvidence]


def required_gate_ids(
    target: str,
    release_channel: str = SIGNED_CLOSED_BETA_CHANNEL,
) -> frozenset[str]:
    if release_channel == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL:
        if target != "windows-x64":
            raise BetaReleaseError(
                "The unsigned technical-beta channel is available only for Windows x64."
            )
        return COMMON_RELEASE_GATES | UNSIGNED_WINDOWS_RELEASE_GATES
    if release_channel != SIGNED_CLOSED_BETA_CHANNEL:
        raise BetaReleaseError("Unsupported beta release channel.")
    try:
        return COMMON_RELEASE_GATES | PLATFORM_RELEASE_GATES[target]
    except KeyError as error:
        supported = ", ".join(SUPPORTED_TARGETS)
        raise BetaReleaseError(f"Unsupported beta target; choose one of: {supported}.") from error


def expected_artifact_filename(release_label: str, target: str) -> str:
    try:
        suffix = ARTIFACT_SUFFIXES[target]
    except KeyError as error:
        required_gate_ids(target)
        raise AssertionError("unreachable") from error
    return f"GazeCut-{release_label}-{target}{suffix}"


def artifact_label_for_application_version(application_version: str) -> str:
    """Return a filesystem-safe human label without weakening beta validation."""
    beta_match = _APPLICATION_VERSION.fullmatch(application_version)
    if beta_match is not None:
        return f"{beta_match.group('base')}-beta.{beta_match.group('number')}"
    if _SAFE_DEVELOPMENT_VERSION.fullmatch(application_version) is None:
        raise BetaReleaseError("Application version cannot be converted to a safe artifact label.")
    return application_version


def load_release_candidate(path: Path) -> ReleaseCandidate:
    raw = _read_json_object(path, kind="candidate descriptor")
    unexpected = frozenset(raw) - _DESCRIPTOR_KEYS
    missing = _DESCRIPTOR_KEYS - frozenset(raw)
    if missing or unexpected:
        raise BetaReleaseError(
            f"Candidate descriptor fields do not match schema version {DESCRIPTOR_SCHEMA_VERSION}. "
            f"Missing: {_display_names(missing)}; unexpected field count: "
            f"{len(unexpected)}."
        )
    if raw["schema_version"] != DESCRIPTOR_SCHEMA_VERSION:
        raise BetaReleaseError(f"Candidate schema_version must be {DESCRIPTOR_SCHEMA_VERSION}.")

    application_version = _required_string(raw, "application_version")
    release_tag = _required_string(raw, "release_tag")
    source_commit = _required_string(raw, "source_commit")
    target = _required_string(raw, "target")
    artifact_filename = _required_string(raw, "artifact_filename")
    artifact_sha256 = _required_string(raw, "artifact_sha256")
    release_channel = _required_string(raw, "release_channel")

    tag_match = _RELEASE_TAG.fullmatch(release_tag)
    version_match = _APPLICATION_VERSION.fullmatch(application_version)
    if tag_match is None:
        raise BetaReleaseError("release_tag must use vMAJOR.MINOR.PATCH-beta.NUMBER.")
    if version_match is None:
        raise BetaReleaseError(
            "application_version must be a release version such as 0.1.0b1; "
            "development versions cannot enter closed beta."
        )
    if tag_match.group("base") != version_match.group("base") or tag_match.group(
        "number"
    ) != version_match.group("number"):
        raise BetaReleaseError(
            "application_version and release_tag identify different beta versions."
        )
    if _COMMIT.fullmatch(source_commit) is None:
        raise BetaReleaseError("source_commit must be a lowercase 40-character hash.")

    required_gates = required_gate_ids(target, release_channel)
    release_label = release_tag.removeprefix("v")
    expected_artifact = expected_artifact_filename(release_label, target)
    if artifact_filename != expected_artifact:
        raise BetaReleaseError(f"artifact_filename must be {expected_artifact!r} for this release.")
    if Path(artifact_filename).name != artifact_filename:
        raise BetaReleaseError("artifact_filename must not contain a path.")
    if _SHA256.fullmatch(artifact_sha256) is None:
        raise BetaReleaseError("artifact_sha256 must be a lowercase SHA-256 digest.")

    gates_raw = raw["gates"]
    if not isinstance(gates_raw, dict):
        raise BetaReleaseError("gates must be an object keyed by release gate id.")
    missing_gates = required_gates - frozenset(gates_raw)
    unexpected_gates = frozenset(gates_raw) - required_gates
    if missing_gates or unexpected_gates:
        raise BetaReleaseError(
            f"Gate set does not match {target}. Missing: "
            f"{_display_names(missing_gates)}; unexpected gate count: "
            f"{len(unexpected_gates)}."
        )

    gates: dict[str, GateEvidence] = {}
    for gate_id in sorted(gates_raw):
        record = gates_raw[gate_id]
        if not isinstance(record, dict) or frozenset(record) != _GATE_KEYS:
            raise BetaReleaseError(
                f"Gate {gate_id!r} must contain status, evidence_ref, "
                "source_commit, and artifact_sha256."
            )
        status = record["status"]
        evidence_ref = record["evidence_ref"]
        if status != "passed":
            raise BetaReleaseError(f"Gate {gate_id!r} is not passed; closed-beta assembly is held.")
        if not isinstance(evidence_ref, str) or _EVIDENCE_REFERENCE.fullmatch(evidence_ref) is None:
            raise BetaReleaseError(
                f"Gate {gate_id!r} needs a privacy-safe evidence reference using "
                "github-actions:, local-evidence:, or release-review:."
            )
        if gate_id in {"human-release-approval", "windows-unsigned-beta-approval"} and not (
            evidence_ref.startswith("release-review:")
        ):
            raise BetaReleaseError(f"Gate {gate_id!r} requires a release-review: approval record.")
        if record["source_commit"] != source_commit:
            raise BetaReleaseError(f"Gate {gate_id!r} evidence is for a different source commit.")
        if record["artifact_sha256"] != artifact_sha256:
            raise BetaReleaseError(f"Gate {gate_id!r} evidence is for a different artifact digest.")
        gates[gate_id] = GateEvidence(
            status=status,
            evidence_ref=evidence_ref,
            source_commit=source_commit,
            artifact_sha256=artifact_sha256,
        )

    return ReleaseCandidate(
        application_version=application_version,
        release_tag=release_tag,
        release_label=release_label,
        release_channel=release_channel,
        source_commit=source_commit,
        target=target,
        artifact_filename=artifact_filename,
        artifact_sha256=artifact_sha256,
        gates=gates,
    )


def prepare_release_bundle(
    *,
    candidate_path: Path,
    artifact_path: Path,
    build_manifest_path: Path,
    output_directory: Path,
    checkout_commit: str,
    checkout_is_clean: bool,
    trust_bundle_path: Path | None = None,
    prepared_at: datetime | None = None,
) -> Path:
    candidate = load_release_candidate(candidate_path)
    if checkout_commit != candidate.source_commit:
        raise BetaReleaseError("The checked-out commit does not match the candidate source_commit.")
    if not checkout_is_clean:
        raise BetaReleaseError(
            "Tracked checkout changes are present; build and assemble from a clean commit."
        )
    _require_regular_file(artifact_path, kind="release artifact")
    _require_regular_file(build_manifest_path, kind="build manifest")
    if artifact_path.name != candidate.artifact_filename:
        raise BetaReleaseError("The supplied artifact path does not match artifact_filename.")
    actual_artifact_sha256 = _sha256(artifact_path)
    if actual_artifact_sha256 != candidate.artifact_sha256:
        raise BetaReleaseError("The supplied artifact does not match artifact_sha256.")

    trust_bundle: dict[str, Any] | None = None
    if candidate.target == "linux-x86_64":
        if trust_bundle_path is None:
            raise BetaReleaseError("The Linux candidate requires its Sigstore signature bundle.")
        expected_trust_bundle_name = f"{candidate.artifact_filename}.sigstore.json"
        if trust_bundle_path.name != expected_trust_bundle_name:
            raise BetaReleaseError(
                f"The Linux signature bundle must be named {expected_trust_bundle_name!r}."
            )
        trust_bundle = _read_json_object(trust_bundle_path, kind="Sigstore signature bundle")
        _validate_linux_sigstore_bundle(
            trust_bundle,
            artifact_sha256=actual_artifact_sha256,
        )
    elif trust_bundle_path is not None:
        raise BetaReleaseError("A Sigstore bundle is not part of this target's release contract.")

    build_manifest = _read_json_object(
        build_manifest_path,
        kind="build manifest",
    )
    _validate_build_manifest(build_manifest, candidate)

    expected_output_name = f"GazeCut-{candidate.release_label}-{candidate.target}"
    if output_directory.name != expected_output_name:
        raise BetaReleaseError(f"output_directory must end in {expected_output_name!r}.")
    if output_directory.exists():
        raise BetaReleaseError(
            "Output directory already exists; release assembly never overwrites it."
        )

    prepared_at = prepared_at or datetime.now(UTC)
    if prepared_at.tzinfo is None:
        raise BetaReleaseError("prepared_at must include a timezone.")
    prepared_at = prepared_at.astimezone(UTC)

    parent = output_directory.parent
    parent.mkdir(parents=True, exist_ok=True)
    temporary = parent / f".{expected_output_name}.partial-{uuid.uuid4().hex}"
    temporary.mkdir(mode=0o700)
    try:
        copied_artifact = temporary / candidate.artifact_filename
        build_manifest_name = f"{expected_output_name}.build-manifest.json"
        copied_build_manifest = temporary / build_manifest_name
        copied_candidate = temporary / "CANDIDATE.json"
        release_manifest_path = temporary / "RELEASE_MANIFEST.json"
        checksum_path = temporary / "SHA256SUMS.txt"
        copied_trust_bundle: Path | None = None

        shutil.copyfile(artifact_path, copied_artifact)
        if _sha256(copied_artifact) != candidate.artifact_sha256:
            raise BetaReleaseError("The copied artifact no longer matches artifact_sha256.")
        shutil.copyfile(build_manifest_path, copied_build_manifest)
        if trust_bundle_path is not None:
            copied_trust_bundle = temporary / trust_bundle_path.name
            shutil.copyfile(trust_bundle_path, copied_trust_bundle)
        _write_json(copied_candidate, _candidate_as_json(candidate))

        release_manifest = {
            "schema_version": RELEASE_MANIFEST_SCHEMA_VERSION,
            "application": {
                "name": "GazeCut",
                "version": candidate.application_version,
            },
            "release": {
                "tag": candidate.release_tag,
                "channel": candidate.release_channel,
                "source_commit": candidate.source_commit,
                "prepared_at_utc": prepared_at.isoformat().replace("+00:00", "Z"),
                "publication_status": "draft; external download not authorized",
            },
            "target": candidate.target,
            "artifacts": [
                _artifact_record(copied_artifact, kind="application-package"),
                _artifact_record(copied_build_manifest, kind="build-manifest"),
            ],
            "gates": {
                gate_id: asdict(evidence) for gate_id, evidence in sorted(candidate.gates.items())
            },
            "privacy": {
                "recording_and_rendering": "local",
                "optional_description_processing": (
                    "may use local or hosted providers; privacy review required"
                ),
                "automatic_telemetry": False,
                "raw_media_in_release": False,
                "raw_endpoint_identity_in_release": False,
            },
        }
        if copied_trust_bundle is not None:
            release_manifest["artifacts"].append(
                _artifact_record(copied_trust_bundle, kind="sigstore-signature-bundle")
            )
            release_manifest["trust"] = {
                "model": "Sigstore keyless artifact signature",
                "bundle_media_type": trust_bundle["mediaType"] if trust_bundle else "",
                "certificate_identity": LINUX_SIGSTORE_CERTIFICATE_IDENTITY,
                "oidc_issuer": LINUX_SIGSTORE_OIDC_ISSUER,
                "verification_required": True,
                "os_store_trust_claimed": False,
            }
        if candidate.target == "windows-x64":
            release_manifest["windows_trust"] = _windows_trust_record(candidate)
        _write_json(release_manifest_path, release_manifest)
        checksummed: tuple[Path, ...] = (
            copied_artifact,
            copied_build_manifest,
            copied_candidate,
            release_manifest_path,
        )
        if copied_trust_bundle is not None:
            checksummed += (copied_trust_bundle,)
        checksum_lines = [f"{_sha256(path)}  {path.name}" for path in sorted(checksummed)]
        checksum_path.write_text("\n".join(checksum_lines) + "\n", encoding="ascii")
        os.replace(temporary, output_directory)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return output_directory


def _validate_build_manifest(
    manifest: Mapping[str, Any],
    candidate: ReleaseCandidate,
) -> None:
    allowed_top_level = {
        "schema_version",
        "application",
        "build",
        "transcription",
        "assets",
        "provenance",
        "validation",
    }
    if set(manifest) != allowed_top_level:
        raise BetaReleaseError(
            "Build manifest fields do not match the reviewed packaging contract."
        )
    if manifest["schema_version"] != BUILD_MANIFEST_SCHEMA_VERSION:
        raise BetaReleaseError(
            f"Build manifest schema_version must be {BUILD_MANIFEST_SCHEMA_VERSION}."
        )
    application = manifest["application"]
    validation = manifest["validation"]
    if not isinstance(application, dict) or not isinstance(validation, dict):
        raise BetaReleaseError("Build manifest application/validation must be objects.")
    expected_application_keys = {
        "name",
        "version",
        "platform",
        "package_format",
        "distribution_status",
        "source_commit",
        "entrypoint",
        "runtime_contract_sha256",
    }
    if set(application) != expected_application_keys:
        raise BetaReleaseError(
            "Build manifest application fields do not match the reviewed contract."
        )
    if application["name"] != "GazeCut":
        raise BetaReleaseError("Build manifest application name must be GazeCut.")
    if application["version"] != candidate.application_version:
        raise BetaReleaseError("Build manifest application version does not match the candidate.")
    if application["source_commit"] != candidate.source_commit:
        raise BetaReleaseError("Build manifest source commit does not match the candidate.")
    if application["entrypoint"] != APPLICATION_ENTRYPOINT:
        raise BetaReleaseError("Build manifest application entrypoint is not reviewed.")
    if application["runtime_contract_sha256"] != runtime_contract_sha256():
        raise BetaReleaseError(
            "Build manifest runtime contract does not match this release checkout."
        )
    if application["platform"] != candidate.target:
        raise BetaReleaseError("Build manifest platform does not match the candidate.")
    if application["package_format"] != PACKAGE_FORMATS[candidate.target]:
        raise BetaReleaseError("Build manifest package format does not match the target contract.")
    if application["distribution_status"] not in ALLOWED_BUILD_DISTRIBUTION_STATUSES:
        raise BetaReleaseError(
            "Build manifest distribution status is not a reviewed candidate state."
        )

    build = manifest["build"]
    transcription = manifest["transcription"]
    assets = manifest["assets"]
    provenance = manifest["provenance"]
    if not isinstance(build, dict) or set(build) != {
        "timestamp_utc",
        "python_version",
        "pyinstaller_version",
    }:
        raise BetaReleaseError("Build manifest build fields do not match the reviewed contract.")
    if (
        not isinstance(build["timestamp_utc"], str)
        or _UTC_TIMESTAMP.fullmatch(build["timestamp_utc"]) is None
    ):
        raise BetaReleaseError("Build timestamp is not a bounded UTC timestamp.")
    for key in ("python_version", "pyinstaller_version"):
        if not isinstance(build[key], str) or _TOOL_VERSION.fullmatch(build[key]) is None:
            raise BetaReleaseError("Build tool version is not a bounded version.")
    if not isinstance(transcription, dict) or set(transcription) != {
        "engine",
        "engine_version",
        "model",
        "backend",
        "backend_version",
        "inference_verified",
    }:
        raise BetaReleaseError(
            "Build manifest transcription fields do not match the reviewed contract."
        )
    for key in ("engine", "engine_version", "model", "backend", "backend_version"):
        value = transcription[key]
        if not isinstance(value, str) or _TRANSCRIPTION_COMPONENT.fullmatch(value) is None:
            raise BetaReleaseError("Build manifest transcription identity is not bounded.")
    if transcription["inference_verified"] is not True:
        raise BetaReleaseError("Build manifest transcription inference must be verified.")
    if not isinstance(assets, dict) or not assets:
        raise BetaReleaseError("Build manifest assets must be a non-empty object.")
    for key, value in assets.items():
        if (
            not isinstance(key, str)
            or _SAFE_MANIFEST_KEY.fullmatch(key) is None
            or not isinstance(value, str)
            or _SHA256.fullmatch(value) is None
        ):
            raise BetaReleaseError("Build manifest assets must contain only named SHA-256 values.")
    if assets.get("package_spec_contract_sha256") != package_spec_contract_sha256():
        raise BetaReleaseError(
            "Build manifest package-spec contract does not match this release checkout."
        )
    if candidate.target == "windows-x64":
        required_windows_assets = {
            "windows_installer_sha256",
            "windows_uninstaller_sha256",
        }
        if candidate.release_channel == SIGNED_CLOSED_BETA_CHANNEL:
            required_windows_assets.add("windows_signature_report_sha256")
        if not required_windows_assets.issubset(assets):
            raise BetaReleaseError(
                "Windows build manifest is missing required package lifecycle "
                "or trust asset hashes."
            )
        if (
            candidate.release_channel == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL
            and "windows_signature_report_sha256" in assets
        ):
            raise BetaReleaseError(
                "Unsigned technical-beta packages must not claim a signature report."
            )
    elif candidate.target == "linux-x86_64":
        linux_lifecycle_assets = {
            "linux_installer_sha256",
            "linux_launcher_template_sha256",
            "linux_uninstaller_sha256",
        }
        if not linux_lifecycle_assets.issubset(assets):
            raise BetaReleaseError(
                "Linux build manifest is missing the package lifecycle asset hashes."
            )
    if not isinstance(provenance, dict) or not provenance:
        raise BetaReleaseError("Build manifest provenance must be a non-empty object.")
    for key, value in provenance.items():
        if (
            not isinstance(key, str)
            or _SAFE_MANIFEST_KEY.fullmatch(key) is None
            or not isinstance(value, str)
            or _PROVENANCE_PATH.fullmatch(value) is None
            or ".." in Path(value).parts
        ):
            raise BetaReleaseError("Build manifest provenance must use reviewed relative paths.")

    required_validation = {
        "packaged_self_test": True,
        "packaged_vision_runtime": True,
        "packaged_transcription_runtime": True,
        "packaged_transcription_inference": True,
        "packaged_desktop_smoke": True,
        "packaged_runtime_contract": True,
        "retained_user_media_scan": "pass",
    }
    if candidate.target in {"windows-x64", "linux-x86_64"}:
        required_validation["packaged_lifecycle"] = True
    if (
        candidate.target == "windows-x64"
        and candidate.release_channel == SIGNED_CLOSED_BETA_CHANNEL
    ):
        required_validation["windows_authenticode_trust"] = "passed-public-trust"
    for key, expected in required_validation.items():
        if validation.get(key) != expected:
            raise BetaReleaseError(f"Build manifest validation {key!r} must equal {expected!r}.")
    if (
        candidate.target == "windows-x64"
        and candidate.release_channel == SIGNED_CLOSED_BETA_CHANNEL
    ):
        signed_files = validation.get("windows_authenticode_files")
        if not isinstance(signed_files, int) or isinstance(signed_files, bool) or signed_files < 1:
            raise BetaReleaseError(
                "Windows build manifest must record positive Authenticode file coverage."
            )
    if (
        candidate.target == "windows-x64"
        and candidate.release_channel == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL
        and (
            "windows_authenticode_trust" in validation or "windows_authenticode_files" in validation
        )
    ):
        raise BetaReleaseError(
            "Unsigned technical-beta packages must not claim Authenticode trust evidence."
        )
    _validate_privacy_safe_manifest(manifest)


def _validate_linux_sigstore_bundle(
    bundle: Mapping[str, Any],
    *,
    artifact_sha256: str,
) -> None:
    if bundle.get("mediaType") != LINUX_SIGSTORE_BUNDLE_MEDIA_TYPE:
        raise BetaReleaseError("The Sigstore bundle media type is not the reviewed v0.3 format.")
    verification_material = bundle.get("verificationMaterial")
    message_signature = bundle.get("messageSignature")
    if not isinstance(verification_material, dict) or not isinstance(message_signature, dict):
        raise BetaReleaseError("The Sigstore bundle is missing verification material or signature.")
    certificate = verification_material.get("certificate")
    transparency_entries = verification_material.get("tlogEntries")
    if not isinstance(certificate, dict) or not isinstance(certificate.get("rawBytes"), str):
        raise BetaReleaseError("The Sigstore bundle is missing its signing certificate.")
    if not isinstance(transparency_entries, list) or not transparency_entries:
        raise BetaReleaseError("The Sigstore bundle is missing transparency-log evidence.")
    message_digest = message_signature.get("messageDigest")
    signature = message_signature.get("signature")
    if (
        not isinstance(message_digest, dict)
        or message_digest.get("algorithm") != "SHA2_256"
        or not isinstance(message_digest.get("digest"), str)
        or not isinstance(signature, str)
    ):
        raise BetaReleaseError("The Sigstore bundle message signature is malformed.")
    for value in (
        certificate["rawBytes"],
        message_digest["digest"],
        signature,
    ):
        if not value or len(value) > 32 * 1024 or re.fullmatch(r"[A-Za-z0-9+/=_-]+", value) is None:
            raise BetaReleaseError("The Sigstore bundle contains an invalid encoded value.")
    try:
        bundled_digest = base64.b64decode(message_digest["digest"], validate=True)
    except (ValueError, TypeError) as error:
        raise BetaReleaseError("The Sigstore bundle contains an invalid message digest.") from error
    if len(bundled_digest) != 32 or bundled_digest.hex() != artifact_sha256:
        raise BetaReleaseError("The Sigstore bundle message digest does not match the artifact.")


def _validate_privacy_safe_manifest(value: Any, *, path: str = "manifest") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or _SAFE_MANIFEST_KEY.fullmatch(key) is None:
                raise BetaReleaseError(f"Unsafe build manifest key at {path}.")
            lowered = key.lower()
            if any(term in lowered for term in _FORBIDDEN_MANIFEST_KEY_TERMS):
                raise BetaReleaseError(
                    f"A build manifest key under {path} crosses the privacy boundary."
                )
            _validate_privacy_safe_manifest(item, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        if len(value) > 100:
            raise BetaReleaseError(f"Build manifest list at {path} is too large.")
        for index, item in enumerate(value):
            _validate_privacy_safe_manifest(item, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        if len(value) > 500 or "\n" in value or "\r" in value:
            raise BetaReleaseError(f"Build manifest string at {path} is not bounded.")
        if value.startswith(("/", "~", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", value):
            raise BetaReleaseError(
                f"Build manifest string at {path} contains a local absolute path."
            )
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise BetaReleaseError(f"Unsupported build manifest value at {path}.")


def _candidate_as_json(candidate: ReleaseCandidate) -> dict[str, Any]:
    return {
        "schema_version": DESCRIPTOR_SCHEMA_VERSION,
        "application_version": candidate.application_version,
        "release_tag": candidate.release_tag,
        "release_channel": candidate.release_channel,
        "source_commit": candidate.source_commit,
        "target": candidate.target,
        "artifact_filename": candidate.artifact_filename,
        "artifact_sha256": candidate.artifact_sha256,
        "gates": {
            gate_id: asdict(evidence) for gate_id, evidence in sorted(candidate.gates.items())
        },
    }


def _windows_trust_record(candidate: ReleaseCandidate) -> dict[str, Any]:
    if candidate.release_channel == UNSIGNED_WINDOWS_TECHNICAL_BETA_CHANNEL:
        return {
            "status": "unsigned-technical-beta",
            "smart_app_control_compatible": False,
            "security_policy_bypass_authorized": False,
        }
    return {
        "status": "passed-public-trust",
        "smart_app_control_compatible": True,
        "security_policy_bypass_authorized": False,
    }


def _artifact_record(path: Path, *, kind: str) -> dict[str, Any]:
    return {
        "filename": path.name,
        "kind": kind,
        "size_bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _read_json_object(path: Path, *, kind: str) -> dict[str, Any]:
    _require_regular_file(path, kind=kind)
    if path.stat().st_size > MAX_METADATA_BYTES:
        raise BetaReleaseError(f"The {kind} exceeds {MAX_METADATA_BYTES} bytes.")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise BetaReleaseError(f"The {kind} is not valid UTF-8 JSON.") from error
    if not isinstance(value, dict):
        raise BetaReleaseError(f"The {kind} must be a JSON object.")
    return value


def _require_regular_file(path: Path, *, kind: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise BetaReleaseError(f"The {kind} must be a regular, non-symlink file.")
    if path.stat().st_size <= 0:
        raise BetaReleaseError(f"The {kind} must not be empty.")


def _required_string(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str) or not value:
        raise BetaReleaseError(f"{key} must be a non-empty string.")
    return value


def _display_names(names: frozenset[str]) -> str:
    return ", ".join(sorted(names)) if names else "none"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _git_checkout_state(repository: Path) -> tuple[str, bool]:
    try:
        commit = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        dirty = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "status",
                "--porcelain",
                "--untracked-files=no",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        raise BetaReleaseError("Could not verify the Git checkout state.") from error
    return commit, not bool(dirty.strip())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=("Assemble a privacy-safe, human-approved closed-beta release bundle.")
    )
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--artifact", required=True, type=Path)
    parser.add_argument("--build-manifest", required=True, type=Path)
    parser.add_argument(
        "--trust-bundle",
        type=Path,
        help="Linux Sigstore bundle named ARTIFACT.sigstore.json",
    )
    parser.add_argument("--output-directory", required=True, type=Path)
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parents[2],
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        commit, is_clean = _git_checkout_state(args.repository)
        output = prepare_release_bundle(
            candidate_path=args.candidate,
            artifact_path=args.artifact,
            build_manifest_path=args.build_manifest,
            trust_bundle_path=args.trust_bundle,
            output_directory=args.output_directory,
            checkout_commit=commit,
            checkout_is_clean=is_clean,
        )
    except BetaReleaseError as error:
        print(f"Beta release held: {error}", file=sys.stderr)
        return 2
    print(f"Closed-beta draft bundle prepared: {output.name}")
    print("Publication remains a separate human-approved action.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
