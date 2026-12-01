from __future__ import annotations

import json
from pathlib import Path

import pytest

from gazecut.package_inventory import (
    INVENTORY_FILENAME,
    PackageInventoryError,
    audit_windows_package,
    load_windows_package_policy,
    write_windows_package_inventory,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPOSITORY_ROOT / "packaging" / "package-spec-contract.json"


def _policy(maximum_size: int = 1_000_000) -> dict[str, object]:
    return {
        "maximum_unpacked_size_bytes": maximum_size,
        "maximum_archive_size_bytes": 500_000,
        "forbidden_top_level_entries": ["src", "tests"],
        "forbidden_top_level_file_names": ["README.md"],
        "forbidden_path_segments": ["__pycache__"],
        "allowed_python_source_top_level_entries": ["cv2"],
        "forbidden_file_extensions": [".py", ".pdb", ".tmp"],
    }


def test_inventory_measures_components_largest_files_and_duplicate_content(
    tmp_path: Path,
) -> None:
    (tmp_path / "GazeCut.exe").write_bytes(b"application")
    dependency = tmp_path / "runtime"
    dependency.mkdir()
    duplicate = b"x" * (64 * 1024)
    (dependency / "first.dll").write_bytes(duplicate)
    (dependency / "second.dll").write_bytes(duplicate)

    inventory = audit_windows_package(tmp_path, _policy())

    measurement = inventory["measurement"]
    assert measurement == {
        "scope": f"all regular package files except {INVENTORY_FILENAME}",
        "file_count": 3,
        "unpacked_size_bytes": len(b"application") + 2 * len(duplicate),
        "maximum_unpacked_size_bytes": 1_000_000,
        "maximum_archive_size_bytes": 500_000,
        "within_size_budget": True,
    }
    assert inventory["largest_components"][0] == {
        "name": "runtime",
        "file_count": 2,
        "size_bytes": 2 * len(duplicate),
    }
    assert inventory["largest_files"][0] == {
        "path": "runtime/first.dll",
        "size_bytes": len(duplicate),
    }
    duplicates = inventory["duplicate_content"]
    assert duplicates["group_count"] == 1
    assert duplicates["additional_bytes"] == len(duplicate)
    assert duplicates["largest_groups"][0]["paths"] == [
        "runtime/first.dll",
        "runtime/second.dll",
    ]


@pytest.mark.parametrize(
    ("relative_path", "message"),
    (
        ("tests/sample.dat", "forbidden top-level entry"),
        ("README.md", "forbidden top-level file"),
        ("runtime/__pycache__/sample.dat", "forbidden path segment"),
        ("runtime/debug.pdb", "forbidden file extension"),
    ),
)
def test_inventory_rejects_non_runtime_package_content(
    tmp_path: Path,
    relative_path: str,
    message: str,
) -> None:
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not runtime content")

    with pytest.raises(PackageInventoryError, match=message):
        audit_windows_package(tmp_path, _policy())


def test_inventory_rejects_package_over_reviewed_size_budget(tmp_path: Path) -> None:
    (tmp_path / "GazeCut.exe").write_bytes(b"too large")

    with pytest.raises(PackageInventoryError, match="exceeds its reviewed"):
        audit_windows_package(tmp_path, _policy(maximum_size=3))


def test_inventory_allows_only_reviewed_opencv_runtime_python_sources(tmp_path: Path) -> None:
    cv2_loader = tmp_path / "cv2" / "config.py"
    cv2_loader.parent.mkdir()
    cv2_loader.write_text("RUNTIME = True\n", encoding="utf-8")

    inventory = audit_windows_package(tmp_path, _policy())

    assert inventory["measurement"]["file_count"] == 1


def test_inventory_rejects_filesystem_links(tmp_path: Path) -> None:
    target = tmp_path / "runtime.dll"
    target.write_bytes(b"runtime")
    try:
        (tmp_path / "linked.dll").symlink_to(target)
    except OSError:
        pytest.skip("Windows developer mode does not permit this symlink test")

    with pytest.raises(PackageInventoryError, match="filesystem link"):
        audit_windows_package(tmp_path, _policy())


def test_inventory_rejects_a_linked_package_root(tmp_path: Path) -> None:
    package_root = tmp_path / "package"
    package_root.mkdir()
    (package_root / "GazeCut.exe").write_bytes(b"runtime")
    linked_root = tmp_path / "linked-package"
    try:
        linked_root.symlink_to(package_root, target_is_directory=True)
    except OSError:
        pytest.skip("Windows developer mode does not permit this symlink test")

    with pytest.raises(PackageInventoryError, match="regular directory"):
        audit_windows_package(linked_root, _policy())


def test_inventory_file_is_replaced_and_excluded_from_its_measurement(tmp_path: Path) -> None:
    (tmp_path / "GazeCut.exe").write_bytes(b"runtime")
    (tmp_path / INVENTORY_FILENAME).write_text("stale", encoding="utf-8")

    output = write_windows_package_inventory(tmp_path, CONTRACT_PATH)
    inventory = json.loads(output.read_text(encoding="utf-8"))

    assert output == tmp_path / INVENTORY_FILENAME
    assert inventory["measurement"]["file_count"] == 1
    assert inventory["measurement"]["unpacked_size_bytes"] == len(b"runtime")


def test_checked_in_windows_package_policy_is_valid() -> None:
    policy = load_windows_package_policy(CONTRACT_PATH)

    assert policy["maximum_unpacked_size_bytes"] == 1_425_000_000
    assert policy["maximum_archive_size_bytes"] == 650_000_000
