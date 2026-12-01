from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import mediapipe
import numpy as np
import pytest

from gazecut.vision.mediapipe_adapter import (
    EXPECTED_MEDIAPIPE_VERSION,
    MediaPipeVideoObserver,
)
from gazecut.vision.observation import ObservationConfig

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODEL_MANIFEST_PATH = REPOSITORY_ROOT / "third_party" / "mediapipe" / "face-landmarker.json"
PACKAGE_MANIFEST_PATH = REPOSITORY_ROOT / "third_party" / "mediapipe" / "windows-x64.json"
FORBIDDEN_BINARY_MARKERS = (
    b"https://play.googleapis.com/log",
    b"clearcut_logging_client.cc",
    b"portable_clearcut_uploader.cc",
)

pytestmark = pytest.mark.integration


def test_pinned_mediapipe_binary_has_no_rejected_network_logger(record_property) -> None:
    package_root = Path(mediapipe.__file__).resolve().parent
    if os.name == "nt":
        manifest = json.loads(PACKAGE_MANIFEST_PATH.read_text(encoding="utf-8"))
        assert manifest["version"] == EXPECTED_MEDIAPIPE_VERSION
        binaries = tuple(package_root.rglob("*.pyd")) + tuple(package_root.rglob("*.dll"))
    elif sys.platform == "darwin":
        binaries = tuple(package_root.rglob("*.dylib")) + tuple(package_root.rglob("*.so"))
    else:
        binaries = tuple(package_root.rglob("*.so"))

    assert mediapipe.__version__ == EXPECTED_MEDIAPIPE_VERSION
    assert binaries
    for binary in binaries:
        content = binary.read_bytes()
        for marker in FORBIDDEN_BINARY_MARKERS:
            assert marker not in content, f"{binary.name} contains {marker.decode()}"
    record_property("mediapipe_version", mediapipe.__version__)
    record_property("audited_binary_count", len(binaries))


def test_face_landmarker_processes_a_blank_local_frame(record_property) -> None:
    manifest = json.loads(MODEL_MANIFEST_PATH.read_text(encoding="utf-8"))
    model_path = REPOSITORY_ROOT / manifest["install_path"]
    if not model_path.is_file():
        pytest.fail("run the platform bootstrap before the vision gate")

    assert model_path.stat().st_size == manifest["size_bytes"]
    assert hashlib.sha256(model_path.read_bytes()).hexdigest() == manifest["sha256"]
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    config = ObservationConfig(smoothing_alpha=0.30)

    with MediaPipeVideoObserver(model_path, config) as observer:
        sample = observer.observe_rgb_frame(frame, 0)

    assert sample.at_ms == 0
    assert not sample.face_detected
    assert sample.direction_vector is None
    record_property("model_sha256", manifest["sha256"])
