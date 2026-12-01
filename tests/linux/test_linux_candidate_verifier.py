from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux candidate verifier contract needs a Linux shell"
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
VERIFIER = REPOSITORY_ROOT / "scripts" / "verify-linux-candidate.sh"
EXPECTED_IDENTITY = (
    "https://github.com/Adamgdwn/gazecut/.github/workflows/"
    "linux-package-candidate.yml@refs/heads/main"
)


def _inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    archive = tmp_path / "GazeCut-0.1.0.dev0-linux-x86_64.tar.gz"
    bundle = tmp_path / f"{archive.name}.sigstore.json"
    checksum = tmp_path / f"{archive.name}.sha256"
    archive.write_bytes(b"held internal fixture")
    bundle.write_text("{}\n", encoding="utf-8")
    checksum.write_text(
        f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n",
        encoding="ascii",
    )
    return archive, bundle, checksum


def _fake_cosign(tmp_path: Path) -> tuple[dict[str, str], Path]:
    binary_root = tmp_path / "bin"
    binary_root.mkdir()
    capture = tmp_path / "cosign-arguments.txt"
    cosign = binary_root / "cosign"
    cosign.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$@" > "$GAZECUT_COSIGN_CAPTURE"\n',
        encoding="utf-8",
    )
    cosign.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{binary_root}:{os.environ['PATH']}",
        "GAZECUT_COSIGN_CAPTURE": str(capture),
    }
    return environment, capture


def test_verifier_pins_exact_workflow_identity_issuer_and_checksum(tmp_path: Path) -> None:
    archive, bundle, checksum = _inputs(tmp_path)
    environment, capture = _fake_cosign(tmp_path)

    completed = subprocess.run(
        [str(VERIFIER), str(archive), str(bundle), str(checksum)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert completed.returncode == 0, completed.stderr
    arguments = capture.read_text(encoding="utf-8").splitlines()
    assert arguments == [
        "verify-blob",
        "--bundle",
        str(bundle),
        "--certificate-identity",
        EXPECTED_IDENTITY,
        "--certificate-oidc-issuer",
        "https://token.actions.githubusercontent.com",
        str(archive),
    ]
    assert "not a Linux app-store endorsement" in completed.stdout


def test_verifier_rejects_wrong_checksum_or_linked_bundle(tmp_path: Path) -> None:
    archive, bundle, checksum = _inputs(tmp_path)
    environment, capture = _fake_cosign(tmp_path)
    checksum.write_text(f"{'0' * 64}  {archive.name}\n", encoding="ascii")

    mismatched = subprocess.run(
        [str(VERIFIER), str(archive), str(bundle), str(checksum)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert mismatched.returncode == 2
    assert "checksum does not match" in mismatched.stderr
    assert capture.is_file()

    bundle.unlink()
    actual_bundle = tmp_path / "actual.sigstore.json"
    actual_bundle.write_text("{}\n", encoding="utf-8")
    bundle.symlink_to(actual_bundle)
    linked = subprocess.run(
        [str(VERIFIER), str(archive), str(bundle), str(checksum)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert linked.returncode == 2
    assert "regular, non-link" in linked.stderr
