from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import pairwise

from gazecut.director import (
    CAMERA_IDS,
    STABLE_PRESET,
    CameraCalibration,
    Vector3,
    angular_distance_degrees,
    normalize_vector,
)

PREPARATION_DISCARD_MS = 500
MINIMUM_VALID_SAMPLES = 6
PREFERRED_VALID_SAMPLES = 12
MINIMUM_RETAINED_SAMPLES = 5
OUTLIER_PERCENTILE = 80.0
MAXIMUM_DISPERSION_DEGREES = 8.0
MINIMUM_ACCEPTANCE_RADIUS_DEGREES = 8.0
MAXIMUM_ACCEPTANCE_RADIUS_DEGREES = 22.0
MAXIMUM_SPARSE_CENTER_SHIFT_DEGREES = STABLE_PRESET.minimum_margin_degrees / 2.0


class CalibrationError(ValueError):
    """A calibration cannot safely produce camera-selection thresholds."""


@dataclass(frozen=True)
class CalibrationSample:
    at_ms: int
    direction_vector: Vector3

    def __post_init__(self) -> None:
        if self.at_ms < 0:
            raise ValueError("Calibration sample time cannot be negative.")
        object.__setattr__(self, "direction_vector", normalize_vector(self.direction_vector))


@dataclass(frozen=True)
class CalibrationTarget:
    camera_id: str
    direction_vector: Vector3
    dispersion_degrees: float
    valid_sample_count: int
    retained_sample_count: int
    retained_direction_vectors: tuple[Vector3, ...] = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.camera_id not in CAMERA_IDS:
            raise ValueError(f"Unknown camera id: {self.camera_id}")
        object.__setattr__(self, "direction_vector", normalize_vector(self.direction_vector))
        if not math.isfinite(self.dispersion_degrees) or self.dispersion_degrees < 0:
            raise ValueError("Calibration dispersion must be a finite non-negative angle.")
        if self.valid_sample_count < MINIMUM_VALID_SAMPLES:
            raise ValueError("A calibration target must record the required valid sample count.")
        if not MINIMUM_RETAINED_SAMPLES <= self.retained_sample_count <= self.valid_sample_count:
            raise ValueError("A calibration target has an invalid retained sample count.")
        if len(self.retained_direction_vectors) != self.retained_sample_count:
            raise ValueError(
                "A calibration target must retain one direction vector per retained sample."
            )
        object.__setattr__(
            self,
            "retained_direction_vectors",
            tuple(normalize_vector(vector) for vector in self.retained_direction_vectors),
        )


def calibrate_target(
    camera_id: str,
    samples: tuple[CalibrationSample, ...],
    *,
    collection_started_at_ms: int,
) -> CalibrationTarget:
    if camera_id not in CAMERA_IDS:
        raise ValueError(f"Unknown camera id: {camera_id}")
    if collection_started_at_ms < 0:
        raise ValueError("Calibration collection start time cannot be negative.")
    _require_monotonic_samples(samples)

    usable = tuple(
        sample
        for sample in samples
        if sample.at_ms - collection_started_at_ms >= PREPARATION_DISCARD_MS
    )
    if len(usable) < MINIMUM_VALID_SAMPLES:
        raise CalibrationError(
            f"{camera_id} has {len(usable)} valid samples; "
            f"at least {MINIMUM_VALID_SAMPLES} are needed to estimate a stable direction "
            "after the preparation interval."
        )

    initial_mean = _normalized_mean(tuple(sample.direction_vector for sample in usable))
    ranked = sorted(
        (
            angular_distance_degrees(sample.direction_vector, initial_mean),
            sample.at_ms,
            sample,
        )
        for sample in usable
    )
    threshold = _percentile(tuple(distance for distance, _, _ in ranked), OUTLIER_PERCENTILE)
    retained = [sample for distance, _, sample in ranked if distance <= threshold]
    if len(retained) < MINIMUM_RETAINED_SAMPLES:
        retained = [sample for _, _, sample in ranked[:MINIMUM_RETAINED_SAMPLES]]

    direction_vector = _normalized_mean(tuple(sample.direction_vector for sample in retained))
    distances = tuple(
        angular_distance_degrees(sample.direction_vector, direction_vector) for sample in retained
    )
    dispersion = math.sqrt(sum(distance**2 for distance in distances) / len(distances))
    if dispersion > MAXIMUM_DISPERSION_DEGREES:
        raise CalibrationError(
            f"{camera_id} dispersion is {dispersion:.2f} degrees; "
            f"the maximum is {MAXIMUM_DISPERSION_DEGREES:.0f} degrees."
        )
    if len(usable) < PREFERRED_VALID_SAMPLES:
        center_shift = _maximum_leave_one_out_center_shift(
            tuple(sample.direction_vector for sample in retained),
            direction_vector,
        )
        if center_shift > MAXIMUM_SPARSE_CENTER_SHIFT_DEGREES:
            raise CalibrationError(
                f"{camera_id} has {len(usable)} valid samples, but its learned direction "
                f"has not converged. Removing one retained observation can shift the center "
                f"by {center_shift:.2f} degrees; sparse evidence must stay within "
                f"{MAXIMUM_SPARSE_CENTER_SHIFT_DEGREES:.2f} degrees so it cannot consume "
                "Stable directing's decision margin. Hold the direction steady and retry."
            )

    return CalibrationTarget(
        camera_id=camera_id,
        direction_vector=direction_vector,
        dispersion_degrees=dispersion,
        valid_sample_count=len(usable),
        retained_sample_count=len(retained),
        retained_direction_vectors=tuple(sample.direction_vector for sample in retained),
    )


def build_camera_calibrations(
    targets: tuple[CalibrationTarget, ...],
) -> tuple[CameraCalibration, ...]:
    if not targets:
        raise CalibrationError("At least one calibration target is required.")
    camera_ids = tuple(target.camera_id for target in targets)
    if len(set(camera_ids)) != len(camera_ids):
        raise CalibrationError("Calibration targets must have unique camera ids.")
    for target in targets:
        if target.dispersion_degrees > MAXIMUM_DISPERSION_DEGREES:
            raise CalibrationError(
                f"{target.camera_id} dispersion exceeds {MAXIMUM_DISPERSION_DEGREES:.0f} degrees."
            )

    calibrations: list[CameraCalibration] = []
    for target in targets:
        maximum_retained_offset = max(
            angular_distance_degrees(vector, target.direction_vector)
            for vector in target.retained_direction_vectors
        )
        if maximum_retained_offset > MAXIMUM_ACCEPTANCE_RADIUS_DEGREES:
            raise CalibrationError(
                f"{target.camera_id} includes a retained direction "
                f"{maximum_retained_offset:.2f} degrees from its learned center; "
                f"the maximum live directing region is "
                f"{MAXIMUM_ACCEPTANCE_RADIUS_DEGREES:.0f} degrees. Hold your face toward "
                "that camera and retry."
            )
        calibrations.append(
            CameraCalibration(
                camera_id=target.camera_id,
                direction_vector=target.direction_vector,
                acceptance_radius_degrees=MAXIMUM_ACCEPTANCE_RADIUS_DEGREES,
            )
        )
    return tuple(calibrations)


def _require_monotonic_samples(samples: tuple[CalibrationSample, ...]) -> None:
    for previous, current in pairwise(samples):
        if current.at_ms < previous.at_ms:
            raise ValueError(
                f"Calibration sample time regressed from {previous.at_ms} ms to {current.at_ms} ms."
            )


def _normalized_mean(vectors: tuple[Vector3, ...]) -> Vector3:
    if not vectors:
        raise CalibrationError("Cannot calculate a calibration from zero vectors.")
    component_sums = tuple(sum(vector[index] for vector in vectors) for index in range(3))
    try:
        return normalize_vector(component_sums)  # type: ignore[arg-type]
    except ValueError as error:
        raise CalibrationError(
            "Calibration directions cancel each other out; repeat this target."
        ) from error


def _maximum_leave_one_out_center_shift(
    vectors: tuple[Vector3, ...],
    center: Vector3,
) -> float:
    if len(vectors) < 2:
        raise CalibrationError("Sparse calibration needs at least two retained directions.")
    return max(
        angular_distance_degrees(
            _normalized_mean(vectors[:index] + vectors[index + 1 :]),
            center,
        )
        for index in range(len(vectors))
    )


def _percentile(values: tuple[float, ...], percentile: float) -> float:
    if not values:
        raise ValueError("A percentile requires at least one value.")
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile / 100.0
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight
