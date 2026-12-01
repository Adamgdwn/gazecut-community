"""Validate held native release identity and retained-file integrity.

This is an evidence index, not permission to publish. Signing, corresponding
source coverage, physical residuals and owner approval require release review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from gazecut.package_parity import PackageParityError, verify_three_platform_parity

PLATFORMS = frozenset({"windows-x64", "linux-x86_64", "macos-arm64"})
SHA256 = re.compile(r"[0-9a-f]{64}")


def _verify_file(base: Path, entry: object) -> Path:
    if not isinstance(entry, dict) or set(entry) != {"path", "sha256", "size_bytes"}:
        raise PackageParityError("Release file reference must contain path, size and SHA-256.")
    name, digest, size = entry["path"], entry["sha256"], entry["size_bytes"]
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 500
        or Path(name).is_absolute()
        or ".." in Path(name).parts
        or not isinstance(digest, str)
        or SHA256.fullmatch(digest) is None
        or type(size) is not int
        or size <= 0
    ):
        raise PackageParityError("Release file reference is invalid.")
    path = base / name
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
        raise PackageParityError("Release files must be contained regular files.")
    if path.stat().st_size != size:
        raise PackageParityError(f"Release file size changed: {name}.")
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    if checksum.hexdigest() != digest:
        raise PackageParityError(f"Release file SHA-256 changed: {name}.")
    return path


def verify_release_set(record_path: Path) -> dict:
    if (
        record_path.is_symlink()
        or not record_path.is_file()
        or record_path.stat().st_size > 128 * 1024
    ):
        raise PackageParityError("Release record must be a bounded regular file.")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PackageParityError("Release record is not valid UTF-8 JSON.") from error
    if not isinstance(record, dict) or set(record) != {
        "schema_version",
        "publication_state",
        "application_version",
        "source_commit",
        "reviewed_macos_backend_version",
        "platforms",
    }:
        raise PackageParityError("Release record fields do not match schema 1.")
    if (
        type(record["schema_version"]) is not int
        or record["schema_version"] != 1
        or record["publication_state"] != "held"
    ):
        raise PackageParityError("This validator accepts only held schema-1 release records.")
    for key, maximum in (
        ("application_version", 64),
        ("source_commit", 40),
        ("reviewed_macos_backend_version", 64),
    ):
        value = record[key]
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise PackageParityError(f"Release record {key!r} is invalid.")
    if re.fullmatch(r"[0-9a-f]{40}", record["source_commit"]) is None:
        raise PackageParityError("Release source commit is invalid.")
    platforms = record["platforms"]
    if not isinstance(platforms, dict) or platforms.keys() != PLATFORMS:
        raise PackageParityError("Release set must contain exactly Windows, Linux and Mac.")
    manifests = {}
    for platform, entry in platforms.items():
        if not isinstance(entry, dict) or set(entry) != {
            "artifact",
            "build_manifest",
            "source_packet",
            "evidence",
        }:
            raise PackageParityError("Platform record is missing artifact, source or evidence.")
        evidence = entry["evidence"]
        if not isinstance(evidence, list) or not evidence or len(evidence) > 20:
            raise PackageParityError("Platform record needs bounded acceptance evidence.")
        for reference in [entry["artifact"], entry["source_packet"], *evidence]:
            _verify_file(record_path.parent, reference)
        manifests[platform] = _verify_file(record_path.parent, entry["build_manifest"])
    identity = verify_three_platform_parity(
        manifests["windows-x64"],
        manifests["linux-x86_64"],
        manifests["macos-arm64"],
        expected_source_commit=record["source_commit"],
        reviewed_macos_backend_version=record["reviewed_macos_backend_version"],
    )
    if identity.version != record["application_version"]:
        raise PackageParityError("Release record version differs from the native packages.")
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    arguments = parser.parse_args()
    try:
        record = verify_release_set(arguments.record)
    except (OSError, PackageParityError) as error:
        parser.exit(2, f"Release set held: {error}\n")
    print(
        f"Held release set verified: {record['application_version']} at {record['source_commit']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
