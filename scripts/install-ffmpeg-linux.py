#!/usr/bin/env python3
"""Install the pinned Linux development FFmpeg pair without replacing other tools."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def install(archive: Path, destination: Path, manifest: dict) -> None:
    if sha256(archive) != manifest["archive_sha256"]:
        raise ValueError("FFmpeg archive checksum does not match the pinned build.")
    names = ("ffmpeg", "ffprobe")
    # Extract only regular files with exact expected paths, never archive paths.
    archive_root = manifest["archive_name"].removesuffix(".tar.xz")
    with tempfile.TemporaryDirectory(prefix="gazecut-ffmpeg-verified-") as temporary:
        stage = Path(temporary)
        with tarfile.open(archive) as bundle:
            for name in names:
                member = bundle.getmember(f"{archive_root}/bin/{name}")
                if not member.isfile():
                    raise ValueError(f"The pinned {name} is not a regular file.")
                source = bundle.extractfile(member)
                if source is None:
                    raise ValueError(f"The pinned archive has no readable {name}.")
                with source, (stage / name).open("wb") as target:
                    shutil.copyfileobj(source, target)
                if sha256(stage / name) != manifest["executable_sha256"][name]:
                    raise ValueError(f"The pinned {name} checksum does not match.")
                (stage / name).chmod(0o755)
                result = subprocess.run(
                    [str(stage / name), "-version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                if manifest["source_revision"] not in result.stdout.splitlines()[0]:
                    raise ValueError(f"The pinned {name} version does not match.")
        destination.mkdir(parents=True, exist_ok=True)
        if any((destination / name).exists() for name in names):
            if all(
                (destination / name).is_file()
                and sha256(destination / name) == manifest["executable_sha256"][name]
                for name in names
            ):
                print("The verified FFmpeg pair is already installed.")
                return
            raise ValueError(
                "Destination already contains FFmpeg tools. Preserve them before retrying."
            )
        created: list[Path] = []
        try:
            for name in names:
                target = destination / name
                with target.open("xb") as output:
                    created.append(target)
                    with (stage / name).open("rb") as source:
                        shutil.copyfileobj(source, output)
                target.chmod(0o755)
        except OSError:
            for target in created:
                target.unlink()
            raise
    print(f"Installed verified {manifest['source_revision']} in {destination}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Use an already downloaded pinned archive")
    parser.add_argument("--destination", type=Path, default=REPOSITORY_ROOT / "bin")
    args = parser.parse_args()
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        parser.error("This build requires x86_64 Linux.")
    manifest = json.loads((REPOSITORY_ROOT / "third_party/ffmpeg/linux-x64.json").read_text())
    if args.archive is not None:
        install(args.archive, args.destination, manifest)
        return
    with tempfile.TemporaryDirectory(prefix="gazecut-ffmpeg-download-") as temporary:
        archive = Path(temporary) / manifest["archive_name"]
        print(f"Downloading pinned {manifest['source_revision']}...", flush=True)
        subprocess.run(
            [
                "curl",
                "--fail",
                "--location",
                "--max-time",
                "120",
                "--output",
                str(archive),
                manifest["download_url"],
            ],
            timeout=125,
            check=True,
        )
        install(archive, args.destination, manifest)


if __name__ == "__main__":
    main()
