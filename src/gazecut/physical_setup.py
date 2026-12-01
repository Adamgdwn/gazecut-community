from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace

from gazecut.media.devices import CameraInput, MicrophoneInput, PhysicalInputSelection
from gazecut.synchronization import MAX_SYNC_DELAY_MS, SyncDelayPlan

_ROTATIONS = frozenset({0, 90, 180, 270})
LEGACY_CALIBRATION_COMPATIBILITY_VERSION = 1
SINGLE_VIEW_CALIBRATION_COMPATIBILITY_VERSION = 2
CALIBRATION_COMPATIBILITY_VERSION = 3
CAPTURE_TIMESTAMP_SYNC_METHOD = "capture_timestamps"
SOURCE_SYNC_FPS = 30
MAX_CAMERA_SYNC_CORRECTION_FRAMES = SOURCE_SYNC_FPS


@dataclass(frozen=True)
class PhysicalCalibrationQuality:
    camera_id: str
    valid_sample_count: int
    retained_sample_count: int
    dispersion_degrees: float

    def __post_init__(self) -> None:
        if self.valid_sample_count <= 0 or self.retained_sample_count <= 0:
            raise ValueError("Calibration quality requires retained valid samples.")
        if self.retained_sample_count > self.valid_sample_count:
            raise ValueError("Retained calibration samples cannot exceed valid samples.")
        if not 0 <= self.dispersion_degrees <= 180:
            raise ValueError("Calibration dispersion must be between zero and 180 degrees.")

    def manifest_payload(self) -> dict[str, object]:
        return {
            "camera_id": self.camera_id,
            "valid_sample_count": self.valid_sample_count,
            "retained_sample_count": self.retained_sample_count,
            "dispersion_degrees": self.dispersion_degrees,
        }


@dataclass(frozen=True)
class PhysicalCameraSetup:
    """One render-relevant camera slot plus its transient platform media input."""

    camera_id: str
    label: str
    tile_index: int
    input: CameraInput
    rotation_degrees: int = 0
    mirror_horizontal: bool = False
    is_director: bool = False
    is_default: bool = False
    sync_delay_ms: int = 0
    sync_correction_frames: int = 0
    sync_delay_frames: int = 0

    def __post_init__(self) -> None:
        if self.camera_id != f"camera_{self.tile_index + 1}":
            raise ValueError("A physical camera id must match its source-grid tile.")
        if not self.label.strip():
            raise ValueError("Every physical camera needs a visible label.")
        if not 0 <= self.tile_index <= 3:
            raise ValueError("A physical camera tile must be between zero and three.")
        if self.rotation_degrees not in _ROTATIONS:
            raise ValueError("Camera rotation must be 0, 90, 180, or 270 degrees.")
        if not 0 <= self.sync_delay_ms <= MAX_SYNC_DELAY_MS:
            raise ValueError("Camera synchronization delay must be between zero and two seconds.")
        if (
            isinstance(self.sync_correction_frames, bool)
            or not isinstance(self.sync_correction_frames, int)
            or not -MAX_CAMERA_SYNC_CORRECTION_FRAMES
            <= self.sync_correction_frames
            <= MAX_CAMERA_SYNC_CORRECTION_FRAMES
        ):
            raise ValueError("Camera timing correction must be within one second.")
        if (
            isinstance(self.sync_delay_frames, bool)
            or not isinstance(self.sync_delay_frames, int)
            or not 0 <= self.sync_delay_frames <= MAX_SYNC_DELAY_MS * SOURCE_SYNC_FPS // 1_000
        ):
            raise ValueError("Camera timestamp delay must be between zero and two seconds.")

    def manifest_payload(self) -> dict[str, object]:
        """Return useful session metadata without a local endpoint identity."""
        mode = self.input.mode
        return {
            "camera_id": self.camera_id,
            "label": self.label,
            "synthetic": False,
            "tile_index": self.tile_index,
            "mode": {
                "width": mode.width,
                "height": mode.height,
                "fps": mode.fps,
                "format": mode.format_name,
            },
            "rotation_degrees": self.rotation_degrees,
            "mirror_horizontal": self.mirror_horizontal,
            "is_director": self.is_director,
            "is_default": self.is_default,
            "sync_delay_ms": self.sync_delay_ms,
            "sync_correction_frames": self.sync_correction_frames,
            "sync_delay_frames": self.sync_delay_frames,
        }


@dataclass(frozen=True)
class PhysicalRecordingSetup:
    """Immutable physical recording contract derived from one checked selection."""

    cameras: tuple[PhysicalCameraSetup, ...]
    microphone: MicrophoneInput
    audio_sync_delay_ms: int = 0
    audio_sync_delay_frames: int = 0
    sync_method: str | None = CAPTURE_TIMESTAMP_SYNC_METHOD

    def __post_init__(self) -> None:
        if not 1 <= len(self.cameras) <= 4:
            raise ValueError("Physical recording requires between one and four cameras.")
        if tuple(camera.tile_index for camera in self.cameras) != tuple(range(len(self.cameras))):
            raise ValueError("Physical camera tiles must be contiguous and ordered.")
        if len({camera.input.device.stable_id for camera in self.cameras}) != len(self.cameras):
            raise ValueError("The same physical camera cannot fill more than one slot.")
        if sum(camera.is_director for camera in self.cameras) != 1:
            raise ValueError("Physical recording requires exactly one reference camera.")
        if sum(camera.is_default for camera in self.cameras) != 1:
            raise ValueError("Physical recording requires exactly one default camera.")
        if not 0 <= self.audio_sync_delay_ms <= MAX_SYNC_DELAY_MS:
            raise ValueError("Audio synchronization delay must be between zero and two seconds.")
        if (
            isinstance(self.audio_sync_delay_frames, bool)
            or not isinstance(self.audio_sync_delay_frames, int)
            or not 0 <= self.audio_sync_delay_frames <= MAX_SYNC_DELAY_MS * SOURCE_SYNC_FPS // 1_000
        ):
            raise ValueError("Audio timestamp delay must be between zero and two seconds.")
        applied_delays = bool(self.audio_sync_delay_ms) or any(
            camera.sync_delay_ms for camera in self.cameras
        )
        if applied_delays and self.sync_method is None:
            raise ValueError("A synchronization method must identify every applied delay plan.")
        if self.sync_method not in {None, "guided_clap", CAPTURE_TIMESTAMP_SYNC_METHOD}:
            raise ValueError("The physical synchronization method is unsupported.")
        if self.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD:
            if self.audio_sync_delay_ms or any(camera.sync_delay_ms for camera in self.cameras):
                raise ValueError(
                    "Timestamp synchronization uses whole-frame delays, not milliseconds."
                )
            expected_camera_delays, expected_audio_delay = _normalized_frame_delays(
                tuple(camera.sync_correction_frames for camera in self.cameras)
            )
            if (
                tuple(camera.sync_delay_frames for camera in self.cameras)
                != (expected_camera_delays)
                or self.audio_sync_delay_frames != expected_audio_delay
            ):
                raise ValueError("Timestamp synchronization delays do not match the corrections.")
        elif self.audio_sync_delay_frames or any(
            camera.sync_correction_frames or camera.sync_delay_frames for camera in self.cameras
        ):
            raise ValueError("Frame corrections require timestamp synchronization.")

    @classmethod
    def from_selection(
        cls,
        selection: PhysicalInputSelection,
        *,
        sync_plan: SyncDelayPlan | None = None,
    ) -> PhysicalRecordingSetup:
        cameras = tuple(
            PhysicalCameraSetup(
                camera_id=f"camera_{index + 1}",
                label=f"Camera {index + 1}",
                tile_index=index,
                input=camera,
                is_director=index == selection.director_camera_index,
                is_default=index == 0,
            )
            for index, camera in enumerate(selection.cameras)
        )
        setup = cls(cameras=cameras, microphone=selection.microphone)
        return setup.with_sync_plan(sync_plan) if sync_plan is not None else setup

    def with_sync_plan(self, sync_plan: SyncDelayPlan) -> PhysicalRecordingSetup:
        expected_ids = tuple(camera.camera_id for camera in self.cameras)
        supplied_ids = tuple(camera_id for camera_id, _delay in sync_plan.camera_delay_ms)
        if supplied_ids != expected_ids:
            raise ValueError("Synchronization delays do not match the ordered camera slots.")
        cameras = tuple(
            replace(
                camera,
                sync_delay_ms=sync_plan.delay_for_camera(camera.camera_id),
                sync_correction_frames=0,
                sync_delay_frames=0,
            )
            for camera in self.cameras
        )
        return replace(
            self,
            cameras=cameras,
            audio_sync_delay_ms=sync_plan.audio_delay_ms,
            audio_sync_delay_frames=0,
            sync_method=sync_plan.method,
        )

    def with_frame_corrections(
        self,
        corrections: tuple[tuple[str, int], ...],
    ) -> PhysicalRecordingSetup:
        expected_ids = tuple(camera.camera_id for camera in self.cameras)
        supplied_ids = tuple(camera_id for camera_id, _frames in corrections)
        if supplied_ids != expected_ids:
            raise ValueError("Frame corrections do not match the ordered camera slots.")
        correction_values = tuple(frames for _camera_id, frames in corrections)
        camera_delays, audio_delay = _normalized_frame_delays(correction_values)
        cameras = tuple(
            replace(
                camera,
                sync_delay_ms=0,
                sync_correction_frames=correction,
                sync_delay_frames=delay,
            )
            for camera, correction, delay in zip(
                self.cameras,
                correction_values,
                camera_delays,
                strict=True,
            )
        )
        return replace(
            self,
            cameras=cameras,
            audio_sync_delay_ms=0,
            audio_sync_delay_frames=audio_delay,
            sync_method=CAPTURE_TIMESTAMP_SYNC_METHOD,
        )

    def with_camera_frame_correction(
        self,
        camera_id: str,
        correction_frames: int,
    ) -> PhysicalRecordingSetup:
        if camera_id not in {camera.camera_id for camera in self.cameras}:
            raise ValueError(f"Unknown camera timing slot: {camera_id}.")
        return self.with_frame_corrections(
            tuple(
                (
                    camera.camera_id,
                    correction_frames
                    if camera.camera_id == camera_id
                    else camera.sync_correction_frames,
                )
                for camera in self.cameras
            )
        )

    @property
    def frame_corrections(self) -> tuple[tuple[str, int], ...]:
        return tuple((camera.camera_id, camera.sync_correction_frames) for camera in self.cameras)

    @property
    def input_selection(self) -> PhysicalInputSelection:
        return PhysicalInputSelection(
            tuple(camera.input for camera in self.cameras),
            self.microphone,
            next(camera.tile_index for camera in self.cameras if camera.is_director),
        )

    @property
    def director_camera_id(self) -> str:
        return next(camera.camera_id for camera in self.cameras if camera.is_director)

    @property
    def default_camera_id(self) -> str:
        return next(camera.camera_id for camera in self.cameras if camera.is_default)

    @property
    def setup_key(self) -> str:
        """Hash the complete setup without persisting its sensitive device identities."""
        payload = {
            "cameras": [
                {
                    "stable_id": camera.input.device.stable_id,
                    "mode": {
                        "width": camera.input.mode.width,
                        "height": camera.input.mode.height,
                        "fps": camera.input.mode.fps,
                        "format": camera.input.mode.format_name,
                    },
                    "camera_id": camera.camera_id,
                    "label": camera.label,
                    "tile_index": camera.tile_index,
                    "rotation_degrees": camera.rotation_degrees,
                    "mirror_horizontal": camera.mirror_horizontal,
                    "is_director": camera.is_director,
                    "is_default": camera.is_default,
                    "sync_delay_ms": camera.sync_delay_ms,
                    "sync_correction_frames": camera.sync_correction_frames,
                    "sync_delay_frames": camera.sync_delay_frames,
                }
                for camera in self.cameras
            ],
            "microphone": {
                "stable_id": self.microphone.device.stable_id,
                "sample_rate_hz": self.microphone.mode.sample_rate_hz,
                "channels": self.microphone.mode.channels,
                "bits_per_sample": self.microphone.mode.bits_per_sample,
                "sync_delay_ms": self.audio_sync_delay_ms,
                "sync_delay_frames": self.audio_sync_delay_frames,
            },
            "sync_method": self.sync_method,
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @property
    def calibration_compatibility_key(self) -> str:
        """Hash only camera properties that determine direction calibration validity."""
        return self._calibration_compatibility_key(
            version=CALIBRATION_COMPATIBILITY_VERSION,
            use_transport_identity=False,
        )

    @property
    def legacy_calibration_compatibility_key(self) -> str:
        """Reproduce the version-1 digest for exact local-camera compatibility."""
        return self._calibration_compatibility_key(
            version=LEGACY_CALIBRATION_COMPATIBILITY_VERSION,
            use_transport_identity=True,
        )

    @property
    def calibration_compatibilities(self) -> tuple[tuple[int, str], ...]:
        """Offer only profiles learned in the current per-camera view coordinate spaces."""
        return ((CALIBRATION_COMPATIBILITY_VERSION, self.calibration_compatibility_key),)

    def _calibration_compatibility_key(
        self,
        *,
        version: int,
        use_transport_identity: bool,
    ) -> str:
        payload = {
            "compatibility_version": version,
            "cameras": [
                {
                    "stable_id": (
                        camera.input.device.stable_id
                        if use_transport_identity
                        else camera.input.device.calibration_stable_id
                    ),
                    "mode": {
                        "width": camera.input.mode.width,
                        "height": camera.input.mode.height,
                        "fps": camera.input.mode.fps,
                        "format": camera.input.mode.format_name,
                    },
                    "camera_id": camera.camera_id,
                    "label": camera.label,
                    "tile_index": camera.tile_index,
                    "rotation_degrees": camera.rotation_degrees,
                    "mirror_horizontal": camera.mirror_horizontal,
                    "is_director": camera.is_director,
                    "is_default": camera.is_default,
                }
                for camera in self.cameras
            ],
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def manifest_cameras(self) -> list[dict[str, object]]:
        return [camera.manifest_payload() for camera in self.cameras]

    def manifest_audio(self) -> dict[str, object]:
        mode = self.microphone.mode
        return {
            "label": "Selected microphone",
            "synthetic": False,
            "sample_rate_hz": mode.sample_rate_hz,
            "channels": mode.channels,
            "bits_per_sample": mode.bits_per_sample,
            "sync_delay_ms": self.audio_sync_delay_ms,
            "sync_delay_frames": self.audio_sync_delay_frames,
            "sync_method": self.sync_method,
        }


def _normalized_frame_delays(corrections: tuple[int, ...]) -> tuple[tuple[int, ...], int]:
    if not corrections:
        raise ValueError("Timestamp synchronization requires at least one camera correction.")
    if any(
        isinstance(correction, bool)
        or not isinstance(correction, int)
        or not -MAX_CAMERA_SYNC_CORRECTION_FRAMES <= correction <= MAX_CAMERA_SYNC_CORRECTION_FRAMES
        for correction in corrections
    ):
        raise ValueError("Camera timing correction must be within one second.")
    if max(corrections) - min(corrections) > MAX_SYNC_DELAY_MS * SOURCE_SYNC_FPS // 1_000:
        raise ValueError("Camera timing corrections span more than two seconds.")
    baseline = -min(0, *corrections)
    return tuple(correction + baseline for correction in corrections), baseline
