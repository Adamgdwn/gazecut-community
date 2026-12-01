from __future__ import annotations

import stat
import sys
from datetime import UTC, datetime

import pytest

from gazecut.media.preview import PreviewSpec
from gazecut.presentation import (
    LAYOUT_BOTTOM_RIGHT,
    ProgramView,
    ProgramViewEvent,
    presentation_manifest_payload,
    program_view_events_payload,
)
from gazecut.session import (
    PauseInterval,
    RecordingNameError,
    SessionDataError,
    SessionState,
    SwitchEvent,
    append_timeline_event,
    compact_timeline_journal,
    create_session,
    create_session_collection,
    load_manifest,
    load_timeline,
    load_timeline_journal,
    normalize_recording_name,
    pause_intervals_from_manifest,
    pause_intervals_payload,
    resolve_session_path,
    screen_spec_from_manifest,
    session_paths_from_manifest,
    update_manifest,
    write_manifest,
    write_timeline,
)


def test_screen_source_spec_preserves_legacy_and_separate_capture_dimensions():
    manifest = {"final_video_spec": {"width": 3840, "height": 2160, "fps": 30}}
    assert screen_spec_from_manifest(manifest) == PreviewSpec(3840, 2160, 30)
    manifest["screen_source_spec"] = {"width": 1920, "height": 1080, "fps": 30}
    assert screen_spec_from_manifest(manifest) == PreviewSpec(1920, 1080, 30)
    assert screen_spec_from_manifest({}) == PreviewSpec(1920, 1080, 30)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"width": True, "height": 1080, "fps": 30},
        {"width": 3840, "height": 2160, "fps": 30},
        {"width": 1920, "height": 1080, "fps": 60},
        {"width": 1919, "height": 1080, "fps": 30},
    ],
)
def test_manifest_rejects_invalid_screen_source_spec(tmp_path, raw):
    paths = _create_session(tmp_path)
    with pytest.raises(SessionDataError, match="screen-source"):
        update_manifest(paths, screen_source_spec=raw)


def _create_session(tmp_path):
    return create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(),
        now=datetime(2026, 7, 27, 20, 0, tzinfo=UTC),
        session_id="abcdef1234567890",
    )


def test_session_creation_and_updates_are_versioned_and_atomic(tmp_path) -> None:
    paths = _create_session(tmp_path)

    manifest = load_manifest(paths)
    update_manifest(paths, state=SessionState.RECORDING, started_at_utc="2026-07-27T20:00:01Z")
    updated = load_manifest(paths)

    assert paths.root.name.startswith("GazeCut_2026-07-27_")
    assert manifest["schema_version"] == 1
    assert manifest["state"] == "created"
    assert updated["state"] == "recording"
    assert updated["pause_intervals"] == []
    assert updated["started_at_utc"] == "2026-07-27T20:00:01Z"
    assert load_timeline(paths) == []
    assert load_timeline_journal(paths).events == ()
    assert not list(paths.root.glob(".*.tmp"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux permission contract")
def test_linux_session_metadata_is_owner_only_and_repaired_on_read(tmp_path) -> None:
    paths = _create_session(tmp_path)

    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700
    for path in (paths.manifest, paths.timeline, paths.timeline_journal):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    paths.root.chmod(0o775)
    paths.manifest.chmod(0o664)
    paths.timeline.chmod(0o664)
    paths.timeline_journal.chmod(0o664)

    load_manifest(paths)
    load_timeline(paths)
    load_timeline_journal(paths)

    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700
    for path in (paths.manifest, paths.timeline, paths.timeline_journal):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_pause_intervals_round_trip_and_close_an_open_pause_at_source_end(tmp_path) -> None:
    paths = _create_session(tmp_path)
    intervals = (
        PauseInterval(1_000, 2_500),
        PauseInterval(4_000),
    )

    update_manifest(paths, pause_intervals=pause_intervals_payload(intervals))
    manifest = load_manifest(paths)

    assert pause_intervals_from_manifest(manifest) == intervals
    assert pause_intervals_from_manifest(manifest, close_at_ms=5_250) == (
        PauseInterval(1_000, 2_500),
        PauseInterval(4_000, 5_250),
    )


@pytest.mark.parametrize(
    "intervals",
    [
        [{"start_ms": 100, "end_ms": None}, {"start_ms": 200, "end_ms": 300}],
        [{"start_ms": 100, "end_ms": 300}, {"start_ms": 250, "end_ms": 400}],
        [{"start_ms": True, "end_ms": 300}],
    ],
)
def test_manifest_rejects_invalid_pause_intervals(tmp_path, intervals) -> None:
    paths = _create_session(tmp_path)
    manifest = load_manifest(paths)
    manifest["pause_intervals"] = intervals

    with pytest.raises(SessionDataError, match="pause"):
        write_manifest(paths, manifest)


def test_custom_recording_name_controls_folder_and_final_output(tmp_path) -> None:
    paths = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(),
        now=datetime(2026, 7, 27, 20, 0, tzinfo=UTC),
        session_id="abcdef1234567890",
        recording_name="Weekly Update.mp4",
    )

    manifest = load_manifest(paths)
    recovered_paths = session_paths_from_manifest(paths.root, manifest)

    assert paths.root.name.startswith("GazeCut_Weekly Update_2026-07-27_")
    assert paths.root.name.endswith("_abcdef12")
    assert paths.final_output.name == "Weekly Update.mp4"
    assert paths.partial_output.name == "Weekly Update.partial.mp4"
    assert manifest["recording_name"] == "Weekly Update"
    assert manifest["paths"]["final_output"] == "Weekly Update.mp4"
    assert recovered_paths == paths


def test_collection_keeps_named_videos_together_with_private_recovery_roots(tmp_path) -> None:
    created_at = datetime(2026, 7, 27, 14, 0).astimezone()
    collection = create_session_collection(
        tmp_path,
        now=created_at,
        collection_id="collection123456",
    )
    first = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(),
        now=created_at,
        session_id="firstvideo123456",
        recording_name="Opening",
        collection_root=collection,
    )
    second = create_session(
        tmp_path,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(),
        now=created_at,
        session_id="secondvideo12345",
        recording_name="Closing",
        collection_root=collection,
    )

    first_manifest = load_manifest(first)
    recovered_first = session_paths_from_manifest(first.root, first_manifest)

    assert collection.name == "GazeCut_2026-07-27_14-00-00_collecti"
    assert first.video_folder == collection
    assert second.video_folder == collection
    assert first.final_output == collection / "Opening.mp4"
    assert second.final_output == collection / "Closing.mp4"
    assert first.root == collection / ".gazecut" / "firstvideo123456"
    assert second.root == collection / ".gazecut" / "secondvideo12345"
    assert first_manifest["storage_layout"] == "video_collection_v1"
    assert recovered_first == first
    if sys.platform.startswith("linux"):
        assert stat.S_IMODE(collection.stat().st_mode) == 0o700
        assert stat.S_IMODE((collection / ".gazecut").stat().st_mode) == 0o700


def test_collection_requires_a_name_and_never_reuses_an_existing_video_name(tmp_path) -> None:
    collection = create_session_collection(tmp_path)
    kwargs = {
        "ffmpeg_version": "ffmpeg version test",
        "encoder": "h264_qsv",
        "source_spec": PreviewSpec(width=1280, height=720, fps=30),
        "preview_spec": PreviewSpec(),
        "collection_root": collection,
    }

    with pytest.raises(RecordingNameError, match="name for this video"):
        create_session(tmp_path, **kwargs)

    (collection / "Opening.mp4").touch()
    with pytest.raises(RecordingNameError, match="already exists"):
        create_session(tmp_path, recording_name="opening", **kwargs)


@pytest.mark.parametrize(
    "name",
    [
        "CON",
        "LPT1.notes",
        "bad/name",
        "bad:name",
        "trailing.",
        "x" * 81,
        ".mp4",
    ],
)
def test_recording_name_rejects_unsafe_windows_names(name: str) -> None:
    with pytest.raises(RecordingNameError):
        normalize_recording_name(name)


def test_blank_recording_name_preserves_legacy_output_names(tmp_path) -> None:
    paths = _create_session(tmp_path)
    manifest = load_manifest(paths)

    assert paths.final_output.name == "final_gazecut.mp4"
    assert paths.partial_output.name == "final_gazecut.partial.mp4"
    assert manifest["recording_name"] is None


def test_timeline_round_trip_uses_typed_events(tmp_path) -> None:
    paths = _create_session(tmp_path)
    events = [
        SwitchEvent(0, "camera_1", "session_start"),
        SwitchEvent(
            1000,
            "camera_2",
            "automatic",
            best_angle_degrees=1.25,
            second_best_angle_degrees=29.0,
        ),
    ]

    write_timeline(paths, events)

    assert load_timeline(paths) == events


def test_timeline_journal_appends_in_order_and_compacts_to_snapshot(tmp_path) -> None:
    paths = _create_session(tmp_path)
    events = [
        SwitchEvent(0, "camera_1", "session_start", face_detected=False),
        SwitchEvent(1800, "camera_2", "automatic", 1.0, 29.0),
        SwitchEvent(1900, "camera_3", "manual"),
    ]

    for event in events:
        append_timeline_event(paths, event)
    recovery = compact_timeline_journal(paths)

    assert recovery.events == tuple(events)
    assert not recovery.truncated_tail
    assert load_timeline(paths) == events
    assert paths.timeline_journal.read_bytes().endswith(b"\n")


def test_timeline_journal_recovers_truncated_final_record(tmp_path) -> None:
    paths = _create_session(tmp_path)
    event = SwitchEvent(0, "camera_1", "session_start", face_detected=False)
    append_timeline_event(paths, event)
    with paths.timeline_journal.open("ab") as stream:
        stream.write(b'{"at_ms":100,"camera_id":"camera_2"')

    loaded = load_timeline_journal(paths)
    compacted = compact_timeline_journal(paths)

    assert loaded.events == (event,)
    assert loaded.truncated_tail
    assert compacted.events == (event,)
    assert compacted.truncated_tail
    assert paths.timeline_journal.read_bytes().endswith(b"\n")
    assert load_timeline(paths) == [event]


def test_timeline_journal_rejects_corrupt_complete_record(tmp_path) -> None:
    paths = _create_session(tmp_path)
    with paths.timeline_journal.open("ab") as stream:
        stream.write(b"{not-json}\n")

    with pytest.raises(SessionDataError, match="record 2 is corrupt"):
        load_timeline_journal(paths)


def test_timeline_journal_rejects_session_mismatch_and_time_regression(tmp_path) -> None:
    first = _create_session(tmp_path)
    append_timeline_event(first, SwitchEvent(100, "camera_1", "session_start"))
    with pytest.raises(SessionDataError, match="media-time order"):
        append_timeline_event(first, SwitchEvent(50, "camera_2", "manual"))

    second_root = tmp_path / "second"
    second_root.mkdir()
    second = create_session(
        second_root,
        ffmpeg_version="ffmpeg version test",
        encoder="h264_qsv",
        source_spec=PreviewSpec(width=1280, height=720, fps=30),
        preview_spec=PreviewSpec(),
        now=datetime(2026, 7, 27, 20, 1, tzinfo=UTC),
        session_id="fedcba0987654321",
    )
    second.timeline_journal.write_bytes(first.timeline_journal.read_bytes())

    with pytest.raises(SessionDataError, match="does not match"):
        load_timeline_journal(second)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "../outside.mkv",
        "/absolute/source.mkv",
        "C:/outside/source.mkv",
        r"..\outside.mkv",
    ],
)
def test_session_paths_reject_escape_attempts(tmp_path, unsafe_path: str) -> None:
    paths = _create_session(tmp_path)
    manifest = load_manifest(paths)
    manifest["paths"]["source_master"] = unsafe_path

    with pytest.raises(SessionDataError):
        write_manifest(paths, manifest)

    with pytest.raises(SessionDataError):
        resolve_session_path(paths, unsafe_path)


def test_session_path_resolves_inside_session_root(tmp_path) -> None:
    paths = _create_session(tmp_path)

    resolved = resolve_session_path(paths, "source_grid.mkv")

    assert resolved == paths.source_master.resolve()


def test_session_manifest_accepts_only_identity_free_presentation_settings(tmp_path) -> None:
    paths = _create_session(tmp_path)
    events = (ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA),)

    update_manifest(
        paths,
        presentation=presentation_manifest_payload(LAYOUT_BOTTOM_RIGHT),
        program_view_events=program_view_events_payload(events),
    )

    manifest = load_manifest(paths)
    assert manifest["presentation"]["position"] == "bottom-right"
    assert manifest["program_view_events"] == [{"at_ms": 0, "view": "screen-with-camera"}]


def test_session_manifest_rejects_monitor_identity_and_orphan_view_events(tmp_path) -> None:
    paths = _create_session(tmp_path)
    manifest = load_manifest(paths)
    manifest["presentation"] = presentation_manifest_payload(LAYOUT_BOTTOM_RIGHT)
    manifest["presentation"]["monitor_name"] = "Private display name"

    with pytest.raises(SessionDataError, match="unsupported fields"):
        write_manifest(paths, manifest)

    manifest.pop("presentation")
    manifest["program_view_events"] = [{"at_ms": 0, "view": "screen-with-camera"}]

    with pytest.raises(SessionDataError, match="require presentation settings"):
        write_manifest(paths, manifest)
