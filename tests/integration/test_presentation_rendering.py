from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

if os.name != "nt" and sys.platform != "darwin":
    pytest.skip("Windows/macOS native FFmpeg integration contract", allow_module_level=True)

from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg, probe_ffmpeg
from gazecut.media.physical import build_physical_recording_command
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import probe_media, validate_source_master
from gazecut.media.renderer import RenderError, render_session
from gazecut.media.screen_capture import ScreenCaptureSource
from gazecut.physical_setup import PhysicalRecordingSetup
from gazecut.presentation import (
    LAYOUT_BOTTOM_RIGHT,
    PRESENTATION_PROGRAM_SPEC,
    ProgramView,
    ProgramViewEvent,
)
from gazecut.session import (
    PauseInterval,
    SessionState,
    SwitchEvent,
    create_session,
    load_manifest,
    update_manifest,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.integration


class _LavfiCaptureRouter:
    grid_backend_name = "fixture"

    def validate_selection(self, selection: PhysicalInputSelection) -> None:
        assert len(selection.cameras) == 4

    def input_arguments(self, source, *, purpose) -> tuple[str, ...]:
        del purpose
        if isinstance(source, MicrophoneInput):
            return (
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=2",
            )
        frequency = 1 + int(source.device.backend_identifier.removeprefix("camera-"))
        return (
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=640x360:rate=30:duration=2:alpha={frequency * 40}",
        )

    def begin_recording_capture(self, selection, ffmpeg) -> None:
        del selection, ffmpeg

    def end_recording_capture(self, selection) -> None:
        del selection


class _LavfiScreenBackend:
    name = "fixture-screen"

    def input_arguments(self, source, *, fps) -> tuple[str, ...]:
        del source
        return (
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size=800x600:rate={fps}:duration=2,setpts=PTS+1786210000/TB",
        )

    def redact_diagnostic(self, value, source):
        return value.replace(source.platform_reference, source.label)

    def failure_message(self, diagnostic, source):
        del diagnostic, source
        return "Synthetic screen capture failed."

    def end_recording_input(self) -> None:
        return

    def close(self) -> None:
        return


def test_fixture_presentation_capture_writes_ordered_two_video_stream_master(tmp_path) -> None:
    executables = _pinned_executables_or_skip()
    doctor = probe_ffmpeg(executables)
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    source_spec = PreviewSpec(width=640, height=360, fps=30)
    screen_spec = PreviewSpec(width=640, height=360, fps=30)
    preview_spec = PreviewSpec(width=320, height=180, fps=10)
    selection = _fixture_selection()
    setup = PhysicalRecordingSetup.from_selection(selection)
    source_master = tmp_path / "presentation_source.mkv"
    screen_source = ScreenCaptureSource(1, 0, 0, 800, 600, True, "fixture-private")
    command = build_physical_recording_command(
        executables.ffmpeg,
        setup,
        source_master,
        encoder,
        preview_spec=preview_spec,
        source_spec=source_spec,
        router=_LavfiCaptureRouter(),
        screen_capture_source=screen_source,
        screen_capture_backend=_LavfiScreenBackend(),
        screen_spec=screen_spec,
    )

    capture = subprocess.run(command, capture_output=True, timeout=30, check=False)

    assert capture.returncode == 0, capture.stderr.decode(errors="replace")[-1000:]
    assert len(capture.stdout) // preview_spec.frame_size >= 15
    info = probe_media(executables.ffprobe, source_master)
    validate_source_master(
        info,
        width=source_spec.width,
        height=source_spec.height,
        screen_dimensions=(screen_spec.width, screen_spec.height),
    )
    assert [(stream.width, stream.height) for stream in info.video_streams] == [
        (640, 360),
        (640, 360),
    ]


def test_fixture_presentation_renders_switches_pauses_and_retries(tmp_path) -> None:
    executables = _pinned_executables_or_skip()
    doctor = probe_ffmpeg(executables)
    encoder = doctor.capabilities.selected_h264_encoder
    assert encoder is not None
    source_spec = PreviewSpec(width=640, height=360, fps=30)
    paths = create_session(
        tmp_path,
        ffmpeg_version=doctor.ffmpeg_version,
        encoder=encoder,
        source_spec=source_spec,
        preview_spec=source_spec,
        now=datetime(2026, 8, 7, 12, 0, tzinfo=UTC),
        session_id="presentation123456",
    )
    _create_fixture_source(executables.ffmpeg, paths.source_master)
    update_manifest(paths, state=SessionState.SOURCE_COMPLETE)
    source_info = probe_media(executables.ffprobe, paths.source_master)
    source_hash = _sha256(paths.source_master)
    camera_events = [
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(800, "camera_2", "automatic"),
        SwitchEvent(2_000, "camera_3", "manual"),
        SwitchEvent(3_000, "camera_4", "automatic"),
    ]
    program_events = (
        ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
        ProgramViewEvent(1_800, ProgramView.FULL_CAMERA),
        ProgramViewEvent(2_800, ProgramView.SCREEN_WITH_CAMERA),
    )
    pauses = (PauseInterval(1_000, 1_500),)

    with pytest.raises(RenderError):
        render_session(
            replace(executables, ffmpeg=tmp_path / "missing-ffmpeg.exe"),
            paths,
            camera_events,
            source_info,
            pause_intervals=pauses,
            encoder=encoder,
            source_spec=source_spec,
            final_spec=PRESENTATION_PROGRAM_SPEC,
            presentation_layout=LAYOUT_BOTTOM_RIGHT,
            program_view_events=program_events,
        )

    failed_manifest = load_manifest(paths)
    assert failed_manifest["state"] == SessionState.RECOVERABLE.value
    assert failed_manifest["program_view_events"] == [
        {"at_ms": 0, "view": "screen-with-camera"},
        {"at_ms": 1_800, "view": "full-camera"},
        {"at_ms": 2_800, "view": "screen-with-camera"},
    ]
    assert "display" not in json.dumps(failed_manifest).casefold()
    assert "monitor" not in json.dumps(failed_manifest).casefold()
    assert _sha256(paths.source_master) == source_hash

    rendered = render_session(
        executables,
        paths,
        camera_events,
        source_info,
        pause_intervals=pauses,
        encoder=encoder,
        source_spec=source_spec,
        final_spec=PRESENTATION_PROGRAM_SPEC,
    )
    final_info = probe_media(executables.ffprobe, rendered.output_path)
    geometry = LAYOUT_BOTTOM_RIGHT.geometry(PRESENTATION_PROGRAM_SPEC)
    screen_colour = (51, 102, 153)

    assert final_info.duration_seconds == pytest.approx(
        source_info.duration_seconds - 0.5,
        abs=0.25,
    )
    assert (final_info.video_width, final_info.video_height) == (1920, 1080)
    assert (geometry.width, geometry.height) == (288, 288)
    # This point was covered by the old 384-pixel-wide frame.
    assert (
        _colour_distance(
            _sample_average(executables.ffmpeg, rendered.output_path, 0.5, 1540, 896),
            screen_colour,
        )
        < 18
    )
    assert (
        _colour_distance(
            _sample_average(executables.ffmpeg, rendered.output_path, 0.5, 960, 540),
            screen_colour,
        )
        < 18
    )
    assert (
        _colour_distance(
            _sample_average(
                executables.ffmpeg,
                rendered.output_path,
                0.5,
                geometry.x + geometry.width // 2,
                geometry.y + geometry.height // 2,
            ),
            screen_colour,
        )
        > 25
    )
    assert (
        _colour_distance(
            _sample_average(executables.ffmpeg, rendered.output_path, 1.7, 960, 540),
            screen_colour,
        )
        > 25
    )
    assert (
        _colour_distance(
            _sample_average(executables.ffmpeg, rendered.output_path, 2.7, 960, 540),
            screen_colour,
        )
        < 18
    )
    assert paths.program_view_commands.read_text(encoding="utf-8").splitlines() == [
        "0.000 [enter] streamselect@program map 0;",
        "1.300 [enter] streamselect@program map 1;",
        "2.300 [enter] streamselect@program map 0;",
    ]
    assert load_manifest(paths)["state"] == SessionState.COMPLETE.value
    assert _sha256(paths.source_master) == source_hash


def _create_fixture_source(ffmpeg: Path, output: Path) -> None:
    subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x336699:size=640x360:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=4",
            "-map",
            "0:v:0",
            "-map",
            "1:v:0",
            "-map",
            "2:a:0",
            "-c:v",
            "ffv1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(output),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )


def _sample_average(
    ffmpeg: Path,
    media_path: Path,
    at_seconds: float,
    x: int,
    y: int,
) -> tuple[float, float, float]:
    result = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{at_seconds:.3f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            "-vf",
            f"crop=12:12:{x - 6}:{y - 6},format=rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    pixels = tuple(zip(result.stdout[0::3], result.stdout[1::3], result.stdout[2::3], strict=True))
    assert pixels
    return tuple(sum(pixel[channel] for pixel in pixels) / len(pixels) for channel in range(3))


def _colour_distance(
    observed: tuple[float, float, float],
    expected: tuple[int, int, int],
) -> float:
    return sum(abs(actual - target) for actual, target in zip(observed, expected, strict=True))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fixture_selection() -> PhysicalInputSelection:
    cameras = tuple(
        CameraInput(
            MediaDevice(
                "video",
                f"Camera {index}",
                "fixture",
                f"camera-{index}",
                f"camera-{index}",
            ),
            VideoMode(640, 360, 30, pixel_format="yuv420p"),
        )
        for index in range(1, 5)
    )
    microphone = MicrophoneInput(
        MediaDevice("audio", "Microphone", "fixture", "microphone", "microphone"),
        AudioMode(2, 16, 48_000),
    )
    return PhysicalInputSelection(cameras, microphone)


def _pinned_executables_or_skip():
    try:
        return locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    except FfmpegNotFoundError:
        pytest.skip("install the paired native FFmpeg tools for this platform")
