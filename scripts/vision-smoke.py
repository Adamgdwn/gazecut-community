from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from gazecut.vision.mediapipe_adapter import MediaPipeVideoObserver
from gazecut.vision.observation import ObservationConfig


def main() -> int:
    repository_root = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (repository_root / "third_party" / "mediapipe" / "face-landmarker.json").read_text(
            encoding="utf-8"
        )
    )
    model_path = repository_root / manifest["install_path"]
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    with MediaPipeVideoObserver(
        model_path,
        ObservationConfig(smoothing_alpha=0.30),
    ) as observer:
        sample = observer.observe_rgb_frame(frame, 0)
        time.sleep(2.0)
    print(f"face_detected={sample.face_detected} at_ms={sample.at_ms}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
