from __future__ import annotations

import numpy as np
from numpy.typing import ArrayLike

from gazecut.director import Vector3, normalize_vector

FACE_FORWARD_AXIS = (0.0, 0.0, 1.0)


def face_forward_vector(transformation_matrix: ArrayLike) -> Vector3:
    """Convert one MediaPipe facial transform into GazeCut's stable pose convention."""
    matrix = np.asarray(transformation_matrix, dtype=np.float64)
    if matrix.shape != (4, 4):
        raise ValueError("A facial transformation matrix must contain four rows and four columns.")
    if not np.isfinite(matrix).all():
        raise ValueError("A facial transformation matrix must contain only finite values.")

    rotation = matrix[:3, :3]
    transformed = rotation @ np.asarray(FACE_FORWARD_AXIS, dtype=np.float64)
    return normalize_vector(tuple(float(component) for component in transformed))
