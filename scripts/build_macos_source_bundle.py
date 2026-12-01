"""Build the Mac corresponding-source packet from checksum-pinned inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Public source-packet integrity pins, not credentials. Keep these allowances line scoped.
BASELINE_SHA256 = (
    "cb5b0ed1a03c19c0c04df5429329aa3a544ef63a896181cf8747d6a827e78fe5"  # pragma: allowlist secret
)
SELECTED = {
    "pyside-setup-everywhere-src-6.11.1.tar.xz",
    "qtbase-everywhere-src-6.11.1.tar.xz",
    "qtsvg-everywhere-src-6.11.1.tar.xz",
    "qtimageformats-everywhere-src-6.11.1.tar.xz",
    "qttranslations-everywhere-src-6.11.1.tar.xz",
    "opencv-python-93.tar.gz",
    "opencv-wheel-40738fb1.tar.gz",
    "opencv-contrib-wheel-755e5067.tar.gz",
}
FFMPEG_SOURCES = {
    # pragma: allowlist nextline secret
    "ffmpeg-9.0.2.tar.xz": "8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e",
    # pragma: allowlist nextline secret
    "ffmpeg-7.1.1.tar.xz": "733984395e0dbbe5c046abda2dc49a5544e7e0e1e2366bba849222ae9e3a03b1",
}


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def build(
    baseline: Path,
    media_provenance: Path,
    ffmpeg_archive: Path,
    output: Path,
    manifest_path: Path = ROOT / "build/macos-build-manifest.json",
) -> dict:
    if digest(baseline) != BASELINE_SHA256:
        raise ValueError("Approved Windows/Linux source baseline changed")
    if output.exists():
        raise FileExistsError("Refusing to replace a source packet")
    inputs = {
        "ffmpeg-9.0.2.tar.xz": media_provenance / "ffmpeg-9.0.2.tar.xz",
        "ffmpeg-7.1.1.tar.xz": ffmpeg_archive,
    }
    for name, path in inputs.items():
        if digest(path) != FFMPEG_SOURCES[name]:
            raise ValueError(f"Source checksum mismatch: {name}")
    manifest = json.loads(manifest_path.read_text())
    if manifest["build"]["source_worktree_dirty"]:
        raise ValueError("Package must identify a clean source revision")
    index = {
        "schema_version": 1,
        "platform": "macos-arm64",
        "package": manifest["artifact"],
        "source_commit": manifest["application"]["source_commit"],
        "archives": [],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(baseline) as prior, zipfile.ZipFile(output, "x") as bundle:
            entries = json.loads(prior.read("SOURCE_INDEX.json"))["archives"]
            selected = {entry["name"]: entry for entry in entries if entry["name"] in SELECTED}
            if selected.keys() != SELECTED:
                raise ValueError("Missing Mac library source in approved baseline")
            for name, entry in sorted(selected.items()):
                checksum = hashlib.sha256()
                size = 0
                with (
                    prior.open("sources/" + name) as source,
                    bundle.open("sources/" + name, "w") as target,
                ):
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        target.write(chunk)
                        checksum.update(chunk)
                        size += len(chunk)
                if size != entry["size_bytes"] or checksum.hexdigest() != entry["sha256"]:
                    raise ValueError("Library source content changed")
                index["archives"].append(entry)
            for name, path in inputs.items():
                bundle.write(path, "sources/" + name)
                index["archives"].append(
                    {
                        "name": name,
                        "size_bytes": path.stat().st_size,
                        "sha256": FFMPEG_SOURCES[name],
                        "url": "https://ffmpeg.org/releases/" + name,
                    }
                )
            for path in (
                ROOT / "packaging/macos/patches/ffmpeg-avfoundation-frame-consumption.patch",
                ROOT / "scripts/build-macos-ffmpeg.sh",
                ROOT / "scripts/prepare-macos-opencv-lgpl.py",
                ROOT / "packaging/macos/opencv-ffmpeg-build.sh",
            ):
                bundle.write(path, "build/" + path.name)
            for path in sorted((ROOT / "build/macos-notices").rglob("*")):
                if path.is_symlink():
                    raise ValueError("Notice cannot be a link")
                if path.is_file():
                    bundle.write(
                        path, "notices/" + path.relative_to(ROOT / "build/macos-notices").as_posix()
                    )
            bundle.write(ROOT / "packaging/macos/source-readme.md", "README.md")
            bundle.writestr("SOURCE_INDEX.json", json.dumps(index, indent=2) + "\n")
        with zipfile.ZipFile(output) as bundle:
            if bundle.testzip() is not None:
                raise ValueError("Source packet CRC check failed")
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    report = {
        "filename": output.name,
        "size_bytes": output.stat().st_size,
        "sha256": digest(output),
        "source_archives": len(index["archives"]),
    }
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--media-provenance", type=Path, required=True)
    parser.add_argument("--ffmpeg-archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "build/macos-build-manifest.json",
        help="Exact package manifest, including final post-staple artifact identity",
    )
    args = parser.parse_args()
    build(args.baseline, args.media_provenance, args.ffmpeg_archive, args.output, args.manifest)
