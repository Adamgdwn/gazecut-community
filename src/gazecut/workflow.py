from __future__ import annotations

import logging
import math
import shutil
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from gazecut.application_directories import (
    prepare_private_application_file,
    protect_private_application_file,
)
from gazecut.calibration_profiles import CalibrationProfileReference
from gazecut.calibration_workflow import (
    DirectionObserver,
    build_physical_observer,
    director_tile_rgb,
)
from gazecut.director import (
    STABLE_PRESET,
    CameraCalibration,
    CameraDirectionSample,
    DirectionSample,
    DirectorEngine,
    DirectorPreset,
    DirectorStatus,
    DirectorUpdate,
)
from gazecut.media.backend import CaptureInputResolver
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.physical import (
    MINIMUM_MICROPHONE_PEAK_DBFS,
    PhysicalRecordingSession,
    source_spec_for_selection,
)
from gazecut.media.preview import (
    DEFAULT_PREVIEW_SPEC,
    PreviewFrame,
    PreviewSpec,
    SyntheticPreviewSession,
)
from gazecut.media.probe import (
    MediaInfo,
    MediaProbeError,
    probe_audio_peak_dbfs,
    probe_media,
    validate_source_master,
)
from gazecut.media.recording import (
    DEMO_FINAL_SPEC,
    DEMO_SOURCE_SPEC,
    UHD_FINAL_SPEC,
    SyntheticRecordingSession,
)
from gazecut.media.renderer import RenderResult, render_session
from gazecut.media.screen_capture import ScreenCaptureBackend, ScreenCaptureSource
from gazecut.physical_setup import (
    PhysicalCalibrationQuality,
    PhysicalRecordingSetup,
)
from gazecut.presentation import (
    OverlayLayout,
    ProgramView,
    ProgramViewEvent,
    overlay_layout_from_manifest,
    presentation_manifest_payload,
    program_view_events_payload,
)
from gazecut.session import (
    PauseInterval,
    RecordingNameError,
    SessionDataError,
    SessionPaths,
    SessionState,
    SwitchEvent,
    append_timeline_event,
    compact_timeline_journal,
    create_session,
    create_session_collection,
    default_session_root,
    ensure_available_video_name,
    final_spec_from_manifest,
    load_manifest,
    load_timeline,
    normalize_recording_name,
    pause_intervals_from_manifest,
    pause_intervals_payload,
    screen_spec_from_manifest,
    session_paths_from_manifest,
    source_spec_from_manifest,
    update_manifest,
    write_timeline,
)
from gazecut.synchronization import SyncMeasurement

BYTES_PER_GIB = 1024**3
PHYSICAL_RECORDING_BLOCK_GIB = 10
PHYSICAL_RECORDING_WARNING_GIB = 50
PHYSICAL_RECORDING_CRITICAL_GIB = 5
logger = logging.getLogger("gazecut.workflow")


class RecordingWorkflowError(RuntimeError):
    """Raised when the synthetic record-first workflow cannot preserve its contract."""


@dataclass(frozen=True)
class SourceRecordingResult:
    paths: SessionPaths
    media_info: MediaInfo
    events: tuple[SwitchEvent, ...]
    pause_intervals: tuple[PauseInterval, ...] = ()


@dataclass(frozen=True)
class CompletedSession:
    source: SourceRecordingResult
    render: RenderResult


@dataclass(frozen=True)
class StorageAssessment:
    free_bytes: int

    @property
    def free_gib(self) -> float:
        return self.free_bytes / BYTES_PER_GIB

    @property
    def blocked(self) -> bool:
        return self.free_bytes < PHYSICAL_RECORDING_BLOCK_GIB * BYTES_PER_GIB

    @property
    def warning(self) -> bool:
        return self.free_bytes < PHYSICAL_RECORDING_WARNING_GIB * BYTES_PER_GIB

    @property
    def critical(self) -> bool:
        return self.free_bytes < PHYSICAL_RECORDING_CRITICAL_GIB * BYTES_PER_GIB


class SyntheticDemoWorkflow:
    """Orchestrate one local synthetic session without owning any UI objects."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        *,
        ffmpeg_version: str,
        encoder: str,
        output_root: Path | None = None,
        source_spec: PreviewSpec = DEMO_SOURCE_SPEC,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        final_spec: PreviewSpec = DEMO_FINAL_SPEC,
        director_preset: DirectorPreset = STABLE_PRESET,
    ) -> None:
        if director_preset.preview_fps != preview_spec.fps:
            raise ValueError("Director and preview frame rates must match.")
        self.executables = executables
        self.ffmpeg_version = ffmpeg_version
        self.encoder = encoder
        self.output_root = output_root or default_session_root()
        self.session_folder: Path | None = None
        self.recording_name: str | None = None
        self.source_spec = source_spec
        self.preview_spec = preview_spec
        self.final_spec = final_spec
        self.director_preset = director_preset
        self.active_session: SyntheticPreviewSession | None = None
        self.current_paths: SessionPaths | None = None
        self.last_source: SourceRecordingResult | None = None
        self._stop_error: Exception | None = None
        self._director_lock = threading.RLock()
        self._director: DirectorEngine | None = None
        self._last_recording_sequence: int | None = None
        self._latest_media_at_ms: int | None = None
        self._pause_intervals: list[PauseInterval] = []
        self._pause_started_at_ms: int | None = None
        self._resume_pending = False
        self._last_director_diagnostic_second: int | None = None
        self._recording_preview_frame_count: int | None = None
        self._final_video_start_ms: int | None = None

    @property
    def recording_kind(self) -> str:
        return "synthetic"

    @property
    def director_status(self) -> DirectorStatus | None:
        with self._director_lock:
            if (
                self._director is None
                or not self._director.started
                or self._last_recording_sequence is None
            ):
                return None
            return self._director.status

    @property
    def recording_paused(self) -> bool:
        with self._director_lock:
            return self._pause_started_at_ms is not None

    @property
    def final_video_start_ms(self) -> int | None:
        """Return the source-media boundary chosen after capture becomes usable."""
        with self._director_lock:
            return self._final_video_start_ms

    def mark_final_video_start(self) -> int:
        """Start the operator-visible take at the latest analyzed media frame.

        Physical capture may need several seconds to open every approved input. The
        recoverable source keeps that preparation interval, while the final render
        begins at this durable boundary.
        """
        with self._director_lock:
            if self._final_video_start_ms is not None:
                return self._final_video_start_ms
            director = self._ready_director()
            at_ms = self._latest_media_at_ms
            paths = self.current_paths
            if at_ms is None or paths is None:
                raise RecordingWorkflowError(
                    "Wait for the first recording frame before starting the final video."
                )
            status = director.status
            self._persist_director_event(
                SwitchEvent(
                    at_ms,
                    status.current_camera_id,
                    "recording_start",
                    status.best_angle_degrees,
                    status.second_best_angle_degrees,
                    status.face_detected,
                )
            )
            update_manifest(paths, final_video_start_ms=at_ms)
            self._final_video_start_ms = at_ms
            self._resume_pending = True
            self._reset_direction_smoothing()
            logger.info("Final-video recording started at preview media time %d ms", at_ms)
            return at_ms

    def start_recording(self) -> SyntheticPreviewSession:
        if self.active_session is not None and self.active_session.is_running:
            raise RecordingWorkflowError("A recording is already running.")
        self._preflight_recording()
        with self._director_lock:
            self._latest_media_at_ms = None
            self._pause_intervals = []
            self._pause_started_at_ms = None
            self._resume_pending = False
            self._last_director_diagnostic_second = None
            self._recording_preview_frame_count = None
            self._final_video_start_ms = None

        collection_root: Path | None = None
        if self.recording_kind == "physical":
            if self.recording_name is None:
                raise RecordingNameError("Enter a name for this video before recording.")
            if self.session_folder is None:
                self.session_folder = create_session_collection(self.output_root)
            collection_root = self.session_folder
        paths = create_session(
            self.output_root,
            ffmpeg_version=self.ffmpeg_version,
            encoder=self.encoder,
            source_spec=self.source_spec,
            preview_spec=self.preview_spec,
            recording_name=self.recording_name,
            collection_root=collection_root,
            final_spec=self.final_spec,
        )
        try:
            with self._director_lock:
                self._director = DirectorEngine(
                    self._camera_calibrations(),
                    default_camera_id=self._default_camera_id(),
                    preset=self.director_preset,
                )
                self._last_recording_sequence = None
                prepare_private_application_file(paths.source_master)
                prepare_private_application_file(paths.capture_log)
                session = self._create_recording_session(paths)
            update_manifest(
                paths,
                state=SessionState.RECORDING,
                started_at_utc=_utc_now_text(),
                directing_preset=self.director_preset.name,
                automatic_cut_lead_ms=self.director_preset.automatic_cut_lead_ms,
                last_error=None,
                **self._manifest_updates(),
            )
        except Exception as exc:
            self._close_direction_observer()
            try:
                update_manifest(
                    paths,
                    state=SessionState.FAILED,
                    stopped_at_utc=_utc_now_text(),
                    last_error=str(exc),
                )
            except (OSError, SessionDataError):
                logger.exception("Could not mark a recording that failed during preparation")
            raise
        self.active_session = session
        self.current_paths = paths
        self.last_source = None
        self._stop_error = None
        try:
            session.start()
        except Exception as exc:
            self.active_session = None
            self._close_direction_observer()
            update_manifest(
                paths,
                state=SessionState.FAILED,
                stopped_at_utc=_utc_now_text(),
                last_error=str(exc),
            )
            raise

        return session

    def configure_output(self, output_root: Path, recording_name: str | None) -> None:
        """Configure the next local session before its recording process starts."""
        if self.active_session is not None:
            raise RecordingWorkflowError(
                "The recording destination cannot change after recording starts."
            )
        candidate = output_root.expanduser().resolve(strict=False)
        if candidate.exists() and not candidate.is_dir():
            raise RecordingWorkflowError("The recording destination is not a folder.")
        if self.session_folder is not None and candidate != self.output_root:
            raise RecordingWorkflowError(
                "The recording location is locked for this application session."
            )
        normalized_name = normalize_recording_name(recording_name)
        if self.recording_kind == "physical":
            if normalized_name is None:
                raise RecordingNameError("Enter a name for this video before recording.")
            if self.session_folder is not None:
                normalized_name = ensure_available_video_name(
                    self.session_folder,
                    normalized_name,
                )
        self.output_root = candidate
        self.recording_name = normalized_name

    def begin_new_session(self) -> None:
        """Keep the checked setup while releasing the completed session collection."""
        if self.active_session is not None:
            raise RecordingWorkflowError("A new session cannot start while a recording is active.")
        if self.current_paths is not None and self.last_source is None:
            raise RecordingWorkflowError(
                "Finish or recover the current recording before starting a new session."
            )
        with self._director_lock:
            self.session_folder = None
            self.recording_name = None
            self.current_paths = None
            self.last_source = None
            self._stop_error = None
            self._director = None
            self._last_recording_sequence = None
            self._latest_media_at_ms = None
            self._pause_intervals = []
            self._pause_started_at_ms = None
            self._resume_pending = False
            self._last_director_diagnostic_second = None
            self._recording_preview_frame_count = None
            self._final_video_start_ms = None

    def manual_cut(self, camera_id: str) -> DirectorUpdate:
        with self._director_lock:
            director = self._ready_director()
            update = director.manual_cut(camera_id, director.status.at_ms)
            self._persist_director_event(update.event)
            return update

    def set_director_auto(self, enabled: bool) -> DirectorStatus:
        with self._director_lock:
            director = self._ready_director()
            return director.set_auto(enabled, director.status.at_ms)

    def pause_recording(self) -> PauseInterval:
        """Begin a durable non-destructive pause at the latest source-media frame."""
        with self._director_lock:
            if self._pause_started_at_ms is not None:
                raise RecordingWorkflowError("The recording is already paused.")
            self._ready_director()
            if self._latest_media_at_ms is None:
                raise RecordingWorkflowError("Wait for the first recording frame before pausing.")
            paths = self.current_paths
            if paths is None:
                raise RecordingWorkflowError("No active session can be paused.")
            interval = PauseInterval(self._latest_media_at_ms)
            next_intervals = (*self._pause_intervals, interval)
            update_manifest(
                paths,
                pause_intervals=pause_intervals_payload(next_intervals),
            )
            self._pause_intervals = list(next_intervals)
            self._pause_started_at_ms = interval.start_ms
            self._resume_pending = False
            self._reset_direction_smoothing()
            logger.info("Recording paused at source media time %d ms", interval.start_ms)
            return interval

    def resume_recording(self) -> PauseInterval:
        """Close the active pause at the latest source-media frame."""
        with self._director_lock:
            if self._pause_started_at_ms is None or not self._pause_intervals:
                raise RecordingWorkflowError("The recording is not paused.")
            if self._latest_media_at_ms is None:
                raise RecordingWorkflowError("The source-media time is unavailable.")
            paths = self.current_paths
            if paths is None:
                raise RecordingWorkflowError("No active session can be resumed.")
            completed = PauseInterval(
                self._pause_started_at_ms,
                max(self._latest_media_at_ms, self._pause_started_at_ms),
            )
            next_intervals = (*self._pause_intervals[:-1], completed)
            update_manifest(
                paths,
                pause_intervals=pause_intervals_payload(next_intervals),
            )
            self._pause_intervals = list(next_intervals)
            self._pause_started_at_ms = None
            self._resume_pending = True
            self._reset_direction_smoothing()
            logger.info(
                "Recording resumed after a %d ms pause",
                completed.end_ms - completed.start_ms if completed.end_ms is not None else 0,
            )
            return completed

    def stop_recording(self) -> None:
        session = self.active_session
        if session is None:
            return
        runtime_error = session.error_message
        try:
            session.stop()
        except Exception as exc:
            self._stop_error = exc
        finally:
            self._recording_preview_frame_count = session.snapshot().published_frames
            self.active_session = None
            self._close_direction_observer()
        if runtime_error is not None and self._stop_error is None:
            self._stop_error = RecordingWorkflowError(runtime_error)

    def finish_source_recording(self) -> SourceRecordingResult:
        paths = self.current_paths
        if paths is None:
            raise RecordingWorkflowError("No synthetic recording is active.")

        if self.active_session is not None:
            self.stop_recording()
        stop_error = self._stop_error
        self._stop_error = None

        try:
            for private_path in (paths.source_master, paths.capture_log):
                if private_path.is_file():
                    protect_private_application_file(private_path)
            source_info = probe_media(self.executables.ffprobe, paths.source_master)
            screen_spec = screen_spec_from_manifest(load_manifest(paths))
            validate_source_master(
                source_info,
                width=self.source_spec.width,
                height=self.source_spec.height,
                screen_dimensions=(
                    (
                        screen_spec.width,
                        screen_spec.height,
                    )
                    if getattr(self, "presentation_enabled", False)
                    else None
                ),
            )
            self._validate_recorded_source(source_info)
        except MediaProbeError as exc:
            # A failed stop usually explains an unreadable source, so report it first.
            message = str(exc)
            if stop_error is not None:
                message = f"Recording cleanup failed: {stop_error} Source check: {exc}"
            state = (
                SessionState.RECOVERABLE
                if paths.source_master.is_file() and paths.source_master.stat().st_size > 0
                else SessionState.FAILED
            )
            update_manifest(
                paths,
                state=state,
                stopped_at_utc=_utc_now_text(),
                last_error=message,
            )
            raise RecordingWorkflowError(message) from (stop_error or exc)

        try:
            recovery = compact_timeline_journal(paths)
            events = recovery.events
            if not events:
                append_timeline_event(
                    paths,
                    SwitchEvent(
                        0,
                        "camera_1",
                        "recovery",
                        face_detected=False,
                    ),
                )
                events = compact_timeline_journal(paths).events
        except SessionDataError as exc:
            message = f"The decision timeline could not be recovered safely: {exc}"
            update_manifest(
                paths,
                state=SessionState.RECOVERABLE,
                stopped_at_utc=_utc_now_text(),
                source_result=_source_result(source_info),
                last_error=message,
            )
            raise RecordingWorkflowError(message) from exc
        pause_intervals = pause_intervals_from_manifest(
            {"pause_intervals": pause_intervals_payload(tuple(self._pause_intervals))},
            close_at_ms=max(0, round(source_info.duration_seconds * 1000)),
        )
        timeline_offset_ms = self._recording_timeline_alignment_ms(source_info)
        final_video_start_ms = self._final_video_start_ms
        if timeline_offset_ms > 0:
            duration_ms = max(0, round(source_info.duration_seconds * 1000))
            events = tuple(
                event
                if event.at_ms == 0 and event.reason in {"session_start", "recovery"}
                else replace(event, at_ms=min(event.at_ms + timeline_offset_ms, duration_ms))
                for event in events
            )
            pause_intervals = tuple(
                PauseInterval(
                    min(interval.start_ms + timeline_offset_ms, duration_ms),
                    (
                        None
                        if interval.end_ms is None
                        else min(interval.end_ms + timeline_offset_ms, duration_ms)
                    ),
                )
                for interval in pause_intervals
                if interval.start_ms + timeline_offset_ms < duration_ms
            )
            write_timeline(paths, list(events))
            self._align_additional_recording_timelines(timeline_offset_ms, duration_ms)
            if final_video_start_ms is not None:
                final_video_start_ms = min(
                    final_video_start_ms + timeline_offset_ms,
                    max(0, duration_ms - 1),
                )
            logger.info(
                "Aligned recording decisions by +%d ms using %d drained preview frames",
                timeline_offset_ms,
                self._recording_preview_frame_count,
            )
        self._final_video_start_ms = final_video_start_ms
        self._pause_intervals = list(pause_intervals)
        self._pause_started_at_ms = None
        self._resume_pending = False
        result = SourceRecordingResult(
            paths=paths,
            media_info=source_info,
            events=events,
            pause_intervals=pause_intervals,
        )
        self.last_source = result
        if stop_error is not None:
            message = f"Recording cleanup failed: {stop_error}"
            update_manifest(
                paths,
                state=SessionState.RECOVERABLE,
                stopped_at_utc=_utc_now_text(),
                switch_events=[asdict(event) for event in events],
                pause_intervals=pause_intervals_payload(pause_intervals),
                final_video_start_ms=final_video_start_ms,
                source_result=_source_result(source_info),
                last_error=message,
                **self._manifest_updates(),
            )
            raise RecordingWorkflowError(message) from stop_error

        update_manifest(
            paths,
            state=SessionState.SOURCE_COMPLETE,
            stopped_at_utc=_utc_now_text(),
            switch_events=[asdict(event) for event in events],
            pause_intervals=pause_intervals_payload(pause_intervals),
            final_video_start_ms=final_video_start_ms,
            source_result=_source_result(source_info),
            last_error=None,
            **self._manifest_updates(),
        )
        return result

    def render_current(self, *, cancel_event=None) -> RenderResult:
        source = self.last_source
        if source is None:
            paths = self.current_paths
            if paths is None:
                raise RecordingWorkflowError("No source recording is available to render.")
            source = self._load_source(paths)
            self.last_source = source
        manifest = load_manifest(source.paths)
        source_spec = source_spec_from_manifest(manifest)
        validate_source_master(
            source.media_info, width=source_spec.width, height=source_spec.height
        )
        render_spec = final_spec_from_manifest(manifest)
        return render_session(
            self.executables,
            source.paths,
            list(source.events),
            source.media_info,
            pause_intervals=source.pause_intervals,
            encoder=self.encoder,
            source_spec=source_spec,
            final_spec=render_spec,
            cancel_event=cancel_event,
        )

    def finish_and_render(self, *, cancel_event=None) -> CompletedSession:
        source = self.finish_source_recording()
        rendered = self.render_current(cancel_event=cancel_event)
        return CompletedSession(source=source, render=rendered)

    def retry_render(self, paths: SessionPaths, *, cancel_event=None) -> RenderResult:
        self.last_source = self._load_source(paths)
        self.current_paths = self.last_source.paths
        return self.render_current(cancel_event=cancel_event)

    def _load_source(self, paths: SessionPaths) -> SourceRecordingResult:
        manifest = load_manifest(paths)
        source_spec = source_spec_from_manifest(manifest)
        paths = session_paths_from_manifest(paths.root, manifest)
        if manifest["state"] not in {
            SessionState.SOURCE_COMPLETE.value,
            SessionState.RENDERING.value,
            SessionState.COMPLETE.value,
            SessionState.RECOVERABLE.value,
        }:
            raise RecordingWorkflowError(
                f"Session state {manifest['state']} does not contain a renderable source."
            )
        if paths.source_master.is_file():
            protect_private_application_file(paths.source_master)
        source_info = probe_media(self.executables.ffprobe, paths.source_master)
        validate_source_master(
            source_info,
            width=source_spec.width,
            height=source_spec.height,
            screen_dimensions=(
                (
                    screen_spec_from_manifest(manifest).width,
                    screen_spec_from_manifest(manifest).height,
                )
                if overlay_layout_from_manifest(manifest) is not None
                else None
            ),
        )
        self._validate_recorded_source(source_info)
        events = tuple(load_timeline(paths))
        pause_intervals = pause_intervals_from_manifest(
            manifest,
            close_at_ms=max(0, round(source_info.duration_seconds * 1000)),
        )
        return SourceRecordingResult(
            paths=paths,
            media_info=source_info,
            events=events,
            pause_intervals=pause_intervals,
        )

    def _observe_recording_frame(self, frame: PreviewFrame) -> None:
        with self._director_lock:
            director = self._director
            if director is None:
                raise RecordingWorkflowError("The recording director is unavailable.")
            at_ms = round(frame.sequence * 1000 / self.preview_spec.fps)
            previous_sequence = self._last_recording_sequence
            if previous_sequence is None:
                update = director.start(0)
                if frame.sequence != 0:
                    # The capacity-one preview handoff replaces frames under a
                    # startup burst, so the first observed frame may arrive
                    # late; adopt it as a gap instead of aborting the take.
                    logger.warning(
                        "Recording observation began at media frame %s; treating "
                        "the skipped startup frames as a directing gap",
                        frame.sequence,
                    )
                    self._persist_director_event(update.event)
                    self._reset_direction_smoothing()
                    update = director.observe(DirectionSample.gap(at_ms))
            elif frame.sequence <= previous_sequence:
                raise RecordingWorkflowError("Recording preview frame sequence regressed.")
            elif self._pause_started_at_ms is not None:
                if frame.sequence != previous_sequence + 1:
                    self._reset_direction_smoothing()
                self._last_recording_sequence = frame.sequence
                self._latest_media_at_ms = at_ms
                return
            elif self._resume_pending:
                self._reset_direction_smoothing()
                update = director.observe(DirectionSample.gap(at_ms))
                self._resume_pending = False
            else:
                # The observer consumes a capacity-one latest-frame handoff. A busy
                # workstation may therefore skip preview sequence numbers even while
                # fresh frames continue to arrive. Analyze the newest frame instead of
                # turning every expected replacement into a gap; the direction
                # observer itself rejects real analysis gaps longer than its bounded
                # continuity window.
                update = self._observe_director_frame(director, frame, at_ms)
            self._persist_director_event(update.event)
            self._log_director_status(update.status)
            self._last_recording_sequence = frame.sequence
            self._latest_media_at_ms = at_ms

    def _persist_director_event(self, event: SwitchEvent | None) -> None:
        if event is None:
            return
        paths = self.current_paths
        if paths is None:
            raise RecordingWorkflowError("No session is available for the director event.")
        append_timeline_event(paths, event)
        logger.info(
            "Director cut at_ms=%d camera=%s reason=%s best_deg=%s second_deg=%s",
            event.at_ms,
            event.camera_id,
            event.reason,
            _diagnostic_angle(event.best_angle_degrees),
            _diagnostic_angle(event.second_best_angle_degrees),
        )

    def _log_director_status(self, status: DirectorStatus) -> None:
        """Record one privacy-safe decision summary per media second."""
        second = status.at_ms // 1000
        if second == self._last_director_diagnostic_second:
            return
        self._last_director_diagnostic_second = second
        logger.info(
            "Director status at_ms=%d current=%s face=%s accepted=%s pending=%s "
            "ambiguous=%s best_deg=%s second_deg=%s",
            status.at_ms,
            status.current_camera_id,
            status.face_detected,
            status.accepted_camera_id or "none",
            status.pending_camera_id or "none",
            status.ambiguous,
            _diagnostic_angle(status.best_angle_degrees),
            _diagnostic_angle(status.second_best_angle_degrees),
        )

    def _ready_director(self) -> DirectorEngine:
        director = self._director
        if director is None or not director.started or self._last_recording_sequence is None:
            raise RecordingWorkflowError(
                "Wait for the first recording frame before using director controls."
            )
        if self._pause_started_at_ms is not None:
            raise RecordingWorkflowError("Resume recording before using the director controls.")
        return director

    def _preflight_recording(self) -> None:
        return

    def _validate_recorded_source(self, _source_info: MediaInfo) -> None:
        return

    def _camera_calibrations(self) -> tuple[CameraCalibration, ...]:
        return _demo_calibrations()

    def _default_camera_id(self) -> str:
        return "camera_1"

    def _create_recording_session(self, paths: SessionPaths) -> SyntheticRecordingSession:
        return SyntheticRecordingSession(
            self.executables,
            source_master=paths.source_master,
            capture_log=paths.capture_log,
            encoder=self.encoder,
            preview_spec=self.preview_spec,
            source_spec=self.source_spec,
            frame_observer=self._observe_recording_frame,
        )

    def _direction_sample(self, _frame: PreviewFrame, at_ms: int) -> DirectionSample:
        return DirectionSample(
            at_ms=at_ms,
            face_detected=True,
            direction_vector=_demo_direction(at_ms),
        )

    def _observe_director_frame(
        self,
        director: DirectorEngine,
        frame: PreviewFrame,
        at_ms: int,
    ) -> DirectorUpdate:
        return director.observe(self._direction_sample(frame, at_ms))

    def _reset_direction_smoothing(self) -> None:
        return

    def _close_direction_observer(self) -> None:
        return

    def _manifest_updates(self) -> dict[str, object]:
        return {"source_kind": "synthetic"}

    def _recording_timeline_alignment_ms(self, _source_info: MediaInfo) -> int:
        return 0

    def _align_additional_recording_timelines(
        self,
        _offset_ms: int,
        _duration_ms: int,
    ) -> None:
        return


class PhysicalRecordingWorkflow(SyntheticDemoWorkflow):
    """Record one checked physical setup without persisting endpoint or face identity."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        *,
        ffmpeg_version: str,
        encoder: str,
        setup: PhysicalRecordingSetup,
        calibrations: tuple[CameraCalibration, ...],
        calibration_quality: tuple[PhysicalCalibrationQuality, ...],
        calibration_profile: CalibrationProfileReference | None = None,
        output_root: Path | None = None,
        source_spec: PreviewSpec | None = None,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        final_spec: PreviewSpec | None = None,
        director_preset: DirectorPreset = STABLE_PRESET,
        observer_factory: Callable[[], DirectionObserver] | None = None,
        prepared_observer: DirectionObserver | None = None,
        audio_signal_probe: Callable[[Path, Path], float] | None = None,
        input_router: CaptureInputResolver | None = None,
    ) -> None:
        source_spec = source_spec or source_spec_for_selection(setup.input_selection)
        final_spec = final_spec or (
            UHD_FINAL_SPEC if source_spec.tile_width >= 3840 else DEMO_FINAL_SPEC
        )
        super().__init__(
            executables,
            ffmpeg_version=ffmpeg_version,
            encoder=encoder,
            output_root=output_root,
            source_spec=source_spec,
            preview_spec=preview_spec,
            final_spec=final_spec,
            director_preset=director_preset,
        )
        if {calibration.camera_id for calibration in calibrations} != {
            camera.camera_id for camera in setup.cameras
        }:
            raise ValueError("Physical calibration does not match the selected camera slots.")
        if {quality.camera_id for quality in calibration_quality} != {
            camera.camera_id for camera in setup.cameras
        }:
            raise ValueError("Calibration quality does not match the selected camera slots.")
        self.setup = setup
        self.calibrations = calibrations
        self.calibration_quality = calibration_quality
        self.calibration_profile = calibration_profile
        self.input_router = input_router
        self._observer_factory = observer_factory or (
            lambda: build_physical_observer(len(self.setup.cameras))
        )
        self._prepared_observer = prepared_observer
        if self._prepared_observer is not None:
            self._prepared_observer.set_smoothing_alpha(self.director_preset.smoothing_alpha)
        self._direction_observer: DirectionObserver | None = None
        self._audio_signal_probe = audio_signal_probe or probe_audio_peak_dbfs
        self.last_audio_peak_dbfs: float | None = None
        self._screen_capture_source: ScreenCaptureSource | None = None
        self._screen_capture_backend: ScreenCaptureBackend | None = None
        self._presentation_layout: OverlayLayout | None = None
        self._presentation_start_view = ProgramView.SCREEN_WITH_CAMERA
        self._program_view_events: tuple[ProgramViewEvent, ...] = ()

    @property
    def recording_kind(self) -> str:
        return "physical"

    def storage_assessment(self) -> StorageAssessment:
        return assess_storage_capacity(self.output_root)

    @property
    def presentation_enabled(self) -> bool:
        return self._presentation_layout is not None

    @property
    def presentation_layout(self) -> OverlayLayout | None:
        return self._presentation_layout

    @property
    def screen_capture_source(self) -> ScreenCaptureSource | None:
        return self._screen_capture_source

    @property
    def presentation_start_view(self) -> ProgramView:
        return self._presentation_start_view

    @property
    def current_program_view(self) -> ProgramView | None:
        return self._program_view_events[-1].view if self._program_view_events else None

    def configure_presentation(
        self,
        source: ScreenCaptureSource | None,
        backend: ScreenCaptureBackend | None,
        layout: OverlayLayout | None,
    ) -> None:
        """Configure or disable the next take's ephemeral screen selection."""
        if self.active_session is not None:
            raise RecordingWorkflowError(
                "Presentation choices cannot change during an active recording."
            )
        supplied = (source is not None, backend is not None, layout is not None)
        if any(supplied) and not all(supplied):
            raise ValueError("Presentation source, backend, and layout must be provided together.")
        if layout is not None:
            layout.geometry(self.final_spec)
        self._screen_capture_source = source
        self._screen_capture_backend = backend
        self._presentation_layout = layout
        if layout is None:
            self._presentation_start_view = ProgramView.SCREEN_WITH_CAMERA
        self._program_view_events = ()

    def set_presentation_start_view(self, view: ProgramView) -> None:
        """Choose the next take's opening scene without changing display capture."""
        if not self.presentation_enabled or self.active_session is not None:
            raise RecordingWorkflowError(
                "Choose the opening view before starting a Screen + camera recording."
            )
        self._presentation_start_view = ProgramView(view)

    def begin_new_session(self) -> None:
        """Keep display consent while clearing the completed take's scene history."""
        super().begin_new_session()
        with self._director_lock:
            self._program_view_events = ()

    def set_program_view(self, view: ProgramView) -> ProgramViewEvent:
        """Persist a screen/full-camera choice without changing the director."""
        if (
            not self.presentation_enabled
            or self.active_session is None
            or not self.active_session.is_running
        ):
            raise RecordingWorkflowError("No active presentation recording can change views.")
        with self._director_lock:
            self._ready_director()
            if self._latest_media_at_ms is None:
                raise RecordingWorkflowError("Wait for the first recording frame before switching.")
            resolved = ProgramView(view)
            if self._program_view_events and self._program_view_events[-1].view is resolved:
                return self._program_view_events[-1]
            event = ProgramViewEvent(self._latest_media_at_ms, resolved)
            next_events = (*self._program_view_events, event)
            paths = self.current_paths
            if paths is None:
                raise RecordingWorkflowError("No active session can save a program-view change.")
            update_manifest(paths, program_view_events=program_view_events_payload(next_events))
            self._program_view_events = next_events
            return event

    def set_director_preset(self, preset: DirectorPreset) -> None:
        if self.active_session is not None or self.current_paths is not None:
            raise RecordingWorkflowError(
                "Directing response cannot change after a recording has started."
            )
        if preset.preview_fps != self.preview_spec.fps:
            raise ValueError("Director and preview frame rates must match.")
        self.director_preset = preset
        if self._prepared_observer is not None:
            self._prepared_observer.set_smoothing_alpha(preset.smoothing_alpha)

    def apply_sync_measurement(self, measurement: SyncMeasurement) -> None:
        if self.active_session is not None or self.current_paths is not None:
            raise RecordingWorkflowError(
                "Synchronization cannot change after a recording has started."
            )
        self.setup = self.setup.with_sync_plan(measurement.delay_plan)

    def apply_frame_corrections(
        self,
        corrections: tuple[tuple[str, int], ...],
    ) -> None:
        if self.active_session is not None:
            raise RecordingWorkflowError(
                "Synchronization cannot change during an active recording."
            )
        self.setup = self.setup.with_frame_corrections(corrections)

    def close(self) -> None:
        """Release the calibration observer and any approved presentation display."""
        self._close_direction_observer()
        observer = self._prepared_observer
        self._prepared_observer = None
        if observer is not None:
            observer.close()
        backend = self._screen_capture_backend
        self._screen_capture_source = None
        self._screen_capture_backend = None
        self._presentation_layout = None
        self._program_view_events = ()
        if backend is not None:
            backend.close()

    def _preflight_recording(self) -> None:
        self.last_audio_peak_dbfs = None
        self._program_view_events = (
            (ProgramViewEvent(0, self.presentation_start_view),)
            if self.presentation_enabled
            else ()
        )
        assessment = self.storage_assessment()
        if assessment.blocked:
            raise RecordingWorkflowError(
                f"Recording needs at least {PHYSICAL_RECORDING_BLOCK_GIB} GB free; "
                f"{assessment.free_gib:.1f} GB is available."
            )

    def _validate_recorded_source(self, source_info: MediaInfo) -> None:
        peak_dbfs = self._audio_signal_probe(self.executables.ffmpeg, source_info.path)
        self.last_audio_peak_dbfs = peak_dbfs
        if not math.isfinite(peak_dbfs) or peak_dbfs < MINIMUM_MICROPHONE_PEAK_DBFS:
            rendered_peak = "-inf" if not math.isfinite(peak_dbfs) else f"{peak_dbfs:.1f}"
            raise MediaProbeError(
                "Recorded microphone signal is effectively silent "
                f"({rendered_peak} dBFS); choose another microphone or check its "
                "mute and input-level settings."
            )

    def _camera_calibrations(self) -> tuple[CameraCalibration, ...]:
        return self.calibrations

    def _default_camera_id(self) -> str:
        return self.setup.default_camera_id

    def _create_recording_session(self, paths: SessionPaths) -> PhysicalRecordingSession:
        observer = self._prepared_observer
        self._prepared_observer = None
        self._direction_observer = observer or self._observer_factory()
        self._direction_observer.set_smoothing_alpha(self.director_preset.smoothing_alpha)
        self._direction_observer.begin_timeline()
        return PhysicalRecordingSession(
            self.executables,
            self.setup,
            source_master=paths.source_master,
            capture_log=paths.capture_log,
            encoder=self.encoder,
            router=self.input_router,
            preview_spec=self.preview_spec,
            source_spec=self.source_spec,
            screen_capture_source=self._screen_capture_source,
            screen_capture_backend=self._screen_capture_backend,
            screen_spec=self.screen_recording_spec,
            frame_observer=self._observe_recording_frame,
        )

    @property
    def screen_recording_spec(self) -> PreviewSpec:
        """Retain available screen detail and defer enlargement to final rendering."""
        source = self._screen_capture_source
        if source is None:
            return self.final_spec
        scale = min(
            1.0, self.final_spec.width / source.width, self.final_spec.height / source.height
        )
        return PreviewSpec(
            width=max(2, int(source.width * scale) // 2 * 2),
            height=max(2, int(source.height * scale) // 2 * 2),
            fps=self.final_spec.fps,
        )

    def _observe_director_frame(
        self,
        director: DirectorEngine,
        frame: PreviewFrame,
        at_ms: int,
    ) -> DirectorUpdate:
        observer = self._direction_observer
        if observer is None:
            raise RecordingWorkflowError("The local recording observer is unavailable.")
        rgb_tiles = tuple(
            director_tile_rgb(frame, self.preview_spec, camera.tile_index)
            for camera in self.setup.cameras
        )
        samples = observer.observe_camera_rgb_frames(rgb_tiles, at_ms)
        return director.observe_camera_views(
            tuple(
                CameraDirectionSample(camera.camera_id, sample)
                for camera, sample in zip(self.setup.cameras, samples, strict=True)
            )
        )

    def _reset_direction_smoothing(self) -> None:
        if self._direction_observer is not None:
            self._direction_observer.reset_smoothing()

    def _close_direction_observer(self) -> None:
        observer = self._direction_observer
        self._direction_observer = None
        if observer is not None:
            observer.close()

    def _manifest_updates(self) -> dict[str, object]:
        updates: dict[str, object] = {
            "source_kind": "physical",
            "setup_key": self.setup.setup_key,
            "cameras": self.setup.manifest_cameras(),
            "audio": self.setup.manifest_audio(),
            "synchronization_method": self.setup.sync_method,
            "calibration_profile": (
                self.calibration_profile.manifest_payload()
                if self.calibration_profile is not None
                else None
            ),
            "calibration_quality": [
                quality.manifest_payload() for quality in self.calibration_quality
            ],
        }
        if self._presentation_layout is not None:
            updates.update(
                {
                    "presentation": presentation_manifest_payload(self._presentation_layout),
                    "screen_source_spec": asdict(self.screen_recording_spec),
                    "program_view_events": program_view_events_payload(self._program_view_events),
                }
            )
        return updates

    def _recording_timeline_alignment_ms(self, source_info: MediaInfo) -> int:
        """Measure missing leading preview media against the camera stream only."""
        frame_count = self._recording_preview_frame_count
        if frame_count is None or frame_count <= 0:
            return 0
        video_end = source_info.video_end_time_seconds
        if video_end is None:
            logger.warning(
                "Camera stream endpoint unavailable; leaving preview decisions unshifted"
            )
            return 0
        source_duration_ms = max(0, round(video_end * 1000))
        preview_duration_ms = round(frame_count * 1000 / self.preview_spec.fps)
        offset_ms = source_duration_ms - preview_duration_ms
        frame_duration_ms = max(1, round(1000 / self.preview_spec.fps))
        return offset_ms if offset_ms >= frame_duration_ms else 0

    def _align_additional_recording_timelines(
        self,
        offset_ms: int,
        duration_ms: int,
    ) -> None:
        self._program_view_events = tuple(
            event
            if index == 0 and event.at_ms == 0
            else replace(event, at_ms=min(event.at_ms + offset_ms, duration_ms))
            for index, event in enumerate(self._program_view_events)
        )


def _demo_calibrations() -> tuple[CameraCalibration, ...]:
    return (
        CameraCalibration("camera_1", (0.0, 0.0, 1.0), 14.0),
        CameraCalibration("camera_2", (0.5, 0.0, 0.8660254038), 14.0),
        CameraCalibration("camera_3", (-0.5, 0.0, 0.8660254038), 14.0),
    )


def _demo_direction(at_ms: int) -> tuple[float, float, float]:
    if at_ms < 500:
        return (0.0, 0.0, 1.0)
    if at_ms < 3500:
        return (0.5, 0.0, 0.8660254038)
    return (-0.5, 0.0, 0.8660254038)


def _utc_now_text() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _diagnostic_angle(value: float | None) -> str:
    return "none" if value is None else f"{value:.2f}"


def _source_result(source_info: MediaInfo) -> dict[str, object]:
    return {
        "status": "complete",
        "duration_seconds": source_info.duration_seconds,
        "video_end_time_seconds": source_info.video_end_time_seconds,
        "size_bytes": source_info.size_bytes,
        "width": source_info.video_width,
        "height": source_info.video_height,
        "video_codec": source_info.video_codec,
        "audio_codec": source_info.audio_codec,
        "audio_sample_rate_hz": source_info.audio_sample_rate_hz,
        "audio_channels": source_info.audio_channels,
        "video_stream_count": (len(source_info.video_streams) if source_info.video_streams else 1),
        "video_start_time_seconds": source_info.video_start_time_seconds,
        "audio_start_time_seconds": source_info.audio_start_time_seconds,
        "synchronized_start_time_seconds": source_info.synchronized_start_time_seconds,
    }


def assess_storage_capacity(output_root: Path) -> StorageAssessment:
    candidate = output_root.expanduser().resolve()
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            raise RecordingWorkflowError(
                "The recording destination does not have an accessible parent folder."
            )
        candidate = parent
    try:
        usage = shutil.disk_usage(candidate)
    except OSError as exc:
        raise RecordingWorkflowError(
            "GazeCut could not check free space for the recording destination."
        ) from exc
    return StorageAssessment(free_bytes=usage.free)
