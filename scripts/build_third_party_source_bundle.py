"""Build the pinned GazeCut third-party source offer from private retained archives."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path

REVIEW_SHA256 = (
    "cd215da332a8ebe0e072cb9682916156571babd29c40b652e44dbb7c80408f51"  # pragma: allowlist secret
)
WINDOWS_SOURCE_COMMIT = "0318e3074408c5b4230bcb4b30f13eac986a78db"  # pragma: allowlist secret
LINUX_SOURCE_COMMIT = "38e7ce42b7a38c6a5c75038d869ce7de6f1961e1"  # pragma: allowlist secret
WINDOWS_SHA256 = (
    "2713211b5d8f85e75e57cc21f489429b6f2d2bd5e5e091f34cd7fdec62d23720"  # pragma: allowlist secret
)
LINUX_SHA256 = (
    "54903779f544e6a8d22e23314cbbdfd313bad8aa0e645f8406b1cee730875799"  # pragma: allowlist secret
)
EXCLUDED = {"openh264-a8e04adb69c79757da014007d4694684a64c7b74.tar.gz"}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
ROOT = Path(__file__).resolve().parents[1]
RETAINED_SOURCE_SHA256 = (
    "cb5b0ed1a03c19c0c04df5429329aa3a544ef63a896181cf8747d6a827e78fe5"  # pragma: allowlist secret
)


def rebind(retained: Path, identities: Path, output: Path) -> dict:
    """Reissue unchanged reviewed library source for new exact native packages."""
    if digest_file(retained) != RETAINED_SOURCE_SHA256:
        raise ValueError("Retained corresponding-source baseline changed")
    if identities.is_symlink() or identities.stat().st_size > 4096:
        raise ValueError("Package identities must be a bounded regular file")
    packages = json.loads(identities.read_text(encoding="utf-8"))
    if not isinstance(packages, dict) or set(packages) != {"windows-x64", "linux-x86_64"}:
        raise ValueError("Both native package identities are required")
    for entry in packages.values():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"source_commit", "sha256"}
            or not isinstance(entry["source_commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}", entry["source_commit"]) is None
            or not isinstance(entry["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None
        ):
            raise ValueError("Invalid exact package identity")
    if len({entry["source_commit"] for entry in packages.values()}) != 1:
        raise ValueError("Coordinated source packets require one source commit")
    if output.exists():
        raise FileExistsError("Refusing to replace a source packet")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(retained) as prior, zipfile.ZipFile(output, "x") as bundle:
            index = json.loads(prior.read("SOURCE_INDEX.json"))
            for entry in index["archives"]:
                validate_entry(entry)
                with (
                    prior.open("sources/" + entry["name"]) as source,
                    bundle.open(zip_info("sources/" + entry["name"]), "w") as target,
                ):
                    copy_checked(source, target, entry["size_bytes"], entry["sha256"])
            for name in prior.namelist():
                if name.startswith(("notices/", "build/")) and not name.endswith("/"):
                    bundle.writestr(zip_info(name), prior.read(name))
            index["packages"] = packages
            index["retained_source_sha256"] = RETAINED_SOURCE_SHA256
            bundle.writestr(zip_info("SOURCE_INDEX.json"), json.dumps(index, indent=2) + "\n")
            bundle.writestr(
                zip_info("README.md"),
                (ROOT / "packaging/third-party-source-readme.md").read_bytes(),
            )
        with zipfile.ZipFile(output) as bundle:
            if bundle.testzip() is not None:
                raise ValueError("Source packet CRC check failed")
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {
        "filename": output.name,
        "size_bytes": output.stat().st_size,
        "sha256": digest_file(output),
        "source_archives": len(index["archives"]),
    }


def digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_checked(source, target, size: int, expected_sha256: str) -> None:
    digest = hashlib.sha256()
    copied = 0
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        copied += len(chunk)
        digest.update(chunk)
        target.write(chunk)
    if copied != size or digest.hexdigest() != expected_sha256:
        raise ValueError("Source archive size or SHA-256 mismatch")


def zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(2026, 9, 27, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = 0o644 << 16
    return info


def validate_entry(entry: dict) -> None:
    if (
        not NAME.fullmatch(entry["name"])
        or not isinstance(entry["size_bytes"], int)
        or entry["size_bytes"] <= 0
        or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
        or not entry["url"].startswith("https://")
    ):
        raise ValueError("Invalid source archive manifest entry")


def build(review_zip: Path, additions_dir: Path, notices_dir: Path, output: Path) -> dict:
    if digest_file(review_zip) != REVIEW_SHA256:
        raise ValueError("Private review packet changed")
    additions = json.loads(
        (ROOT / "packaging" / "third-party-source-additions.json").read_text(encoding="utf-8")
    )
    if additions["schema_version"] != 1:
        raise ValueError("Unsupported additions manifest")
    notices = json.loads(
        (ROOT / "packaging" / "third-party-notice-additions.json").read_text(encoding="utf-8")
    )
    if notices["schema_version"] != 1:
        raise ValueError("Unsupported notices manifest")
    readme = (ROOT / "packaging" / "third-party-source-readme.md").read_bytes()
    index = {
        "schema_version": 2,
        "packages": {
            "windows-x64": {
                "source_commit": WINDOWS_SOURCE_COMMIT,
                "sha256": WINDOWS_SHA256,
            },
            "linux-x86_64": {
                "source_commit": LINUX_SOURCE_COMMIT,
                "sha256": LINUX_SHA256,
            },
        },
        "archives": [],
        "notices": [],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError("Refusing to replace an existing source bundle")
    try:
        with (
            zipfile.ZipFile(review_zip) as prior,
            zipfile.ZipFile(output, "w", allowZip64=True) as bundle,
        ):
            prior_index = json.loads(prior.read("SOURCE_CANDIDATES.json"))
            if prior_index["schema_version"] != 1 or len(prior_index["archives"]) != 67:
                raise ValueError("Unexpected private source index")
            seen = set()
            for entry in prior_index["archives"]:
                validate_entry(entry)
                name = entry["name"]
                if name in EXCLUDED:
                    continue
                if name in seen:
                    raise ValueError("Duplicate source archive")
                seen.add(name)
                old_name = f"source-candidates/{name}"
                if prior.getinfo(old_name).file_size != entry["size_bytes"]:
                    raise ValueError("Private source size changed")
                with (
                    prior.open(old_name) as source,
                    bundle.open(zip_info(f"sources/{name}"), "w") as target,
                ):
                    copy_checked(source, target, entry["size_bytes"], entry["sha256"])
                index["archives"].append(
                    {
                        "name": name,
                        "size_bytes": entry["size_bytes"],
                        "sha256": entry["sha256"],
                        "url": entry["url"],
                        "authority": entry["hash_authority"],
                    }
                )
            for entry in additions["archives"]:
                validate_entry(entry)
                name = entry["name"]
                if name in seen:
                    raise ValueError("Duplicate source archive")
                seen.add(name)
                path = additions_dir / name
                if not path.is_file() or path.stat().st_size != entry["size_bytes"]:
                    raise ValueError("Added source missing or wrong size")
                with (
                    path.open("rb") as source,
                    bundle.open(zip_info(f"sources/{name}"), "w") as target,
                ):
                    copy_checked(source, target, entry["size_bytes"], entry["sha256"])
                index["archives"].append(entry)
            for entry in notices["notices"]:
                validate_entry(entry)
                name = entry["name"]
                path = notices_dir / name
                if not path.is_file() or path.stat().st_size != entry["size_bytes"]:
                    raise ValueError("Added notice missing or wrong size")
                with (
                    path.open("rb") as source,
                    bundle.open(zip_info(f"notices/{name}"), "w") as target,
                ):
                    copy_checked(source, target, entry["size_bytes"], entry["sha256"])
                index["notices"].append(entry)
            index["archives"].sort(key=lambda entry: entry["name"])
            index["notices"].sort(key=lambda entry: entry["name"])
            bundle.writestr(zip_info("README.md"), readme)
            bundle.writestr(
                zip_info("SOURCE_INDEX.json"),
                json.dumps(index, sort_keys=True, indent=2).encode("utf-8") + b"\n",
            )
        with zipfile.ZipFile(output) as bundle:
            if bundle.testzip() is not None:
                raise ValueError("Built source ZIP failed integrity check")
        return {
            "filename": output.name,
            "size_bytes": output.stat().st_size,
            "sha256": digest_file(output),
            "source_archives": len(index["archives"]),
            "notices": len(index["notices"]),
        }
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-zip", type=Path)
    parser.add_argument("--additions-dir", type=Path)
    parser.add_argument("--notices-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--retained-source", type=Path)
    parser.add_argument("--package-identities", type=Path)
    args = parser.parse_args()
    if args.retained_source:
        if not args.package_identities or any(
            (args.review_zip, args.additions_dir, args.notices_dir)
        ):
            parser.error(
                "Retained-source mode requires package identities and no original-build inputs"
            )
        print(
            json.dumps(
                rebind(args.retained_source, args.package_identities, args.output), sort_keys=True
            )
        )
        return
    if args.package_identities or not all((args.review_zip, args.additions_dir, args.notices_dir)):
        parser.error("Original-build mode requires review ZIP, additions and notices")
    print(
        json.dumps(
            build(args.review_zip, args.additions_dir, args.notices_dir, args.output),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
