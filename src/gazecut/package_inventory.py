from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

INVENTORY_FILENAME = "PACKAGE_INVENTORY.json"
_DUPLICATE_HASH_MINIMUM_BYTES = 64 * 1024
_LARGEST_ITEM_LIMIT = 20


class PackageInventoryError(RuntimeError):
    """Raised when a frozen package violates its reviewed content policy."""


@dataclass(frozen=True)
class PackageInventoryItem:
    path: str
    size_bytes: int


@dataclass(frozen=True)
class PackageInventoryComponent:
    name: str
    file_count: int
    size_bytes: int


@dataclass(frozen=True)
class DuplicateContentGroup:
    size_bytes: int
    paths: tuple[str, ...]

    @property
    def additional_bytes(self) -> int:
        return self.size_bytes * (len(self.paths) - 1)


def _relative_path(package_root: Path, path: Path) -> str:
    return path.relative_to(package_root).as_posix()


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def _normalized_string_set(value: object, *, field: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise PackageInventoryError(f"{field} must be a list of non-empty strings.")
    return frozenset(item.casefold() for item in value)


def _positive_integer(policy: dict[str, Any], field: str) -> int:
    value = policy.get(field)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise PackageInventoryError(f"{field} must be a positive integer.")
    return value


def _regular_package_root(package_root: Path) -> Path:
    package_root = package_root.absolute()
    if not package_root.is_dir() or _is_link(package_root):
        raise PackageInventoryError("The package root must be a regular directory.")
    return package_root.resolve()


def load_windows_package_policy(contract_path: Path) -> dict[str, Any]:
    try:
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PackageInventoryError(f"Could not read the package contract: {error}") from error
    policy = contract.get("windows_package_policy")
    if not isinstance(policy, dict):
        raise PackageInventoryError("The package contract has no Windows payload policy.")
    _positive_integer(policy, "maximum_unpacked_size_bytes")
    _positive_integer(policy, "maximum_archive_size_bytes")
    _normalized_string_set(
        policy.get("forbidden_top_level_entries"),
        field="forbidden_top_level_entries",
    )
    _normalized_string_set(
        policy.get("forbidden_top_level_file_names"),
        field="forbidden_top_level_file_names",
    )
    _normalized_string_set(
        policy.get("forbidden_path_segments"),
        field="forbidden_path_segments",
    )
    _normalized_string_set(
        policy.get("allowed_python_source_top_level_entries"),
        field="allowed_python_source_top_level_entries",
    )
    _normalized_string_set(
        policy.get("forbidden_file_extensions"),
        field="forbidden_file_extensions",
    )
    return policy


def _inspect_paths(
    package_root: Path,
    policy: dict[str, Any],
) -> tuple[list[Path], list[str]]:
    top_level = _normalized_string_set(
        policy["forbidden_top_level_entries"],
        field="forbidden_top_level_entries",
    )
    top_level_files = _normalized_string_set(
        policy["forbidden_top_level_file_names"],
        field="forbidden_top_level_file_names",
    )
    segments = _normalized_string_set(
        policy["forbidden_path_segments"],
        field="forbidden_path_segments",
    )
    allowed_python_roots = _normalized_string_set(
        policy["allowed_python_source_top_level_entries"],
        field="allowed_python_source_top_level_entries",
    )
    extensions = _normalized_string_set(
        policy["forbidden_file_extensions"],
        field="forbidden_file_extensions",
    )
    files: list[Path] = []
    violations: list[str] = []
    for path in sorted(package_root.rglob("*")):
        relative = path.relative_to(package_root)
        relative_string = relative.as_posix()
        if _is_link(path):
            violations.append(f"filesystem link: {relative_string}")
            continue
        if not path.is_file():
            continue
        if relative_string == INVENTORY_FILENAME:
            continue
        folded_parts = tuple(part.casefold() for part in relative.parts)
        if folded_parts and folded_parts[0] in top_level:
            violations.append(f"forbidden top-level entry: {relative_string}")
        elif len(folded_parts) == 1 and folded_parts[0] in top_level_files:
            violations.append(f"forbidden top-level file: {relative_string}")
        elif any(part in segments for part in folded_parts):
            violations.append(f"forbidden path segment: {relative_string}")
        elif path.suffix.casefold() == ".py" and folded_parts[0] in allowed_python_roots:
            pass
        elif path.suffix.casefold() in extensions:
            violations.append(f"forbidden file extension: {relative_string}")
        files.append(path)
    return files, violations


def _components(package_root: Path, files: list[Path]) -> list[PackageInventoryComponent]:
    sizes: dict[str, int] = defaultdict(int)
    counts: dict[str, int] = defaultdict(int)
    for path in files:
        relative = path.relative_to(package_root)
        component = relative.parts[0] if len(relative.parts) > 1 else "(package root files)"
        sizes[component] += path.stat().st_size
        counts[component] += 1
    return sorted(
        (PackageInventoryComponent(name, counts[name], size) for name, size in sizes.items()),
        key=lambda item: (-item.size_bytes, item.name.casefold()),
    )


def _duplicate_groups(package_root: Path, files: list[Path]) -> list[DuplicateContentGroup]:
    paths_by_size: dict[int, list[Path]] = defaultdict(list)
    for path in files:
        size = path.stat().st_size
        if size >= _DUPLICATE_HASH_MINIMUM_BYTES:
            paths_by_size[size].append(path)

    paths_by_digest: dict[tuple[int, str], list[Path]] = defaultdict(list)
    for size, same_size_paths in paths_by_size.items():
        if len(same_size_paths) < 2:
            continue
        for path in same_size_paths:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            paths_by_digest[(size, digest)].append(path)

    groups = [
        DuplicateContentGroup(
            size_bytes=size,
            paths=tuple(sorted(_relative_path(package_root, path) for path in paths)),
        )
        for (size, _digest), paths in paths_by_digest.items()
        if len(paths) > 1
    ]
    return sorted(groups, key=lambda group: (-group.additional_bytes, group.paths))


def audit_windows_package(
    package_root: Path,
    policy: dict[str, Any],
) -> dict[str, Any]:
    package_root = _regular_package_root(package_root)

    files, violations = _inspect_paths(package_root, policy)
    if not files:
        violations.append("the package contains no regular payload files")
    if violations:
        detail = "; ".join(violations[:10])
        if len(violations) > 10:
            detail += f"; and {len(violations) - 10} more"
        raise PackageInventoryError(f"Windows package content policy failed: {detail}")

    maximum_size = _positive_integer(policy, "maximum_unpacked_size_bytes")
    maximum_archive_size = _positive_integer(policy, "maximum_archive_size_bytes")
    unpacked_size = sum(path.stat().st_size for path in files)
    if unpacked_size > maximum_size:
        raise PackageInventoryError(
            "Windows package exceeds its reviewed unpacked-size budget: "
            f"{unpacked_size} bytes > {maximum_size} bytes."
        )

    duplicate_groups = _duplicate_groups(package_root, files)
    largest_files = sorted(
        (
            PackageInventoryItem(_relative_path(package_root, path), path.stat().st_size)
            for path in files
        ),
        key=lambda item: (-item.size_bytes, item.path.casefold()),
    )[:_LARGEST_ITEM_LIMIT]
    components = _components(package_root, files)[:_LARGEST_ITEM_LIMIT]
    return {
        "schema_version": 1,
        "platform": "windows-x64",
        "measurement": {
            "scope": f"all regular package files except {INVENTORY_FILENAME}",
            "file_count": len(files),
            "unpacked_size_bytes": unpacked_size,
            "maximum_unpacked_size_bytes": maximum_size,
            "maximum_archive_size_bytes": maximum_archive_size,
            "within_size_budget": True,
        },
        "largest_components": [asdict(component) for component in components],
        "largest_files": [asdict(item) for item in largest_files],
        "duplicate_content": {
            "review_only": (
                "Matching bytes can still be required at different runtime search paths; "
                "duplicates are never removed automatically."
            ),
            "minimum_hashed_file_size_bytes": _DUPLICATE_HASH_MINIMUM_BYTES,
            "group_count": len(duplicate_groups),
            "additional_bytes": sum(group.additional_bytes for group in duplicate_groups),
            "largest_groups": [
                {
                    "size_bytes": group.size_bytes,
                    "additional_bytes": group.additional_bytes,
                    "paths": list(group.paths),
                }
                for group in duplicate_groups[:_LARGEST_ITEM_LIMIT]
            ],
        },
    }


def write_windows_package_inventory(
    package_root: Path,
    contract_path: Path,
) -> Path:
    package_root = _regular_package_root(package_root)
    output_path = package_root / INVENTORY_FILENAME
    temporary_path = package_root / f"{INVENTORY_FILENAME}.tmp"
    output_path.unlink(missing_ok=True)
    temporary_path.unlink(missing_ok=True)
    policy = load_windows_package_policy(contract_path)
    inventory = audit_windows_package(package_root, policy)
    temporary_path.write_text(
        json.dumps(inventory, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(output_path)
    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit one frozen GazeCut Windows package.")
    parser.add_argument("package_root", type=Path)
    parser.add_argument("contract_path", type=Path)
    arguments = parser.parse_args(argv)
    try:
        output_path = write_windows_package_inventory(
            arguments.package_root,
            arguments.contract_path,
        )
    except PackageInventoryError as error:
        parser.exit(2, f"package audit failed: {error}\n")
    print(output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
