"""Prepare an isolated OpenCV copy using ABI-matched LGPL FFmpeg libraries.

Never changes the installed wheel or owner app. Input libraries must have been
built from the pinned 7.1.1 source using packaging/macos/opencv-ffmpeg-build.sh.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import shutil
import subprocess
import sysconfig
from pathlib import Path

# Public FFmpeg source integrity pin, not a credential.
SOURCE_SHA256 = (
    "733984395e0dbbe5c046abda2dc49a5544e7e0e1e2366bba849222ae9e3a03b1"  # pragma: allowlist secret
)
LIBRARIES = ("avcodec", "avdevice", "avfilter", "avformat", "avutil", "swresample", "swscale")
ROOT = Path(__file__).resolve().parents[1]


def prepare(archive: Path, libraries: Path, output: Path) -> None:
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError("FFmpeg 7.1.1 source checksum mismatch")
    if output.exists() or not output.resolve().is_relative_to(ROOT / "build"):
        raise ValueError("Output must be a new directory inside build")
    runtime = ctypes.CDLL(str((libraries / "libavutil.dylib").resolve(strict=True)))
    runtime.av_version_info.restype = ctypes.c_char_p
    runtime.avutil_configuration.restype = ctypes.c_char_p
    runtime.avutil_license.restype = ctypes.c_char_p
    version = runtime.av_version_info().decode()
    configuration = runtime.avutil_configuration().decode()
    licence = runtime.avutil_license().decode()
    if version != "7.1.1" or "LGPL" not in licence:
        raise ValueError("Expected FFmpeg 7.1.1 LGPL runtime")
    if any(flag in configuration.split() for flag in ("--enable-gpl", "--enable-nonfree")):
        raise ValueError("GPL/nonfree runtime cannot be used in this package")
    wheel = Path(sysconfig.get_paths()["purelib"]) / "cv2"
    replacements = []
    for name in LIBRARIES:
        originals = list((wheel / ".dylibs").glob(f"lib{name}.*.dylib"))
        originals = [path for path in originals if len(path.name.split(".")) == 5]
        if len(originals) != 1:
            raise ValueError(f"Expected one full-version wheel library for {name}")
        original = originals[0]
        library = libraries / original.name
        if not library.is_file():
            raise ValueError(f"ABI-matched replacement missing: {original.name}")
        replacements.append((original.name, library))
    shutil.copytree(wheel, output / "cv2", ignore=shutil.ignore_patterns("__pycache__"))
    destination = output / "cv2" / ".dylibs"
    for name, library in replacements:
        target = destination / name
        shutil.copyfile(library, target)
        subprocess.run(
            ["install_name_tool", "-id", f"@loader_path/{name}", str(target)], check=True
        )
        dependencies = subprocess.check_output(["otool", "-L", str(target)], text=True)
        for line in dependencies.splitlines()[1:]:
            dependency = line.strip().split(" (", 1)[0]
            if dependency.startswith("/") and Path(dependency).resolve().parent == libraries:
                replacement_name = Path(dependency).name
                # Use full-version names to match the existing wheel's ABI contract.
                matches = [
                    name for name, _ in replacements if name.startswith(replacement_name[:-6] + ".")
                ]
                if len(matches) != 1:
                    raise ValueError(f"Unresolved replacement dependency: {dependency}")
                subprocess.run(
                    [
                        "install_name_tool",
                        "-change",
                        dependency,
                        f"@loader_path/{matches[0]}",
                        str(target),
                    ],
                    check=True,
                )
        subprocess.run(["codesign", "--force", "--sign", "-", str(target)], check=True)
    # Retain only libraries reachable from cv2 after replacement. The original
    # wheel also carries GPL codec libraries that must not be copied as extras.
    pending = list((output / "cv2").glob("*.so"))
    retained = set()
    while pending:
        binary = pending.pop()
        if binary in retained:
            continue
        retained.add(binary)
        dependencies = subprocess.check_output(["otool", "-L", str(binary)], text=True)
        for line in dependencies.splitlines()[2:]:
            dependency = line.strip().split(" (", 1)[0]
            if dependency.startswith("@loader_path/"):
                target = (binary.parent / dependency.removeprefix("@loader_path/")).resolve()
                if not target.is_relative_to(output) or not target.is_file():
                    raise ValueError(f"Library dependency escaped isolated OpenCV: {dependency}")
                pending.append(target)
            elif not dependency.startswith(("/usr/lib/", "/System/Library/")):
                raise ValueError(f"Unexpected OpenCV dependency: {dependency}")
    removed = []
    for path in destination.glob("*.dylib"):
        if path not in retained:
            removed.append(path.name)
            path.unlink()
    report = {
        "ffmpeg_version": version,
        "licence": licence,
        "source_sha256": SOURCE_SHA256,
        "modified_wheel": "opencv-contrib-python 5.0.0.93",
        "replacement_libraries": [name for name, _ in replacements],
        "removed_unreferenced_libraries": sorted(removed),
        "build_recipe": "packaging/macos/opencv-ffmpeg-build.sh",
        "configuration": configuration.replace(str(libraries.parent.resolve()), "BUILD_PREFIX"),
    }
    (output / "PROVENANCE.json").write_text(json.dumps(report, indent=2) + "\n")
    print("Prepared isolated OpenCV with seven LGPL FFmpeg replacements.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--libraries", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.archive.resolve(), args.libraries.resolve(), args.output.resolve())
