from __future__ import annotations

import importlib.util
import plistlib
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/verify_macos_signatures.py"
SPEC = importlib.util.spec_from_file_location("verify_macos_signatures", SCRIPT)
assert SPEC and SPEC.loader
signatures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signatures)

IDENTITY = "Developer ID Application: Example Publisher (TEAM123456)"
DETAILS = (
    "CodeDirectory v=20500 size=100 flags=0x10000(runtime) hashes=5+5\n"
    f"Authority={IDENTITY}\n"
    "Authority=Developer ID Certification Authority\n"
    "Authority=Apple Root CA\n"
    "TeamIdentifier=TEAM123456\n"
    "Timestamp=Oct 9, 2026 at 1:00:00 PM\n"
)


@pytest.mark.parametrize(
    "identity",
    [
        "-",
        "Apple Development: Example (TEAM123456)",
        "Developer ID Installer: Example (TEAM123456)",
        'Developer ID Application: Example (TEAM123456)"',
    ],
)
def test_only_exact_developer_id_application_names_are_accepted(identity: str) -> None:
    with pytest.raises(ValueError, match="Developer ID Application"):
        signatures.developer_team(identity)


def test_timestamped_hardened_developer_id_signature_passes() -> None:
    signatures.validate_signature(DETAILS, IDENTITY, runtime=True)
    assert signatures.developer_team(IDENTITY) == "TEAM123456"


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        (f"Authority={IDENTITY}", "Signature=adhoc", "selected Developer ID"),
        ("TeamIdentifier=TEAM123456", "TeamIdentifier=Z9Y8X7W6V5", "selected Developer ID"),
        ("Timestamp=Oct 9, 2026 at 1:00:00 PM", "Signed Time=Oct 9, 2026", "secure timestamp"),
        ("Timestamp=Oct 9, 2026 at 1:00:00 PM", "Timestamp=none", "secure timestamp"),
        ("Timestamp=Oct 9, 2026 at 1:00:00 PM", "Timestamp=", "secure timestamp"),
        ("flags=0x10000(runtime)", "flags=0x0(none)", "hardened runtime"),
    ],
)
def test_incomplete_native_signatures_fail_closed(before: str, after: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        signatures.validate_signature(DETAILS.replace(before, after), IDENTITY, runtime=True)


def test_disk_image_does_not_require_executable_runtime_flag() -> None:
    signatures.validate_signature(DETAILS.replace("(runtime)", "(none)"), IDENTITY, runtime=False)


@pytest.mark.parametrize(
    "entitlements",
    [
        {},
        {
            **signatures.CAPTURE_ENTITLEMENTS,
            "com.apple.security.cs.disable-library-validation": True,
        },
        {**signatures.CAPTURE_ENTITLEMENTS, "com.apple.security.device.camera": 1},
    ],
)
def test_verifier_enforces_apple_anchor_and_rejects_unreviewed_entitlements(
    monkeypatch, entitlements
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
        commands.append(command)
        if "--entitlements" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=plistlib.dumps(entitlements),
            )
        return subprocess.CompletedProcess(command, 0, stderr=DETAILS)

    monkeypatch.setattr(signatures.subprocess, "run", run)
    with pytest.raises(ValueError, match="Unexpected or missing capture entitlements"):
        signatures.verify_code(Path("GazeCut.app"), IDENTITY, runtime=True)
    assert "anchor apple generic" in commands[0][4]
    assert "1.2.840.113635.100.6.1.13" in commands[0][4]
    assert 'subject.OU] = "TEAM123456"' in commands[0][4]


def test_bundle_checks_helpers_and_libraries_and_skips_internal_links(
    tmp_path, monkeypatch
) -> None:
    application = tmp_path / "GazeCut.app"
    (application / "Contents/MacOS").mkdir(parents=True)
    (application / "Contents/Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "launcher"})
    )
    executable = application / "Contents/MacOS/launcher"
    executable.write_bytes(bytes.fromhex("cffaedfe") + b"native executable")
    library = application / "library.dylib"
    library.write_bytes(bytes.fromhex("cafebabe") + b"universal library")
    helper = application / "ffmpeg"
    helper.write_bytes(bytes.fromhex("cffaedfe") + b"native helper")
    (application / "library-link").symlink_to(library)
    (application / "readme").write_text("ordinary resource")
    verified: list[tuple[Path, str]] = []

    def run(command, **kwargs):
        description = "Mach-O shared library" if command[-1].endswith("dylib") else "executable"
        return subprocess.CompletedProcess(command, 0, stdout=description)

    monkeypatch.setattr(signatures.subprocess, "run", run)
    monkeypatch.setattr(
        signatures,
        "verify_code",
        lambda path, *args, **kwargs: verified.append((path, kwargs["policy"])),
    )

    assert signatures.verify_bundle(application, IDENTITY) == 3
    assert set(verified) == {
        (application, "interpreter"),
        (executable, "interpreter"),
        (library, "library"),
        (helper, "capture"),
    }
    (application / "external-link").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="outside its bundle"):
        signatures.verify_bundle(application, IDENTITY)


def test_reviewed_entitlements_only_allow_camera_and_microphone() -> None:
    path = SCRIPT.parents[1] / "packaging/macos/entitlements.plist"
    assert plistlib.loads(path.read_bytes()) == signatures.CAPTURE_ENTITLEMENTS


def test_interpreter_has_only_the_demonstrated_llvm_exception() -> None:
    path = SCRIPT.parents[1] / "packaging/macos/interpreter-entitlements.plist"
    assert plistlib.loads(path.read_bytes()) == signatures.INTERPRETER_ENTITLEMENTS


@pytest.mark.parametrize("policy", ["capture", "library"])
def test_llvm_memory_exception_cannot_leak_to_helpers_or_libraries(policy) -> None:
    with pytest.raises(ValueError, match="entitlements"):
        signatures.validate_entitlements(signatures.INTERPRETER_ENTITLEMENTS, policy)


@pytest.mark.parametrize("entitlements", [{}, signatures.CAPTURE_ENTITLEMENTS])
def test_libraries_accept_only_empty_or_capture_entitlements(entitlements) -> None:
    signatures.validate_entitlements(entitlements, "library")


def test_interpreter_requires_exact_legacy_memory_exception() -> None:
    signatures.validate_entitlements(signatures.INTERPRETER_ENTITLEMENTS, "interpreter")
    for entitlements in (
        signatures.CAPTURE_ENTITLEMENTS,
        {**signatures.INTERPRETER_ENTITLEMENTS, "com.apple.security.cs.allow-jit": True},
        {**signatures.INTERPRETER_ENTITLEMENTS, "com.apple.security.get-task-allow": True},
    ):
        with pytest.raises(ValueError, match="entitlements"):
            signatures.validate_entitlements(entitlements, "interpreter")
