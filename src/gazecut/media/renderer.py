from __future__ import annotations

import logging
import math
import os
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from gazecut.application_directories import (
    prepare_private_application_file,
    protect_private_application_file,
)
from gazecut.director import RESPONSIVE_PRESET, STABLE_PRESET
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import (
    MINIMUM_MICROPHONE_PEAK_DBFS,
    MediaInfo,
    MediaProbeError,
    probe_audio_peak_dbfs,
    probe_media,
    validate_final_output,
)
from gazecut.media.recording import final_video_bitrate, h264_encoder_arguments
from gazecut.presentation import (
    OverlayLayout,
    ProgramView,
    ProgramViewEvent,
    overlay_layout_from_manifest,
    presentation_manifest_payload,
    program_view_events_from_manifest,
    program_view_events_payload,
)
from gazecut.session import (
    PauseInterval,
    SessionPaths,
    SessionState,
    SwitchEvent,
    load_manifest,
    pause_intervals_from_manifest,
    pause_intervals_payload,
    update_manifest,
)

logger = logging.getLogger("gazecut.renderer")

MAX_AUTOMATIC_CUT_LEAD_MS = 2_000
_DIRECTOR_PRESETS = (STABLE_PRESET, RESPONSIVE_PRESET)


class RenderError(RuntimeError):
    """Raised when a retryable render does not produce a validated final file."""


class RenderCancelled(RenderError):
    """Raised when the operator cancels rendering."""


class RecordingAudioError(RenderError):
    """The kept take has no usable microphone signal; rendering cannot restore it."""


@dataclass(frozen=True)
class RenderResult:
    output_path: Path
    duration_seconds: float
    size_bytes: int
    width: int
    height: int


@dataclass(frozen=True)
class RenderEditPlan:
    events: tuple[SwitchEvent, ...]
    kept_segments: tuple[tuple[float, float], ...]
    duration_seconds: float
    removed_seconds: float


@dataclass(frozen=True)
class ProgramViewEditPlan:
    events: tuple[ProgramViewEvent, ...]


def normalize_timeline(
    events: list[SwitchEvent],
    *,
    duration_seconds: float,
    fps: int,
    default_camera_id: str = "camera_1",
) -> list[SwitchEvent]:
    if duration_seconds <= 0:
        raise ValueError("Source duration must be positive.")
    if fps <= 0:
        raise ValueError("Frame rate must be positive.")

    duration_ms = max(0, round(duration_seconds * 1000))
    frame_ms = max(1, round(1000 / fps))
    ordered = sorted(events, key=lambda event: event.at_ms)
    clamped = [replace(event, at_ms=min(max(event.at_ms, 0), duration_ms)) for event in ordered]
    if not clamped:
        clamped.append(SwitchEvent(0, default_camera_id, "session_start"))
    elif clamped[0].at_ms > 0:
        clamped.insert(0, SwitchEvent(0, default_camera_id, "session_start"))

    normalized: list[SwitchEvent] = []
    for event in clamped:
        if normalized and event.camera_id == normalized[-1].camera_id:
            continue
        if normalized and event.at_ms - normalized[-1].at_ms < frame_ms:
            continue
        normalized.append(event)
    return normalized


def _automatic_cut_lead_from_manifest(manifest: dict[str, object]) -> int:
    stored_lead = manifest.get("automatic_cut_lead_ms")
    if (
        not isinstance(stored_lead, bool)
        and isinstance(stored_lead, int)
        and 0 <= stored_lead <= MAX_AUTOMATIC_CUT_LEAD_MS
    ):
        return stored_lead
    preset_name = manifest.get("directing_preset")
    for preset in _DIRECTOR_PRESETS:
        if preset_name == preset.name:
            return preset.automatic_cut_lead_ms
    return 0


def _anticipate_automatic_cuts(
    events: list[SwitchEvent],
    *,
    lead_ms: int,
    fps: int,
    edit_boundaries_ms: tuple[int, ...] = (),
) -> list[SwitchEvent]:
    """Move automatic cuts earlier without crossing a prior cut or removed pause."""
    if lead_ms < 0 or lead_ms > MAX_AUTOMATIC_CUT_LEAD_MS:
        raise ValueError(
            f"Automatic cut lead must be between zero and {MAX_AUTOMATIC_CUT_LEAD_MS} ms."
        )
    if lead_ms == 0:
        return events
    frame_ms = max(1, round(1000 / fps))
    anticipated: list[SwitchEvent] = []
    for event in events:
        at_ms = event.at_ms
        if event.reason == "automatic" and anticipated:
            edit_floor_ms = max(
                (boundary for boundary in edit_boundaries_ms if boundary <= at_ms),
                default=0,
            )
            at_ms = max(
                anticipated[-1].at_ms + frame_ms,
                edit_floor_ms,
                at_ms - lead_ms,
            )
        anticipated.append(replace(event, at_ms=at_ms))
    return anticipated


def _fifties_screen_mask_filter() -> str:
    """Return a CRT mask with matching horizontal and vertical corner depth."""
    return (
        "geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':"
        "a='if(lte(abs((Y-H/2)/(H/2)),"
        "1-0.328*pow(abs((X-W/2)/(W/2)),2.88))*"
        "lte(abs((X-W/2)/(W/2)),"
        "1-0.246*pow(abs((Y-H/2)/(H/2)),2.88)),255,0)'"
    )


def normalize_program_view_timeline(
    events: list[ProgramViewEvent],
    *,
    duration_seconds: float,
    fps: int,
) -> list[ProgramViewEvent]:
    if duration_seconds <= 0:
        raise ValueError("Source duration must be positive.")
    if fps <= 0:
        raise ValueError("Frame rate must be positive.")

    duration_ms = max(0, round(duration_seconds * 1000))
    frame_ms = max(1, round(1000 / fps))
    ordered = sorted(events, key=lambda event: event.at_ms)
    clamped = [replace(event, at_ms=min(event.at_ms, duration_ms)) for event in ordered]
    if not clamped:
        clamped.append(ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA))
    elif clamped[0].at_ms > 0:
        clamped.insert(0, ProgramViewEvent(0, ProgramView.SCREEN_WITH_CAMERA))

    normalized: list[ProgramViewEvent] = []
    for event in clamped:
        if normalized and event.view == normalized[-1].view:
            continue
        if normalized and event.at_ms - normalized[-1].at_ms < frame_ms:
            continue
        normalized.append(event)
    return normalized


def build_program_view_edit_plan(
    events: list[ProgramViewEvent],
    pause_intervals: tuple[PauseInterval, ...],
    *,
    source_duration_seconds: float,
    fps: int,
) -> ProgramViewEditPlan:
    """Compress operator program-view choices around the same final-video pauses."""
    if source_duration_seconds <= 0:
        raise ValueError("Source duration must be positive.")
    source_duration_ms = max(1, round(source_duration_seconds * 1000))
    pauses = pause_intervals_from_manifest(
        {"pause_intervals": pause_intervals_payload(pause_intervals)},
        close_at_ms=source_duration_ms,
    )
    edited_events: list[ProgramViewEvent] = []
    ordered = sorted(events, key=lambda item: item.at_ms)
    for event in ordered:
        removed_before_ms = 0
        omitted = False
        for pause in pauses:
            assert pause.end_ms is not None
            if event.at_ms < pause.start_ms:
                break
            if event.at_ms < pause.end_ms:
                omitted = True
                break
            removed_before_ms += pause.end_ms - pause.start_ms
        if not omitted:
            edited_events.append(replace(event, at_ms=max(0, event.at_ms - removed_before_ms)))
    # Removing startup footage must preserve the selected opening scene unless a
    # switch already applies at the first kept frame.
    if ordered and ordered[0].at_ms == 0 and (not edited_events or edited_events[0].at_ms > 0):
        edited_events.insert(0, ordered[0])
    edited_duration_seconds = source_duration_seconds - sum(
        (pause.end_ms - pause.start_ms) / 1000 for pause in pauses if pause.end_ms is not None
    )
    return ProgramViewEditPlan(
        events=tuple(
            normalize_program_view_timeline(
                edited_events,
                duration_seconds=edited_duration_seconds,
                fps=fps,
            )
        )
    )


def build_render_edit_plan(
    events: list[SwitchEvent],
    pause_intervals: tuple[PauseInterval, ...],
    *,
    source_duration_seconds: float,
    fps: int,
    automatic_cut_lead_ms: int = 0,
) -> RenderEditPlan:
    """Compress source-time decisions around paused intervals for final rendering."""
    if source_duration_seconds <= 0:
        raise ValueError("Source duration must be positive.")
    source_duration_ms = max(1, round(source_duration_seconds * 1000))
    pauses = pause_intervals_from_manifest(
        {"pause_intervals": pause_intervals_payload(pause_intervals)},
        close_at_ms=source_duration_ms,
    )
    if not pauses:
        baseline = normalize_timeline(
            events,
            duration_seconds=source_duration_seconds,
            fps=fps,
        )
        normalized = normalize_timeline(
            _anticipate_automatic_cuts(
                baseline,
                lead_ms=automatic_cut_lead_ms,
                fps=fps,
            ),
            duration_seconds=source_duration_seconds,
            fps=fps,
        )
        return RenderEditPlan(
            events=tuple(normalized),
            kept_segments=(),
            duration_seconds=source_duration_seconds,
            removed_seconds=0.0,
        )

    kept_segments_ms: list[tuple[int, int]] = []
    cursor_ms = 0
    for pause in pauses:
        assert pause.end_ms is not None
        if pause.start_ms > cursor_ms:
            kept_segments_ms.append((cursor_ms, pause.start_ms))
        cursor_ms = pause.end_ms
    if cursor_ms < source_duration_ms:
        kept_segments_ms.append((cursor_ms, source_duration_ms))
    edited_duration_ms = sum(end_ms - start_ms for start_ms, end_ms in kept_segments_ms)
    if edited_duration_ms <= 0:
        raise ValueError(
            "The entire recording is paused. Resume and record some material before stopping."
        )

    edited_events: list[SwitchEvent] = []
    for event in sorted(events, key=lambda item: item.at_ms):
        removed_before_ms = 0
        omitted = False
        for pause in pauses:
            assert pause.end_ms is not None
            if event.at_ms < pause.start_ms:
                break
            if event.at_ms < pause.end_ms:
                omitted = True
                break
            removed_before_ms += pause.end_ms - pause.start_ms
        if not omitted:
            edited_events.append(replace(event, at_ms=max(0, event.at_ms - removed_before_ms)))
    edited_duration_seconds = edited_duration_ms / 1000
    edit_boundaries_ms = tuple(
        sum(end_ms - start_ms for start_ms, end_ms in kept_segments_ms[:index])
        for index in range(1, len(kept_segments_ms))
    )
    baseline = normalize_timeline(
        edited_events,
        duration_seconds=edited_duration_seconds,
        fps=fps,
    )
    normalized = normalize_timeline(
        _anticipate_automatic_cuts(
            baseline,
            lead_ms=automatic_cut_lead_ms,
            fps=fps,
            edit_boundaries_ms=edit_boundaries_ms,
        ),
        duration_seconds=edited_duration_seconds,
        fps=fps,
    )
    return RenderEditPlan(
        events=tuple(normalized),
        kept_segments=tuple(
            (start_ms / 1000, end_ms / 1000) for start_ms, end_ms in kept_segments_ms
        ),
        duration_seconds=edited_duration_seconds,
        removed_seconds=(source_duration_ms - edited_duration_ms) / 1000,
    )


def write_render_commands(
    path: Path,
    events: list[SwitchEvent],
    source_spec: PreviewSpec,
) -> None:
    if not events:
        raise ValueError("At least one switch event is required for rendering.")
    lines: list[str] = []
    for event in events:
        x, y = tile_coordinates(event.camera_id, source_spec)
        lines.append(
            f"{event.at_ms / 1000:.3f} [enter] crop@selector x {x}, [enter] crop@selector y {y};"
        )
    prepare_private_application_file(path)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    protect_private_application_file(path)


def write_program_view_commands(
    path: Path,
    events: list[ProgramViewEvent],
) -> None:
    if not events:
        raise ValueError("At least one program view event is required for presentation rendering.")
    lines = [
        f"{event.at_ms / 1000:.3f} [enter] streamselect@program map "
        f"{0 if event.view is ProgramView.SCREEN_WITH_CAMERA else 1};"
        for event in events
    ]
    prepare_private_application_file(path)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    protect_private_application_file(path)


def _segment_time_ranges(
    kept_segments: tuple[tuple[float, float], ...],
) -> list[tuple[float, float, float, float]]:
    """Return (final_start_s, final_end_s, src_start_s, src_end_s) for each kept segment."""
    result = []
    cursor = 0.0
    for src_start, src_end in kept_segments:
        duration = src_end - src_start
        result.append((cursor, cursor + duration, src_start, src_end))
        cursor += duration
    return result


def _switch_events_for_segment(
    events: tuple[SwitchEvent, ...],
    final_start_ms: int,
    final_end_ms: int,
) -> list[SwitchEvent]:
    """Extract gaze switch events for one segment, timestamps relative to segment start."""
    carry_camera = "camera_1"
    for event in events:
        if event.at_ms <= final_start_ms:
            carry_camera = event.camera_id
        else:
            break
    result: list[SwitchEvent] = [SwitchEvent(0, carry_camera, "session_start")]
    for event in events:
        if event.at_ms <= final_start_ms:
            continue
        if event.at_ms >= final_end_ms:
            break
        result.append(SwitchEvent(event.at_ms - final_start_ms, event.camera_id, event.reason))
    deduped: list[SwitchEvent] = []
    for ev in result:
        if not deduped or ev.camera_id != deduped[-1].camera_id:
            deduped.append(ev)
    return deduped


def _program_view_events_for_segment(
    events: tuple[ProgramViewEvent, ...],
    final_start_ms: int,
    final_end_ms: int,
) -> list[ProgramViewEvent]:
    """Extract program view events for one segment, timestamps relative to segment start."""
    carry_view = ProgramView.SCREEN_WITH_CAMERA
    for event in events:
        if event.at_ms <= final_start_ms:
            carry_view = event.view
        else:
            break
    result: list[ProgramViewEvent] = [ProgramViewEvent(0, carry_view)]
    for event in events:
        if event.at_ms <= final_start_ms:
            continue
        if event.at_ms >= final_end_ms:
            break
        result.append(ProgramViewEvent(event.at_ms - final_start_ms, event.view))
    deduped: list[ProgramViewEvent] = []
    for ev in result:
        if not deduped or ev.view != deduped[-1].view:
            deduped.append(ev)
    return deduped


def tile_coordinates(camera_id: str, source_spec: PreviewSpec) -> tuple[int, int]:
    coordinates = {
        f"camera_{index + 1}": (
            (index % source_spec.grid_columns) * source_spec.tile_width,
            (index // source_spec.grid_columns) * source_spec.tile_height,
        )
        for index in range(source_spec.grid_columns * source_spec.grid_rows)
    }
    try:
        return coordinates[camera_id]
    except KeyError as exc:
        raise ValueError(f"Unknown camera id: {camera_id}") from exc


def build_render_command(
    ffmpeg: Path,
    paths: SessionPaths,
    events: list[SwitchEvent],
    *,
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    kept_segments: tuple[tuple[float, float], ...] = (),
    presentation_layout: OverlayLayout | None = None,
    program_view_events: tuple[ProgramViewEvent, ...] = (),
) -> tuple[str, ...]:
    if not events:
        raise ValueError("At least one switch event is required for rendering.")
    if presentation_layout is not None:
        if not program_view_events:
            raise ValueError(
                "At least one program view event is required for presentation rendering."
            )
        return _build_presentation_render_command(
            ffmpeg,
            paths,
            events,
            encoder=encoder,
            source_spec=source_spec,
            final_spec=final_spec,
            kept_segments=kept_segments,
            layout=presentation_layout,
            program_view_events=program_view_events,
        )
    if program_view_events:
        raise ValueError("Program view events require a presentation layout.")
    initial_x, initial_y = tile_coordinates(events[0].camera_id, source_spec)
    selector_filter = (
        f"sendcmd=f={paths.render_commands.name},"
        f"crop@selector=w={source_spec.tile_width}:h={source_spec.tile_height}:"
        f"x={initial_x}:y={initial_y},"
        f"scale={final_spec.width}:{final_spec.height}:flags=lanczos,"
        "setsar=1,format=yuv420p"
    )
    input_arguments = (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-y",
        "-i",
        paths.source_master.name,
    )
    if kept_segments:
        filter_parts: list[str] = []
        for index, (start_seconds, end_seconds) in enumerate(kept_segments):
            if start_seconds < 0 or end_seconds <= start_seconds:
                raise ValueError("Render segments must have positive ordered durations.")
            filter_parts.extend(
                (
                    f"[0:v:0]trim=start={start_seconds:.3f}:end={end_seconds:.3f},"
                    f"setpts=PTS-STARTPTS[v{index}]",
                    f"[0:a:0]atrim=start={start_seconds:.3f}:end={end_seconds:.3f},"
                    f"asetpts=PTS-STARTPTS[a{index}]",
                )
            )
        if len(kept_segments) == 1:
            edited_video = "v0"
            edited_audio = "a0"
        else:
            concat_inputs = "".join(f"[v{index}][a{index}]" for index in range(len(kept_segments)))
            filter_parts.append(
                f"{concat_inputs}concat=n={len(kept_segments)}:v=1:a=1[editedv][editeda]"
            )
            edited_video = "editedv"
            edited_audio = "editeda"
        filter_parts.append(f"[{edited_video}]{selector_filter}[outv]")
        filter_arguments = (
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[outv]",
            "-map",
            f"[{edited_audio}]",
        )
    else:
        filter_arguments = (
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            selector_filter,
        )
    return (
        *input_arguments,
        *filter_arguments,
        *h264_encoder_arguments(encoder, bitrate=final_video_bitrate(final_spec)),
        "-fps_mode",
        "cfr",
        "-r",
        str(final_spec.fps),
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        paths.partial_output.name,
    )


def _build_presentation_render_command(
    ffmpeg: Path,
    paths: SessionPaths,
    events: list[SwitchEvent],
    *,
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    kept_segments: tuple[tuple[float, float], ...],
    layout: OverlayLayout,
    program_view_events: tuple[ProgramViewEvent, ...],
) -> tuple[str, ...]:
    initial_x, initial_y = tile_coordinates(events[0].camera_id, source_spec)
    geometry = layout.geometry(final_spec)
    inner_width = geometry.width - (2 * geometry.border_px)
    inner_height = geometry.height - (2 * geometry.border_px)
    initial_view = program_view_events[0].view
    input_arguments = (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-y",
        "-i",
        paths.source_master.name,
    )
    filter_parts: list[str] = []
    if kept_segments:
        for index, (start_seconds, end_seconds) in enumerate(kept_segments):
            if start_seconds < 0 or end_seconds <= start_seconds:
                raise ValueError("Render segments must have positive ordered durations.")
            filter_parts.extend(
                (
                    f"[0:v:0]trim=start={start_seconds:.3f}:end={end_seconds:.3f},"
                    f"setpts=PTS-STARTPTS[grid{index}]",
                    f"[0:v:1]trim=start={start_seconds:.3f}:end={end_seconds:.3f},"
                    f"setpts=PTS-STARTPTS[screen{index}]",
                    f"[0:a:0]atrim=start={start_seconds:.3f}:end={end_seconds:.3f},"
                    f"asetpts=PTS-STARTPTS[audio{index}]",
                )
            )
        if len(kept_segments) == 1:
            grid_input = "grid0"
            screen_input = "screen0"
            audio_input = "audio0"
        else:
            concat_inputs = "".join(
                f"[grid{index}][screen{index}][audio{index}]" for index in range(len(kept_segments))
            )
            filter_parts.append(
                f"{concat_inputs}concat=n={len(kept_segments)}:v=2:a=1"
                "[edited_grid][edited_screen][edited_audio]"
            )
            grid_input = "edited_grid"
            screen_input = "edited_screen"
            audio_input = "edited_audio"
    else:
        grid_input = "0:v:0"
        screen_input = "0:v:1"
        audio_input = "0:a:0"

    filter_parts.extend(
        (
            f"[{grid_input}]sendcmd=f={paths.render_commands.name},"
            f"crop@selector=w={source_spec.tile_width}:h={source_spec.tile_height}:"
            f"x={initial_x}:y={initial_y},scale={final_spec.width}:{final_spec.height}:flags=lanczos,"
            "setsar=1,format=yuv420p[directed_camera]",
            "[directed_camera]split=2[full_camera][overlay_camera_source]",
            f"[{screen_input}]scale={final_spec.width}:{final_spec.height}:"
            "force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={final_spec.width}:{final_spec.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            "setsar=1,format=yuv420p[screen_program]",
            f"[overlay_camera_source]scale={inner_width}:{inner_height}:"
            "force_original_aspect_ratio=increase,"
            f"crop={inner_width}:{inner_height}:(iw-ow)/2:(ih-oh)/2,setsar=1,"
            f"pad={geometry.width}:{geometry.height}:{geometry.border_px}:"
            f"{geometry.border_px}:color=0x2b2522,format=yuva420p,"
            f"{_fifties_screen_mask_filter()}[overlay_camera]",
            f"[screen_program][overlay_camera]overlay=x={geometry.x}:y={geometry.y}:"
            "shortest=1:eof_action=endall:repeatlast=0[screen_with_camera]",
            f"[screen_with_camera]sendcmd=f={paths.program_view_commands.name}[program_commands]",
            "[program_commands][full_camera]streamselect@program=inputs=2:"
            f"map={0 if initial_view is ProgramView.SCREEN_WITH_CAMERA else 1}[outv]",
        )
    )
    return (
        *input_arguments,
        "-filter_complex",
        ";".join(filter_parts),
        "-map",
        "[outv]",
        "-map",
        f"[{audio_input}]" if kept_segments else audio_input,
        *h264_encoder_arguments(encoder, bitrate=final_video_bitrate(final_spec)),
        "-fps_mode",
        "cfr",
        "-r",
        str(final_spec.fps),
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        paths.partial_output.name,
    )


def _build_segment_plain_command(
    ffmpeg: Path,
    source_path: Path,
    commands_path: Path,
    *,
    src_start: float,
    src_end: float,
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    initial_camera_id: str,
    output_path: Path,
) -> tuple[str, ...]:
    """Build a per-segment render command for non-presentation sessions."""
    initial_x, initial_y = tile_coordinates(initial_camera_id, source_spec)
    video_filter = (
        f"trim=start={src_start:.3f}:end={src_end:.3f},setpts=PTS-STARTPTS,"
        f"sendcmd=f={commands_path.name},"
        f"crop@selector=w={source_spec.tile_width}:h={source_spec.tile_height}:"
        f"x={initial_x}:y={initial_y},"
        f"scale={final_spec.width}:{final_spec.height}:flags=lanczos,"
        "setsar=1,format=yuv420p"
    )
    audio_filter = f"atrim=start={src_start:.3f}:end={src_end:.3f},asetpts=PTS-STARTPTS"
    return (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-y",
        "-i",
        source_path.name,
        "-vf",
        video_filter,
        "-af",
        audio_filter,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        *h264_encoder_arguments(encoder, bitrate=final_video_bitrate(final_spec)),
        "-fps_mode",
        "cfr",
        "-r",
        str(final_spec.fps),
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-f",
        "mp4",
        output_path.name,
    )


def _build_segment_presentation_command(
    ffmpeg: Path,
    source_path: Path,
    commands_path: Path,
    program_view_commands_path: Path,
    layout: OverlayLayout,
    *,
    src_start: float,
    src_end: float,
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    initial_camera_id: str,
    initial_view: ProgramView,
    output_path: Path,
) -> tuple[str, ...]:
    """Build a per-segment render command for presentation sessions."""
    initial_x, initial_y = tile_coordinates(initial_camera_id, source_spec)
    geometry = layout.geometry(final_spec)
    inner_width = geometry.width - (2 * geometry.border_px)
    inner_height = geometry.height - (2 * geometry.border_px)
    filter_parts = [
        f"[0:v:0]trim=start={src_start:.3f}:end={src_end:.3f},setpts=PTS-STARTPTS,"
        f"sendcmd=f={commands_path.name},"
        f"crop@selector=w={source_spec.tile_width}:h={source_spec.tile_height}:"
        f"x={initial_x}:y={initial_y},"
        f"scale={final_spec.width}:{final_spec.height}:flags=lanczos,"
        "setsar=1,format=yuv420p[directed_camera]",
        "[directed_camera]split=2[full_camera][overlay_camera_source]",
        f"[0:v:1]trim=start={src_start:.3f}:end={src_end:.3f},setpts=PTS-STARTPTS,"
        f"scale={final_spec.width}:{final_spec.height}:"
        "force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={final_spec.width}:{final_spec.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        "setsar=1,format=yuv420p[screen_program]",
        f"[overlay_camera_source]scale={inner_width}:{inner_height}:"
        "force_original_aspect_ratio=increase,"
        f"crop={inner_width}:{inner_height}:(iw-ow)/2:(ih-oh)/2,setsar=1,"
        f"pad={geometry.width}:{geometry.height}:{geometry.border_px}:"
        f"{geometry.border_px}:color=0x2b2522,format=yuva420p,"
        f"{_fifties_screen_mask_filter()}[overlay_camera]",
        f"[screen_program][overlay_camera]overlay=x={geometry.x}:y={geometry.y}:"
        "shortest=1:eof_action=endall:repeatlast=0[screen_with_camera]",
        f"[screen_with_camera]sendcmd=f={program_view_commands_path.name}[program_commands]",
        "[program_commands][full_camera]streamselect@program=inputs=2:"
        f"map={0 if initial_view is ProgramView.SCREEN_WITH_CAMERA else 1}[outv]",
        f"[0:a:0]atrim=start={src_start:.3f}:end={src_end:.3f},asetpts=PTS-STARTPTS[outa]",
    ]
    return (
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-y",
        "-i",
        source_path.name,
        "-filter_complex",
        ";".join(filter_parts),
        "-map",
        "[outv]",
        "-map",
        "[outa]",
        *h264_encoder_arguments(encoder, bitrate=final_video_bitrate(final_spec)),
        "-fps_mode",
        "cfr",
        "-r",
        str(final_spec.fps),
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-f",
        "mp4",
        output_path.name,
    )


def render_session(
    executables: FfmpegExecutables,
    paths: SessionPaths,
    events: list[SwitchEvent],
    source_info: MediaInfo,
    *,
    pause_intervals: tuple[PauseInterval, ...] = (),
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    cancel_event: threading.Event | None = None,
    presentation_layout: OverlayLayout | None = None,
    program_view_events: tuple[ProgramViewEvent, ...] = (),
) -> RenderResult:
    try:
        if paths.final_output.exists() or paths.final_output.is_symlink():
            raise RenderError(
                f'A video named "{paths.final_output.name}" already exists in this session. '
                "Choose a different name for the new video."
            )
        manifest = load_manifest(paths)
        resolved_layout = presentation_layout
        resolved_program_events = program_view_events
        if resolved_layout is None and not resolved_program_events:
            resolved_layout = overlay_layout_from_manifest(manifest)
            resolved_program_events = program_view_events_from_manifest(manifest)
        elif resolved_layout is None:
            raise ValueError("Program view events require a presentation layout.")
        render_end_seconds = source_info.render_end_time_seconds
        resolved_pauses = pause_intervals_from_manifest(
            {"pause_intervals": pause_intervals_payload(pause_intervals)},
            close_at_ms=max(1, round(render_end_seconds * 1000)),
        )
        source_duration_ms = max(1, round(render_end_seconds * 1000))
        capture_startup_trim_ms = min(
            round(source_info.synchronized_start_time_seconds * 1000),
            source_duration_ms - 1,
        )
        final_video_start_ms = min(
            manifest.get("final_video_start_ms") or 0,
            source_duration_ms - 1,
        )
        startup_trim_ms = max(capture_startup_trim_ms, final_video_start_ms)
        if startup_trim_ms > 0:
            logger.info(
                "Excluding %d ms of capture startup pre-roll from the final video",
                startup_trim_ms,
            )
        if final_video_start_ms > capture_startup_trim_ms:
            logger.info(
                "Final video begins at the post-readiness recording boundary (%d ms)",
                final_video_start_ms,
            )
        render_exclusions = _merge_render_exclusions(
            resolved_pauses,
            startup_trim_ms=startup_trim_ms,
            source_duration_ms=source_duration_ms,
        )
        automatic_cut_lead_ms = _automatic_cut_lead_from_manifest(manifest)
        edit_plan = build_render_edit_plan(
            events,
            render_exclusions,
            source_duration_seconds=render_end_seconds,
            fps=source_spec.fps,
            automatic_cut_lead_ms=automatic_cut_lead_ms,
        )
        if manifest.get("audio", {}).get("synthetic") is False:
            if cancel_event is not None and cancel_event.is_set():
                raise RenderCancelled(
                    "Final video creation was cancelled. The source is preserved."
                )
            # Discarded startup sounds, pauses and audio-only tails cannot
            # establish that the actual finished take contains usable sound.
            peak = probe_audio_peak_dbfs(
                executables.ffmpeg,
                paths.source_master,
                kept_segments=edit_plan.kept_segments or ((0.0, render_end_seconds),),
            )
            if cancel_event is not None and cancel_event.is_set():
                raise RenderCancelled(
                    "Final video creation was cancelled. The source is preserved."
                )
            if not math.isfinite(peak) or peak < MINIMUM_MICROPHONE_PEAK_DBFS:
                raise RecordingAudioError(
                    "The recorded take has no usable microphone sound. The source is kept. "
                    "Creating the video again cannot restore missing sound. Check the selected "
                    "microphone, its mute button and input level, then make and play a short "
                    "speaking test before recording again."
                )
        write_render_commands(paths.render_commands, list(edit_plan.events), source_spec)
        program_edit_plan: ProgramViewEditPlan | None = None
        source_program_events: tuple[ProgramViewEvent, ...] = ()
        if resolved_layout is not None:
            source_program_events = tuple(
                normalize_program_view_timeline(
                    list(resolved_program_events),
                    duration_seconds=render_end_seconds,
                    fps=source_spec.fps,
                )
            )
            program_edit_plan = build_program_view_edit_plan(
                list(source_program_events),
                render_exclusions,
                source_duration_seconds=render_end_seconds,
                fps=source_spec.fps,
            )
            write_program_view_commands(
                paths.program_view_commands,
                list(program_edit_plan.events),
            )
        paths.partial_output.unlink(missing_ok=True)
        manifest_updates: dict[str, object] = {
            "switch_events": [asdict(event) for event in edit_plan.events],
            "pause_intervals": pause_intervals_payload(resolved_pauses),
            "edited_duration_seconds": edit_plan.duration_seconds,
            "removed_pause_seconds": sum(
                ((pause.end_ms or pause.start_ms) - pause.start_ms) / 1000
                for pause in resolved_pauses
            ),
            "startup_trim_seconds": startup_trim_ms / 1000,
            "capture_startup_trim_seconds": capture_startup_trim_ms / 1000,
            "automatic_cut_lead_ms": automatic_cut_lead_ms,
            "last_error": None,
        }
        if resolved_layout is not None and program_edit_plan is not None:
            manifest_updates.update(
                {
                    "presentation": presentation_manifest_payload(resolved_layout),
                    "program_view_events": program_view_events_payload(source_program_events),
                }
            )
        update_manifest(paths, state=SessionState.RENDERING, **manifest_updates)
        if len(edit_plan.kept_segments) > 1:
            return _render_multi_segment(
                executables,
                paths,
                edit_plan,
                encoder=encoder,
                source_spec=source_spec,
                final_spec=final_spec,
                resolved_layout=resolved_layout,
                program_edit_plan=program_edit_plan,
                cancel_event=cancel_event,
            )
        arguments = build_render_command(
            executables.ffmpeg,
            paths,
            list(edit_plan.events),
            encoder=encoder,
            source_spec=source_spec,
            final_spec=final_spec,
            kept_segments=edit_plan.kept_segments,
            presentation_layout=resolved_layout,
            program_view_events=(program_edit_plan.events if program_edit_plan else ()),
        )
        return _run_and_validate(
            arguments,
            executables,
            paths,
            edit_plan.duration_seconds,
            final_spec,
            cancel_event,
        )
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        MediaProbeError,
        RenderError,
    ) as exc:
        detail = str(exc)
        update_manifest(
            paths,
            state=SessionState.RECOVERABLE,
            last_error=detail,
            render_result={
                "status": "cancelled" if isinstance(exc, RenderCancelled) else "failed",
                "error": detail,
                "log_tail": list(_log_tail(paths.render_log)),
            },
        )
        if isinstance(exc, RenderError):
            raise
        raise RenderError(detail) from exc


def _merge_render_exclusions(
    pauses: tuple[PauseInterval, ...],
    *,
    startup_trim_ms: int,
    source_duration_ms: int,
) -> tuple[PauseInterval, ...]:
    """Merge hidden capture pre-roll with operator pauses for one render timeline."""
    intervals = [
        PauseInterval(
            max(0, pause.start_ms),
            min(pause.end_ms or source_duration_ms, source_duration_ms),
        )
        for pause in pauses
    ]
    if startup_trim_ms > 0:
        intervals.append(PauseInterval(0, startup_trim_ms))
    if not intervals:
        return ()

    merged: list[PauseInterval] = []
    for interval in sorted(intervals, key=lambda item: item.start_ms):
        assert interval.end_ms is not None
        if interval.end_ms <= interval.start_ms:
            continue
        if not merged or interval.start_ms > (merged[-1].end_ms or 0):
            merged.append(interval)
            continue
        previous = merged[-1]
        assert previous.end_ms is not None
        merged[-1] = PauseInterval(previous.start_ms, max(previous.end_ms, interval.end_ms))
    return tuple(merged)


def _run_and_validate(
    arguments: tuple[str, ...],
    executables: FfmpegExecutables,
    paths: SessionPaths,
    expected_duration_seconds: float,
    final_spec: PreviewSpec,
    cancel_event: threading.Event | None,
) -> RenderResult:
    prepare_private_application_file(paths.partial_output)
    prepare_private_application_file(paths.render_log)
    with paths.render_log.open("wb") as log_stream:
        process = subprocess.Popen(
            arguments,
            cwd=paths.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log_stream,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            shell=False,
        )
        while process.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _stop_render_process(process)
                raise RenderCancelled(
                    "Final video creation was cancelled. The source is preserved."
                )
            time.sleep(0.1)
        returncode = process.returncode

    if returncode != 0:
        detail = _log_tail(paths.render_log)
        message = detail[-1] if detail else "no diagnostic output"
        raise RenderError(f"FFmpeg render failed with exit code {returncode}: {message}")

    partial_info = probe_media(executables.ffprobe, paths.partial_output)
    validate_final_output(
        partial_info,
        source_duration_seconds=expected_duration_seconds,
        width=final_spec.width,
        height=final_spec.height,
    )
    os.replace(paths.partial_output, paths.final_output)
    protect_private_application_file(paths.final_output)
    final_info = probe_media(executables.ffprobe, paths.final_output)
    validate_final_output(
        final_info,
        source_duration_seconds=expected_duration_seconds,
        width=final_spec.width,
        height=final_spec.height,
    )
    result = RenderResult(
        output_path=paths.final_output,
        duration_seconds=final_info.duration_seconds,
        size_bytes=final_info.size_bytes,
        width=final_spec.width,
        height=final_spec.height,
    )
    update_manifest(
        paths,
        state=SessionState.COMPLETE,
        render_result={
            "status": "complete",
            "duration_seconds": result.duration_seconds,
            "size_bytes": result.size_bytes,
            "width": result.width,
            "height": result.height,
            "output": paths.final_output.name,
        },
        last_error=None,
    )
    return result


def _stop_render_process(process: subprocess.Popen[bytes]) -> None:
    if process.stdin is not None:
        try:
            process.stdin.write(b"q\n")
            process.stdin.flush()
        except OSError:
            pass
        finally:
            process.stdin.close()
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1.0)


def _log_tail(path: Path, line_count: int = 20) -> tuple[str, ...]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    return tuple(line.strip() for line in lines[-line_count:] if line.strip())


def _render_multi_segment(
    executables: FfmpegExecutables,
    paths: SessionPaths,
    edit_plan: RenderEditPlan,
    *,
    encoder: str,
    source_spec: PreviewSpec,
    final_spec: PreviewSpec,
    resolved_layout: OverlayLayout | None,
    program_edit_plan: ProgramViewEditPlan | None,
    cancel_event: threading.Event | None,
) -> RenderResult:
    """Render each kept segment individually then concatenate.

    Replaces the monolithic trim+concat filtergraph approach which holds all
    decoded segment branches in memory simultaneously. Each segment is rendered
    independently so only one segment's frames are resident at a time.
    """
    seg_ranges = _segment_time_ranges(edit_plan.kept_segments)
    seg_files: list[Path] = []
    seg_cmd_files: list[Path] = []
    seg_pv_cmd_files: list[Path] = []
    concat_list: Path | None = None
    try:
        for seg_idx, (final_start_s, final_end_s, src_start_s, src_end_s) in enumerate(seg_ranges):
            final_start_ms = round(final_start_s * 1000)
            final_end_ms = round(final_end_s * 1000)

            seg_events = _switch_events_for_segment(edit_plan.events, final_start_ms, final_end_ms)
            seg_cmd_path = paths.root / f"render_seg{seg_idx}_commands.txt"
            seg_cmd_files.append(seg_cmd_path)
            write_render_commands(seg_cmd_path, seg_events, source_spec)

            seg_output = paths.root / f"render_seg{seg_idx}.mp4"
            seg_output.unlink(missing_ok=True)
            seg_files.append(seg_output)

            if resolved_layout is not None and program_edit_plan is not None:
                pv_events = _program_view_events_for_segment(
                    program_edit_plan.events, final_start_ms, final_end_ms
                )
                seg_pv_cmd_path = paths.root / f"render_seg{seg_idx}_pv_commands.txt"
                seg_pv_cmd_files.append(seg_pv_cmd_path)
                write_program_view_commands(seg_pv_cmd_path, pv_events)
                seg_cmd = _build_segment_presentation_command(
                    executables.ffmpeg,
                    paths.source_master,
                    seg_cmd_path,
                    seg_pv_cmd_path,
                    resolved_layout,
                    src_start=src_start_s,
                    src_end=src_end_s,
                    encoder=encoder,
                    source_spec=source_spec,
                    final_spec=final_spec,
                    initial_camera_id=seg_events[0].camera_id,
                    initial_view=pv_events[0].view,
                    output_path=seg_output,
                )
            else:
                seg_cmd = _build_segment_plain_command(
                    executables.ffmpeg,
                    paths.source_master,
                    seg_cmd_path,
                    src_start=src_start_s,
                    src_end=src_end_s,
                    encoder=encoder,
                    source_spec=source_spec,
                    final_spec=final_spec,
                    initial_camera_id=seg_events[0].camera_id,
                    output_path=seg_output,
                )

            logger.info(
                "Rendering segment %d/%d (source %.1fs-%.1fs)",
                seg_idx + 1,
                len(seg_ranges),
                src_start_s,
                src_end_s,
            )
            log_mode = "wb" if seg_idx == 0 else "ab"
            prepare_private_application_file(paths.render_log)
            with paths.render_log.open(log_mode) as log_stream:
                if seg_idx > 0:
                    log_stream.write(
                        f"\n--- Segment {seg_idx + 1}/{len(seg_ranges)} ---\n".encode()
                    )
                process = subprocess.Popen(
                    seg_cmd,
                    cwd=paths.root,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=log_stream,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    shell=False,
                )
                while process.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        _stop_render_process(process)
                        raise RenderCancelled("Final video creation was cancelled.")
                    time.sleep(0.1)
                returncode = process.returncode
            if returncode != 0:
                detail = _log_tail(paths.render_log)
                message = detail[-1] if detail else "no diagnostic output"
                raise RenderError(
                    f"Segment {seg_idx + 1}/{len(seg_ranges)} render failed"
                    f" (exit {returncode}): {message}"
                )

        concat_list = paths.root / "render_concat_list.txt"
        concat_list.write_text(
            "\n".join(f"file '{f.name}'" for f in seg_files) + "\n",
            encoding="utf-8",
        )
        concat_cmd = (
            str(executables.ffmpeg),
            "-hide_banner",
            "-loglevel",
            "info",
            "-nostats",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            "render_concat_list.txt",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            paths.partial_output.name,
        )
        logger.info("Concatenating %d segments into final output", len(seg_files))
        prepare_private_application_file(paths.partial_output)
        with paths.render_log.open("ab") as log_stream:
            log_stream.write(f"\n--- Concat ({len(seg_files)} segments) ---\n".encode())
            process = subprocess.Popen(
                concat_cmd,
                cwd=paths.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log_stream,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                shell=False,
            )
            while process.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    _stop_render_process(process)
                    raise RenderCancelled("Final video creation was cancelled.")
                time.sleep(0.1)
            returncode = process.returncode
        if returncode != 0:
            detail = _log_tail(paths.render_log)
            message = detail[-1] if detail else "no diagnostic output"
            raise RenderError(f"Segment concatenation failed (exit {returncode}): {message}")
    finally:
        for f in seg_files:
            f.unlink(missing_ok=True)
        for f in seg_cmd_files:
            f.unlink(missing_ok=True)
        for f in seg_pv_cmd_files:
            f.unlink(missing_ok=True)
        if concat_list is not None:
            concat_list.unlink(missing_ok=True)

    partial_info = probe_media(executables.ffprobe, paths.partial_output)
    validate_final_output(
        partial_info,
        source_duration_seconds=edit_plan.duration_seconds,
        width=final_spec.width,
        height=final_spec.height,
    )
    os.replace(paths.partial_output, paths.final_output)
    protect_private_application_file(paths.final_output)
    final_info = probe_media(executables.ffprobe, paths.final_output)
    validate_final_output(
        final_info,
        source_duration_seconds=edit_plan.duration_seconds,
        width=final_spec.width,
        height=final_spec.height,
    )
    result = RenderResult(
        output_path=paths.final_output,
        duration_seconds=final_info.duration_seconds,
        size_bytes=final_info.size_bytes,
        width=final_spec.width,
        height=final_spec.height,
    )
    update_manifest(
        paths,
        state=SessionState.COMPLETE,
        render_result={
            "status": "complete",
            "duration_seconds": result.duration_seconds,
            "size_bytes": result.size_bytes,
            "width": result.width,
            "height": result.height,
            "output": paths.final_output.name,
        },
        last_error=None,
    )
    return result
