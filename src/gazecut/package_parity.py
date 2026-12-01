from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from gazecut.package_spec_contract import package_spec_contract_sha256
from gazecut.runtime_contract import (
    APPLICATION_ENTRYPOINT,
    BUILD_MANIFEST_SCHEMA_VERSION,
    runtime_contract_sha256,
)

MAX_MANIFEST_BYTES = 128 * 1024
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CANDIDATE_STATUSES = frozenset(
    {
        "internal release candidate; clean-machine and human approval held",
        "package candidate; release held",
    }
)


class PackageParityError(ValueError):
    """Raised when native packages do not share one reviewed runtime identity."""


@dataclass(frozen=True, slots=True)
class PackageIdentity:
    name: str
    version: str
    source_commit: str
    entrypoint: str
    runtime_contract_sha256: str
    package_spec_contract_sha256: str
    transcription_engine: str
    transcription_engine_version: str
    transcription_model: str
    transcription_backend: str
    transcription_backend_version: str


def verify_windows_linux_parity(
    windows_manifest_path: Path,
    linux_manifest_path: Path,
    *,
    expected_source_commit: str | None = None,
) -> PackageIdentity:
    windows = _load_identity(windows_manifest_path, expected_platform="windows-x64")
    linux = _load_identity(linux_manifest_path, expected_platform="linux-x86_64")
    if windows != linux:
        mismatches = [
            field.name
            for field in fields(PackageIdentity)
            if getattr(windows, field.name) != getattr(linux, field.name)
        ]
        raise PackageParityError(
            "Windows and Linux package identities differ: " + ", ".join(mismatches) + "."
        )
    if expected_source_commit is not None and windows.source_commit != expected_source_commit:
        raise PackageParityError(
            "The matching packages were not built from the expected release commit."
        )
    return windows


def verify_three_platform_parity(
    windows_manifest_path: Path,
    linux_manifest_path: Path,
    macos_manifest_path: Path,
    *,
    expected_source_commit: str,
    reviewed_macos_backend_version: str,
) -> PackageIdentity:
    """Require shared contracts while recording the reviewed native Torch difference.

    Mac schema 1 has runtime evidence but no clean-machine lifecycle evidence.
    This comparison does not supply physical acceptance or release approval.
    """
    identity = verify_windows_linux_parity(
        windows_manifest_path,
        linux_manifest_path,
        expected_source_commit=expected_source_commit,
    )
    macos = _load_identity(macos_manifest_path, expected_platform="macos-arm64")
    mismatches = [
        field.name
        for field in fields(PackageIdentity)
        if field.name != "transcription_backend_version"
        and getattr(identity, field.name) != getattr(macos, field.name)
    ]
    if mismatches:
        raise PackageParityError("Mac package identity differs: " + ", ".join(mismatches) + ".")
    if macos.transcription_backend_version != reviewed_macos_backend_version:
        raise PackageParityError("Mac transcription backend differs from its reviewed native pin.")
    return identity


def _load_identity(path: Path, *, expected_platform: str) -> PackageIdentity:
    manifest = _read_manifest(path)
    macos = expected_platform == "macos-arm64"
    schema_version = 1 if macos else BUILD_MANIFEST_SCHEMA_VERSION
    if manifest.get("schema_version") != schema_version:
        raise PackageParityError(
            f"{expected_platform} build manifest schema must be {schema_version}."
        )
    application = manifest.get("application")
    assets = manifest.get("assets")
    transcription = manifest.get("transcription")
    validation = manifest.get("validation")
    if (
        not isinstance(application, dict)
        or not isinstance(assets, dict)
        or not isinstance(transcription, dict)
        or not isinstance(validation, dict)
    ):
        raise PackageParityError(
            f"{expected_platform} build manifest is missing application or validation evidence."
        )
    if set(transcription) != {
        "engine",
        "engine_version",
        "model",
        "backend",
        "backend_version",
        "inference_verified",
    }:
        raise PackageParityError(
            f"{expected_platform} transcription evidence does not match schema 2."
        )
    if transcription["inference_verified"] is not True:
        raise PackageParityError(f"{expected_platform} transcription inference is not verified.")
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
        raise PackageParityError(
            f"{expected_platform} application identity fields do not match schema 2."
        )
    if application.get("platform") != expected_platform:
        raise PackageParityError(
            f"The supplied {expected_platform} manifest identifies another platform."
        )
    name = _bounded_string(application, "name")
    version = _bounded_string(application, "version")
    source_commit = _bounded_string(application, "source_commit")
    entrypoint = _bounded_string(application, "entrypoint")
    contract_hash = _bounded_string(application, "runtime_contract_sha256")
    package_spec_contract_hash = _bounded_string(assets, "package_spec_contract_sha256")
    transcription_engine = _bounded_string(transcription, "engine")
    transcription_engine_version = _bounded_string(transcription, "engine_version")
    transcription_model = _bounded_string(transcription, "model")
    transcription_backend = _bounded_string(transcription, "backend")
    transcription_backend_version = _bounded_string(transcription, "backend_version")
    if name != "GazeCut":
        raise PackageParityError("Build manifest application name must be GazeCut.")
    expected_format = (
        "PyInstaller app bundle in Developer ID signed DMG" if macos else "PyInstaller one-folder"
    )
    if application["package_format"] != expected_format:
        raise PackageParityError("Build manifest package format is not reviewed.")
    statuses = (
        {"Developer ID candidate; notarization and exact release review pending"}
        if macos
        else _CANDIDATE_STATUSES
    )
    if application["distribution_status"] not in statuses:
        raise PackageParityError("Build manifest is not a release candidate.")
    if _VERSION.fullmatch(version) is None or ".." in version:
        raise PackageParityError("Build manifest application version is unsafe.")
    if _COMMIT.fullmatch(source_commit) is None:
        raise PackageParityError("Build manifest source commit is invalid.")
    if entrypoint != APPLICATION_ENTRYPOINT:
        raise PackageParityError("Build manifest application entrypoint is not reviewed.")
    if _SHA256.fullmatch(contract_hash) is None:
        raise PackageParityError("Build manifest runtime contract digest is invalid.")
    if contract_hash != runtime_contract_sha256():
        raise PackageParityError(
            "Build manifest runtime contract does not match this release checkout."
        )
    if _SHA256.fullmatch(package_spec_contract_hash) is None:
        raise PackageParityError("Build manifest package-spec contract digest is invalid.")
    if package_spec_contract_hash != package_spec_contract_sha256():
        raise PackageParityError(
            "Build manifest package-spec contract does not match this release checkout."
        )
    gates = (
        "packaged_self_test",
        "packaged_vision_runtime",
        "packaged_transcription_runtime",
        "packaged_transcription_inference",
        "packaged_desktop_smoke",
        "packaged_lifecycle",
        "packaged_runtime_contract",
    )
    if macos:
        gates = tuple(
            key for key in gates if key not in {"packaged_desktop_smoke", "packaged_lifecycle"}
        )
        build = manifest.get("build")
        if not isinstance(build, dict) or build.get("source_worktree_dirty") is not False:
            raise PackageParityError("Mac package must identify a clean build source.")
        for key in (
            "signed_with_developer_id",
            "hardened_runtime_verified",
            "secure_timestamps_verified",
        ):
            if build.get(key) is not True:
                raise PackageParityError(f"Mac package signature evidence {key!r} is not passed.")
        if build.get("nested_code_executable_memory_exception") is not False:
            raise PackageParityError("Mac nested code cannot inherit the interpreter exception.")
    for key in gates:
        if validation.get(key) is not True:
            raise PackageParityError(
                f"{expected_platform} build manifest validation {key!r} is not passed."
            )
    return PackageIdentity(
        name=name,
        version=version,
        source_commit=source_commit,
        entrypoint=entrypoint,
        runtime_contract_sha256=contract_hash,
        package_spec_contract_sha256=package_spec_contract_hash,
        transcription_engine=transcription_engine,
        transcription_engine_version=transcription_engine_version,
        transcription_model=transcription_model,
        transcription_backend=transcription_backend,
        transcription_backend_version=transcription_backend_version,
    )


def _read_manifest(path: Path) -> Mapping[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise PackageParityError("A build manifest must be a regular, non-symlink file.")
    if path.stat().st_size <= 0 or path.stat().st_size > MAX_MANIFEST_BYTES:
        raise PackageParityError("A build manifest has an invalid size.")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PackageParityError("A build manifest is not valid UTF-8 JSON.") from error
    if not isinstance(value, dict):
        raise PackageParityError("A build manifest must be a JSON object.")
    return value


def _bounded_string(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value or len(value) > 500:
        raise PackageParityError(f"Build manifest string field {key!r} is invalid.")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify that Windows and Linux GazeCut packages share one runtime identity."
    )
    parser.add_argument("--windows-manifest", required=True, type=Path)
    parser.add_argument("--linux-manifest", required=True, type=Path)
    parser.add_argument("--expected-source-commit")
    parser.add_argument("--macos-manifest", type=Path)
    parser.add_argument("--reviewed-macos-backend-version")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.macos_manifest:
            if not arguments.expected_source_commit or not arguments.reviewed_macos_backend_version:
                raise PackageParityError(
                    "Three-platform parity needs an exact commit and reviewed Mac backend pin."
                )
            identity = verify_three_platform_parity(
                arguments.windows_manifest,
                arguments.linux_manifest,
                arguments.macos_manifest,
                expected_source_commit=arguments.expected_source_commit,
                reviewed_macos_backend_version=arguments.reviewed_macos_backend_version,
            )
        else:
            identity = verify_windows_linux_parity(
                arguments.windows_manifest,
                arguments.linux_manifest,
                expected_source_commit=arguments.expected_source_commit,
            )
    except PackageParityError as error:
        print(f"Package parity held: {error}", file=sys.stderr)
        return 2
    print(
        ("Windows/Linux/Mac" if arguments.macos_manifest else "Windows/Linux")
        + " package parity verified: "
        f"GazeCut {identity.version}, commit {identity.source_commit[:12]}, "
        f"runtime contract {identity.runtime_contract_sha256}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
