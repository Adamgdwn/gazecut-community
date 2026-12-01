from dataclasses import replace
from pathlib import Path

import pytest
from test_physical import _FixtureInputRouter, _four_camera_selection

from gazecut.media.devices import VideoMode, select_uhd_video_mode
from gazecut.media.physical import (
    build_physical_capacity_check_command,
    build_physical_recording_command,
    source_spec_for_selection,
)
from gazecut.media.preview import DEFAULT_PREVIEW_SPEC, PreviewSpec
from gazecut.media.recording import UHD_FINAL_SPEC, source_encoder_arguments
from gazecut.physical_setup import PhysicalRecordingSetup
from gazecut.session import SessionDataError, final_spec_from_manifest


@pytest.mark.parametrize("encoder", ["h264_nvenc", "h264_qsv"])
@pytest.mark.parametrize("camera_count", [2, 3])
@pytest.mark.parametrize("backend", ["fixture", "directshow"])
def test_4k_capture_and_capacity_check_retain_native_tiles(camera_count, backend, encoder):
    selection = _four_camera_selection()
    selection = replace(
        selection,
        cameras=tuple(
            replace(camera, mode=VideoMode(3840, 2160, 30, codec="mjpeg"))
            for camera in selection.cameras[:camera_count]
        ),
    )
    spec = source_spec_for_selection(selection)
    assert (spec.tile_width, spec.tile_height) == (3840, 2160)
    router = _FixtureInputRouter()
    router.grid_backend_name = backend
    check = build_physical_capacity_check_command(Path("ffmpeg"), selection, encoder, router=router)
    capture = build_physical_recording_command(
        Path("ffmpeg"),
        PhysicalRecordingSetup.from_selection(selection),
        Path("source.mkv"),
        encoder,
        router=router,
    )
    for command in (check, capture):
        graph = command[command.index("-filter_complex") + 1]
        assert f"scale={DEFAULT_PREVIEW_SPEC.width}:{DEFAULT_PREVIEW_SPEC.height}" in graph
        assert graph.count("scale=3840:2160:force_original_aspect_ratio=decrease") == camera_count
        assert encoder.replace("h264", "hevc") in command
        assert command[command.index("-b:v") + 1] == "200M"
        if encoder == "h264_qsv":
            assert command[command.index("-low_power") + 1] == "1"
            assert command[command.index("-preset") + 1] == "veryfast"
        assert "scale=1920:1080" not in graph
    assert "null" in check
    assert "source.mkv" not in check
    assert "source.mkv" in capture


def test_4k_mode_chooses_compressed_thirty_fps_without_inventing_modes():
    mode = VideoMode(3840, 2160, 30, codec="mjpeg")
    assert (
        select_uhd_video_mode(
            [
                VideoMode(3840, 2160, 30, pixel_format="yuyv422"),
                VideoMode(3840, 2160, 60, codec="mjpeg"),
                mode,
            ]
        )
        == mode
    )
    assert select_uhd_video_mode([VideoMode(1920, 1080, 30, codec="mjpeg")]) is None


@pytest.mark.parametrize("encoder", ["h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox"])
def test_large_grid_uses_hevc_but_hd_grid_keeps_h264(encoder):
    assert encoder in source_encoder_arguments(encoder, PreviewSpec(3840, 2160, 30))
    assert encoder.replace("h264", "hevc") in source_encoder_arguments(
        encoder, PreviewSpec(7680, 4320, 30)
    )


def test_qsv_hd_source_keeps_existing_encoder_quality_policy():
    arguments = source_encoder_arguments("h264_qsv", PreviewSpec(3840, 2160, 30))
    assert arguments[arguments.index("-preset") + 1] == "medium"
    assert arguments[arguments.index("-b:v") + 1] == "50M"
    assert "-low_power" not in arguments


def test_recovery_resolution_is_saved_and_legacy_defaults_to_hd():
    assert (
        final_spec_from_manifest(
            {
                "final_video_spec": {
                    "width": 3840,
                    "height": 2160,
                    "fps": 30,
                }
            }
        )
        == UHD_FINAL_SPEC
    )
    assert final_spec_from_manifest({}) == PreviewSpec(1920, 1080, 30)


@pytest.mark.parametrize(
    "value",
    [
        [],
        {"width": 7680, "height": 4320, "fps": 30},
        {"width": True, "height": 2160, "fps": 30},
        {"width": 3840, "height": 2160, "fps": 0},
    ],
)
def test_invalid_saved_output_resolution_fails_explicitly(value):
    with pytest.raises(SessionDataError):
        final_spec_from_manifest({"final_video_spec": value})


def test_desktop_handoff_uses_camera_resolution_and_persists_it(tmp_path, monkeypatch):
    from test_physical_workflow import FakeDirectionObserver, FakePhysicalRecordingSession

    from gazecut.calibration_profiles import AcceptedCalibration
    from gazecut.desktop import build_physical_recording_workflow
    from gazecut.director import CameraCalibration
    from gazecut.media.ffmpeg import FfmpegExecutables
    from gazecut.physical_setup import PhysicalCalibrationQuality
    from gazecut.session import load_manifest
    from gazecut.workflow import SyntheticDemoWorkflow

    selection = _four_camera_selection()
    selection = replace(
        selection,
        cameras=tuple(
            replace(camera, mode=VideoMode(3840, 2160, 30, codec="mjpeg"))
            for camera in selection.cameras[:2]
        ),
    )
    accepted = AcceptedCalibration(
        tuple(CameraCalibration(f"camera_{i}", (0, 0, 1), 14) for i in (1, 2)),
        tuple(PhysicalCalibrationQuality(f"camera_{i}", 16, 16, 1) for i in (1, 2)),
    )
    demo = SyntheticDemoWorkflow(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        ffmpeg_version="test",
        encoder="h264_nvenc",
        output_root=tmp_path,
    )
    workflow = build_physical_recording_workflow(demo, selection, accepted, FakeDirectionObserver())
    assert demo.final_spec == PreviewSpec(1920, 1080, 30)
    assert workflow.final_spec == UHD_FINAL_SPEC
    monkeypatch.setattr("gazecut.workflow.PhysicalRecordingSession", FakePhysicalRecordingSession)
    monkeypatch.setattr(workflow, "_preflight_recording", lambda: None)
    workflow.configure_output(tmp_path, "UHD Test")
    try:
        workflow.start_recording()
        assert final_spec_from_manifest(load_manifest(workflow.current_paths)) == UHD_FINAL_SPEC
    finally:
        workflow.stop_recording()
        workflow.close()


@pytest.mark.parametrize(
    "diagnostic", ["Unknown encoder 'hevc_nvenc'", "Low power mode is unsupported"]
)
def test_unsupported_uhd_encoder_has_actionable_setup_error(diagnostic):
    from test_physical import _snapshot

    from gazecut.media.physical import physical_failure_message

    selection = _four_camera_selection()
    selection = replace(
        selection,
        cameras=tuple(
            replace(camera, mode=VideoMode(3840, 2160, 30, codec="mjpeg"))
            for camera in selection.cameras[:2]
        ),
    )
    snapshot = replace(_snapshot(published_frames=0), stderr_tail=(diagnostic,))
    message = physical_failure_message(snapshot, selection, router=_FixtureInputRouter())
    assert "4K recording" in message
    assert "1080p camera modes" in message
