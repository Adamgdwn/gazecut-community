from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from gazecut.calibration_workflow import (
    MAXIMUM_COLLECTION_MS,
    CalibrationCoordinator,
    CalibrationPhase,
    build_physical_calibration,
    director_tile_rgb,
)
from gazecut.director import DirectionSample
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewFrame, PreviewSpec
from gazecut.media.windows_media import DirectShowDevice


class FakeDirectionObserver:
    def __init__(self, _camera_count: int | None = None) -> None:
        self.direction = _direction(0)
        self.face_detected = True
        self.reset_calls = 0
        self.close_calls = 0
        self.observed_at_ms: list[int] = []
        self.observed_camera_indices: list[int] = []

    def observe_rgb_frame(self, rgb_frame, at_ms: int) -> DirectionSample:
        assert isinstance(rgb_frame, np.ndarray)
        self.observed_at_ms.append(at_ms)
        return DirectionSample(
            at_ms=at_ms,
            face_detected=self.face_detected,
            direction_vector=self.direction if self.face_detected else None,
        )

    def observe_camera_rgb_frame(self, camera_index, rgb_frame, at_ms: int) -> DirectionSample:
        self.observed_camera_indices.append(camera_index)
        return self.observe_rgb_frame(rgb_frame, at_ms)

    def observe_camera_rgb_frames(self, rgb_frames, at_ms: int):
        return tuple(
            self.observe_camera_rgb_frame(index, frame, at_ms)
            for index, frame in enumerate(rgb_frames)
        )

    def reset_smoothing(self, _camera_index=None) -> None:
        self.reset_calls += 1

    def set_smoothing_alpha(self, smoothing_alpha: float) -> None:
        self.smoothing_alpha = smoothing_alpha
        self.reset_smoothing()

    def begin_timeline(self) -> None:
        return

    def close(self) -> None:
        self.close_calls += 1


def test_build_physical_calibration_threads_the_shared_input_router(monkeypatch) -> None:
    sentinel_router = object()
    captured: dict[str, object] = {}

    class FakePreviewSession:
        def __init__(self, _executables, _selection, *, router=None, **_kwargs) -> None:
            captured["router"] = router

    monkeypatch.setattr(
        "gazecut.calibration_workflow.build_physical_observer",
        FakeDirectionObserver,
    )
    monkeypatch.setattr(
        "gazecut.calibration_workflow.PhysicalPreviewSession",
        FakePreviewSession,
    )
    selection = PhysicalInputSelection(
        (
            CameraInput(
                DirectShowDevice("video", "Front Camera", "@front", 0),
                VideoMode(1280, 720, 30, codec="mjpeg"),
            ),
        ),
        MicrophoneInput(
            DirectShowDevice("audio", "Desk Microphone", "@mic", 0),
            AudioMode(2, 16, 48000),
        ),
    )

    bundle = build_physical_calibration(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        selection,
        router=sentinel_router,
    )

    assert captured["router"] is sentinel_router
    bundle.coordinator.close()


def test_director_tile_is_cropped_and_converted_from_bgr_to_rgb() -> None:
    spec = PreviewSpec(width=4, height=2, fps=10)
    frame = PreviewFrame(
        sequence=0,
        captured_at_monotonic=0,
        data=bytes(
            [
                1,
                2,
                3,
                4,
                5,
                6,
                10,
                20,
                30,
                40,
                50,
                60,
                7,
                8,
                9,
                10,
                11,
                12,
                70,
                80,
                90,
                100,
                110,
                120,
            ]
        ),
    )

    tile = director_tile_rgb(frame, spec, 1)

    assert tile.shape == (1, 2, 3)
    assert tile.tolist() == [[[30, 20, 10], [60, 50, 40]]]
    assert tile.flags.c_contiguous


def test_sequential_calibration_builds_live_director_ready_profile() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)

    coordinator.start_current_target()
    _feed(coordinator, spec, 0, 30)

    first_status = coordinator.status()
    assert first_status.phase is CalibrationPhase.READY
    assert first_status.current_camera_id == "camera_2"
    assert first_status.targets[0].complete

    observer.direction = _direction(30)
    coordinator.start_current_target()
    _feed(coordinator, spec, 31, 61)

    completed = coordinator.status()
    assert completed.phase is CalibrationPhase.COMPLETE
    assert completed.director_ready
    assert len(completed.calibrations) == 2
    assert all(target.complete for target in completed.targets)
    assert observer.observed_at_ms == sorted(observer.observed_at_ms)
    assert observer.reset_calls >= 2


def test_no_face_failure_can_retry_without_retaining_failed_samples() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)
    observer.face_detected = False

    coordinator.start_current_target()
    _feed(coordinator, spec, 0, MAXIMUM_COLLECTION_MS // 100 + 10)

    failed = coordinator.status()
    assert failed.phase is CalibrationPhase.FAILED
    assert "0 valid samples" in (failed.error_message or "")
    assert not failed.targets[0].complete

    observer.face_detected = True
    coordinator.retry_current_target()
    retry_start = MAXIMUM_COLLECTION_MS // 100 + 11
    _feed(coordinator, spec, retry_start, retry_start + 30)

    retried = coordinator.status()
    assert retried.phase is CalibrationPhase.READY
    assert retried.current_camera_id == "camera_2"
    assert retried.targets[0].complete


def test_calibration_extends_collection_for_intermittent_face_detection() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)

    coordinator.start_current_target()
    for sequence in range(0, 31):
        observer.face_detected = sequence % 3 == 0
        _feed(coordinator, spec, sequence, sequence)

    collecting = coordinator.status()
    assert collecting.phase is CalibrationPhase.COLLECTING
    assert collecting.current_valid_samples < 12

    for sequence in range(31, 61):
        observer.face_detected = sequence % 3 == 0
        _feed(coordinator, spec, sequence, sequence)
        if coordinator.status().phase is CalibrationPhase.READY:
            break

    extended = coordinator.status()
    assert extended.phase is CalibrationPhase.READY
    assert extended.current_camera_id == "camera_2"
    assert extended.targets[0].complete


def test_calibration_uses_sparse_stable_evidence_at_the_collection_deadline() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)
    detected_sequences = {15, 22, 29, 36, 43, 50, 57, 64}

    coordinator.start_current_target()
    for sequence in range(0, MAXIMUM_COLLECTION_MS // 100 + 12):
        observer.face_detected = sequence in detected_sequences
        _feed(coordinator, spec, sequence, sequence)
        if coordinator.status().phase is CalibrationPhase.READY:
            break

    completed_target = coordinator.status()
    assert completed_target.phase is CalibrationPhase.READY
    assert completed_target.current_camera_id == "camera_2"
    assert completed_target.targets[0].complete
    assert completed_target.targets[0].valid_sample_count == 8


def test_camera_local_targets_do_not_need_cross_camera_direction_separation() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)

    coordinator.start_current_target()
    _feed(coordinator, spec, 0, 30)
    observer.direction = _direction(2)
    coordinator.start_current_target()
    _feed(coordinator, spec, 31, 61)

    completed = coordinator.status()
    assert completed.phase is CalibrationPhase.COMPLETE
    assert completed.director_ready
    assert all(target.complete for target in completed.targets)


def test_three_camera_local_calibration_keeps_each_completed_target() -> None:
    observer = FakeDirectionObserver()
    spec = PreviewSpec(width=4, height=2, fps=10)
    coordinator = CalibrationCoordinator(
        camera_count=3,
        observer=observer,
        preview_spec=spec,
    )

    coordinator.start_current_target()
    _feed(coordinator, spec, 0, 30)
    observer.direction = _direction(2)
    coordinator.start_current_target()
    _feed(coordinator, spec, 31, 61)
    observer.direction = _direction(30)
    coordinator.start_current_target()
    _feed(coordinator, spec, 62, 92)

    completed = coordinator.status()
    assert completed.phase is CalibrationPhase.COMPLETE
    assert completed.current_camera_id == "camera_3"
    assert all(target.complete for target in completed.targets)
    assert set(observer.observed_camera_indices[:31]) == {0}
    assert set(observer.observed_camera_indices[31:62]) == {1}
    assert set(observer.observed_camera_indices[62:]) == {2}


def test_restart_clears_targets_and_close_is_idempotent() -> None:
    observer = FakeDirectionObserver()
    coordinator, spec = _coordinator(observer)
    coordinator.start_current_target()
    _feed(coordinator, spec, 0, 30)

    coordinator.restart()
    restarted = coordinator.status()
    assert restarted.phase is CalibrationPhase.READY
    assert restarted.current_camera_id == "camera_1"
    assert not any(target.complete for target in restarted.targets)

    coordinator.close()
    coordinator.close()
    assert observer.close_calls == 1


def _coordinator(
    observer: FakeDirectionObserver,
) -> tuple[CalibrationCoordinator, PreviewSpec]:
    spec = PreviewSpec(width=4, height=2, fps=10)
    return (
        CalibrationCoordinator(
            camera_count=2,
            observer=observer,
            preview_spec=spec,
        ),
        spec,
    )


def _feed(
    coordinator: CalibrationCoordinator,
    spec: PreviewSpec,
    first_sequence: int,
    last_sequence: int,
) -> None:
    for sequence in range(first_sequence, last_sequence + 1):
        coordinator.observe_frame(
            PreviewFrame(
                sequence=sequence,
                captured_at_monotonic=sequence / spec.fps,
                data=bytes(spec.frame_size),
            )
        )


def _direction(yaw_degrees: float) -> tuple[float, float, float]:
    radians = math.radians(yaw_degrees)
    return (math.sin(radians), 0.0, math.cos(radians))
