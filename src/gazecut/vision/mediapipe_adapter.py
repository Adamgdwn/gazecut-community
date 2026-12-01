from __future__ import annotations

from pathlib import Path
from types import ModuleType

import numpy as np
from numpy.typing import NDArray

from gazecut.director import DirectionSample
from gazecut.vision.observation import ObservationAdapter, ObservationConfig

EXPECTED_MEDIAPIPE_VERSION = "0.10.32"


class VisionDependencyError(RuntimeError):
    """The pinned local vision runtime is missing or has changed."""


def first_transformation_matrix(result: object) -> object | None:
    matrices = getattr(result, "facial_transformation_matrixes", None)
    if matrices is None:
        raise TypeError("A MediaPipe result must expose facial transformation matrices.")
    if not matrices:
        return None
    return matrices[0]


class MediaPipeVideoObserver:
    """Run pinned, on-device video-mode inference and emit pure direction samples."""

    def __init__(
        self,
        model_path: Path,
        config: ObservationConfig,
    ) -> None:
        if not model_path.is_file():
            raise VisionDependencyError(f"Face Landmarker model is missing: {model_path}")
        media_pipe = _load_mediapipe()
        if getattr(media_pipe, "__version__", None) != EXPECTED_MEDIAPIPE_VERSION:
            raise VisionDependencyError(
                f"GazeCut requires MediaPipe {EXPECTED_MEDIAPIPE_VERSION}; "
                f"found {getattr(media_pipe, '__version__', 'unknown')}."
            )

        options = media_pipe.tasks.vision.FaceLandmarkerOptions(
            base_options=media_pipe.tasks.BaseOptions(model_asset_path=str(model_path.resolve())),
            running_mode=media_pipe.tasks.vision.RunningMode.VIDEO,
            num_faces=1,
            min_face_detection_confidence=0.5,
            min_face_presence_confidence=0.5,
            min_tracking_confidence=0.5,
            output_face_blendshapes=False,
            output_facial_transformation_matrixes=True,
        )
        self._media_pipe = media_pipe
        self._landmarker = media_pipe.tasks.vision.FaceLandmarker.create_from_options(options)
        self._observations = ObservationAdapter(config)
        self._timestamp_offset_ms = 0
        self._last_runtime_timestamp_ms: int | None = None
        self._closed = False

    def observe_rgb_frame(
        self,
        rgb_frame: NDArray[np.uint8],
        at_ms: int,
    ) -> DirectionSample:
        if self._closed:
            raise RuntimeError("The MediaPipe observer is closed.")
        if not isinstance(rgb_frame, np.ndarray):
            raise TypeError("A vision frame must be a NumPy array.")
        if rgb_frame.dtype != np.uint8 or rgb_frame.ndim != 3 or rgb_frame.shape[2] != 3:
            raise ValueError("A vision frame must be an H-by-W-by-3 uint8 RGB array.")
        if rgb_frame.shape[0] <= 0 or rgb_frame.shape[1] <= 0:
            raise ValueError("A vision frame must have positive width and height.")

        contiguous_frame = np.ascontiguousarray(rgb_frame)
        image = self._media_pipe.Image(
            image_format=self._media_pipe.ImageFormat.SRGB,
            data=contiguous_frame,
        )
        runtime_timestamp_ms = self._timestamp_offset_ms + at_ms
        if (
            self._last_runtime_timestamp_ms is not None
            and runtime_timestamp_ms <= self._last_runtime_timestamp_ms
        ):
            raise ValueError("MediaPipe video timestamps must increase for every observed frame.")
        result = self._landmarker.detect_for_video(image, runtime_timestamp_ms)
        self._last_runtime_timestamp_ms = runtime_timestamp_ms
        return self._observations.observe(at_ms, first_transformation_matrix(result))

    def reset_smoothing(self) -> None:
        self._observations.reset_smoothing()

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        self._observations.set_smoothing_alpha(smoothing_alpha)

    def reset(self) -> None:
        self._observations.reset()

    def begin_timeline(self) -> None:
        """Reset logical media time while preserving MediaPipe's monotonic runtime clock."""
        if self._closed:
            raise RuntimeError("The MediaPipe observer is closed.")
        self._observations.reset()
        if self._last_runtime_timestamp_ms is not None:
            self._timestamp_offset_ms = self._last_runtime_timestamp_ms + 1

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._landmarker.close()

    def __enter__(self) -> MediaPipeVideoObserver:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _load_mediapipe() -> ModuleType:
    try:
        import mediapipe
    except ImportError as error:
        raise VisionDependencyError(
            "The pinned MediaPipe runtime is not installed. Run scripts/bootstrap.ps1."
        ) from error
    return mediapipe
