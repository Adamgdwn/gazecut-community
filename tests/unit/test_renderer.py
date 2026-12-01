from __future__ import annotations

import stat
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import MediaInfo, VideoStreamInfo
from gazecut.media.renderer import (
    RecordingAudioError,
    RenderCancelled,
    RenderError,
    build_program_view_edit_plan,
    build_render_command,
    build_render_edit_plan,
    normalize_program_view_timeline,
    normalize_timeline,
    render_session,
    tile_coordinates,
    write_program_view_commands,
    write_render_commands,
)
from gazecut.presentation import (
    LAYOUT_BOTTOM_LEFT,
    LAYOUT_BOTTOM_RIGHT,
    LAYOUT_TOP_RIGHT,
    ProgramView,
    ProgramViewEvent,
)
from gazecut.session import (
    PauseInterval,
    SessionPaths,
    SessionState,
    SwitchEvent,
    create_session,
    create_session_collection,
    load_manifest,
    update_manifest,
)


@pytest.mark.parametrize("peak", [-60.0, -60.1, float("-inf"), float("nan")])
def test_physical_kept_audio_gate_uses_existing_floor_and_camera_endpoint(
    tmp_path, monkeypatch, peak
):
    spec = PreviewSpec(width=320, height=180, fps=30)
    paths = create_session(
        tmp_path, ffmpeg_version="test", encoder="libx264", source_spec=spec, preview_spec=spec
    )
    update_manifest(
        paths,
        audio={**load_manifest(paths)["audio"], "synthetic": False},
        final_video_start_ms=1500,
    )
    info = MediaInfo(
        paths.source_master,
        5.0,
        1000,
        320,
        180,
        "h264",
        "aac",
        48000,
        2,
        video_streams=(VideoStreamInfo(320, 180, "h264", 0.0, 3.0),),
    )
    measured = []
    rendered = []

    def measure(_ffmpeg, _path, *, kept_segments):
        measured.append(kept_segments)
        return peak

    monkeypatch.setattr("gazecut.media.renderer.probe_audio_peak_dbfs", measure)
    monkeypatch.setattr(
        "gazecut.media.renderer._run_and_validate", lambda *_: rendered.append(True)
    )
    args = (
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        paths,
        [SwitchEvent(0, "camera_1", "session_start")],
        info,
    )
    if peak == -60.0:
        render_session(*args, encoder="libx264", source_spec=spec, final_spec=spec)
        assert rendered == [True]
    else:
        with pytest.raises(RecordingAudioError):
            render_session(*args, encoder="libx264", source_spec=spec, final_spec=spec)
        assert not rendered
    assert measured == [((1.5, 3.0),)]


def test_cancellation_during_kept_audio_check_never_starts_video_encode(tmp_path, monkeypatch):
    spec = PreviewSpec(width=320, height=180, fps=30)
    paths = create_session(
        tmp_path, ffmpeg_version="test", encoder="libx264", source_spec=spec, preview_spec=spec
    )
    update_manifest(paths, audio={**load_manifest(paths)["audio"], "synthetic": False})
    info = MediaInfo(paths.source_master, 3.0, 1000, 320, 180, "h264", "aac", 48000, 2)
    cancelled = threading.Event()

    def measure(*_args, **_kwargs):
        cancelled.set()
        return -12.0

    monkeypatch.setattr("gazecut.media.renderer.probe_audio_peak_dbfs", measure)
    with pytest.raises(RenderCancelled):
        render_session(
            FfmpegExecutables(Path("must-not-run"), Path("ffprobe"), "test"),
            paths,
            [SwitchEvent(0, "camera_1", "session_start")],
            info,
            encoder="libx264",
            source_spec=spec,
            final_spec=spec,
            cancel_event=cancelled,
        )
    assert not paths.render_log.exists()
    assert load_manifest(paths)["render_result"]["status"] == "cancelled"


def test_timeline_normalization_sorts_clamps_and_removes_redundancy() -> None:
    events = [
        SwitchEvent(800, "camera_2", "manual"),
        SwitchEvent(900, "camera_2", "manual"),
        SwitchEvent(50, "camera_1", "automatic"),
        SwitchEvent(10_000, "camera_3", "automatic"),
    ]

    normalized = normalize_timeline(events, duration_seconds=2.0, fps=30)

    assert normalized == [
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(800, "camera_2", "manual"),
        SwitchEvent(2000, "camera_3", "automatic"),
    ]


def test_render_commands_map_three_cameras_to_scaled_grid(tmp_path) -> None:
    source_spec = PreviewSpec(width=1280, height=720, fps=30)
    commands = tmp_path / "render_commands.txt"
    events = [
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(1000, "camera_2", "synthetic_demo"),
        SwitchEvent(2000, "camera_3", "synthetic_demo"),
    ]

    write_render_commands(commands, events, source_spec)

    assert commands.read_text(encoding="utf-8").splitlines() == [
        "0.000 [enter] crop@selector x 0, [enter] crop@selector y 0;",
        "1.000 [enter] crop@selector x 640, [enter] crop@selector y 0;",
        "2.000 [enter] crop@selector x 0, [enter] crop@selector y 360;",
    ]
    assert tile_coordinates("camera_4", source_spec) == (640, 360)
    if sys.platform.startswith("linux"):
        assert stat.S_IMODE(commands.stat().st_mode) == 0o600


def test_render_edit_plan_removes_pauses_and_compresses_switch_times() -> None:
    plan = build_render_edit_plan(
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(1_500, "camera_2", "manual"),
            SwitchEvent(2_500, "camera_3", "manual"),
            SwitchEvent(4_000, "camera_2", "manual"),
        ],
        (
            PauseInterval(1_000, 2_000),
            PauseInterval(3_000, 3_500),
        ),
        source_duration_seconds=5.0,
        fps=30,
    )

    assert plan.kept_segments == ((0.0, 1.0), (2.0, 3.0), (3.5, 5.0))
    assert plan.duration_seconds == 3.5
    assert plan.removed_seconds == 1.5
    assert plan.events == (
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(1_500, "camera_3", "manual"),
        SwitchEvent(2_500, "camera_2", "manual"),
    )


def test_render_edit_plan_anticipates_only_confirmed_automatic_cuts() -> None:
    plan = build_render_edit_plan(
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(3_000, "camera_2", "automatic"),
            SwitchEvent(4_000, "camera_3", "manual"),
            SwitchEvent(5_200, "camera_1", "automatic"),
            SwitchEvent(6_000, "camera_2", "fallback"),
        ],
        (),
        source_duration_seconds=7.0,
        fps=30,
        automatic_cut_lead_ms=650,
    )

    assert plan.events == (
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(2_350, "camera_2", "automatic"),
        SwitchEvent(4_000, "camera_3", "manual"),
        SwitchEvent(4_550, "camera_1", "automatic"),
        SwitchEvent(6_000, "camera_2", "fallback"),
    )


def test_automatic_cut_anticipation_never_crosses_the_previous_cut() -> None:
    plan = build_render_edit_plan(
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(2_000, "camera_2", "manual"),
            SwitchEvent(2_100, "camera_3", "automatic"),
        ],
        (),
        source_duration_seconds=3.0,
        fps=30,
        automatic_cut_lead_ms=650,
    )

    assert plan.events[-1] == SwitchEvent(2_033, "camera_3", "automatic")


def test_automatic_cut_anticipation_never_crosses_a_removed_pause() -> None:
    plan = build_render_edit_plan(
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(2_100, "camera_2", "automatic"),
        ],
        (PauseInterval(1_000, 2_000),),
        source_duration_seconds=3.0,
        fps=30,
        automatic_cut_lead_ms=650,
    )

    assert plan.kept_segments == ((0.0, 1.0), (2.0, 3.0))
    assert plan.events[-1] == SwitchEvent(1_000, "camera_2", "automatic")


def test_render_session_excludes_stream_startup_preroll_and_preserves_user_pause(
    tmp_path,
    monkeypatch,
) -> None:
    source_spec = PreviewSpec(width=1280, height=720, fps=30)
    final_spec = PreviewSpec(width=640, height=360, fps=30)
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="libx264",
        source_spec=source_spec,
        preview_spec=source_spec,
        session_id="startuptrim12345",
    )
    source_info = MediaInfo(
        path=paths.source_master,
        duration_seconds=10.0,
        size_bytes=100_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
        video_start_time_seconds=0.0,
        audio_start_time_seconds=3.366,
    )
    captured: dict[str, object] = {}

    def fake_multi_segment(_executables, _paths, edit_plan, **_kwargs):
        captured["edit_plan"] = edit_plan
        return SimpleNamespace(output_path=paths.final_output, duration_seconds=5.634)

    monkeypatch.setattr("gazecut.media.renderer._render_multi_segment", fake_multi_segment)

    render_session(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        paths,
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(4_000, "camera_2", "automatic"),
        ],
        source_info,
        pause_intervals=(PauseInterval(6_000, 7_000),),
        encoder="libx264",
        source_spec=source_spec,
        final_spec=final_spec,
    )

    edit_plan = captured["edit_plan"]
    assert edit_plan.kept_segments[0] == pytest.approx((3.366, 6.0))
    assert edit_plan.kept_segments[1] == pytest.approx((7.0, 10.0))
    assert edit_plan.duration_seconds == pytest.approx(5.634)
    assert load_manifest(paths)["pause_intervals"] == [{"start_ms": 6000, "end_ms": 7000}]
    assert load_manifest(paths)["removed_pause_seconds"] == 1.0
    assert load_manifest(paths)["startup_trim_seconds"] == 3.366


@pytest.mark.parametrize("container_duration", [10.0, 13.262])
def test_render_session_begins_at_later_final_video_readiness_boundary(
    tmp_path,
    monkeypatch,
    container_duration,
) -> None:
    source_spec = PreviewSpec(width=1280, height=720, fps=30)
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="libx264",
        source_spec=source_spec,
        preview_spec=source_spec,
        session_id="readinessstart123",
    )
    update_manifest(paths, final_video_start_ms=5_200)
    source_info = MediaInfo(
        path=paths.source_master,
        duration_seconds=container_duration,
        size_bytes=100_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
        video_start_time_seconds=0.0,
        audio_start_time_seconds=3.366,
        video_streams=(VideoStreamInfo(1280, 720, "h264", 0.0, 10.0),),
    )
    captured: dict[str, object] = {}

    def fake_run(arguments, _executables, _paths, expected_duration, *_args):
        captured["arguments"] = arguments
        captured["expected_duration"] = expected_duration
        return SimpleNamespace(output_path=paths.final_output, duration_seconds=4.8)

    monkeypatch.setattr("gazecut.media.renderer._run_and_validate", fake_run)

    render_session(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        paths,
        [
            SwitchEvent(0, "camera_1", "session_start"),
            SwitchEvent(5_200, "camera_2", "recording_start"),
        ],
        source_info,
        encoder="libx264",
        source_spec=source_spec,
        final_spec=PreviewSpec(width=640, height=360, fps=30),
    )

    filter_graph = captured["arguments"][captured["arguments"].index("-filter_complex") + 1]
    assert "trim=start=5.200:end=10.000" in filter_graph
    assert captured["expected_duration"] == pytest.approx(4.8)
    manifest = load_manifest(paths)
    assert manifest["capture_startup_trim_seconds"] == 3.366
    assert manifest["startup_trim_seconds"] == 5.2
    assert manifest["switch_events"][0]["camera_id"] == "camera_2"


def test_program_view_edit_plan_removes_pauses_and_preserves_view_changes() -> None:
    plan = build_program_view_edit_plan(
        [
            ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
            ProgramViewEvent(1_500, ProgramView.FULL_CAMERA),
            ProgramViewEvent(4_000, ProgramView.SCREEN_WITH_CAMERA),
        ],
        (
            PauseInterval(1_000, 2_000),
            PauseInterval(3_000, 3_500),
        ),
        source_duration_seconds=5.0,
        fps=30,
    )

    assert plan.events == (ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),)


def test_program_view_timeline_inserts_default_and_removes_redundancy() -> None:
    assert normalize_program_view_timeline(
        [
            ProgramViewEvent(800, ProgramView.FULL_CAMERA),
            ProgramViewEvent(900, ProgramView.FULL_CAMERA),
        ],
        duration_seconds=2.0,
        fps=30,
    ) == [
        ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
        ProgramViewEvent(800, ProgramView.FULL_CAMERA),
    ]


@pytest.mark.parametrize("switch_at_ms", [1_000, 1_500])
def test_program_view_edit_plan_preserves_opening_view_after_startup_trim(switch_at_ms) -> None:
    plan = build_program_view_edit_plan(
        [
            ProgramViewEvent(0, ProgramView.FULL_CAMERA),
            ProgramViewEvent(switch_at_ms, ProgramView.SCREEN_WITH_CAMERA),
        ],
        (PauseInterval(0, 1_000),),
        source_duration_seconds=3.0,
        fps=30,
    )

    next_view = ProgramViewEvent(switch_at_ms - 1_000, ProgramView.SCREEN_WITH_CAMERA)
    if switch_at_ms == 1_000:
        assert plan.events == (next_view,)
    else:
        assert plan.events == (ProgramViewEvent(0, ProgramView.FULL_CAMERA), next_view)


def test_render_command_uses_relative_session_artifacts_and_partial_output(tmp_path) -> None:
    paths = SessionPaths(tmp_path)
    events = [SwitchEvent(0, "camera_2", "session_start")]

    arguments = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        events,
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=640, height=360, fps=30),
    )
    video_filter = arguments[arguments.index("-vf") + 1]

    assert paths.source_master.name in arguments
    assert str(paths.source_master) not in arguments
    assert paths.partial_output.name == arguments[-1]
    assert "sendcmd=f=render_commands.txt" in video_filter
    assert "crop@selector=w=640:h=360:x=640:y=0" in video_filter
    assert "scale=640:360" in video_filter
    assert "+faststart" in arguments


def test_presentation_disabled_keeps_camera_only_command_byte_equal(tmp_path) -> None:
    paths = SessionPaths(tmp_path)
    events = [SwitchEvent(0, "camera_2", "session_start")]
    keyword = {
        "encoder": "h264_qsv",
        "source_spec": PreviewSpec(width=1280, height=720, fps=30),
        "final_spec": PreviewSpec(width=1920, height=1080, fps=30),
    }

    existing = build_render_command(Path("ffmpeg.exe"), paths, events, **keyword)
    explicit_disabled = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        events,
        presentation_layout=None,
        program_view_events=(),
        **keyword,
    )

    assert explicit_disabled == existing


@pytest.mark.parametrize(
    ("camera_id", "selector_coordinates"),
    [
        ("camera_1", "x=0:y=0"),
        ("camera_2", "x=640:y=0"),
        ("camera_3", "x=0:y=360"),
        ("camera_4", "x=640:y=360"),
    ],
)
def test_presentation_command_accepts_each_camera_tile(
    tmp_path,
    camera_id,
    selector_coordinates,
) -> None:
    arguments = build_render_command(
        Path("ffmpeg.exe"),
        SessionPaths(tmp_path),
        [SwitchEvent(0, camera_id, "session_start")],
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=1920, height=1080, fps=30),
        presentation_layout=LAYOUT_BOTTOM_RIGHT,
        program_view_events=(ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),),
    )

    assert selector_coordinates in arguments[arguments.index("-filter_complex") + 1]


@pytest.mark.parametrize(
    ("layout", "overlay_expression"),
    [
        (LAYOUT_BOTTOM_RIGHT, "overlay=x=1592:y=752"),
        (LAYOUT_BOTTOM_LEFT, "overlay=x=40:y=752"),
        (LAYOUT_TOP_RIGHT, "overlay=x=1592:y=40"),
    ],
)
def test_presentation_command_derives_overlay_geometry_from_layout(
    tmp_path,
    layout,
    overlay_expression,
) -> None:
    paths = SessionPaths(tmp_path)
    events = [SwitchEvent(0, "camera_4", "session_start")]
    views = (
        ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
        ProgramViewEvent(1_500, ProgramView.FULL_CAMERA),
    )

    arguments = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        events,
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=1920, height=1080, fps=30),
        presentation_layout=layout,
        program_view_events=views,
    )
    filter_graph = arguments[arguments.index("-filter_complex") + 1]

    assert "[0:v:0]sendcmd=f=render_commands.txt" in filter_graph
    assert "crop@selector=w=640:h=360:x=640:y=360" in filter_graph
    assert "[0:v:1]scale=1920:1080:force_original_aspect_ratio=decrease" in filter_graph
    assert "scale=282:282:force_original_aspect_ratio=increase" in filter_graph
    assert "crop=282:282:(iw-ow)/2:(ih-oh)/2" in filter_graph
    assert "pad=288:288:3:3:color=0x2b2522" in filter_graph
    assert "format=yuva420p,geq=lum='lum(X,Y)'" in filter_graph
    assert "a='if(lte(abs((Y-H/2)/(H/2)),1-0.328*pow" in filter_graph
    assert "1-0.246*pow(abs((Y-H/2)/(H/2)),2.88)),255,0)" in filter_graph
    assert overlay_expression in filter_graph
    assert "streamselect@program=inputs=2:map=0" in filter_graph
    assert arguments[arguments.index("-map") + 1] == "[outv]"
    assert arguments[arguments.index("-map", arguments.index("-map") + 1) + 1] == "0:a:0"


def test_presentation_command_trims_camera_screen_and_audio_together(tmp_path) -> None:
    paths = SessionPaths(tmp_path)

    arguments = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        [SwitchEvent(0, "camera_1", "session_start")],
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=1920, height=1080, fps=30),
        kept_segments=((0.0, 1.0), (2.0, 4.0)),
        presentation_layout=LAYOUT_BOTTOM_RIGHT,
        program_view_events=(ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),),
    )
    filter_graph = arguments[arguments.index("-filter_complex") + 1]

    assert "[0:v:0]trim=start=0.000:end=1.000" in filter_graph
    assert "[0:v:1]trim=start=2.000:end=4.000" in filter_graph
    assert "[0:a:0]atrim=start=2.000:end=4.000" in filter_graph
    assert "concat=n=2:v=2:a=1[edited_grid][edited_screen][edited_audio]" in filter_graph


def test_program_view_commands_select_screen_overlay_and_full_camera(tmp_path) -> None:
    commands = tmp_path / "program_view_commands.txt"
    events = [
        ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),
        ProgramViewEvent(1_500, ProgramView.FULL_CAMERA),
        ProgramViewEvent(2_250, ProgramView.SCREEN_WITH_CAMERA),
    ]

    write_program_view_commands(commands, events)

    assert commands.read_text(encoding="utf-8").splitlines() == [
        "0.000 [enter] streamselect@program map 0;",
        "1.500 [enter] streamselect@program map 1;",
        "2.250 [enter] streamselect@program map 0;",
    ]


def test_render_command_uses_custom_final_output_partial_name(tmp_path) -> None:
    paths = SessionPaths(tmp_path, final_output_name="Weekly Update.mp4")

    arguments = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        [SwitchEvent(0, "camera_1", "session_start")],
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=640, height=360, fps=30),
    )

    assert arguments[-1] == "Weekly Update.partial.mp4"


def test_render_never_replaces_an_existing_named_video(tmp_path) -> None:
    source_spec = PreviewSpec(width=1280, height=720, fps=30)
    final_spec = PreviewSpec(width=640, height=360, fps=30)
    collection = create_session_collection(
        tmp_path,
        now=datetime(2026, 8, 1, 20, 0, tzinfo=UTC),
        collection_id="collection123456",
    )
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="libx264",
        source_spec=source_spec,
        preview_spec=source_spec,
        session_id="recording123456",
        recording_name="Interview",
        collection_root=collection,
    )
    paths.final_output.write_bytes(b"existing-final")
    source_info = MediaInfo(
        path=paths.source_master,
        duration_seconds=3.0,
        size_bytes=1_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
    )

    with pytest.raises(RenderError, match="already exists"):
        render_session(
            FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
            paths,
            [SwitchEvent(0, "camera_1", "session_start")],
            source_info,
            encoder="libx264",
            source_spec=source_spec,
            final_spec=final_spec,
        )

    assert paths.final_output.read_bytes() == b"existing-final"
    assert load_manifest(paths)["state"] == SessionState.RECOVERABLE.value


def test_render_command_trims_and_concatenates_video_and_audio_for_pauses(tmp_path) -> None:
    paths = SessionPaths(tmp_path)

    arguments = build_render_command(
        Path("ffmpeg.exe"),
        paths,
        [SwitchEvent(0, "camera_1", "session_start")],
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        final_spec=PreviewSpec(width=640, height=360, fps=30),
        kept_segments=((0.0, 1.0), (2.0, 4.0)),
    )
    filter_graph = arguments[arguments.index("-filter_complex") + 1]

    assert "trim=start=0.000:end=1.000" in filter_graph
    assert "atrim=start=2.000:end=4.000" in filter_graph
    assert "concat=n=2:v=1:a=1[editedv][editeda]" in filter_graph
    assert "[editedv]sendcmd=f=render_commands.txt" in filter_graph
    assert arguments[arguments.index("-map") + 1] == "[outv]"
    assert arguments[arguments.index("-map", arguments.index("-map") + 1) + 1] == "[editeda]"
