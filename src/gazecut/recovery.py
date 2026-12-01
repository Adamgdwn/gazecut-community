from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from gazecut.application_directories import protect_private_application_file
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.probe import MediaInfo, MediaProbeError, probe_media, validate_source_master
from gazecut.presentation import overlay_layout_from_manifest
from gazecut.session import (
    SESSION_COLLECTION_WORKSPACE,
    SESSION_FOLDER_PREFIX,
    SessionDataError,
    SessionPaths,
    SessionState,
    SwitchEvent,
    append_timeline_event,
    compact_timeline_journal,
    load_manifest,
    load_timeline,
    load_timeline_journal,
    resolve_session_path,
    screen_spec_from_manifest,
    session_paths_from_manifest,
    source_spec_from_manifest,
    update_manifest,
)
from gazecut.workflow import CompletedSession, RecordingWorkflowError, SyntheticDemoWorkflow

RECOVERY_STATES = frozenset(
    {
        SessionState.RECORDING,
        SessionState.SOURCE_COMPLETE,
        SessionState.RENDERING,
        SessionState.FAILED,
        SessionState.RECOVERABLE,
    }
)


@dataclass(frozen=True)
class RecoveryCandidate:
    paths: SessionPaths
    state: SessionState
    created_at_utc: str
    source_kind: str
    media_info: MediaInfo
    events: tuple[SwitchEvent, ...]
    truncated_journal_tail: bool


@dataclass(frozen=True)
class RecoveryIssue:
    session_root: Path
    message: str
    kind: Literal["missing_source", "unusable_source", "unavailable", "invalid_session"] = (
        "invalid_session"
    )


@dataclass(frozen=True)
class RecoveryScanResult:
    candidates: tuple[RecoveryCandidate, ...]
    issues: tuple[RecoveryIssue, ...]


def scan_recoverable_sessions(
    output_roots: Iterable[Path],
    executables: FfmpegExecutables,
    *,
    maximum_sessions: int = 50,
) -> RecoveryScanResult:
    """Inspect bounded session roots without changing retained user data."""
    if maximum_sessions <= 0:
        raise ValueError("Recovery scanning requires a positive session limit.")

    candidates: list[RecoveryCandidate] = []
    issues: list[RecoveryIssue] = []
    scanned = 0
    for output_root in _unique_roots(output_roots):
        if not output_root.is_dir():
            continue
        try:
            session_roots = _discover_session_roots(output_root)
        except OSError as exc:
            issues.append(
                RecoveryIssue(
                    output_root, f"Could not scan this output folder: {exc}", "unavailable"
                )
            )
            continue

        for session_root in session_roots:
            if scanned >= maximum_sessions:
                break
            scanned += 1
            try:
                candidate = _inspect_session(output_root, session_root, executables)
            except FileNotFoundError as exc:
                issues.append(RecoveryIssue(session_root, str(exc), "missing_source"))
                continue
            except MediaProbeError as exc:
                issues.append(RecoveryIssue(session_root, str(exc), "unusable_source"))
                continue
            except OSError as exc:
                issues.append(RecoveryIssue(session_root, str(exc), "unavailable"))
                continue
            except (SessionDataError, ValueError) as exc:
                issues.append(
                    RecoveryIssue(
                        session_root.resolve(strict=False),
                        f"This interrupted session needs manual attention: {exc}",
                    )
                )
                continue
            if candidate is not None:
                candidates.append(candidate)
        if scanned >= maximum_sessions:
            break

    candidates.sort(key=lambda item: item.created_at_utc, reverse=True)
    return RecoveryScanResult(tuple(candidates), tuple(issues))


def _discover_session_roots(output_root: Path) -> tuple[Path, ...]:
    """Find legacy roots plus private per-video roots inside collection folders."""
    roots: list[Path] = []
    containers = (
        child for child in output_root.iterdir() if child.name.startswith(SESSION_FOLDER_PREFIX)
    )
    for container in containers:
        if (
            container.is_symlink()
            or not container.is_dir()
            or (container / "session.json").is_file()
        ):
            roots.append(container)
            continue
        workspace = container / SESSION_COLLECTION_WORKSPACE
        if not workspace.exists() and not workspace.is_symlink():
            continue
        if workspace.is_symlink() or not workspace.is_dir():
            roots.append(workspace)
            continue
        roots.extend(child for child in workspace.iterdir() if child.is_dir() or child.is_symlink())
    return tuple(sorted(roots, key=_modified_time, reverse=True))


def recover_and_render(
    workflow: SyntheticDemoWorkflow,
    candidate: RecoveryCandidate,
    *,
    cancel_event: threading.Event | None = None,
) -> CompletedSession:
    """Repair only the safe journal tail, then reuse the existing guarded renderer."""
    manifest = load_manifest(candidate.paths)
    state = SessionState(manifest["state"])
    if state not in RECOVERY_STATES:
        raise RecordingWorkflowError(f"Session state {state.value} is not recoverable.")

    # When finalization completed (RENDERING state), timeline.json holds the
    # aligned event timestamps written by finish_source_recording(). Load those
    # directly. Compacting the journal would overwrite the alignment with raw
    # (unshifted) timestamps, displacing every cut by the recording startup gap.
    if state == SessionState.RENDERING and candidate.paths.timeline.is_file():
        try:
            events = load_timeline(candidate.paths)
        except SessionDataError:
            events = []
        if not events and candidate.paths.timeline_journal.is_file():
            events = list(compact_timeline_journal(candidate.paths).events)
    elif candidate.paths.timeline_journal.is_file():
        events = list(compact_timeline_journal(candidate.paths).events)
    else:
        events = load_timeline(candidate.paths)
    if not events:
        event = SwitchEvent(0, "camera_1", "recovery", face_detected=False)
        if candidate.paths.timeline_journal.is_file():
            append_timeline_event(candidate.paths, event)
            events = list(compact_timeline_journal(candidate.paths).events)
        else:
            raise RecordingWorkflowError(
                "The session has no committed directing event and no recovery journal."
            )

    update_manifest(
        candidate.paths,
        state=SessionState.RECOVERABLE,
        switch_events=[asdict(event) for event in events],
        last_error=None,
    )
    rendered = workflow.retry_render(candidate.paths, cancel_event=cancel_event)
    source = workflow.last_source
    if source is None:
        raise RecordingWorkflowError("The recovered source result was unavailable.")
    return CompletedSession(source=source, render=rendered)


def _inspect_session(
    output_root: Path,
    session_root: Path,
    executables: FfmpegExecutables,
) -> RecoveryCandidate | None:
    bounded_root = output_root.resolve()
    if session_root.is_symlink() or not session_root.is_dir():
        raise SessionDataError("Session folders cannot be links or non-directories.")
    resolved_session = session_root.resolve()
    try:
        resolved_session.relative_to(bounded_root)
    except ValueError as exc:
        raise SessionDataError("Session folder escapes the configured output root.") from exc

    initial_paths = SessionPaths(resolved_session)
    if not initial_paths.manifest.is_file():
        return None
    manifest = load_manifest(initial_paths)
    paths = session_paths_from_manifest(resolved_session, manifest)
    state = SessionState(manifest["state"])
    if state not in RECOVERY_STATES:
        return None

    source_relative = manifest["paths"].get("source_master")
    if not isinstance(source_relative, str):
        raise SessionDataError("Session manifest has no source-master path.")
    source_path = resolve_session_path(paths, source_relative)
    if source_path != paths.source_master.resolve():
        raise SessionDataError("The retained source master has an unsupported name.")
    if not source_path.is_file():
        raise FileNotFoundError("The retained source master is missing.")
    if source_path.stat().st_size <= 0:
        raise MediaProbeError("The retained source master is empty.")
    protect_private_application_file(source_path)

    source_spec = source_spec_from_manifest(manifest)
    media_info = probe_media(executables.ffprobe, source_path)
    validate_source_master(
        media_info,
        width=source_spec.width,
        height=source_spec.height,
        screen_dimensions=(
            (screen_spec_from_manifest(manifest).width, screen_spec_from_manifest(manifest).height)
            if overlay_layout_from_manifest(manifest) is not None
            else None
        ),
    )
    events, truncated_tail = _load_recovery_events(paths)
    created_at = manifest.get("created_at_utc")
    if not isinstance(created_at, str) or not created_at:
        raise SessionDataError("Session manifest has no creation timestamp.")
    source_kind = manifest.get("source_kind", "synthetic")
    if source_kind not in {"synthetic", "physical"}:
        raise SessionDataError("Session manifest has an unknown source kind.")
    return RecoveryCandidate(
        paths=paths,
        state=state,
        created_at_utc=created_at,
        source_kind=source_kind,
        media_info=media_info,
        events=events,
        truncated_journal_tail=truncated_tail,
    )


def _load_recovery_events(paths: SessionPaths) -> tuple[tuple[SwitchEvent, ...], bool]:
    if paths.timeline_journal.is_file():
        recovery = load_timeline_journal(paths)
        return recovery.events, recovery.truncated_tail
    if paths.timeline.is_file():
        return tuple(load_timeline(paths)), False
    raise SessionDataError("The decision timeline and journal are both missing.")


def _unique_roots(output_roots: Iterable[Path]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for root in output_roots:
        normalized = root.expanduser().resolve(strict=False)
        if normalized not in roots:
            roots.append(normalized)
    return tuple(roots)


def _modified_time(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
