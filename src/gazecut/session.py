from __future__ import annotations

import json
import math
import os
import unicodedata
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from gazecut import __version__
from gazecut.application_directories import (
    ensure_private_application_directory,
    protect_private_application_file,
)
from gazecut.media.preview import PreviewSpec, SourceGridSpec
from gazecut.presentation import (
    overlay_layout_from_manifest,
    program_view_events_from_manifest,
)

SESSION_SCHEMA_VERSION = 1
COMPACT_SOURCE_SCHEMA_VERSION = 2
TIMELINE_SCHEMA_VERSION = 1
TIMELINE_JOURNAL_SCHEMA_VERSION = 1
SESSION_FOLDER_PREFIX = "GazeCut_"
SESSION_COLLECTION_LAYOUT = "video_collection_v1"
SESSION_COLLECTION_WORKSPACE = ".gazecut"
DEFAULT_FINAL_OUTPUT_NAME = "final_gazecut.mp4"
MAX_RECORDING_NAME_LENGTH = 80
MAX_PAUSE_INTERVALS = 500
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
_WINDOWS_INVALID_FILENAME_CHARACTERS = frozenset('<>:"/\\|?*')
SWITCH_REASONS = frozenset(
    {
        "session_start",
        "recording_start",
        "automatic",
        "manual",
        "fallback",
        "recovery",
        "synthetic_demo",
    }
)


class SessionDataError(ValueError):
    """Raised when persisted session data violates the trusted local schema."""


class RecordingNameError(ValueError):
    """Raised when an operator-supplied recording name is not filesystem-safe."""


class SessionState(StrEnum):
    CREATED = "created"
    PREVIEWING = "previewing"
    CALIBRATED = "calibrated"
    RECORDING = "recording"
    SOURCE_COMPLETE = "source_complete"
    RENDERING = "rendering"
    COMPLETE = "complete"
    FAILED = "failed"
    RECOVERABLE = "recoverable"


@dataclass(frozen=True)
class SwitchEvent:
    at_ms: int
    camera_id: str
    reason: str
    best_angle_degrees: float | None = None
    second_best_angle_degrees: float | None = None
    face_detected: bool = True

    def __post_init__(self) -> None:
        if self.at_ms < 0:
            raise ValueError("Switch event time cannot be negative.")
        if self.camera_id not in {"camera_1", "camera_2", "camera_3", "camera_4"}:
            raise ValueError(f"Unknown camera id: {self.camera_id}")
        if self.reason not in SWITCH_REASONS:
            raise ValueError(f"Unknown switch event reason: {self.reason}")
        for angle in (self.best_angle_degrees, self.second_best_angle_degrees):
            if angle is not None and (not math.isfinite(angle) or angle < 0 or angle > 180):
                raise ValueError("Switch event angles must be between zero and 180 degrees.")
        if not isinstance(self.face_detected, bool):
            raise ValueError("Switch event face-detected value must be a boolean.")


@dataclass(frozen=True)
class PauseInterval:
    """One source-media interval omitted from the final video."""

    start_ms: int
    end_ms: int | None = None

    def __post_init__(self) -> None:
        if self.start_ms < 0:
            raise ValueError("Pause start time cannot be negative.")
        if self.end_ms is not None and self.end_ms < self.start_ms:
            raise ValueError("Pause end time cannot precede its start time.")


@dataclass(frozen=True)
class SessionPaths:
    root: Path
    final_output_name: str = DEFAULT_FINAL_OUTPUT_NAME
    video_folder_root: Path | None = None

    def __post_init__(self) -> None:
        _validated_output_filename(self.final_output_name)

    @property
    def manifest(self) -> Path:
        return self.root / "session.json"

    @property
    def timeline(self) -> Path:
        return self.root / "timeline.json"

    @property
    def timeline_journal(self) -> Path:
        return self.root / "timeline.journal.jsonl"

    @property
    def source_master(self) -> Path:
        return self.root / "source_grid.mkv"

    @property
    def video_folder(self) -> Path:
        return self.video_folder_root or self.root

    @property
    def final_output(self) -> Path:
        return self.video_folder / self.final_output_name

    @property
    def partial_output(self) -> Path:
        return self.root / f"{Path(self.final_output_name).stem}.partial.mp4"

    @property
    def render_commands(self) -> Path:
        return self.root / "render_commands.txt"

    @property
    def program_view_commands(self) -> Path:
        return self.root / "program_view_commands.txt"

    @property
    def capture_log(self) -> Path:
        return self.root / "capture_ffmpeg.log"

    @property
    def render_log(self) -> Path:
        return self.root / "render_ffmpeg.log"

    @property
    def diagnostics(self) -> Path:
        return self.root / "diagnostics.json"


def default_session_root() -> Path:
    from gazecut.application_directories import resolve_application_directories

    return resolve_application_directories().recordings


def normalize_recording_name(value: str | None) -> str | None:
    """Return a portable display filename stem or preserve the automatic default."""
    if value is None or not value.strip():
        return None
    normalized = unicodedata.normalize("NFC", value.strip())
    if normalized.casefold().endswith(".mp4"):
        normalized = normalized[:-4].rstrip()
    if not normalized:
        raise RecordingNameError("Enter a name before the optional .mp4 extension.")
    if len(normalized) > MAX_RECORDING_NAME_LENGTH:
        raise RecordingNameError(
            f"Recording names can contain at most {MAX_RECORDING_NAME_LENGTH} characters."
        )
    if normalized.endswith("."):
        raise RecordingNameError("Recording names cannot end with a period.")
    if any(
        ord(character) < 32 or character in _WINDOWS_INVALID_FILENAME_CHARACTERS
        for character in normalized
    ):
        raise RecordingNameError(
            'Recording names cannot contain < > : " / \\ | ? * or control characters.'
        )
    if normalized.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise RecordingNameError("Choose a name other than a reserved device name.")
    return normalized


def create_session_collection(
    output_root: Path,
    *,
    now: datetime | None = None,
    collection_id: str | None = None,
) -> Path:
    """Create one private user-facing folder for videos from a checked app session."""
    created_at = now or datetime.now(UTC)
    if created_at.tzinfo is None:
        raise ValueError("Session timestamps must include a timezone.")
    normalized_id = _validated_session_id(collection_id or uuid.uuid4().hex)
    timestamp = created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    collection = (
        output_root.expanduser().resolve()
        / f"{SESSION_FOLDER_PREFIX}{timestamp}_{normalized_id[:8]}"
    )
    collection.mkdir(mode=0o700, parents=True, exist_ok=False)
    ensure_private_application_directory(collection)
    ensure_private_application_directory(collection / SESSION_COLLECTION_WORKSPACE)
    return collection


def ensure_available_video_name(collection: Path, recording_name: str | None) -> str:
    """Validate one required collection video name without allowing an overwrite."""
    normalized_name = normalize_recording_name(recording_name)
    if normalized_name is None:
        raise RecordingNameError("Enter a name for this video before recording.")
    _require_available_video_name(collection, f"{normalized_name}.mp4")
    return normalized_name


def create_session(
    output_root: Path,
    *,
    ffmpeg_version: str,
    encoder: str,
    source_spec: PreviewSpec,
    preview_spec: PreviewSpec,
    final_spec: PreviewSpec | None = None,
    now: datetime | None = None,
    session_id: str | None = None,
    recording_name: str | None = None,
    collection_root: Path | None = None,
) -> SessionPaths:
    created_at = now or datetime.now(UTC)
    if created_at.tzinfo is None:
        raise ValueError("Session timestamps must include a timezone.")

    normalized_id = _validated_session_id(session_id or uuid.uuid4().hex)

    normalized_name = normalize_recording_name(recording_name)
    timestamp = created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    final_output_name = f"{normalized_name}.mp4" if normalized_name else DEFAULT_FINAL_OUTPUT_NAME
    resolved_output_root = output_root.expanduser().resolve()
    storage_layout: str | None = None
    if collection_root is None:
        folder_stem = f"{normalized_name}_{timestamp}" if normalized_name else timestamp
        folder_name = f"{SESSION_FOLDER_PREFIX}{folder_stem}_{normalized_id[:8]}"
        paths = SessionPaths(
            resolved_output_root / folder_name,
            final_output_name=final_output_name,
        )
    else:
        raw_collection = collection_root.expanduser()
        if raw_collection.is_symlink():
            raise RecordingNameError("The active session folder cannot be a link.")
        collection = raw_collection.resolve()
        if collection.parent != resolved_output_root:
            raise RecordingNameError(
                "The active session folder is outside the selected recording location."
            )
        if not collection.name.startswith(SESSION_FOLDER_PREFIX):
            raise RecordingNameError("The active session folder is not a GazeCut folder.")
        if not collection.is_dir():
            raise RecordingNameError("The active session folder is unavailable.")
        ensure_private_application_directory(collection)
        workspace = collection / SESSION_COLLECTION_WORKSPACE
        if workspace.is_symlink():
            raise RecordingNameError("The private session workspace cannot be a link.")
        ensure_private_application_directory(workspace)
        normalized_name = ensure_available_video_name(collection, normalized_name)
        final_output_name = f"{normalized_name}.mp4"
        paths = SessionPaths(
            workspace / normalized_id,
            final_output_name=final_output_name,
            video_folder_root=collection,
        )
        storage_layout = SESSION_COLLECTION_LAYOUT
    paths.root.mkdir(mode=0o700, parents=True, exist_ok=False)
    ensure_private_application_directory(paths.root)

    manifest = {
        "schema_version": (
            COMPACT_SOURCE_SCHEMA_VERSION
            if (source_spec.grid_columns, source_spec.grid_rows) != (2, 2)
            else SESSION_SCHEMA_VERSION
        ),
        "session_id": normalized_id,
        "created_at_utc": _utc_text(created_at),
        "started_at_utc": None,
        "stopped_at_utc": None,
        "app_version": __version__,
        "ffmpeg_version": ffmpeg_version,
        "encoder": encoder,
        "recording_name": normalized_name,
        "storage_layout": storage_layout,
        "source_grid": {
            "width": source_spec.width,
            "height": source_spec.height,
            "fps": source_spec.fps,
            **(
                {"columns": source_spec.grid_columns, "rows": source_spec.grid_rows}
                if (source_spec.grid_columns, source_spec.grid_rows) != (2, 2)
                else {}
            ),
        },
        "final_video_spec": (
            {"width": final_spec.width, "height": final_spec.height, "fps": final_spec.fps}
            if final_spec is not None
            else None
        ),
        "preview": {
            "width": preview_spec.width,
            "height": preview_spec.height,
            "fps": preview_spec.fps,
        },
        "cameras": [
            {"camera_id": "camera_1", "label": "Test pattern", "synthetic": True},
            {"camera_id": "camera_2", "label": "Colour bars", "synthetic": True},
            {"camera_id": "camera_3", "label": "RGB pattern", "synthetic": True},
        ],
        "audio": {
            "label": "Generated 880 Hz tone",
            "synthetic": True,
            "sample_rate_hz": 48_000,
            "channels": 2,
        },
        "calibration_profile": None,
        "directing_preset": "synthetic-demo",
        "switch_events": [],
        "pause_intervals": [],
        "final_video_start_ms": None,
        "paths": {
            "timeline": "timeline.json",
            "timeline_journal": "timeline.journal.jsonl",
            "source_master": "source_grid.mkv",
            "final_output": final_output_name,
            "capture_log": "capture_ffmpeg.log",
            "render_log": "render_ffmpeg.log",
            "render_commands": "render_commands.txt",
            "diagnostics": "diagnostics.json",
        },
        "state": SessionState.CREATED.value,
        "source_result": None,
        "render_result": None,
        "last_error": None,
    }
    write_manifest(paths, manifest)
    write_timeline(paths, [])
    create_timeline_journal(paths)
    return paths


def session_paths_from_manifest(root: Path, manifest: dict[str, Any]) -> SessionPaths:
    """Rebuild dynamic output paths after a restart without trusting path escape."""
    raw_paths = manifest.get("paths")
    if not isinstance(raw_paths, dict):
        raise SessionDataError("Session manifest paths must be an object.")
    final_output = raw_paths.get("final_output")
    if not isinstance(final_output, str):
        raise SessionDataError("Session manifest has no final-output path.")
    final_output_name = _validated_output_filename(final_output)
    storage_layout = manifest.get("storage_layout")
    if storage_layout is None:
        return SessionPaths(root, final_output_name=final_output_name)
    if storage_layout != SESSION_COLLECTION_LAYOUT:
        raise SessionDataError("Session manifest has an unsupported storage layout.")
    session_id = manifest.get("session_id")
    if not isinstance(session_id, str):
        raise SessionDataError("Session manifest requires a session id.")
    collection = _collection_root_from_session(root, session_id)
    return SessionPaths(
        root.expanduser().resolve(),
        final_output_name=final_output_name,
        video_folder_root=collection,
    )


def load_manifest(paths: SessionPaths) -> dict[str, Any]:
    if paths.root.is_dir():
        ensure_private_application_directory(paths.root)
    payload = _load_json_object(paths.manifest)
    validation_paths = paths
    if (
        payload.get("storage_layout") == SESSION_COLLECTION_LAYOUT
        and paths.video_folder_root is None
    ):
        validation_paths = session_paths_from_manifest(paths.root, payload)
    _validate_manifest(payload, validation_paths)
    return payload


def write_manifest(paths: SessionPaths, manifest: dict[str, Any]) -> None:
    _validate_manifest(manifest, paths)
    _atomic_write_json(paths.manifest, manifest)


def update_manifest(
    paths: SessionPaths,
    *,
    state: SessionState | None = None,
    **updates: Any,
) -> dict[str, Any]:
    manifest = load_manifest(paths)
    if state is not None:
        manifest["state"] = state.value
    manifest.update(updates)
    write_manifest(paths, manifest)
    return manifest


def pause_intervals_from_manifest(
    manifest: dict[str, Any],
    *,
    close_at_ms: int | None = None,
) -> tuple[PauseInterval, ...]:
    """Load bounded pause edits, optionally closing/clamping them to source duration."""
    if close_at_ms is not None and close_at_ms < 0:
        raise ValueError("Pause close time cannot be negative.")
    raw_intervals = manifest.get("pause_intervals", [])
    if not isinstance(raw_intervals, list):
        raise SessionDataError("Session pause intervals must be a list.")
    if len(raw_intervals) > MAX_PAUSE_INTERVALS:
        raise SessionDataError(
            f"A session can contain at most {MAX_PAUSE_INTERVALS} pause intervals."
        )

    intervals: list[PauseInterval] = []
    previous_end = 0
    for index, payload in enumerate(raw_intervals):
        if not isinstance(payload, dict):
            raise SessionDataError("Every pause interval must be an object.")
        try:
            raw_start = payload["start_ms"]
            raw_end = payload.get("end_ms")
            if isinstance(raw_start, bool) or not isinstance(raw_start, int):
                raise ValueError("start_ms must be an integer")
            if raw_end is not None and (isinstance(raw_end, bool) or not isinstance(raw_end, int)):
                raise ValueError("end_ms must be an integer or null")
            interval = PauseInterval(raw_start, raw_end)
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionDataError(f"Session pause interval {index + 1} is invalid: {exc}") from exc
        if interval.start_ms < previous_end:
            raise SessionDataError("Session pause intervals overlap or are out of order.")
        if interval.end_ms is None and index != len(raw_intervals) - 1:
            raise SessionDataError("Only the final pause interval may still be open.")
        if interval.end_ms is not None:
            previous_end = interval.end_ms

        if close_at_ms is None:
            intervals.append(interval)
            continue
        start_ms = min(interval.start_ms, close_at_ms)
        end_ms = min(
            close_at_ms if interval.end_ms is None else interval.end_ms,
            close_at_ms,
        )
        if end_ms > start_ms:
            intervals.append(PauseInterval(start_ms, end_ms))
    return tuple(intervals)


def pause_intervals_payload(intervals: tuple[PauseInterval, ...]) -> list[dict[str, int | None]]:
    """Return the manifest representation after reusing the schema validator."""
    payload = [asdict(interval) for interval in intervals]
    pause_intervals_from_manifest({"pause_intervals": payload})
    return payload


def load_timeline(paths: SessionPaths) -> list[SwitchEvent]:
    payload = _load_json_object(paths.timeline)
    if payload.get("schema_version") != TIMELINE_SCHEMA_VERSION:
        raise SessionDataError("Unsupported timeline schema version.")
    if payload.get("session_id") != load_manifest(paths)["session_id"]:
        raise SessionDataError("Timeline session id does not match the manifest.")
    raw_events = payload.get("events")
    if not isinstance(raw_events, list):
        raise SessionDataError("Timeline events must be a list.")
    if not all(isinstance(event, dict) for event in raw_events):
        raise SessionDataError("Every timeline event must be an object.")
    try:
        return [_switch_event_from_payload(event) for event in raw_events]
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionDataError(f"Timeline contains an invalid switch event: {exc}") from exc


def write_timeline(paths: SessionPaths, events: list[SwitchEvent]) -> None:
    manifest = load_manifest(paths)
    payload = {
        "schema_version": TIMELINE_SCHEMA_VERSION,
        "session_id": manifest["session_id"],
        "events": [asdict(event) for event in events],
    }
    _atomic_write_json(paths.timeline, payload)


@dataclass(frozen=True)
class TimelineJournalRecovery:
    events: tuple[SwitchEvent, ...]
    truncated_tail: bool


def create_timeline_journal(paths: SessionPaths) -> None:
    manifest = load_manifest(paths)
    header = {
        "record_type": "header",
        "schema_version": TIMELINE_JOURNAL_SCHEMA_VERSION,
        "session_id": manifest["session_id"],
    }
    _write_new_synced_line(paths.timeline_journal, header)


def load_timeline_journal(paths: SessionPaths) -> TimelineJournalRecovery:
    try:
        if paths.root.is_dir():
            ensure_private_application_directory(paths.root)
        contents = paths.timeline_journal.read_bytes()
        protect_private_application_file(paths.timeline_journal)
    except OSError as exc:
        raise SessionDataError(f"Could not read {paths.timeline_journal.name}: {exc}") from exc

    complete_prefix, truncated_tail = _complete_line_prefix(contents)
    complete_lines = complete_prefix.splitlines()
    if not complete_lines:
        raise SessionDataError("Timeline journal does not contain a complete header.")

    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(complete_lines, start=1):
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SessionDataError(
                f"Timeline journal record {line_number} is corrupt: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise SessionDataError(f"Timeline journal record {line_number} must be a JSON object.")
        records.append(record)

    manifest = load_manifest(paths)
    header = records[0]
    if (
        header.get("record_type") != "header"
        or header.get("schema_version") != TIMELINE_JOURNAL_SCHEMA_VERSION
        or header.get("session_id") != manifest["session_id"]
    ):
        raise SessionDataError("Timeline journal header does not match the session.")

    events: list[SwitchEvent] = []
    for line_number, record in enumerate(records[1:], start=2):
        if record.get("record_type") != "switch_event":
            raise SessionDataError(
                f"Timeline journal record {line_number} has an unknown record type."
            )
        try:
            event = _switch_event_from_payload(record)
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionDataError(
                f"Timeline journal record {line_number} is invalid: {exc}"
            ) from exc
        if events and event.at_ms < events[-1].at_ms:
            raise SessionDataError("Timeline journal switch timestamps are out of order.")
        events.append(event)
    return TimelineJournalRecovery(events=tuple(events), truncated_tail=truncated_tail)


def append_timeline_event(paths: SessionPaths, event: SwitchEvent) -> None:
    recovery = load_timeline_journal(paths)
    if recovery.truncated_tail:
        raise SessionDataError(
            "Timeline journal has an incomplete tail and must be recovered before appending."
        )
    if recovery.events and event.at_ms < recovery.events[-1].at_ms:
        raise SessionDataError("Timeline events must be appended in media-time order.")
    record = {"record_type": "switch_event", **asdict(event)}
    _append_synced_line(paths.timeline_journal, record)


def recover_timeline_journal(paths: SessionPaths) -> TimelineJournalRecovery:
    recovery = load_timeline_journal(paths)
    if not recovery.truncated_tail:
        return recovery
    contents = paths.timeline_journal.read_bytes()
    complete_prefix, _ = _complete_line_prefix(contents)
    _atomic_write_bytes(paths.timeline_journal, complete_prefix)
    return TimelineJournalRecovery(events=recovery.events, truncated_tail=True)


def compact_timeline_journal(paths: SessionPaths) -> TimelineJournalRecovery:
    recovery = recover_timeline_journal(paths)
    write_timeline(paths, list(recovery.events))
    return recovery


def resolve_session_path(paths: SessionPaths, relative_path: str) -> Path:
    normalized = _validated_relative_path(relative_path)
    root = paths.root.resolve()
    candidate = (root / Path(*normalized.parts)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SessionDataError("Session path escapes the session folder.") from exc
    return candidate


def source_spec_from_manifest(manifest: dict[str, object]) -> PreviewSpec:
    """Read the saved grid used for both source validation and camera cropping."""
    raw_spec = manifest.get("source_grid")
    if not isinstance(raw_spec, dict):
        raise SessionDataError("Session manifest has no source-grid specification.")
    try:
        if "columns" in raw_spec or "rows" in raw_spec:
            dimensions = tuple(raw_spec[key] for key in ("width", "height", "fps"))
            if any(type(value) is not int for value in dimensions):
                raise ValueError("Source-grid dimensions and frame rate must be integers.")
            return SourceGridSpec(
                width=raw_spec["width"],
                height=raw_spec["height"],
                fps=raw_spec["fps"],
                columns=raw_spec["columns"],
                rows=raw_spec["rows"],
            )
        return PreviewSpec(
            width=int(raw_spec["width"]),
            height=int(raw_spec["height"]),
            fps=int(raw_spec["fps"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionDataError(f"Session source-grid specification is invalid: {exc}") from exc


def final_spec_from_manifest(
    manifest: dict[str, object],
) -> PreviewSpec:
    """Restore a take's output dimensions without changing legacy sessions."""
    raw = manifest.get("final_video_spec")
    if raw is None:
        return PreviewSpec(width=1920, height=1080, fps=30)
    if not isinstance(raw, dict):
        raise SessionDataError("Session final-video specification must be an object.")
    try:
        values = tuple(raw[key] for key in ("width", "height", "fps"))
        if any(type(value) is not int for value in values):
            raise ValueError("Dimensions and frame rate must be integers.")
        width, height, fps = values
        if not (0 < width <= 3840 and 0 < height <= 2160 and 0 < fps <= 60):
            raise ValueError("Final-video dimensions or frame rate are outside supported bounds.")
        return PreviewSpec(width=width, height=height, fps=fps)
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionDataError(f"Session final-video specification is invalid: {exc}") from exc


def screen_spec_from_manifest(manifest: dict[str, object]) -> PreviewSpec:
    """Restore capture dimensions separately from final presentation dimensions."""
    final_spec = final_spec_from_manifest(manifest)
    if "screen_source_spec" not in manifest:
        return final_spec
    raw = manifest["screen_source_spec"]
    if not isinstance(raw, dict):
        raise SessionDataError("Session screen-source specification must be an object.")
    try:
        values = tuple(raw[key] for key in ("width", "height", "fps"))
        if any(type(value) is not int for value in values):
            raise ValueError("Dimensions and frame rate must be integers.")
        width, height, fps = values
        if width > final_spec.width or height > final_spec.height or fps != final_spec.fps:
            raise ValueError("Screen capture must fit the final-video dimensions and frame rate.")
        return PreviewSpec(width=width, height=height, fps=fps)
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionDataError(f"Session screen-source specification is invalid: {exc}") from exc


def _validate_manifest(manifest: dict[str, Any], paths: SessionPaths) -> None:
    final_spec_from_manifest(manifest)
    screen_spec_from_manifest(manifest)
    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version not in {
        SESSION_SCHEMA_VERSION,
        COMPACT_SOURCE_SCHEMA_VERSION,
    }:
        raise SessionDataError("Unsupported session schema version.")
    source_grid = manifest.get("source_grid")
    explicit_layout = isinstance(source_grid, dict) and (
        "columns" in source_grid or "rows" in source_grid
    )
    if explicit_layout != (schema_version == COMPACT_SOURCE_SCHEMA_VERSION):
        raise SessionDataError("Session schema does not match its source-grid layout.")
    if explicit_layout:
        source_spec_from_manifest(manifest)
    session_id = manifest.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise SessionDataError("Session manifest requires a session id.")
    storage_layout = manifest.get("storage_layout")
    if storage_layout not in {None, SESSION_COLLECTION_LAYOUT}:
        raise SessionDataError("Session manifest has an unsupported storage layout.")
    if storage_layout == SESSION_COLLECTION_LAYOUT:
        collection = _collection_root_from_session(paths.root, session_id)
        if paths.video_folder_root is None or paths.video_folder.resolve() != collection:
            raise SessionDataError("Session collection path does not match its manifest.")
    elif paths.video_folder_root is not None:
        raise SessionDataError("A legacy session cannot publish outside its session folder.")
    try:
        SessionState(str(manifest.get("state")))
    except ValueError as exc:
        raise SessionDataError("Session manifest contains an invalid state.") from exc

    path_values = manifest.get("paths")
    if not isinstance(path_values, dict):
        raise SessionDataError("Session manifest paths must be an object.")
    for name, value in path_values.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise SessionDataError("Session path names and values must be strings.")
        if name == "final_output":
            _validated_output_filename(value)
        else:
            resolve_session_path(paths, value)
    if "recording_name" in manifest:
        raw_recording_name = manifest.get("recording_name")
        if raw_recording_name is not None and not isinstance(raw_recording_name, str):
            raise SessionDataError("Session recording name must be text or null.")
        try:
            recording_name = normalize_recording_name(raw_recording_name)
        except RecordingNameError as exc:
            raise SessionDataError(f"Session recording name is invalid: {exc}") from exc
        if raw_recording_name is not None and recording_name != raw_recording_name:
            raise SessionDataError("Session recording name is not normalized.")
        expected_output = f"{recording_name}.mp4" if recording_name else DEFAULT_FINAL_OUTPUT_NAME
        if path_values.get("final_output") != expected_output:
            raise SessionDataError("Session recording name does not match its final output.")
    pause_intervals_from_manifest(manifest)
    final_video_start_ms = manifest.get("final_video_start_ms")
    if final_video_start_ms is not None and (
        isinstance(final_video_start_ms, bool)
        or not isinstance(final_video_start_ms, int)
        or final_video_start_ms < 0
    ):
        raise SessionDataError("Session final-video start must be a non-negative integer or null.")
    try:
        presentation_layout = overlay_layout_from_manifest(manifest)
        program_view_events = program_view_events_from_manifest(manifest)
    except ValueError as exc:
        raise SessionDataError(str(exc)) from exc
    if presentation_layout is None and program_view_events:
        raise SessionDataError("Program view events require presentation settings.")


def _validated_session_id(value: str) -> str:
    if not value.isascii() or not value.isalnum() or len(value) < 8:
        raise ValueError("Session id must contain at least eight letters or digits.")
    return value


def _collection_root_from_session(root: Path, session_id: str) -> Path:
    _validated_session_id(session_id)
    candidate = root.expanduser()
    if candidate.name != session_id or candidate.parent.name != SESSION_COLLECTION_WORKSPACE:
        raise SessionDataError("Session recovery data is outside a supported collection layout.")
    if (
        candidate.is_symlink()
        or candidate.parent.is_symlink()
        or candidate.parent.parent.is_symlink()
    ):
        raise SessionDataError("Session collection paths cannot be links.")
    collection = candidate.parent.parent
    if not collection.name.startswith(SESSION_FOLDER_PREFIX):
        raise SessionDataError("Session recovery data is outside a GazeCut collection.")
    return collection.resolve()


def _require_available_video_name(collection: Path, final_output_name: str) -> None:
    stem = Path(final_output_name).stem
    requested = {
        name.casefold()
        for name in (
            final_output_name,
            f"{stem}.srt",
            f"{stem}_describe.txt",
            f"{stem}_publishing_review.json",
        )
    }
    try:
        occupied = any(
            unicodedata.normalize("NFC", child.name).casefold() in requested
            for child in collection.iterdir()
        )
    except OSError as exc:
        raise RecordingNameError("The active session folder could not be checked.") from exc
    if occupied:
        raise RecordingNameError(
            f'A video or publishing file for "{final_output_name}" already exists in this session. '
            "Choose a different name."
        )


def _validated_relative_path(value: str) -> PurePosixPath:
    if not value or "\\" in value:
        raise SessionDataError("Session paths must use non-empty forward-slash relative paths.")
    candidate = PurePosixPath(value)
    if candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise SessionDataError("Session paths must stay inside the session folder.")
    if ":" in candidate.parts[0]:
        raise SessionDataError("Session paths cannot contain a drive prefix.")
    return candidate


def _validated_output_filename(value: str) -> str:
    try:
        candidate = _validated_relative_path(value)
    except SessionDataError as exc:
        raise SessionDataError(f"Final output filename is invalid: {exc}") from exc
    if len(candidate.parts) != 1 or candidate.suffix.casefold() != ".mp4":
        raise SessionDataError("Final output must be one MP4 filename inside the session folder.")
    try:
        normalized_stem = normalize_recording_name(candidate.stem)
    except RecordingNameError as exc:
        raise SessionDataError(f"Final output filename is invalid: {exc}") from exc
    if normalized_stem != candidate.stem:
        raise SessionDataError("Final output filename is not normalized.")
    return candidate.name


def _load_json_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        protect_private_application_file(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionDataError(f"Could not read {path.name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SessionDataError(f"{path.name} must contain a JSON object.")
    return payload


def _switch_event_from_payload(payload: dict[str, Any]) -> SwitchEvent:
    best_angle = payload.get("best_angle_degrees")
    second_angle = payload.get("second_best_angle_degrees")
    face_detected = payload.get("face_detected", True)
    if not isinstance(face_detected, bool):
        raise ValueError("face_detected must be a boolean")
    return SwitchEvent(
        at_ms=int(payload["at_ms"]),
        camera_id=str(payload["camera_id"]),
        reason=str(payload["reason"]),
        best_angle_degrees=float(best_angle) if best_angle is not None else None,
        second_best_angle_degrees=(float(second_angle) if second_angle is not None else None),
        face_detected=face_detected,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, path)
        protect_private_application_file(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_new_synced_line(path: Path, payload: dict[str, Any]) -> None:
    encoded = _json_line(payload)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        protect_private_application_file(path)
    except OSError as exc:
        raise SessionDataError(f"Could not create {path.name}: {exc}") from exc


def _append_synced_line(path: Path, payload: dict[str, Any]) -> None:
    encoded = _json_line(payload)
    try:
        with path.open("ab") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        protect_private_application_file(path)
    except OSError as exc:
        raise SessionDataError(f"Could not append {path.name}: {exc}") from exc


def _json_line(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def _complete_line_prefix(contents: bytes) -> tuple[bytes, bool]:
    if contents.endswith(b"\n"):
        return contents, False
    final_newline = contents.rfind(b"\n")
    if final_newline < 0:
        return b"", bool(contents)
    return contents[: final_newline + 1], True


def _atomic_write_bytes(path: Path, contents: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        protect_private_application_file(path)
    except OSError as exc:
        raise SessionDataError(f"Could not recover {path.name}: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _utc_text(value: datetime | None = None) -> str:
    instant = value or datetime.now(UTC)
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")
