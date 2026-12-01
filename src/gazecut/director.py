from __future__ import annotations

import math
from dataclasses import dataclass

from gazecut.session import SwitchEvent

Vector3 = tuple[float, float, float]
CAMERA_IDS = frozenset({"camera_1", "camera_2", "camera_3", "camera_4"})
CAMERA_LOCAL_FORWARD: Vector3 = (0.0, 0.0, 1.0)
CAMERA_VIEW_ACCEPTANCE_RADIUS_DEGREES = 28.0
EDITORIAL_CUT_ANTICIPATION_MS = 150


@dataclass(frozen=True)
class DirectorPreset:
    name: str
    preview_fps: int
    smoothing_alpha: float
    dwell_ms: int
    minimum_shot_ms: int
    minimum_margin_degrees: float
    face_missing_hold_ms: int
    fallback_to_default_ms: int

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Director preset name is required.")
        if self.preview_fps <= 0:
            raise ValueError("Director preview frame rate must be positive.")
        if not 0 < self.smoothing_alpha <= 1:
            raise ValueError("Director smoothing alpha must be greater than zero and at most one.")
        if self.dwell_ms < 0 or self.minimum_shot_ms < 0:
            raise ValueError("Director dwell and minimum-shot times cannot be negative.")
        if self.minimum_margin_degrees < 0:
            raise ValueError("Director minimum angle margin cannot be negative.")
        if self.face_missing_hold_ms < 0:
            raise ValueError("Director face-missing hold cannot be negative.")
        if self.fallback_to_default_ms < self.face_missing_hold_ms:
            raise ValueError("Director fallback time cannot be shorter than face-missing hold.")

    @property
    def automatic_cut_lead_ms(self) -> int:
        """Return the final-edit lead that removes dwell and anticipates eye contact."""
        return self.dwell_ms + EDITORIAL_CUT_ANTICIPATION_MS


STABLE_PRESET = DirectorPreset(
    name="Stable",
    preview_fps=10,
    smoothing_alpha=0.30,
    dwell_ms=800,
    minimum_shot_ms=3000,
    minimum_margin_degrees=3.0,
    face_missing_hold_ms=1500,
    fallback_to_default_ms=3000,
)

RESPONSIVE_PRESET = DirectorPreset(
    name="Responsive",
    preview_fps=10,
    smoothing_alpha=0.40,
    dwell_ms=500,
    minimum_shot_ms=1800,
    minimum_margin_degrees=2.5,
    face_missing_hold_ms=1000,
    fallback_to_default_ms=2500,
)


@dataclass(frozen=True)
class CameraCalibration:
    camera_id: str
    direction_vector: Vector3
    acceptance_radius_degrees: float

    def __post_init__(self) -> None:
        if self.camera_id not in CAMERA_IDS:
            raise ValueError(f"Unknown camera id: {self.camera_id}")
        if not 0 < self.acceptance_radius_degrees <= 180:
            raise ValueError("Camera acceptance radius must be greater than zero and at most 180.")
        object.__setattr__(self, "direction_vector", normalize_vector(self.direction_vector))


@dataclass(frozen=True)
class DirectionSample:
    at_ms: int
    face_detected: bool
    direction_vector: Vector3 | None
    analysis_available: bool = True

    def __post_init__(self) -> None:
        if self.at_ms < 0:
            raise ValueError("Direction sample time cannot be negative.")
        if not self.analysis_available:
            if self.face_detected or self.direction_vector is not None:
                raise ValueError("An analysis gap cannot contain a face or direction vector.")
            return
        if self.face_detected != (self.direction_vector is not None):
            raise ValueError("Face detection and direction-vector availability must agree.")
        if self.direction_vector is not None:
            object.__setattr__(self, "direction_vector", normalize_vector(self.direction_vector))

    @classmethod
    def gap(cls, at_ms: int) -> DirectionSample:
        return cls(
            at_ms=at_ms,
            face_detected=False,
            direction_vector=None,
            analysis_available=False,
        )


@dataclass(frozen=True)
class CameraDirectionSample:
    """One camera-local face observation on a shared media timestamp."""

    camera_id: str
    sample: DirectionSample

    def __post_init__(self) -> None:
        if self.camera_id not in CAMERA_IDS:
            raise ValueError(f"Unknown camera id: {self.camera_id}")


@dataclass(frozen=True)
class DirectorStatus:
    at_ms: int
    current_camera_id: str
    auto_enabled: bool
    face_detected: bool
    accepted_camera_id: str | None
    pending_camera_id: str | None
    pending_progress: float
    best_angle_degrees: float | None
    second_best_angle_degrees: float | None
    ambiguous: bool
    smoothing_reset_required: bool


@dataclass(frozen=True)
class DirectorUpdate:
    status: DirectorStatus
    event: SwitchEvent | None = None


@dataclass(frozen=True)
class _RankedCamera:
    calibration: CameraCalibration
    angle_degrees: float


class DirectorEngine:
    """Own deterministic cut decisions without depending on UI or vision libraries."""

    def __init__(
        self,
        calibrations: tuple[CameraCalibration, ...],
        *,
        default_camera_id: str,
        preset: DirectorPreset = STABLE_PRESET,
    ) -> None:
        if not calibrations:
            raise ValueError("At least one camera calibration is required.")
        calibration_ids = [calibration.camera_id for calibration in calibrations]
        if len(set(calibration_ids)) != len(calibration_ids):
            raise ValueError("Camera calibrations must have unique camera ids.")
        if default_camera_id not in calibration_ids:
            raise ValueError("The default camera must have an active calibration.")

        self._calibrations = calibrations
        self.default_camera_id = default_camera_id
        self.preset = preset
        self._started = False
        self._auto_enabled = True
        self._current_camera_id = default_camera_id
        self._current_shot_started_ms = 0
        self._last_at_ms = 0
        self._pending_camera_id: str | None = None
        self._pending_since_ms: int | None = None
        self._missing_since_ms: int | None = None
        self._last_face_detected = False
        self._accepted_camera_id: str | None = None
        self._best_angle_degrees: float | None = None
        self._second_best_angle_degrees: float | None = None
        self._ambiguous = False
        self._smoothing_reset_required = True

    @property
    def started(self) -> bool:
        return self._started

    @property
    def status(self) -> DirectorStatus:
        pending_progress = 0.0
        if self._pending_since_ms is not None:
            if self.preset.dwell_ms == 0:
                pending_progress = 1.0
            else:
                pending_progress = min(
                    1.0,
                    max(0.0, (self._last_at_ms - self._pending_since_ms) / self.preset.dwell_ms),
                )
        return DirectorStatus(
            at_ms=self._last_at_ms,
            current_camera_id=self._current_camera_id,
            auto_enabled=self._auto_enabled,
            face_detected=self._last_face_detected,
            accepted_camera_id=self._accepted_camera_id,
            pending_camera_id=self._pending_camera_id,
            pending_progress=pending_progress,
            best_angle_degrees=self._best_angle_degrees,
            second_best_angle_degrees=self._second_best_angle_degrees,
            ambiguous=self._ambiguous,
            smoothing_reset_required=self._smoothing_reset_required,
        )

    def start(self, at_ms: int = 0) -> DirectorUpdate:
        if self._started:
            raise RuntimeError("The director has already started.")
        if at_ms != 0:
            raise ValueError("The director timeline must start at media timestamp zero.")
        self._started = True
        self._last_at_ms = at_ms
        event = SwitchEvent(
            at_ms=at_ms,
            camera_id=self.default_camera_id,
            reason="session_start",
            face_detected=False,
        )
        return DirectorUpdate(status=self.status, event=event)

    def observe(self, sample: DirectionSample) -> DirectorUpdate:
        self._require_started()
        self._advance_time(sample.at_ms)
        self._smoothing_reset_required = False
        self._accepted_camera_id = None
        self._best_angle_degrees = None
        self._second_best_angle_degrees = None
        self._ambiguous = False

        if not sample.analysis_available:
            self._last_face_detected = False
            self._missing_since_ms = None
            self._clear_pending()
            self._smoothing_reset_required = True
            return DirectorUpdate(status=self.status)

        self._last_face_detected = sample.face_detected
        if not sample.face_detected:
            return self._observe_missing_face(sample.at_ms)

        reset_after_missing = (
            self._missing_since_ms is not None
            and sample.at_ms - self._missing_since_ms >= self.preset.face_missing_hold_ms
        )
        self._missing_since_ms = None
        self._smoothing_reset_required = reset_after_missing
        ranked = self._rank(sample.direction_vector)
        best = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        self._best_angle_degrees = best.angle_degrees
        self._second_best_angle_degrees = second.angle_degrees if second is not None else None

        outside_radius = best.angle_degrees > best.calibration.acceptance_radius_degrees
        too_close_to_call = (
            second is not None
            and second.angle_degrees - best.angle_degrees < self.preset.minimum_margin_degrees
        )
        if outside_radius or too_close_to_call:
            self._ambiguous = True
            self._clear_pending()
            return DirectorUpdate(status=self.status)

        candidate_id = best.calibration.camera_id
        self._accepted_camera_id = candidate_id
        if not self._auto_enabled or candidate_id == self._current_camera_id:
            self._clear_pending()
            return DirectorUpdate(status=self.status)

        if self._pending_camera_id != candidate_id:
            self._pending_camera_id = candidate_id
            self._pending_since_ms = sample.at_ms
            return DirectorUpdate(status=self.status)

        assert self._pending_since_ms is not None
        dwell_complete = sample.at_ms - self._pending_since_ms >= self.preset.dwell_ms
        shot_long_enough = (
            sample.at_ms - self._current_shot_started_ms >= self.preset.minimum_shot_ms
        )
        if not (dwell_complete and shot_long_enough):
            return DirectorUpdate(status=self.status)

        event = self._commit_switch(
            candidate_id,
            sample.at_ms,
            reason="automatic",
            best_angle_degrees=best.angle_degrees,
            second_best_angle_degrees=(second.angle_degrees if second is not None else None),
            face_detected=True,
        )
        return DirectorUpdate(status=self.status, event=event)

    def observe_camera_views(
        self,
        samples: tuple[CameraDirectionSample, ...],
    ) -> DirectorUpdate:
        """Rank how directly each camera sees the face in its own optical space.

        A camera-local transformation already expresses pose relative to that
        camera. Comparing it with a learned pose can make a mistaken setup cue
        look "correct" forever; the local optical axis is the stable definition
        of the most useful, most frontal view.
        """
        self._require_started()
        if not samples:
            raise ValueError("Camera-view directing requires at least one observation.")
        sample_ids = tuple(item.camera_id for item in samples)
        calibration_ids = tuple(calibration.camera_id for calibration in self._calibrations)
        if len(set(sample_ids)) != len(sample_ids):
            raise ValueError("Camera-view observations must have unique camera ids.")
        if set(sample_ids) != set(calibration_ids):
            raise ValueError("Camera-view observations must match the active calibrations.")
        timestamps = {item.sample.at_ms for item in samples}
        if len(timestamps) != 1:
            raise ValueError("Camera-view observations must share one media timestamp.")

        at_ms = timestamps.pop()
        self._advance_time(at_ms)
        self._smoothing_reset_required = False
        self._accepted_camera_id = None
        self._best_angle_degrees = None
        self._second_best_angle_degrees = None
        self._ambiguous = False

        available = tuple(item for item in samples if item.sample.analysis_available)
        if not available:
            self._last_face_detected = False
            self._missing_since_ms = None
            self._clear_pending()
            self._smoothing_reset_required = True
            return DirectorUpdate(status=self.status)

        detected = tuple(item for item in available if item.sample.face_detected)
        self._last_face_detected = bool(detected)
        if not detected:
            return self._observe_missing_face(at_ms)

        reset_after_missing = (
            self._missing_since_ms is not None
            and at_ms - self._missing_since_ms >= self.preset.face_missing_hold_ms
        )
        self._missing_since_ms = None
        self._smoothing_reset_required = reset_after_missing
        calibrations = {calibration.camera_id: calibration for calibration in self._calibrations}
        ranked = sorted(
            (
                _RankedCamera(
                    calibration=calibrations[item.camera_id],
                    angle_degrees=angular_distance_degrees(
                        item.sample.direction_vector,
                        CAMERA_LOCAL_FORWARD,
                    ),
                )
                for item in detected
            ),
            key=lambda candidate: (
                candidate.angle_degrees,
                candidate.calibration.camera_id,
            ),
        )
        return self._observe_ranked(at_ms, ranked)

    def manual_cut(self, camera_id: str, at_ms: int) -> DirectorUpdate:
        self._require_started()
        self._advance_time(at_ms)
        if camera_id not in {calibration.camera_id for calibration in self._calibrations}:
            raise ValueError(f"Camera is not active: {camera_id}")
        self._clear_pending()
        if camera_id == self._current_camera_id:
            return DirectorUpdate(status=self.status)
        event = self._commit_switch(
            camera_id,
            at_ms,
            reason="manual",
            face_detected=self._last_face_detected,
        )
        return DirectorUpdate(status=self.status, event=event)

    def set_auto(self, enabled: bool, at_ms: int) -> DirectorStatus:
        self._require_started()
        self._advance_time(at_ms)
        if enabled == self._auto_enabled:
            return self.status
        self._auto_enabled = enabled
        self._clear_pending()
        if enabled:
            self._missing_since_ms = None
            self._smoothing_reset_required = True
        return self.status

    def _observe_missing_face(self, at_ms: int) -> DirectorUpdate:
        self._clear_pending()
        if self._missing_since_ms is None:
            self._missing_since_ms = at_ms
        missing_duration_ms = at_ms - self._missing_since_ms
        self._smoothing_reset_required = missing_duration_ms >= self.preset.face_missing_hold_ms
        fallback_allowed = (
            self._auto_enabled
            and self._current_camera_id != self.default_camera_id
            and missing_duration_ms >= self.preset.fallback_to_default_ms
            and at_ms - self._current_shot_started_ms >= self.preset.minimum_shot_ms
        )
        if not fallback_allowed:
            return DirectorUpdate(status=self.status)
        event = self._commit_switch(
            self.default_camera_id,
            at_ms,
            reason="fallback",
            face_detected=False,
        )
        return DirectorUpdate(status=self.status, event=event)

    def _rank(self, direction_vector: Vector3 | None) -> list[_RankedCamera]:
        if direction_vector is None:
            raise ValueError("A detected face requires a direction vector.")
        return sorted(
            (
                _RankedCamera(
                    calibration=calibration,
                    angle_degrees=angular_distance_degrees(
                        direction_vector,
                        calibration.direction_vector,
                    ),
                )
                for calibration in self._calibrations
            ),
            key=lambda candidate: (candidate.angle_degrees, candidate.calibration.camera_id),
        )

    def _observe_ranked(
        self,
        at_ms: int,
        ranked: list[_RankedCamera],
    ) -> DirectorUpdate:
        """Apply the existing radius, ambiguity, dwell, and shot rules to a ranking."""
        if not ranked:
            raise ValueError("A detected face must produce at least one ranked camera.")
        best = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        self._best_angle_degrees = best.angle_degrees
        self._second_best_angle_degrees = second.angle_degrees if second is not None else None

        outside_radius = best.angle_degrees > max(
            best.calibration.acceptance_radius_degrees,
            CAMERA_VIEW_ACCEPTANCE_RADIUS_DEGREES,
        )
        too_close_to_call = (
            second is not None
            and second.angle_degrees - best.angle_degrees < self.preset.minimum_margin_degrees
        )
        if outside_radius or too_close_to_call:
            self._ambiguous = True
            self._clear_pending()
            return DirectorUpdate(status=self.status)

        candidate_id = best.calibration.camera_id
        self._accepted_camera_id = candidate_id
        if not self._auto_enabled or candidate_id == self._current_camera_id:
            self._clear_pending()
            return DirectorUpdate(status=self.status)

        if self._pending_camera_id != candidate_id:
            self._pending_camera_id = candidate_id
            self._pending_since_ms = at_ms
            return DirectorUpdate(status=self.status)

        assert self._pending_since_ms is not None
        dwell_complete = at_ms - self._pending_since_ms >= self.preset.dwell_ms
        shot_long_enough = at_ms - self._current_shot_started_ms >= self.preset.minimum_shot_ms
        if not (dwell_complete and shot_long_enough):
            return DirectorUpdate(status=self.status)

        event = self._commit_switch(
            candidate_id,
            at_ms,
            reason="automatic",
            best_angle_degrees=best.angle_degrees,
            second_best_angle_degrees=(second.angle_degrees if second is not None else None),
            face_detected=True,
        )
        return DirectorUpdate(status=self.status, event=event)

    def _commit_switch(
        self,
        camera_id: str,
        at_ms: int,
        *,
        reason: str,
        best_angle_degrees: float | None = None,
        second_best_angle_degrees: float | None = None,
        face_detected: bool,
    ) -> SwitchEvent:
        self._current_camera_id = camera_id
        self._current_shot_started_ms = at_ms
        self._clear_pending()
        return SwitchEvent(
            at_ms=at_ms,
            camera_id=camera_id,
            reason=reason,
            best_angle_degrees=best_angle_degrees,
            second_best_angle_degrees=second_best_angle_degrees,
            face_detected=face_detected,
        )

    def _clear_pending(self) -> None:
        self._pending_camera_id = None
        self._pending_since_ms = None

    def _advance_time(self, at_ms: int) -> None:
        if at_ms < self._last_at_ms:
            raise ValueError(
                f"Director media timestamp regressed from {self._last_at_ms} ms to {at_ms} ms."
            )
        self._last_at_ms = at_ms

    def _require_started(self) -> None:
        if not self._started:
            raise RuntimeError("The director must be started before it can accept input.")


def normalize_vector(vector: Vector3) -> Vector3:
    if len(vector) != 3 or not all(math.isfinite(component) for component in vector):
        raise ValueError("Direction vectors require three finite components.")
    magnitude = math.sqrt(sum(component * component for component in vector))
    if not math.isfinite(magnitude) or magnitude <= 1e-12:
        raise ValueError("Direction vectors require a finite non-zero magnitude.")
    return tuple(component / magnitude for component in vector)  # type: ignore[return-value]


def angular_distance_degrees(left: Vector3, right: Vector3) -> float:
    normalized_left = normalize_vector(left)
    normalized_right = normalize_vector(right)
    dot = sum(a * b for a, b in zip(normalized_left, normalized_right, strict=True))
    return math.degrees(math.acos(min(1.0, max(-1.0, dot))))
