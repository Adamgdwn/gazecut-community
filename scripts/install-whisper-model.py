from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Any


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    required = {
        "schema_version",
        "download_url",
        "filename",
        "size_bytes",
        "sha256",
        "install_path",
    }
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("The Whisper model manifest has an unsupported schema.")
    if not required.issubset(payload):
        raise ValueError("The Whisper model manifest is incomplete.")
    return payload


def _download_model(url: str, destination: Path, expected_size: int) -> None:
    if not url.startswith("https://"):
        raise ValueError("The Whisper model download must use HTTPS.")
    received = 0
    with (
        urllib.request.urlopen(url, timeout=60) as response,
        destination.open("wb") as output,
    ):
        while block := response.read(1024 * 1024):
            received += len(block)
            if received > expected_size:
                raise RuntimeError(f"Model download exceeds the expected {expected_size} bytes.")
            output.write(block)


def install_model(destination: Path | None = None, *, force: bool = False) -> Path:
    repository_root = Path(__file__).resolve().parents[1]
    manifest = _load_manifest(
        repository_root / "third_party" / "openai-whisper" / "base-model.json"
    )
    destination = (
        repository_root / str(manifest["install_path"])
        if destination is None
        else destination.expanduser().resolve()
    )
    expected_hash = str(manifest["sha256"]).lower()
    expected_size = int(manifest["size_bytes"])

    if destination.is_file():
        if destination.stat().st_size == expected_size and _sha256(destination) == expected_hash:
            print(f"Verified existing Whisper base model: {destination}")
            return destination
        if not force:
            raise RuntimeError(
                f"A different model already exists at {destination}. "
                "Re-run with --force to replace it."
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial_path = destination.with_name(f".{destination.name}.partial")
    try:
        with tempfile.TemporaryDirectory(prefix="gazecut-whisper-model-") as temporary_root:
            download_path = Path(temporary_root) / str(manifest["filename"])
            print("Downloading pinned OpenAI Whisper base model...")
            _download_model(str(manifest["download_url"]), download_path, expected_size)
            if download_path.stat().st_size != expected_size:
                raise RuntimeError(
                    f"Model size mismatch. Expected {expected_size}, "
                    f"got {download_path.stat().st_size}."
                )
            actual_hash = _sha256(download_path)
            if actual_hash != expected_hash:
                raise RuntimeError(
                    f"Model checksum mismatch. Expected {expected_hash}, got {actual_hash}."
                )
            shutil.copyfile(download_path, partial_path)
            os.replace(partial_path, destination)
    finally:
        partial_path.unlink(missing_ok=True)

    if _sha256(destination) != expected_hash:
        raise RuntimeError("Installed Whisper model checksum does not match the pinned manifest.")
    print(f"Installed Whisper base model: {destination}")
    print(f"SHA-256: {expected_hash}")
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install GazeCut's pinned local transcription model."
    )
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--force", action="store_true")
    arguments = parser.parse_args()
    install_model(arguments.destination, force=arguments.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
