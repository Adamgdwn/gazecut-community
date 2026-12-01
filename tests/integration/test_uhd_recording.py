"""Opt-in native NVIDIA/Linux and Intel/Windows UHD recovery acceptance.

Run one worker under an external five-minute timeout with GAZECUT_TEST_UHD=1.
Only generated patterns and tones are captured. No physical devices are opened.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import sys
from dataclasses import replace

import numpy as np
import pytest

from gazecut.director import CameraCalibration
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegExecutables, locate_ffmpeg
from gazecut.media.physical import build_physical_recording_command
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import probe_media, validate_source_master
from gazecut.media.screen_capture import ScreenCaptureSource
from gazecut.physical_setup import PhysicalCalibrationQuality, PhysicalRecordingSetup
from gazecut.presentation import (
    LAYOUT_TOP_RIGHT,
    ProgramView,
    ProgramViewEvent,
    presentation_manifest_payload,
    program_view_events_payload,
)
from gazecut.recovery import recover_and_render, scan_recoverable_sessions
from gazecut.session import (
    SessionState,
    SwitchEvent,
    create_session,
    load_manifest,
    update_manifest,
    write_timeline,
)
from gazecut.workflow import PhysicalRecordingWorkflow, SyntheticDemoWorkflow

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("GAZECUT_TEST_UHD") != "1",
        reason="Opt-in native NVIDIA/Linux or Intel/Windows UHD acceptance",
    ),
]


class PatternRouter:
    grid_backend_name = "directshow" if os.name == "nt" else "fixture"

    def validate_selection(self, selection):
        assert len(selection.cameras) in (2, 3)

    def input_arguments(self, source, *, purpose):
        if source.device.kind == "audio":
            pattern = "sine=frequency=880:sample_rate=48000"
        elif source.device.backend_identifier == "1":
            # Alternating single-pixel columns disappear in a 1080p downscale.
            pattern = (
                "color=black:size=3840x2160:rate=30,"
                "drawgrid=width=2:height=2160:thickness=1:color=white"
            )
        else:
            color = "red" if source.device.backend_identifier == "2" else "blue"
            pattern = f"color={color}:size=3840x2160:rate=30"
        return ("-f", "lavfi", "-i", pattern)


class PatternScreen:
    name = "fixture"

    def input_arguments(self, source, *, fps):
        return ("-f", "lavfi", "-i", f"color=yellow:size={source.width}x{source.height}:rate={fps}")


def _selection(count):
    return PhysicalInputSelection(
        tuple(
            CameraInput(
                MediaDevice(
                    "video",
                    f"Camera {i}",
                    "avfoundation"
                    if sys.platform == "darwin"
                    else "directshow"
                    if os.name == "nt"
                    else "fixture",
                    str(i),
                    f"fixture:{i}",
                ),
                VideoMode(3840, 2160, 30, codec="mjpeg"),
            )
            for i in range(1, count + 1)
        ),
        MicrophoneInput(
            MediaDevice("audio", "Tone", "fixture", "tone", "fixture:tone"), AudioMode(2, 16, 48000)
        ),
    )


@pytest.mark.parametrize(
    ("count", "presentation", "paused", "hd_screen"),
    [
        (2, False, False, False),
        (2, False, True, False),
        (3, False, True, False),
        (3, True, True, False),
        (2, True, False, False),
        (3, True, True, True),
    ],
)
def test_native_uhd_source_pixels_cuts_pause_and_recovery(
    tmp_path,
    count,
    presentation,
    paused,
    hd_screen,
):
    native = locate_ffmpeg()
    if sys.platform == "darwin" and count != 2:
        pytest.skip("This Mac acceptance covers the compact two-camera UHD layout.")
    encoder = (
        "h264_videotoolbox"
        if sys.platform == "darwin"
        else "h264_qsv"
        if os.name == "nt"
        else "h264_nvenc"
    )
    executables = native
    if os.name != "nt":
        wrapper = tmp_path / "bounded-ffmpeg"
        wrapper.write_text(
            "#!/bin/sh\nexec "
            + shlex.quote(str(native.ffmpeg))
            + ' -threads 1 -filter_threads 1 -filter_complex_threads 1 "$@"\n'
        )
        wrapper.chmod(0o700)
        executables = FfmpegExecutables(wrapper, native.ffprobe, "bounded-native-test")
    setup = replace(PhysicalRecordingSetup.from_selection(_selection(count)), sync_method=None)
    workflow = PhysicalRecordingWorkflow(
        executables,
        ffmpeg_version="native UHD acceptance",
        encoder=encoder,
        setup=setup,
        calibrations=tuple(
            CameraCalibration(f"camera_{i}", (0, 0, 1), 14) for i in range(1, count + 1)
        ),
        calibration_quality=tuple(
            PhysicalCalibrationQuality(f"camera_{i}", 16, 16, 1) for i in range(1, count + 1)
        ),
        output_root=tmp_path,
    )
    paths = create_session(
        tmp_path,
        ffmpeg_version="test",
        encoder=encoder,
        source_spec=workflow.source_spec,
        preview_spec=workflow.preview_spec,
        final_spec=workflow.final_spec,
    )
    screen_spec = PreviewSpec(1920, 1080, 30) if hd_screen else workflow.final_spec
    screen = (
        ScreenCaptureSource(1, 0, 0, screen_spec.width, screen_spec.height, True, "fixture")
        if presentation
        else None
    )
    command = list(
        build_physical_recording_command(
            executables.ffmpeg,
            setup,
            paths.source_master,
            encoder,
            router=PatternRouter(),
            screen_capture_source=screen,
            screen_capture_backend=PatternScreen() if presentation else None,
            screen_spec=screen_spec,
        )
    )
    # Both outputs need a bound because the generated inputs are deliberately continuous.
    for output in (str(paths.source_master), "pipe:1"):
        index = command.index(output)
        command[index:index] = ["-t", "1.4"]
    print(f"Capturing {count} UHD patterns, presentation={presentation}", flush=True)
    with paths.capture_log.open("wb") as log:
        result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=log, timeout=60)
    assert result.returncode == 0, paths.capture_log.read_text()
    source = probe_media(executables.ffprobe, paths.source_master)
    validate_source_master(
        source,
        width=workflow.source_spec.width,
        height=workflow.source_spec.height,
        screen_dimensions=(screen_spec.width, screen_spec.height) if presentation else None,
    )
    assert source.video_codec == "hevc"
    source_digest = hashlib.sha256(paths.source_master.read_bytes()).hexdigest()
    events = [SwitchEvent(0, "camera_1", "session_start"), SwitchEvent(400, "camera_2", "manual")]
    if count == 3:
        events.append(SwitchEvent(900, "camera_3", "manual"))
    write_timeline(paths, events)
    extra = {}
    if presentation:
        extra = {
            "presentation": presentation_manifest_payload(LAYOUT_TOP_RIGHT),
            "program_view_events": program_view_events_payload(
                (
                    ProgramViewEvent(0, ProgramView.FULL_CAMERA),
                    ProgramViewEvent(400, ProgramView.SCREEN_WITH_CAMERA),
                    ProgramViewEvent(900, ProgramView.FULL_CAMERA),
                )
            ),
        }
        if hd_screen:
            extra["screen_source_spec"] = {"width": 1920, "height": 1080, "fps": 30}
    update_manifest(
        paths,
        state=SessionState.RENDERING,
        source_kind="physical",
        pause_intervals=[{"start_ms": 600, "end_ms": 700}] if paused else [],
        **extra,
    )
    # Recovery starts from a fresh workflow whose default output is only 1080p.
    scan = scan_recoverable_sessions((tmp_path,), executables)
    assert not scan.issues
    assert len(scan.candidates) == 1
    recovery = SyntheticDemoWorkflow(
        executables, ffmpeg_version="test", encoder=encoder, output_root=tmp_path
    )
    print("Rendering through recovery with cut and pause timelines", flush=True)
    completed = recover_and_render(recovery, scan.candidates[0])
    final = probe_media(executables.ffprobe, completed.render.output_path)
    assert (final.video_width, final.video_height, final.video_codec) == (3840, 2160, "h264")
    assert abs(final.duration_seconds - (source.duration_seconds - (0.1 if paused else 0))) < 0.15
    assert hashlib.sha256(paths.source_master.read_bytes()).hexdigest() == source_digest
    assert load_manifest(paths)["state"] == "complete"
    # Decode a small crop from the first shot to prove real retained spatial detail.
    pixels = subprocess.run(
        [
            str(executables.ffmpeg),
            "-v",
            "error",
            "-ss",
            "0.1",
            "-i",
            str(completed.render.output_path),
            "-vf",
            "crop=64:2:1000:100",
            "-frames:v",
            "1",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    row = np.frombuffer(pixels, dtype=np.uint8).reshape(2, 64)[0].astype(float)
    assert np.abs(np.diff(row)).mean() > 100, "Native single-pixel detail was downscaled away"
    assert not paths.partial_output.exists()

    # Verify the camera cut, and the presentation scene when enabled, using pixels.
    checks = [(0.5, "yellow" if presentation else "red")]
    if count == 3:
        checks.append((1.0, "blue"))
    for at_seconds, color in checks:
        pixels = subprocess.run(
            [
                str(executables.ffmpeg),
                "-v",
                "error",
                "-ss",
                str(at_seconds),
                "-i",
                str(completed.render.output_path),
                "-vf",
                "crop=16:2:1000:1000",
                "-frames:v",
                "1",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "-",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
        r, g, b = np.frombuffer(pixels, dtype=np.uint8).reshape(-1, 3).mean(axis=0)
        if color == "red":
            assert r > 180 and g < 50 and b < 50
        elif color == "yellow":
            assert r > 180 and g > 180 and b < 50
        else:
            assert b > 180 and r < 50 and g < 50
