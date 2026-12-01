from __future__ import annotations

from collections.abc import Callable

import pytest

from gazecut.macos_physical_spike import (
    EXIT_PREREQUISITE_MISSING,
    MacPhysicalSpikeCancelled,
    main,
    prompt_for_physical_selection,
    run_bounded_no_media_check,
)
from gazecut.media.devices import (
    AudioMode,
    DeviceInventory,
    DeviceModeCatalog,
    MediaDevice,
    VideoMode,
)
from gazecut.media.preview import PreviewFrame, PreviewProcessError, PreviewSnapshot


def _inventory(camera_count: int = 6, microphone_count: int = 2) -> DeviceInventory:
    cameras = tuple(
        DeviceModeCatalog(
            MediaDevice(
                "video",
                f"Private Camera {index + 1}",
                "avfoundation",
                backend_identifier=f"macos:fixture:camera:{index}",
                input_reference=f"Private Camera {index + 1}",
            ),
            video_modes=(
                VideoMode(1920, 1080, 30, pixel_format="yuv420p"),
                VideoMode(1280, 720, 30, pixel_format="yuv420p"),
            ),
        )
        for index in range(camera_count)
    )
    microphones = tuple(
        DeviceModeCatalog(
            MediaDevice(
                "audio",
                f"Private Microphone {index + 1}",
                "avfoundation",
                backend_identifier=f"macos:fixture:microphone:{index}",
                input_reference=f"Private Microphone {index + 1}",
            ),
            audio_modes=(AudioMode(2, 32, 48000),),
        )
        for index in range(microphone_count)
    )
    return DeviceInventory(cameras, microphones, selected_h264_encoder="libx264")


def _reader(*responses: str) -> Callable[[str], str]:
    pending = iter(responses)
    return lambda _prompt: next(pending)


def test_physical_spike_selection_keeps_uncapped_inventory_and_four_camera_grid() -> None:
    output: list[str] = []

    selection = prompt_for_physical_selection(
        _inventory(),
        read=_reader("1,3,5,6", "2"),
        write=output.append,
    )

    assert [camera.device.display_label for camera in selection.cameras] == [
        "Private Camera 1",
        "Private Camera 3",
        "Private Camera 5",
        "Private Camera 6",
    ]
    assert all(
        (camera.mode.width, camera.mode.height) == (1280, 720) for camera in selection.cameras
    )
    assert selection.microphone.device.display_label == "Private Microphone 2"
    assert any("6 discovered" in line for line in output)


def test_physical_spike_cli_requires_explicit_access_confirmation(capsys) -> None:
    status = main([])

    assert status == EXIT_PREREQUISITE_MISSING
    assert "Physical Mac access remains disabled" in capsys.readouterr().err


def test_physical_spike_cli_rejects_non_target_host_before_discovery(
    capsys,
    monkeypatch,
) -> None:
    monkeypatch.setattr("gazecut.macos_physical_spike.platform.machine", lambda: "x86_64")

    status = main(["--confirm-physical-device-access"])

    assert status == EXIT_PREREQUISITE_MISSING
    assert "requires an Apple Silicon macOS host" in capsys.readouterr().err


def test_physical_spike_selection_retries_invalid_or_duplicate_ordinals() -> None:
    output: list[str] = []

    selection = prompt_for_physical_selection(
        _inventory(camera_count=3, microphone_count=1),
        read=_reader("1,1", "1,4", "1,2,3", "9", "1"),
        write=output.append,
    )

    assert len(selection.cameras) == 3
    assert selection.microphone.device.display_label == "Private Microphone 1"
    assert (
        output.count("Choose one through four unique camera numbers from the displayed inventory.")
        == 2
    )
    assert "Choose one microphone number from the displayed inventory." in output


def test_physical_spike_selection_treats_closed_input_as_safe_cancellation() -> None:
    def closed_input(_prompt: str) -> str:
        raise EOFError

    with pytest.raises(MacPhysicalSpikeCancelled):
        prompt_for_physical_selection(_inventory(), read=closed_input, write=lambda _line: None)


class _FakeClock:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _FakeFrames:
    def __init__(self, session: _FakeSession, clock: _FakeClock) -> None:
        self.session = session
        self.clock = clock

    def wait_for_frame(self, timeout_seconds: float) -> PreviewFrame | None:
        if not self.session.produce_frames:
            self.clock.advance(timeout_seconds)
            return None
        self.clock.advance(min(timeout_seconds, 0.1))
        self.session.published_frames += 1
        return PreviewFrame(self.session.published_frames - 1, self.clock(), b"")


class _FakeSession:
    def __init__(
        self,
        clock: _FakeClock,
        *,
        produce_frames: bool = True,
        stop_error: str | None = None,
    ) -> None:
        self.frames = _FakeFrames(self, clock)
        self.produce_frames = produce_frames
        self.stop_error = stop_error
        self.running = False
        self.published_frames = 0
        self.microphone_level_dbfs = -30.0 if produce_frames else None
        self.microphone_peak_dbfs = -12.0 if produce_frames else None
        self.stop_calls = 0

    @property
    def is_running(self) -> bool:
        return self.running

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.running = False
        if self.stop_error is not None:
            raise PreviewProcessError(self.stop_error)

    def snapshot(self) -> PreviewSnapshot:
        return PreviewSnapshot(
            running=self.running,
            process_id=123 if self.running else None,
            published_frames=self.published_frames,
            replaced_frames=0,
            slot_depth=0,
            reader_alive=self.running,
            stderr_reader_alive=self.running,
            frame_observer_alive=False,
            last_returncode=None if self.running else 0,
            error=None,
            stderr_tail=(),
        )


def test_bounded_no_media_check_passes_cadence_meter_and_cleanup() -> None:
    clock = _FakeClock()
    session = _FakeSession(clock)
    levels: list[tuple[float | None, float | None]] = []

    assessment, snapshot = run_bounded_no_media_check(
        session,  # type: ignore[arg-type]
        duration_seconds=2,
        first_frame_timeout_seconds=1,
        meter_refresh_seconds=0.5,
        clock=clock,
        progress=lambda current, peak: levels.append((current, peak)),
    )

    assert assessment.passed
    assert 8.0 <= assessment.average_fps <= 12.0
    assert assessment.microphone_peak_dbfs == -12.0
    assert assessment.cleanup_confirmed
    assert snapshot.last_returncode == 0
    assert levels
    assert session.stop_calls == 1


def test_bounded_no_media_check_reports_first_frame_failure_and_still_cleans_up() -> None:
    clock = _FakeClock()
    session = _FakeSession(clock, produce_frames=False)

    assessment, _snapshot = run_bounded_no_media_check(
        session,  # type: ignore[arg-type]
        duration_seconds=2,
        first_frame_timeout_seconds=1,
        clock=clock,
    )

    assert not assessment.passed
    assert "no complete preview frames" in assessment.issues[0]
    assert assessment.cleanup_confirmed
    assert session.stop_calls == 1


def test_bounded_no_media_check_turns_cleanup_exception_into_failed_evidence() -> None:
    clock = _FakeClock()
    session = _FakeSession(clock, stop_error="fixture worker did not stop")

    assessment, _snapshot = run_bounded_no_media_check(
        session,  # type: ignore[arg-type]
        duration_seconds=1,
        first_frame_timeout_seconds=1,
        clock=clock,
    )

    assert not assessment.passed
    assert not assessment.cleanup_confirmed
    assert assessment.issues[-1] == "Preview cleanup failed. fixture worker did not stop"
    assert session.stop_calls == 1
