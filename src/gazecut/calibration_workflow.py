from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from gazecut.director import (
    CAMERA_LOCAL_FORWARD,
    STABLE_PRESET,
    CameraCalibration,
    CameraDirectionSample,
    DirectionSample,
    DirectorEngine,
)
from gazecut.media.backend import CaptureInputResolver
from gazecut.media.devices import PhysicalInputSelection
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.physical import PhysicalPreviewSession
from gazecut.media.preview import DEFAULT_PREVIEW_SPEC, PreviewFrame, PreviewSpec
from gazecut.runtime_paths import face_landmarker_model_path
from gazecut.vision.calibration import (
    PREFERRED_VALID_SAMPLES,
    PREPARATION_DISCARD_MS,
    CalibrationError,
    CalibrationSample,
    CalibrationTarget,
    build_camera_calibrations,
    calibrate_target,
)
from gazecut.vision.mediapipe_adapter import MediaPipeVideoObserver
from gazecut.vision.observation import ObservationConfig

PREPARATION_MS = 1_000
MINIMUM_COLLECTION_MS = 2_000
MAXIMUM_COLLECTION_MS = 6_000
DEFAULT_MODEL_PATH = face_landmarker_model_path()

logger = logging.getLogger("gazecut.calibration")


class DirectionObserver(Protocol):
    def observe_camera_rgb_frame(
        self,
        camera_index: int,
        rgb_frame: NDArray[np.uint8],
        at_ms: int,
    ) -> DirectionSample: ...

    def observe_camera_rgb_frames(
        self,
        rgb_frames: tuple[NDArray[np.uint8], ...],
        at_ms: int,
    ) -> tuple[DirectionSample, ...]: ...

    def reset_smoothing(self, camera_index: int | None = None) -> None: ...

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None: ...

    def begin_timeline(self) -> None: ...

    def close(self) -> None: ...


class MultiCameraDirectionObserver:
    """Keep tracking and smoothing state isolated for every physical camera view."""

    def __init__(self, observers: tuple[MediaPipeVideoObserver, ...]) -> None:
        if not observers:
            raise ValueError("At least one camera observer is required.")
        self._observers = observers
        self._closed = False

    @property
    def camera_count(self) -> int:
        return len(self._observers)

    def observe_camera_rgb_frame(
        self,
        camera_index: int,
        rgb_frame: NDArray[np.uint8],
        at_ms: int,
    ) -> DirectionSample:
        self._require_open()
        try:
            observer = self._observers[camera_index]
        except IndexError as exc:
            raise ValueError("Camera observer index is outside the active setup.") from exc
        return observer.observe_rgb_frame(rgb_frame, at_ms)

    def observe_camera_rgb_frames(
        self,
        rgb_frames: tuple[NDArray[np.uint8], ...],
        at_ms: int,
    ) -> tuple[DirectionSample, ...]:
        self._require_open()
        if len(rgb_frames) != len(self._observers):
            raise ValueError("Camera frames must match the active observer count.")
        return tuple(
            observer.observe_rgb_frame(rgb_frame, at_ms)
            for observer, rgb_frame in zip(self._observers, rgb_frames, strict=True)
        )

    def reset_smoothing(self, camera_index: int | None = None) -> None:
        self._require_open()
        if camera_index is None:
            observers = self._observers
        else:
            try:
                observers = (self._observers[camera_index],)
            except IndexError as exc:
                raise ValueError("Camera observer index is outside the active setup.") from exc
        for observer in observers:
            observer.reset_smoothing()

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        self._require_open()
        for observer in self._observers:
            observer.set_smoothing_alpha(smoothing_alpha)

    def begin_timeline(self) -> None:
        self._require_open()
        for observer in self._observers:
            observer.begin_timeline()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        first_error: Exception | None = None
        for observer in self._observers:
            try:
                observer.close()
            except Exception as exc:  # pragma: no cover - provider cleanup best effort
                first_error = first_error or exc
        if first_error is not None:
            raise first_error

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("The multi-camera direction observer is closed.")


class CalibrationPhase(StrEnum):
    READY = "ready"
    PREPARING = "preparing"
    COLLECTING = "collecting"
    FAILED = "failed"
    COMPLETE = "complete"


@dataclass(frozen=True)
class CalibrationTargetStatus:
    camera_id: str
    complete: bool
    valid_sample_count: int
    retained_sample_count: int
    dispersion_degrees: float | None


@dataclass(frozen=True)
class CalibrationStatus:
    phase: CalibrationPhase
    current_camera_id: str
    current_index: int
    camera_count: int
    progress: float
    remaining_ms: int
    face_detected: bool
    current_valid_samples: int
    targets: tuple[CalibrationTargetStatus, ...]
    calibrations: tuple[CameraCalibration, ...]
    director_ready: bool
    error_message: str | None


@dataclass(frozen=True)
class PhysicalCalibrationBundle:
    coordinator: CalibrationCoordinator
    session: PhysicalPreviewSession


class CalibrationCoordinator:
    """Own sequential calibration state behind the preview observer thread."""

    def __init__(
        self,
        *,
        camera_count: int,
        observer: DirectionObserver,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        director_tile_index: int = 0,
    ) -> None:
        if not 1 <= camera_count <= 4:
            raise ValueError("Calibration requires between one and four cameras.")
        if not 0 <= director_tile_index <= 3:
            raise ValueError("The director tile index must be between zero and three.")
        if director_tile_index >= camera_count:
            raise ValueError("The director tile must refer to an active camera.")

        self.camera_ids = tuple(f"camera_{index}" for index in range(1, camera_count + 1))
        self.preview_spec = preview_spec
        self.director_tile_index = director_tile_index
        observer_camera_count = getattr(observer, "camera_count", camera_count)
        if observer_camera_count != camera_count:
            raise ValueError("Calibration observers must match the active camera count.")
        self._observer = observer
        self._lock = threading.RLock()
        self._observer_lock = threading.Lock()
        self._phase = CalibrationPhase.READY
        self._current_index = 0
        self._phase_started_at_ms: int | None = None
        self._collection_started_at_ms: int | None = None
        self._last_at_ms = 0
        self._face_detected = False
        self._samples: list[CalibrationSample] = []
        self._targets: list[CalibrationTarget | None] = [None] * camera_count
        self._calibrations: tuple[CameraCalibration, ...] = ()
        self._director_ready = False
        self._error_message: str | None = None
        self._reset_smoothing_pending = True
        self._closed = False

    @property
    def is_complete(self) -> bool:
        with self._lock:
            return self._phase is CalibrationPhase.COMPLETE

    def start_current_target(self) -> None:
        with self._lock:
            self._require_open()
            if self._phase not in {CalibrationPhase.READY, CalibrationPhase.FAILED}:
                raise RuntimeError("The current calibration target cannot be started now.")
            self._phase = CalibrationPhase.PREPARING
            self._phase_started_at_ms = None
            self._collection_started_at_ms = None
            self._samples.clear()
            self._face_detected = False
            self._error_message = None
            self._calibrations = ()
            self._director_ready = False
            self._targets[self._current_index] = None
            self._reset_smoothing_pending = True

    def retry_current_target(self) -> None:
        with self._lock:
            if self._phase is not CalibrationPhase.FAILED:
                raise RuntimeError("Retry is available only after a calibration failure.")
        self.start_current_target()

    def restart(self) -> None:
        with self._lock:
            self._require_open()
            self._phase = CalibrationPhase.READY
            self._current_index = 0
            self._phase_started_at_ms = None
            self._collection_started_at_ms = None
            self._samples.clear()
            self._targets = [None] * len(self.camera_ids)
            self._calibrations = ()
            self._director_ready = False
            self._face_detected = False
            self._error_message = None
            self._reset_smoothing_pending = True

    def observe_frame(self, frame: PreviewFrame) -> None:
        at_ms = round(frame.sequence * 1000 / self.preview_spec.fps)

        with self._observer_lock:
            with self._lock:
                self._require_open()
                camera_index = self._current_index
                reset_smoothing = self._reset_smoothing_pending
                self._reset_smoothing_pending = False
            rgb_tile = director_tile_rgb(frame, self.preview_spec, camera_index)
            if reset_smoothing:
                self._observer.reset_smoothing(camera_index)
            sample = self._observer.observe_camera_rgb_frame(camera_index, rgb_tile, at_ms)

        with self._lock:
            self._last_at_ms = at_ms
            self._face_detected = sample.face_detected
            if self._phase is CalibrationPhase.PREPARING:
                self._advance_preparation(sample)
            elif self._phase is CalibrationPhase.COLLECTING:
                self._advance_collection(sample)

    def status(self) -> CalibrationStatus:
        with self._lock:
            progress, remaining_ms = self._phase_progress()
            target_statuses = tuple(
                CalibrationTargetStatus(
                    camera_id=camera_id,
                    complete=target is not None,
                    valid_sample_count=target.valid_sample_count if target is not None else 0,
                    retained_sample_count=target.retained_sample_count if target is not None else 0,
                    dispersion_degrees=target.dispersion_degrees if target is not None else None,
                )
                for camera_id, target in zip(self.camera_ids, self._targets, strict=True)
            )
            return CalibrationStatus(
                phase=self._phase,
                current_camera_id=self.camera_ids[self._current_index],
                current_index=self._current_index,
                camera_count=len(self.camera_ids),
                progress=progress,
                remaining_ms=remaining_ms,
                face_detected=self._face_detected,
                current_valid_samples=self._usable_sample_count(),
                targets=target_statuses,
                calibrations=self._calibrations,
                director_ready=self._director_ready,
                error_message=self._error_message,
            )

    def close(self) -> None:
        with self._observer_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
            self._observer.close()

    def release_observer(self) -> DirectionObserver:
        """Transfer the already-loaded observer after preview publication has stopped."""
        with self._observer_lock:
            with self._lock:
                self._require_open()
                if self._phase is not CalibrationPhase.COMPLETE or not self._director_ready:
                    raise RuntimeError("Only a completed calibration can release its observer.")
                self._closed = True
            return self._observer

    def _advance_preparation(self, sample: DirectionSample) -> None:
        if self._phase_started_at_ms is None:
            self._phase_started_at_ms = sample.at_ms
            return
        if sample.at_ms - self._phase_started_at_ms < PREPARATION_MS:
            return
        self._phase = CalibrationPhase.COLLECTING
        self._phase_started_at_ms = sample.at_ms
        self._collection_started_at_ms = sample.at_ms
        self._samples.clear()
        if sample.face_detected and sample.direction_vector is not None:
            self._samples.append(CalibrationSample(sample.at_ms, sample.direction_vector))

    def _advance_collection(self, sample: DirectionSample) -> None:
        started_at_ms = self._collection_started_at_ms
        if started_at_ms is None:
            raise RuntimeError("Calibration collection has no start timestamp.")
        if sample.face_detected and sample.direction_vector is not None:
            self._samples.append(CalibrationSample(sample.at_ms, sample.direction_vector))
        elapsed_ms = sample.at_ms - started_at_ms
        if elapsed_ms < MINIMUM_COLLECTION_MS:
            return
        if (
            self._usable_sample_count() < PREFERRED_VALID_SAMPLES
            and elapsed_ms < MAXIMUM_COLLECTION_MS
        ):
            return
        self._finish_current_target(started_at_ms)

    def _usable_sample_count(self) -> int:
        started_at_ms = self._collection_started_at_ms
        if started_at_ms is None:
            return 0
        return sum(
            sample.at_ms - started_at_ms >= PREPARATION_DISCARD_MS for sample in self._samples
        )

    def _finish_current_target(self, collection_started_at_ms: int) -> None:
        camera_id = self.camera_ids[self._current_index]
        try:
            target = calibrate_target(
                camera_id,
                tuple(self._samples),
                collection_started_at_ms=collection_started_at_ms,
            )
        except CalibrationError as exc:
            self._fail(str(exc))
            return

        self._targets[self._current_index] = target
        self._samples.clear()
        missing_index = next(
            (index for index, saved_target in enumerate(self._targets) if saved_target is None),
            None,
        )
        if missing_index is not None:
            self._current_index = missing_index
            self._phase = CalibrationPhase.READY
            self._phase_started_at_ms = None
            self._collection_started_at_ms = None
            self._face_detected = False
            self._reset_smoothing_pending = True
            return

        completed_targets = tuple(target for target in self._targets if target is not None)
        try:
            calibrations = build_camera_calibrations(completed_targets)
            self._prove_director_readiness(calibrations)
        except (CalibrationError, RuntimeError, ValueError) as exc:
            self._fail(str(exc))
            return

        self._calibrations = calibrations
        self._director_ready = True
        self._phase = CalibrationPhase.COMPLETE
        self._phase_started_at_ms = None
        self._collection_started_at_ms = None
        self._error_message = None

    def _prove_director_readiness(
        self,
        calibrations: tuple[CameraCalibration, ...],
    ) -> None:
        engine = DirectorEngine(
            calibrations,
            default_camera_id=self.camera_ids[0],
            preset=STABLE_PRESET,
        )
        engine.start(0)
        for target_index, target in enumerate(calibrations):
            update = engine.observe_camera_views(
                tuple(
                    CameraDirectionSample(
                        calibration.camera_id,
                        DirectionSample(
                            at_ms=target_index + 1,
                            face_detected=index == target_index,
                            direction_vector=(
                                CAMERA_LOCAL_FORWARD if index == target_index else None
                            ),
                        ),
                    )
                    for index, calibration in enumerate(calibrations)
                )
            )
            if update.status.accepted_camera_id != target.camera_id:
                raise RuntimeError(
                    f"The completed calibration for {target.camera_id} was not accepted "
                    "by the live multi-view director."
                )

    def _fail(self, message: str) -> None:
        logger.info(
            "Calibration failed for %s: %s",
            self.camera_ids[self._current_index],
            message,
        )
        self._phase = CalibrationPhase.FAILED
        self._phase_started_at_ms = None
        self._collection_started_at_ms = None
        self._error_message = message
        self._calibrations = ()
        self._director_ready = False

    def _phase_progress(self) -> tuple[float, int]:
        if self._phase is CalibrationPhase.COMPLETE:
            return 1.0, 0
        if self._phase not in {CalibrationPhase.PREPARING, CalibrationPhase.COLLECTING}:
            return 0.0, 0
        if self._phase_started_at_ms is None:
            duration_ms = (
                PREPARATION_MS
                if self._phase is CalibrationPhase.PREPARING
                else MAXIMUM_COLLECTION_MS
            )
            return 0.0, duration_ms
        duration_ms = (
            PREPARATION_MS if self._phase is CalibrationPhase.PREPARING else MAXIMUM_COLLECTION_MS
        )
        elapsed_ms = max(self._last_at_ms - self._phase_started_at_ms, 0)
        return min(elapsed_ms / duration_ms, 1.0), max(duration_ms - elapsed_ms, 0)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("The calibration coordinator is closed.")


def director_tile_rgb(
    frame: PreviewFrame,
    spec: PreviewSpec,
    tile_index: int,
) -> NDArray[np.uint8]:
    if not 0 <= tile_index <= 3:
        raise ValueError("The source-grid tile index must be between zero and three.")
    if len(frame.data) != spec.frame_size:
        raise ValueError(
            f"Preview frame {frame.sequence} has {len(frame.data)} bytes; "
            f"expected {spec.frame_size}."
        )

    grid = np.frombuffer(frame.data, dtype=np.uint8).reshape(spec.height, spec.width, 3)
    row, column = divmod(tile_index, 2)
    top = row * spec.tile_height
    left = column * spec.tile_width
    bgr_tile = grid[
        top : top + spec.tile_height,
        left : left + spec.tile_width,
    ]
    return np.ascontiguousarray(bgr_tile[:, :, ::-1])


def build_physical_calibration(
    executables: FfmpegExecutables,
    selection: PhysicalInputSelection,
    *,
    router: CaptureInputResolver | None = None,
) -> PhysicalCalibrationBundle:
    observer = build_physical_observer(len(selection.cameras))
    coordinator = CalibrationCoordinator(
        camera_count=len(selection.cameras),
        observer=observer,
        preview_spec=DEFAULT_PREVIEW_SPEC,
        director_tile_index=selection.director_camera_index,
    )
    session = PhysicalPreviewSession(
        executables,
        selection,
        router=router,
        preview_spec=DEFAULT_PREVIEW_SPEC,
        frame_observer=coordinator.observe_frame,
    )
    return PhysicalCalibrationBundle(coordinator, session)


def build_physical_observer(camera_count: int = 1) -> DirectionObserver:
    if not 1 <= camera_count <= 4:
        raise ValueError("Physical direction observation requires one through four cameras.")
    observers: list[MediaPipeVideoObserver] = []
    try:
        for _ in range(camera_count):
            observers.append(
                MediaPipeVideoObserver(
                    DEFAULT_MODEL_PATH,
                    ObservationConfig(smoothing_alpha=STABLE_PRESET.smoothing_alpha),
                )
            )
    except Exception:
        for observer in observers:
            observer.close()
        raise
    return MultiCameraDirectionObserver(tuple(observers))
