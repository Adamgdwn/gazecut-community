from __future__ import annotations

import math

import pytest

from gazecut.vision.calibration import (
    CalibrationError,
    CalibrationSample,
    CalibrationTarget,
    build_camera_calibrations,
    calibrate_target,
)


def _direction(yaw_degrees: float) -> tuple[float, float, float]:
    radians = math.radians(yaw_degrees)
    return (math.sin(radians), 0.0, math.cos(radians))


def _target(
    camera_id: str,
    yaw_degrees: float,
    *,
    dispersion: float = 1.0,
    retained_yaws: tuple[float, ...] | None = None,
):
    retained_yaws = retained_yaws or (yaw_degrees,) * 12
    return CalibrationTarget(
        camera_id=camera_id,
        direction_vector=_direction(yaw_degrees),
        dispersion_degrees=dispersion,
        valid_sample_count=15,
        retained_sample_count=12,
        retained_direction_vectors=tuple(_direction(yaw) for yaw in retained_yaws),
    )


def test_calibration_discards_preparation_and_rejects_angular_outliers() -> None:
    samples = tuple(
        CalibrationSample(at_ms, _direction(yaw))
        for at_ms, yaw in [
            (0, 80),
            (400, -80),
            (500, -2),
            (600, -1),
            (700, 0),
            (800, 1),
            (900, 2),
            (1000, -2),
            (1100, -1),
            (1200, 0),
            (1300, 1),
            (1400, 2),
            (1500, -1),
            (1600, 0),
            (1700, 1),
            (1800, 35),
            (1900, -35),
        ]
    )

    target = calibrate_target("camera_1", samples, collection_started_at_ms=0)

    assert target.valid_sample_count == 15
    assert target.retained_sample_count >= 10
    assert target.retained_sample_count < target.valid_sample_count
    assert len(target.retained_direction_vectors) == target.retained_sample_count
    assert "retained_direction_vectors" not in repr(target)
    assert target.direction_vector == pytest.approx(_direction(0), abs=0.02)
    assert target.dispersion_degrees < 3


def test_calibration_accepts_sparse_samples_when_the_learned_center_has_converged() -> None:
    samples = tuple(
        CalibrationSample(at_ms, _direction(yaw))
        for at_ms, yaw in zip(
            range(500, 1300, 100),
            (-0.4, -0.3, -0.2, -0.1, 0.1, 0.2, 0.3, 0.4),
            strict=True,
        )
    )

    target = calibrate_target("camera_1", samples, collection_started_at_ms=0)

    assert target.valid_sample_count == 8
    assert target.direction_vector == pytest.approx(_direction(0), abs=0.01)


def test_calibration_rejects_too_few_or_unconverged_sparse_samples() -> None:
    too_few = tuple(CalibrationSample(at_ms, _direction(0)) for at_ms in range(500, 1000, 100))
    unconverged = tuple(
        CalibrationSample(at_ms, _direction(yaw))
        for at_ms, yaw in zip(
            range(500, 1100, 100),
            (-8.0, -8.0, 0.0, 0.0, 8.0, 8.0),
            strict=True,
        )
    )

    with pytest.raises(CalibrationError, match="5 valid samples"):
        calibrate_target("camera_1", too_few, collection_started_at_ms=0)
    with pytest.raises(CalibrationError, match="has not converged"):
        calibrate_target("camera_1", unconverged, collection_started_at_ms=0)


def test_calibration_rejects_time_regression_and_excessive_dispersion() -> None:
    regressed = (
        CalibrationSample(600, _direction(0)),
        CalibrationSample(500, _direction(0)),
    )
    spread = tuple(
        CalibrationSample(500 + index * 100, _direction(-28 + index * 4)) for index in range(15)
    )

    with pytest.raises(ValueError, match="regressed"):
        calibrate_target("camera_1", regressed, collection_started_at_ms=0)
    with pytest.raises(CalibrationError, match="dispersion"):
        calibrate_target("camera_1", spread, collection_started_at_ms=0)


def test_camera_local_calibrations_use_independent_live_regions() -> None:
    calibrations = build_camera_calibrations(
        (
            _target("camera_1", -30),
            _target("camera_2", 0),
            _target("camera_3", 40),
        )
    )
    assert {item.acceptance_radius_degrees for item in calibrations} == {22.0}


def test_camera_local_calibrations_accept_identical_local_face_directions() -> None:
    calibrations = build_camera_calibrations(
        (
            _target(
                "camera_1",
                0.0,
                dispersion=0.3,
                retained_yaws=(-0.4, -0.3, -0.2, -0.1, 0.0, 0.1) * 2,
            ),
            _target(
                "camera_2",
                0.0,
                dispersion=0.3,
                retained_yaws=(-0.3, -0.2, -0.1, 0.0, 0.1, 0.2) * 2,
            ),
        )
    )

    assert len(calibrations) == 2
    assert {item.acceptance_radius_degrees for item in calibrations} == {22.0}


def test_camera_local_calibration_rejects_a_retained_direction_outside_live_region() -> None:
    with pytest.raises(CalibrationError, match=r"30\.00 degrees.*maximum live"):
        build_camera_calibrations(
            (
                _target(
                    "camera_1",
                    0.0,
                    dispersion=1.4,
                    retained_yaws=(0.0,) * 11 + (30.0,),
                ),
            )
        )


def test_calibration_rejects_duplicate_targets() -> None:
    with pytest.raises(CalibrationError, match="unique camera ids"):
        build_camera_calibrations((_target("camera_1", 0), _target("camera_1", 30)))
