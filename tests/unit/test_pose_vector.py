from __future__ import annotations

import math

import numpy as np
import pytest

from gazecut.vision.pose_vector import face_forward_vector


def test_identity_and_yaw_use_one_stable_face_forward_convention() -> None:
    identity = np.eye(4)
    yaw_right = np.array(
        [
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [-1.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
    )

    assert face_forward_vector(identity) == pytest.approx((0.0, 0.0, 1.0))
    assert face_forward_vector(yaw_right) == pytest.approx((1.0, 0.0, 0.0))


@pytest.mark.parametrize(
    "matrix, message",
    [
        (np.eye(3), "four rows and four columns"),
        (np.full((4, 4), math.nan), "finite"),
        (np.zeros((4, 4)), "zero magnitude"),
    ],
)
def test_invalid_transformation_matrices_fail_at_the_adapter_boundary(
    matrix,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        face_forward_vector(matrix)
