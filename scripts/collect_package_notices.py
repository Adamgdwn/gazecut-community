"""Collect installed wheel notices for a native build, without executing packages.

This inventory proves which texts were copied. It does not certify the licences
or supply missing upstream source, native-library or model notices.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sysconfig
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

NOTICE_PREFIXES = ("license", "licence", "copying", "copyright", "notice", "authors")
PLATFORMS = ("windows-x64", "linux-x86_64", "macos-arm64")


class NoticeCollectionError(RuntimeError):
    """Required installed metadata or licence files could not be safely copied."""


def normalized_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _read_regular_file(root: Path, path: Path) -> bytes:
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        is_junction = getattr(current, "is_junction", lambda: False)
        if current.is_symlink() or is_junction():
            raise NoticeCollectionError(f"Notice path is a link: {relative}")
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise NoticeCollectionError(f"Notice file is missing or outside metadata: {relative}")
    content = path.read_bytes()
    if not content:
        raise NoticeCollectionError(f"Notice file is empty: {relative}")
    return content


def _declared_file(root: Path, value: str) -> Path:
    # Wheel paths use forward slashes on both operating systems.
    relative = PurePosixPath(value)
    if (
        not value
        or relative.is_absolute()
        or any(part in {".", "..", ""} for part in value.split("/"))
        or "\\" in value
        or ":" in value
    ):
        raise NoticeCollectionError(f"Unsafe License-File declaration in {root.name}")
    for path in (root / "licenses" / value, root / value):
        if path.exists() or path.is_symlink():
            _read_regular_file(root.parent, path)
            return path
    raise NoticeCollectionError(f"Declared licence missing in {root.name}: {value}")


def collect_notices(site_packages: Path, names: list[str], destination: Path) -> dict:
    """Copy only approved metadata/notices into a new destination directory."""
    required = {normalized_name(name) for name in names}
    if not required or len(required) != len(names):
        raise NoticeCollectionError("The distribution list must be nonempty and unique.")
    if destination.exists() or destination.is_symlink():
        raise NoticeCollectionError("Notice destination must not already exist.")
    distributions = {}
    for root in sorted(site_packages.glob("*.dist-info")):
        metadata = BytesParser().parsebytes(_read_regular_file(site_packages, root / "METADATA"))
        name = normalized_name(metadata.get("Name", ""))
        if name not in required:
            continue
        if name in distributions:
            raise NoticeCollectionError(f"Duplicate installed distribution: {name}")
        if not metadata.get("Version"):
            raise NoticeCollectionError(f"Missing installed version: {name}")
        distributions[name] = (root, metadata)
    missing = required - distributions.keys()
    if missing:
        raise NoticeCollectionError("Missing required distributions: " + ", ".join(sorted(missing)))

    planned: dict[str, bytes] = {}
    inventory = []
    for name, (root, metadata) in sorted(distributions.items()):
        selected = {root / "METADATA"}
        for path in root.iterdir():
            if path.name.lower().startswith(NOTICE_PREFIXES):
                if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    raise NoticeCollectionError(f"Notice path is a link: {path.name}")
                if path.is_dir():
                    for child in path.rglob("*"):
                        if child.is_symlink() or getattr(child, "is_junction", lambda: False)():
                            raise NoticeCollectionError(f"Notice path is a link: {child.name}")
                        if child.is_file():
                            selected.add(child)
                else:
                    selected.add(path)
        for declaration in metadata.get_all("License-File", []):
            selected.add(_declared_file(root, declaration))

        files = []
        for source in sorted(selected):
            relative = source.relative_to(site_packages).as_posix()
            # Preserve metadata as readable text, without RECORD, direct_url.json
            # or other build-environment data that is not a redistribution notice.
            if source.name == "METADATA":
                relative += ".txt"
            content = _read_regular_file(site_packages, source)
            planned[relative] = content
            files.append(
                {
                    "path": relative,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        inventory.append(
            {
                "name": name,
                "version": metadata["Version"],
                "metadata_only": len(selected) == 1,
                "files": files,
            }
        )

    report = {
        "schema": 1,
        "purpose": "copied wheel notices; review still required",
        "distributions": inventory,
    }
    # Validate the entire input first. A failed build must never leave a report
    # that claims collection succeeded. The caller recreates its build directory.
    destination.mkdir(parents=True, exist_ok=False)
    for relative, content in sorted(planned.items()):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)
    with (destination / "NOTICE_INVENTORY.json").open("x", encoding="utf-8") as output:
        output.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(
        (Path(__file__).resolve().parents[1] / "packaging/notice-distributions.json").read_text(
            encoding="utf-8"
        )
    )
    try:
        report = collect_notices(
            Path(sysconfig.get_paths()["purelib"]),
            config["common"] + config[args.platform],
            args.destination,
        )
    except (NoticeCollectionError, OSError) as error:
        parser.exit(1, f"Notice collection failed: {error}\n")
    count = len(report["distributions"])
    metadata_only = [item["name"] for item in report["distributions"] if item["metadata_only"]]
    print(f"Collected notices for {count} installed distributions.")
    if metadata_only:
        print("Metadata-only entries require review: " + ", ".join(metadata_only))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
