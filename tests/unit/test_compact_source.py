from dataclasses import replace
from pathlib import Path

import pytest

from gazecut.media.backend import MediaInputRouter
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.macos_media import MacMediaBackend
from gazecut.media.physical import (
    build_physical_capacity_check_command,
    build_physical_recording_command,
    source_spec_for_selection,
)
from gazecut.media.preview import PreviewSpec, SourceGridSpec
from gazecut.media.recording import h264_encoder_arguments, source_encoder_arguments
from gazecut.media.renderer import tile_coordinates
from gazecut.physical_setup import PhysicalRecordingSetup
from gazecut.session import (
    SessionDataError,
    create_session,
    load_manifest,
    source_spec_from_manifest,
    update_manifest,
)


def _selection(count=2, backend="avfoundation"):
    return PhysicalInputSelection(
        cameras=tuple(
            CameraInput(
                MediaDevice("video", f"Camera {i}", backend, f"fixture:{i}", f"Camera {i}"),
                VideoMode(3840, 2160, 30, pixel_format="yuv420p"),
            )
            for i in range(count)
        ),
        microphone=MicrophoneInput(
            MediaDevice("audio", "Microphone", backend, "fixture:audio", "Microphone"),
            AudioMode(2, 16, 48000),
        ),
    )


@pytest.mark.parametrize("backend", ["avfoundation", "directshow"])
@pytest.mark.parametrize("count", [1, 2])
def test_native_uhd_source_preserves_native_tiles_without_unused_slots(count, backend):
    spec = source_spec_for_selection(_selection(count, backend))
    assert (spec.width, spec.height, spec.fps) == (3840 * count, 2160, 30)
    assert (spec.tile_width, spec.tile_height) == (3840, 2160)
    assert (spec.grid_columns, spec.grid_rows) == (count, 1)
    assert tile_coordinates(f"camera_{count}", spec) == (3840 * (count - 1), 0)
    with pytest.raises(ValueError, match="Unknown camera"):
        tile_coordinates(f"camera_{count + 1}", spec)


@pytest.mark.parametrize("backend,count", [("directshow", 3), ("v4l2", 2), ("avfoundation", 3)])
def test_other_uhd_sources_keep_legacy_geometry(backend, count):
    assert source_spec_for_selection(_selection(count, backend)) == PreviewSpec(7680, 4320, 30)


def test_mac_hd_source_keeps_legacy_geometry():
    selection = _selection()
    selection = replace(
        selection,
        cameras=tuple(
            replace(camera, mode=VideoMode(1920, 1080, 30, pixel_format="yuv420p"))
            for camera in selection.cameras
        ),
    )
    assert source_spec_for_selection(selection) == PreviewSpec(3840, 2160, 30)


@pytest.mark.parametrize("count", [1, 2])
def test_windows_check_and_recording_use_the_same_compact_native_tiles(count, tmp_path):
    selection = _selection(count, "directshow")
    commands = (
        build_physical_capacity_check_command(Path("ffmpeg"), selection, "h264_qsv"),
        build_physical_recording_command(
            Path("ffmpeg"),
            PhysicalRecordingSetup.from_selection(selection),
            tmp_path / "source.mkv",
            "h264_qsv",
        ),
    )
    for command in commands:
        graph = command[command.index("-filter_complex") + 1]
        assert "color=c=black" not in graph
        assert "scale=3840:2160:" in graph
        assert f"scale={640 * count}:360,pad=1280:720:0:0:color=black" in graph
        assert "[cam0]null[grid]" in graph if count == 1 else "hstack=inputs=2" in graph
        assert command[command.index("-c:v") + 1] == ("h264_qsv" if count == 1 else "hevc_qsv")


@pytest.mark.parametrize("count", [1, 2])
def test_compact_check_and_recording_preserve_four_slot_preview(count, tmp_path):
    selection = _selection(count)
    router = MediaInputRouter(MacMediaBackend(physical_operations_enabled=True))
    check = build_physical_capacity_check_command(
        Path("ffmpeg"),
        selection,
        "h264_videotoolbox",
        router=router,
    )
    recording = build_physical_recording_command(
        Path("ffmpeg"),
        PhysicalRecordingSetup.from_selection(selection),
        tmp_path / "source.mkv",
        "h264_videotoolbox",
        router=router,
    )
    for command in (check, recording):
        graph = command[command.index("-filter_complex") + 1]
        assert "xstack" not in graph
        assert "color=c=black" not in graph
        assert f"scale={640 * count}:360,pad=1280:720:0:0:color=black" in graph
        assert "[cam0]null[grid]" in graph if count == 1 else "hstack=inputs=2" in graph
        assert command[command.index("-realtime") + 1] == "1"
        assert command[command.index("-c:v") + 1] == (
            "h264_videotoolbox" if count == 1 else "hevc_videotoolbox"
        )


def test_compact_geometry_round_trips_and_legacy_manifest_stays_unchanged(tmp_path):
    spec = source_spec_for_selection(_selection())
    paths = create_session(
        tmp_path,
        ffmpeg_version="fixture",
        encoder="h264_videotoolbox",
        source_spec=spec,
        preview_spec=PreviewSpec(),
    )
    manifest = load_manifest(paths)
    assert manifest["schema_version"] == 2
    assert manifest["source_grid"] == {
        "width": 7680,
        "height": 2160,
        "fps": 30,
        "columns": 2,
        "rows": 1,
    }
    restored = source_spec_from_manifest(manifest)
    assert restored == spec
    assert (restored.tile_width, restored.tile_height) == (3840, 2160)
    legacy = source_spec_from_manifest(
        {
            "source_grid": {
                "width": 7680,
                "height": 4320,
                "fps": 30,
            }
        }
    )
    assert legacy == PreviewSpec(7680, 4320, 30)
    assert tile_coordinates("camera_4", legacy) == (3840, 2160)
    with pytest.raises(SessionDataError, match="schema"):
        update_manifest(paths, schema_version=1)
    with pytest.raises(SessionDataError, match="schema"):
        update_manifest(paths, schema_version=[2])


@pytest.mark.parametrize(
    "layout",
    [
        {"columns": 2},
        {"rows": 1},
        {"columns": 0, "rows": 1},
        {"columns": 3, "rows": 1},
        {"columns": True, "rows": 1},
        {"columns": "2", "rows": 1},
    ],
)
def test_manifest_rejects_malformed_compact_geometry(layout):
    with pytest.raises(SessionDataError, match="source-grid"):
        source_spec_from_manifest(
            {
                "source_grid": {
                    "width": 7680,
                    "height": 2160,
                    "fps": 30,
                    **layout,
                }
            }
        )


def test_realtime_hint_applies_to_mac_capture_only():
    spec = SourceGridSpec(7680, 2160, 30, columns=2, rows=1)
    assert "-realtime" in source_encoder_arguments("h264_videotoolbox", spec)
    assert "-realtime" not in h264_encoder_arguments("h264_videotoolbox", bitrate="40M")
    assert "-realtime" not in source_encoder_arguments("h264_qsv", spec)


@pytest.mark.parametrize("key,value", [("width", "7680"), ("height", 2160.5), ("fps", True)])
def test_compact_manifest_rejects_coerced_dimensions(key, value):
    source = {"width": 7680, "height": 2160, "fps": 30, "columns": 2, "rows": 1}
    source[key] = value
    with pytest.raises(SessionDataError, match="must be integers"):
        source_spec_from_manifest({"source_grid": source})


def test_capture_rejects_layout_that_would_discard_a_selected_camera(tmp_path):
    selection = _selection()
    source_spec = SourceGridSpec(3840, 2160, 30, columns=1, rows=1)
    with pytest.raises(ValueError, match="omit a selected camera"):
        build_physical_capacity_check_command(
            Path("ffmpeg"),
            selection,
            "h264_videotoolbox",
            source_spec=source_spec,
        )
    with pytest.raises(ValueError, match="omit a selected camera"):
        build_physical_recording_command(
            Path("ffmpeg"),
            PhysicalRecordingSetup.from_selection(selection),
            tmp_path / "source.mkv",
            "h264_videotoolbox",
            source_spec=source_spec,
        )
