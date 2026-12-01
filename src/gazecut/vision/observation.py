from __future__ import annotations

from dataclasses import dataclass, replace

from numpy.typing import ArrayLike

from gazecut.director import DirectionSample, Vector3, normalize_vector
from gazecut.vision.pose_vector import face_forward_vector


@dataclass(frozen=True)
class ObservationConfig:
    smoothing_alpha: float
    maximum_analysis_gap_ms: int = 500
    face_missing_reset_ms: int = 1500

    def __post_init__(self) -> None:
        if not 0 < self.smoothing_alpha <= 1:
            raise ValueError("Smoothing alpha must be greater than zero and at most one.")
        if self.maximum_analysis_gap_ms <= 0:
            raise ValueError("Maximum analysis gap must be greater than zero.")
        if self.face_missing_reset_ms <= 0:
            raise ValueError("Face-missing reset time must be greater than zero.")


class ObservationAdapter:
    """Own timestamp validation and vector smoothing before the pure director."""

    def __init__(self, config: ObservationConfig) -> None:
        self.config = config
        self._last_at_ms: int | None = None
        self._missing_since_ms: int | None = None
        self._smoothed_vector: Vector3 | None = None

    @property
    def smoothed_vector(self) -> Vector3 | None:
        return self._smoothed_vector

    def observe(
        self,
        at_ms: int,
        transformation_matrix: ArrayLike | None,
    ) -> DirectionSample:
        if at_ms < 0:
            raise ValueError("Direction observation time cannot be negative.")
        if self._last_at_ms is not None and at_ms < self._last_at_ms:
            raise ValueError(
                f"Direction observation time regressed from {self._last_at_ms} ms to {at_ms} ms."
            )
        if (
            self._last_at_ms is not None
            and at_ms - self._last_at_ms > self.config.maximum_analysis_gap_ms
        ):
            self._last_at_ms = at_ms
            self._missing_since_ms = None
            self.reset_smoothing()
            return DirectionSample.gap(at_ms)

        self._last_at_ms = at_ms
        if transformation_matrix is None:
            if self._missing_since_ms is None:
                self._missing_since_ms = at_ms
            elif at_ms - self._missing_since_ms >= self.config.face_missing_reset_ms:
                self.reset_smoothing()
            return DirectionSample(at_ms=at_ms, face_detected=False, direction_vector=None)

        if (
            self._missing_since_ms is not None
            and at_ms - self._missing_since_ms >= self.config.face_missing_reset_ms
        ):
            self.reset_smoothing()
        self._missing_since_ms = None

        current = face_forward_vector(transformation_matrix)
        self._smoothed_vector = self._smooth(current)
        return DirectionSample(
            at_ms=at_ms,
            face_detected=True,
            direction_vector=self._smoothed_vector,
        )

    def reset_smoothing(self) -> None:
        """Reset pose history without permitting the media clock to regress."""
        self._smoothed_vector = None

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        """Change the directing response deliberately and discard prior smoothing."""
        self.config = replace(self.config, smoothing_alpha=smoothing_alpha)
        self.reset_smoothing()

    def reset(self) -> None:
        """Begin a new observation timeline, such as a new recording or calibration."""
        self._last_at_ms = None
        self._missing_since_ms = None
        self.reset_smoothing()

    def _smooth(self, current: Vector3) -> Vector3:
        if self._smoothed_vector is None:
            return current
        alpha = self.config.smoothing_alpha
        combined = tuple(
            alpha * new + (1.0 - alpha) * previous
            for new, previous in zip(current, self._smoothed_vector, strict=True)
        )
        return normalize_vector(combined)  # type: ignore[arg-type]
