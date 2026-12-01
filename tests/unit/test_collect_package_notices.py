from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/collect_package_notices.py"
SPEC = importlib.util.spec_from_file_location("collect_package_notices", SCRIPT)
assert SPEC and SPEC.loader
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)


def distribution(site: Path, name: str, *, declared: list[str] = ()) -> Path:
    root = site / f"{name}-1.0.dist-info"
    root.mkdir(parents=True)
    (root / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {name}\nVersion: 1.0\n"
        + "".join(f"License-File: {value}\n" for value in declared),
        encoding="utf-8",
    )
    return root


def test_copies_legacy_and_nested_notices_with_exact_bytes_and_inventory(tmp_path: Path) -> None:
    site = tmp_path / "site"
    legacy = distribution(site, "legacy", declared=["LICENSE.txt", "LICENSE-3RD-PARTY.txt"])
    (legacy / "LICENSE.txt").write_bytes(b"upstream licence\r\n")
    (legacy / "LICENSE-3RD-PARTY.txt").write_bytes(b"third-party terms\n")
    (legacy / "NOTICE").write_bytes(b"attribution\n")
    (legacy / "COPYING").write_bytes(b"copying terms\n")
    (legacy / "direct_url.json").write_bytes(b"private build location")
    (legacy / "RECORD").write_bytes(b"not a licence")
    modern = distribution(site, "modern_name", declared=["sub/LICENSE"])
    (modern / "licenses/sub").mkdir(parents=True)
    (modern / "licenses/sub/LICENSE").write_bytes(b"nested terms\n")
    distribution(site, "irrelevant")

    output = tmp_path / "output"
    report = collector.collect_notices(site, ["legacy", "Modern.Name"], output)
    files = [file for item in report["distributions"] for file in item["files"]]
    assert len(files) == 7
    assert all(not item["metadata_only"] for item in report["distributions"])
    assert (output / legacy.name / "LICENSE-3RD-PARTY.txt").read_bytes() == b"third-party terms\n"
    assert (output / modern.name / "licenses/sub/LICENSE").read_bytes() == b"nested terms\n"
    assert not list(output.rglob("direct_url.json"))
    assert not list(output.rglob("RECORD"))
    assert not (output / "irrelevant-1.0.dist-info").exists()
    for file in files:
        content = (output / file["path"]).read_bytes()
        assert len(content) == file["size_bytes"]
        assert hashlib.sha256(content).hexdigest() == file["sha256"]
    assert json.loads((output / "NOTICE_INVENTORY.json").read_text()) == report


def test_metadata_only_entries_remain_visible_for_review(tmp_path: Path) -> None:
    site = tmp_path / "site"
    distribution(site, "old_package")
    report = collector.collect_notices(site, ["old-package"], tmp_path / "output")
    assert report["distributions"][0]["metadata_only"] is True


@pytest.mark.parametrize(
    "declaration", ["../secret", "/secret", "C:/secret", "..\\secret", "./LICENSE", "a//b"]
)
def test_refuses_unsafe_declared_paths_before_writing(tmp_path: Path, declaration: str) -> None:
    site = tmp_path / "site"
    distribution(site, "bad", declared=[declaration])
    output = tmp_path / "output"
    with pytest.raises(collector.NoticeCollectionError, match="Unsafe"):
        collector.collect_notices(site, ["bad"], output)
    assert not output.exists()


@pytest.mark.parametrize("kind", ["absent", "empty"])
def test_refuses_missing_or_empty_declared_notice(tmp_path: Path, kind: str) -> None:
    site = tmp_path / "site"
    root = distribution(site, "bad", declared=["LICENSE"])
    if kind == "empty":
        (root / "LICENSE").touch()
    with pytest.raises(collector.NoticeCollectionError, match=r"missing|empty"):
        collector.collect_notices(site, ["bad"], tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_refuses_missing_duplicate_or_repeated_distributions(tmp_path: Path) -> None:
    site = tmp_path / "site"
    distribution(site, "sample")
    with pytest.raises(collector.NoticeCollectionError, match="Missing required"):
        collector.collect_notices(site, ["sample", "missing"], tmp_path / "output")
    with pytest.raises(collector.NoticeCollectionError, match="unique"):
        collector.collect_notices(site, ["sample", "SAMPLE"], tmp_path / "output")
    duplicate = distribution(site, "other")
    (duplicate / "METADATA").write_text("Name: SAMPLE\nVersion: 2.0\n", encoding="utf-8")
    with pytest.raises(collector.NoticeCollectionError, match="Duplicate installed"):
        collector.collect_notices(site, ["sample"], tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_refuses_to_overwrite_previous_collection(tmp_path: Path) -> None:
    site = tmp_path / "site"
    distribution(site, "sample")
    output = tmp_path / "output"
    collector.collect_notices(site, ["sample"], output)
    original = (output / "NOTICE_INVENTORY.json").read_bytes()
    with pytest.raises(collector.NoticeCollectionError, match="must not already exist"):
        collector.collect_notices(site, ["sample"], output)
    assert (output / "NOTICE_INVENTORY.json").read_bytes() == original


def test_refuses_links_inside_notices(tmp_path: Path) -> None:
    site = tmp_path / "site"
    root = distribution(site, "sample")
    outside = tmp_path / "private.txt"
    outside.write_text("not a package notice")
    try:
        (root / "LICENSE").symlink_to(outside)
    except OSError:
        pytest.skip("Host does not permit unprivileged symlinks")
    with pytest.raises(collector.NoticeCollectionError, match="link"):
        collector.collect_notices(site, ["sample"], tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x86_64", "macos-arm64"])
def test_required_notices_are_available_in_the_platform_build_locks(platform: str) -> None:
    repository = SCRIPT.parents[1]
    config = json.loads((repository / "packaging/notice-distributions.json").read_text())
    locks = ["requirements-whisper-lock.txt"]
    locks += {
        "windows-x64": ["requirements-lock.txt"],
        "linux-x86_64": ["requirements-linux-lock.txt", "requirements-linux-package-lock.txt"],
        "macos-arm64": ["requirements-macos-lock.txt"],
    }[platform]
    installed = {
        collector.normalized_name(name)
        for lock in locks
        for name in re.findall(r"^([A-Za-z0-9_.-]+)==", (repository / lock).read_text(), re.M)
    }
    names = config["common"] + config[platform]
    required = {collector.normalized_name(name) for name in names}
    assert len(required) == len(names)
    assert required <= installed
