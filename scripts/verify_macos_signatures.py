"""Fail closed on incomplete Developer ID signatures in a held Mac candidate."""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import subprocess
from pathlib import Path

CAPTURE_ENTITLEMENTS = {
    "com.apple.security.device.camera": True,
    "com.apple.security.device.audio-input": True,
}
INTERPRETER_ENTITLEMENTS = {
    **CAPTURE_ENTITLEMENTS,
    "com.apple.security.cs.allow-unsigned-executable-memory": True,
}
MACH_O_MAGIC = {
    bytes.fromhex(value)
    for value in (
        "feedface",
        "cefaedfe",
        "feedfacf",
        "cffaedfe",
        "cafebabe",
        "bebafeca",
        "cafebabf",
        "bfbafeca",
    )
}


def developer_team(identity: str) -> str:
    match = re.fullmatch(r"Developer ID Application: .+ \(([A-Z0-9]{10})\)", identity)
    if not match:
        raise ValueError("Use the full name of a Developer ID Application identity.")
    return match[1]


def validate_signature(details: str, identity: str, *, runtime: bool) -> None:
    team = developer_team(identity)
    lines = details.splitlines()
    if f"Authority={identity}" not in lines or f"TeamIdentifier={team}" not in lines:
        raise ValueError("Signature does not match the selected Developer ID Application team.")
    if not any(
        line.startswith("Timestamp=")
        and line.removeprefix("Timestamp=").strip() not in {"", "none"}
        for line in lines
    ):
        raise ValueError("Signature is missing a secure timestamp.")
    if runtime and not any(
        re.search(r"flags=0x[0-9a-f]+\([^)]*\bruntime\b", line) for line in lines
    ):
        raise ValueError("Native code is missing hardened runtime.")


def validate_entitlements(entitlements: dict, policy: str) -> None:
    if policy not in {"interpreter", "capture", "library"}:
        raise ValueError("Unknown entitlement policy.")
    expected = INTERPRETER_ENTITLEMENTS if policy == "interpreter" else CAPTURE_ENTITLEMENTS
    if policy == "library" and not entitlements:
        return
    if set(entitlements) != set(expected) or any(
        value is not True for value in entitlements.values()
    ):
        raise ValueError(f"Unexpected or missing {policy} entitlements.")


def verify_code(path: Path, identity: str, *, runtime: bool, policy: str = "capture") -> None:
    team = developer_team(identity)
    requirement = (
        "=anchor apple generic and "
        "certificate leaf[field.1.2.840.113635.100.6.1.13] exists and "
        f'certificate leaf[subject.OU] = "{team}"'
    )
    subprocess.run(
        ["codesign", "--verify", "--strict", "-R", requirement, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    details = subprocess.run(
        ["codesign", "--display", "--verbose=4", str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stderr
    validate_signature(details, identity, runtime=runtime)
    if runtime:
        result = subprocess.run(
            ["codesign", "--display", "--entitlements", "-", "--xml", str(path)],
            check=True,
            capture_output=True,
        )
        entitlements = plistlib.loads(result.stdout) if result.stdout.strip() else {}
        try:
            validate_entitlements(entitlements, policy)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error


def verify_bundle(application: Path, identity: str) -> int:
    root = application.resolve(strict=True)
    subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(root)],
        check=True,
        capture_output=True,
    )
    info = plistlib.loads((root / "Contents/Info.plist").read_bytes())
    executable_name = info["CFBundleExecutable"]
    if not isinstance(executable_name, str) or Path(executable_name).name != executable_name:
        raise ValueError("App has an invalid main executable name.")
    interpreter = (root / "Contents/MacOS" / executable_name).resolve(strict=True)
    if not interpreter.is_relative_to(root):
        raise ValueError("Main executable resolves outside its bundle.")
    verify_code(root, identity, runtime=True, policy="interpreter")
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            if not path.resolve(strict=True).is_relative_to(root):
                raise ValueError("App contains a symlink outside its bundle.")
            continue
        if not path.is_file():
            continue
        with path.open("rb") as source:
            magic = source.read(4)
        if magic in MACH_O_MAGIC:
            description = subprocess.run(
                ["file", "--brief", str(path)], check=True, capture_output=True, text=True
            ).stdout
            policy = "capture"
            if path == interpreter:
                policy = "interpreter"
            elif "shared library" in description or "bundle" in description:
                policy = "library"
            verify_code(path, identity, runtime=True, policy=policy)
            count += 1
    verify_code(interpreter, identity, runtime=True, policy="interpreter")
    if count == 0:
        raise ValueError("App contains no native code.")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("identity", "bundle", "dmg"))
    parser.add_argument("--identity", required=True)
    parser.add_argument("--path", type=Path)
    args = parser.parse_args()
    team = developer_team(args.identity)
    if args.kind == "identity":
        identities = subprocess.run(
            ["security", "find-identity", "-v", "-p", "codesigning"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        if f'"{args.identity}"' not in identities:
            raise ValueError(
                "Selected Developer ID Application identity is not installed and valid."
            )
        print("Selected Developer ID Application identity is installed and valid.")
        return
    if args.path is None:
        parser.error("--path is required for bundle/dmg verification")
    if args.kind == "bundle":
        count = verify_bundle(args.path, args.identity)
        print(
            json.dumps(
                {
                    "developer_id_verified": True,
                    "team_id": team,
                    "hardened_runtime": True,
                    "secure_timestamps": True,
                    "verified_mach_o_files": count,
                },
                sort_keys=True,
            )
        )
    else:
        verify_code(args.path, args.identity, runtime=False)
        print("Disk image Developer ID and secure timestamp verified.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        detail = error.stderr or error.stdout or "Native signature verification failed."
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        raise SystemExit(detail.strip()) from error
    except ValueError as error:
        raise SystemExit(str(error)) from error
