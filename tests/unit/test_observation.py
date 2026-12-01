from __future__ import annotations

import numpy as np
import pytest

from gazecut.vision.mediapipe_adapter import MediaPipeVideoObserver, first_transformation_matrix
from gazecut.vision.observation import ObservationAdapter, ObservationConfig

IDENTITY = np.eye(4)
YAW_RIGHT = np.array(
    [
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
)


def _adapter() -> ObservationAdapter:
    return ObservationAdapter(
        ObservationConfig(
            smoothing_alpha=0.5,
            maximum_analysis_gap_ms=500,
            face_missing_reset_ms=1000,
        )
    )


def test_observations_are_smoothed_and_normalized() -> None:
    adapter = _adapter()

    first = adapter.observe(0, IDENTITY)
    second = adapter.observe(100, YAW_RIGHT)

    assert first.face_detected
    assert first.direction_vector == pytest.approx((0.0, 0.0, 1.0))
    assert second.direction_vector == pytest.approx((2**-0.5, 0.0, 2**-0.5))


def test_face_loss_resets_smoothing_only_after_the_hold_period() -> None:
    adapter = _adapter()
    adapter.observe(0, IDENTITY)
    adapter.observe(100, None)
    adapter.observe(500, None)
    brief_return = adapter.observe(900, YAW_RIGHT)
    adapter.observe(1000, None)
    adapter.observe(1500, None)
    adapter.observe(2000, None)
    reset_return = adapter.observe(2100, YAW_RIGHT)

    assert brief_return.direction_vector == pytest.approx((2**-0.5, 0.0, 2**-0.5))
    assert reset_return.direction_vector == pytest.approx((1.0, 0.0, 0.0))


def test_long_callback_gap_emits_explicit_gap_and_discards_stale_smoothing() -> None:
    adapter = _adapter()
    adapter.observe(0, IDENTITY)

    gap = adapter.observe(600, YAW_RIGHT)
    resumed = adapter.observe(700, YAW_RIGHT)

    assert not gap.analysis_available
    assert gap.direction_vector is None
    assert resumed.direction_vector == pytest.approx((1.0, 0.0, 0.0))


def test_timestamp_regression_and_invalid_config_are_rejected() -> None:
    adapter = _adapter()
    adapter.observe(100, IDENTITY)

    with pytest.raises(ValueError, match="regressed"):
        adapter.observe(99, IDENTITY)
    with pytest.raises(ValueError, match="Smoothing alpha"):
        ObservationConfig(smoothing_alpha=0.0)


def test_explicit_reset_starts_a_new_media_timeline() -> None:
    adapter = _adapter()
    adapter.observe(100, IDENTITY)
    adapter.reset()

    restarted = adapter.observe(0, YAW_RIGHT)

    assert restarted.direction_vector == pytest.approx((1.0, 0.0, 0.0))


def test_changing_smoothing_response_discards_the_previous_direction() -> None:
    adapter = _adapter()
    adapter.observe(0, IDENTITY)
    adapter.set_smoothing_alpha(0.8)

    restarted = adapter.observe(100, YAW_RIGHT)

    assert adapter.config.smoothing_alpha == 0.8
    assert restarted.direction_vector == pytest.approx((1.0, 0.0, 0.0))


def test_mediapipe_result_boundary_extracts_only_the_first_matrix() -> None:
    result = type("Result", (), {"facial_transformation_matrixes": [IDENTITY, YAW_RIGHT]})()
    empty = type("Result", (), {"facial_transformation_matrixes": []})()

    assert first_transformation_matrix(result) is IDENTITY
    assert first_transformation_matrix(empty) is None
    with pytest.raises(TypeError, match="transformation matrices"):
        first_transformation_matrix(object())


def test_mediapipe_observer_can_begin_new_logical_timeline_without_runtime_regression() -> None:
    observer = object.__new__(MediaPipeVideoObserver)
    observer._closed = False
    observer._observations = _adapter()
    observer._observations.observe(900, IDENTITY)
    observer._timestamp_offset_ms = 0
    observer._last_runtime_timestamp_ms = 1_200

    observer.begin_timeline()

    assert observer._timestamp_offset_ms == 1_201
    restarted = observer._observations.observe(0, YAW_RIGHT)
    assert restarted.direction_vector == pytest.approx((1.0, 0.0, 0.0))
