from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/build_macos_source_bundle.py"
SPEC = importlib.util.spec_from_file_location("build_macos_source_bundle", SCRIPT)
assert SPEC and SPEC.loader
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)
SOURCE_SPEC = importlib.util.spec_from_file_location(
    "build_third_party_source_bundle", SCRIPT.with_name("build_third_party_source_bundle.py")
)
assert SOURCE_SPEC and SOURCE_SPEC.loader
sources = importlib.util.module_from_spec(SOURCE_SPEC)
SOURCE_SPEC.loader.exec_module(sources)


@pytest.mark.parametrize("dirty", [False, True])
def test_source_packet_uses_the_selected_final_package_manifest(tmp_path, monkeypatch, dirty):
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(builder, "SELECTED", {"library.tar.xz"})
    data = b"retained library source"
    baseline = tmp_path / "baseline.zip"
    with zipfile.ZipFile(baseline, "w") as bundle:
        bundle.writestr("sources/library.tar.xz", data)
        bundle.writestr(
            "SOURCE_INDEX.json",
            json.dumps(
                {
                    "archives": [
                        {
                            "name": "library.tar.xz",
                            "size_bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    ]
                }
            ),
        )
    monkeypatch.setattr(builder, "BASELINE_SHA256", builder.digest(baseline))
    ffmpeg = tmp_path / "ffmpeg-7.1.1.tar.xz"
    ffmpeg.write_bytes(data)
    (tmp_path / "ffmpeg-9.0.2.tar.xz").write_bytes(data)
    monkeypatch.setattr(
        builder,
        "FFMPEG_SOURCES",
        {
            name: hashlib.sha256(data).hexdigest()
            for name in ("ffmpeg-9.0.2.tar.xz", "ffmpeg-7.1.1.tar.xz")
        },
    )
    for name in (
        "packaging/macos/patches/ffmpeg-avfoundation-frame-consumption.patch",
        "scripts/build-macos-ffmpeg.sh",
        "scripts/prepare-macos-opencv-lgpl.py",
        "packaging/macos/opencv-ffmpeg-build.sh",
        "packaging/macos/source-readme.md",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("recipe or notice")
    artifact = {
        "name": "GazeCut-0.1.0-beta.2-macos-arm64-NOTARIZED.dmg",
        "sha256": "a" * 64,
        "size_bytes": 123,
    }
    manifest = tmp_path / "final-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "artifact": artifact,
                "application": {"source_commit": "b" * 40},
                "build": {"source_worktree_dirty": dirty},
            }
        )
    )
    output = tmp_path / "source.zip"
    if dirty:
        with pytest.raises(ValueError, match="clean source"):
            builder.build(baseline, tmp_path, ffmpeg, output, manifest)
        assert not output.exists()
    else:
        report = builder.build(baseline, tmp_path, ffmpeg, output, manifest)
        with zipfile.ZipFile(output) as bundle:
            index = json.loads(bundle.read("SOURCE_INDEX.json"))
            assert index["package"] == artifact
            assert index["source_commit"] == "b" * 40
            assert bundle.read("sources/library.tar.xz") == data
        assert report["sha256"] == builder.digest(output)


@pytest.mark.parametrize("issue", [None, "changed_source", "mixed_commits", "changed_baseline"])
def test_reissued_native_source_verifies_archive_pins_and_exact_package_commits(
    tmp_path,
    monkeypatch,
    issue,
):
    data = b"reviewed native library source"
    baseline = tmp_path / "baseline.zip"
    with zipfile.ZipFile(baseline, "w") as bundle:
        bundle.writestr("sources/library.tar.xz", b"changed" if issue == "changed_source" else data)
        bundle.writestr("notices/LICENSE.txt", b"library licence")
        bundle.writestr(
            "SOURCE_INDEX.json",
            json.dumps(
                {
                    "archives": [
                        {
                            "name": "library.tar.xz",
                            "size_bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "url": "https://example.com/source",
                        }
                    ]
                }
            ),
        )
    monkeypatch.setattr(sources, "RETAINED_SOURCE_SHA256", sources.digest_file(baseline))
    monkeypatch.setattr(sources, "ROOT", tmp_path)
    (tmp_path / "packaging").mkdir()
    (tmp_path / "packaging/third-party-source-readme.md").write_text("New exact source offer")
    if issue == "changed_baseline":
        baseline.write_bytes(b"changed baseline")
    packages = {
        target: {"source_commit": "a" * 40, "sha256": "b" * 64}
        for target in ("windows-x64", "linux-x86_64")
    }
    if issue == "mixed_commits":
        packages["linux-x86_64"]["source_commit"] = "c" * 40
    identities = tmp_path / "packages.json"
    identities.write_text(json.dumps(packages))
    output = tmp_path / "new-source.zip"
    if issue:
        with pytest.raises(ValueError):
            sources.rebind(baseline, identities, output)
        assert not output.exists()
    else:
        report = sources.rebind(baseline, identities, output)
        with zipfile.ZipFile(output) as bundle:
            assert json.loads(bundle.read("SOURCE_INDEX.json"))["packages"] == packages
            assert bundle.read("sources/library.tar.xz") == data
            assert bundle.read("notices/LICENSE.txt") == b"library licence"
        assert report["sha256"] == sources.digest_file(output)
