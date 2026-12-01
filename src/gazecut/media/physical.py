from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gazecut.capture_optimization import CaptureLoadAssessment, CaptureLoadLevel
from gazecut.media.audio_continuity import (
    RAW_AUDIO_FILTER,
    AudioContinuityAssessment,
    AudioContinuityTracker,
    AudioTimestampMode,
    redact_raw_audio_diagnostic,
)
from gazecut.media.backend import (
    CaptureInputPurpose,
    CaptureInputResolver,
    media_input_router_for_selection,
)
from gazecut.media.devices import PhysicalInputSelection
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import (
    DEFAULT_PREVIEW_SPEC,
    PreviewFrame,
    PreviewSnapshot,
    PreviewSpec,
    SourceGridSpec,
    SyntheticPreviewSession,
)
from gazecut.media.probe import MINIMUM_MICROPHONE_PEAK_DBFS as MINIMUM_MICROPHONE_PEAK_DBFS
from gazecut.media.recording import RecordingPreviewSession, source_encoder_arguments
from gazecut.media.screen_capture import ScreenCaptureBackend, ScreenCaptureSource
from gazecut.physical_setup import (
    CAPTURE_TIMESTAMP_SYNC_METHOD,
    SOURCE_SYNC_FPS,
    PhysicalRecordingSetup,
)
from gazecut.presentation import PRESENTATION_PROGRAM_SPEC
from gazecut.synchronization import SYNC_PREVIEW_SPEC, SyncFeatureCollector

_FATAL_DIAGNOSTIC_PATTERN = re.compile(
    r"(?:error opening input|could not open|conversion failed|invalid argument|i/o error)",
    re.IGNORECASE,
)
_MICROPHONE_PEAK_PATTERN = re.compile(
    r"lavfi\.astats\.Overall\.Peak_level=(?P<peak>-?(?:inf|\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_MICROPHONE_PTS_PATTERN = re.compile(r"\bpts_time:(?P<pts>\d+(?:\.\d+)?)")
_MICROPHONE_PEAK_FILTER = (
    "astats=metadata=1:reset=1,"
    # Publish each level immediately, before the short device check ends.
    "ametadata=mode=print:key=lavfi.astats.Overall.Peak_level:direct=1:file=pipe\\\\:2"
)
MICROPHONE_LEVEL_STALE_SECONDS = 1.0
RECORDING_MICROPHONE_SIGNAL_SECONDS = 0.5
# Readings reach the application late and bunched under load. With audio timestamps, a gap
# this long with no reading at all still means the input stopped, so the check starts over.
RECORDING_MICROPHONE_DELIVERY_GAP_SECONDS = 4.0
_AUDIO_CLOCK_TOLERANCE_SECONDS = 0.001  # pts_time is printed to three decimals
PHYSICAL_SOURCE_SPEC = PreviewSpec(width=3840, height=2160, fps=30)
PRESENTATION_SOURCE_SPEC = PRESENTATION_PROGRAM_SPEC


def source_spec_for_selection(selection: PhysicalInputSelection) -> PreviewSpec:
    """Keep a native UHD tile when any selected camera supplies UHD pixels."""
    if any(
        camera.mode.width >= 3840 and camera.mode.height >= 2160 for camera in selection.cameras
    ):
        camera_backends = {camera.device.backend_name for camera in selection.cameras}
        # Preserve native camera pixels without processing empty UHD tiles.
        # The same persisted layout drives the capacity check and recording.
        if len(selection.cameras) <= 2 and camera_backends in (
            {"avfoundation"},
            {"directshow"},
        ):
            return SourceGridSpec(
                width=3840 * len(selection.cameras),
                height=2160,
                fps=30,
                columns=len(selection.cameras),
                rows=1,
            )
        return PreviewSpec(width=7680, height=4320, fps=30)
    return PHYSICAL_SOURCE_SPEC


class _MicrophoneLevelTracker:
    """Keep only the latest and loudest aggregate microphone levels.

    FFmpeg prints the audio timestamp of each reading just before the reading. When that
    timestamp is known, the recording check judges continuity and sustained signal on the
    audio's own clock: readings that reach the application late or bunched together still
    count, while a hole in the audio, a rewind, or a long silence from the stream does not.
    Without timestamps the strict arrival-time rule applies, as it always has.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current_dbfs: float | None = None
        self._peak_dbfs: float | None = None
        self._observed_at: float | None = None
        self._signal_started_at: float | None = None
        self._signal_confirmed = False
        self._pending_pts: float | None = None
        self._last_pts: float | None = None
        self._signal_started_pts: float | None = None
        self._audio_clock = False
        # Counts and times only, so a stuck check can be explained without audio or names.
        self._check_started_at: float | None = None
        self._readings = 0
        self._loud_readings = 0
        self._late_gaps = 0
        self._audio_holes = 0
        self._longest_gap_seconds = 0.0

    def observe(self, text: str) -> None:
        pts_match = _MICROPHONE_PTS_PATTERN.search(text)
        if pts_match is not None:
            with self._lock:
                self._pending_pts = float(pts_match.group("pts"))
            return
        match = _MICROPHONE_PEAK_PATTERN.search(text)
        if match is None:
            return
        raw_peak = match.group("peak").lower()
        current = -100.0 if raw_peak == "-inf" else float(raw_peak)
        with self._lock:
            now = time.monotonic()
            pts, self._pending_pts = self._pending_pts, None
            wall_gap = None if self._observed_at is None else now - self._observed_at
            audio_gap = None if pts is None or self._last_pts is None else pts - self._last_pts
            self._readings += 1
            if wall_gap is not None:
                self._longest_gap_seconds = max(self._longest_gap_seconds, wall_gap)
                if wall_gap >= MICROPHONE_LEVEL_STALE_SECONDS:
                    self._late_gaps += 1
            if audio_gap is not None and not 0 <= audio_gap < MICROPHONE_LEVEL_STALE_SECONDS:
                self._audio_holes += 1
            if wall_gap is None:
                broken = True
            elif pts is not None:
                broken = (
                    wall_gap >= RECORDING_MICROPHONE_DELIVERY_GAP_SECONDS
                    or audio_gap is None
                    or not 0 <= audio_gap < MICROPHONE_LEVEL_STALE_SECONDS
                )
            else:
                broken = wall_gap >= MICROPHONE_LEVEL_STALE_SECONDS
            if broken:
                self._signal_confirmed = False
            if current >= MINIMUM_MICROPHONE_PEAK_DBFS:
                self._loud_readings += 1
                if broken or self._signal_started_at is None:
                    self._signal_started_at = now
                    self._signal_started_pts = pts
                if pts is not None and self._signal_started_pts is not None:
                    sustained = pts - self._signal_started_pts + _AUDIO_CLOCK_TOLERANCE_SECONDS
                else:
                    sustained = now - self._signal_started_at
                if sustained >= RECORDING_MICROPHONE_SIGNAL_SECONDS:
                    self._signal_confirmed = True
            else:
                self._signal_started_at = None
                self._signal_started_pts = None
            self._current_dbfs = current
            self._observed_at = now
            self._last_pts = pts
            self._audio_clock = pts is not None
            if raw_peak != "-inf" and (self._peak_dbfs is None or current > self._peak_dbfs):
                self._peak_dbfs = current

    @property
    def current_dbfs(self) -> float | None:
        with self._lock:
            # A disconnected or stalled input must not leave a live meter green.
            if (
                self._observed_at is None
                or time.monotonic() - self._observed_at >= MICROPHONE_LEVEL_STALE_SECONDS
            ):
                return None
            return self._current_dbfs

    @property
    def peak_dbfs(self) -> float | None:
        with self._lock:
            return self._peak_dbfs

    def reset_peak(self) -> None:
        """Exclude device startup sounds from the next measurement window."""
        with self._lock:
            self._peak_dbfs = None

    def begin_recording_check(self) -> None:
        """Discard all evidence from before the recording's first video frame."""
        with self._lock:
            self._current_dbfs = None
            self._observed_at = None
            self._peak_dbfs = None
            self._signal_started_at = None
            self._signal_started_pts = None
            self._pending_pts = None
            self._last_pts = None
            self._audio_clock = False
            self._signal_confirmed = False
            self._check_started_at = time.monotonic()
            self._readings = 0
            self._loud_readings = 0
            self._late_gaps = 0
            self._audio_holes = 0
            self._longest_gap_seconds = 0.0

    def gate_summary(self) -> str:
        """Describe this recording check in counts and seconds, for the application log."""
        with self._lock:
            now = time.monotonic()
            waited = (
                "not started"
                if self._check_started_at is None
                else f"{now - self._check_started_at:.1f}s"
            )
            age = "none" if self._observed_at is None else f"{now - self._observed_at:.2f}s"
            return (
                f"waited={waited} readings={self._readings} loud={self._loud_readings} "
                f"gaps_over_{MICROPHONE_LEVEL_STALE_SECONDS:g}s={self._late_gaps} "
                f"audio_holes={self._audio_holes} "
                f"longest_gap={self._longest_gap_seconds:.2f}s last_reading_age={age} "
                f"audio_clock={self._audio_clock} confirmed={self._signal_confirmed}"
            )

    @property
    def signal_confirmed(self) -> bool:
        with self._lock:
            limit = (
                RECORDING_MICROPHONE_DELIVERY_GAP_SECONDS
                if self._audio_clock
                else MICROPHONE_LEVEL_STALE_SECONDS
            )
            return (
                self._signal_confirmed
                and self._observed_at is not None
                and time.monotonic() - self._observed_at < limit
            )


@dataclass(frozen=True)
class DeviceCheckAssessment:
    passed: bool
    elapsed_seconds: float
    published_frames: int
    average_fps: float
    replaced_frames: int
    microphone_peak_dbfs: float | None
    cleanup_confirmed: bool
    capture_load: CaptureLoadAssessment | None
    optimization_retry_recommended: bool
    issues: tuple[str, ...]
    audio_continuity: AudioContinuityAssessment | None = None
    minimum_fps: float = 8.0


def build_physical_preview_command(
    ffmpeg: Path,
    selection: PhysicalInputSelection,
    *,
    preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
    router: CaptureInputResolver | None = None,
    purpose: CaptureInputPurpose = CaptureInputPurpose.DEVICE_CHECK,
) -> tuple[str, ...]:
    if purpose not in {
        CaptureInputPurpose.DEVICE_CHECK,
        CaptureInputPurpose.SYNCHRONIZATION,
    }:
        raise ValueError("A physical preview requires a device-check or synchronization purpose.")
    router = router or media_input_router_for_selection(selection)
    router.validate_selection(selection)
    arguments: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info" if purpose is CaptureInputPurpose.DEVICE_CHECK else "warning",
        "-nostats",
    ]
    for camera in selection.cameras:
        arguments.extend(
            router.input_arguments(
                camera,
                purpose=purpose,
            )
        )

    microphone = selection.microphone
    arguments.extend(
        router.input_arguments(
            microphone,
            purpose=purpose,
        )
    )

    tile_size = f"{preview_spec.tile_width}x{preview_spec.tile_height}"
    tile_dimensions = f"{preview_spec.tile_width}:{preview_spec.tile_height}"
    preview_rate = _format_rate(preview_spec.fps)
    filter_parts: list[str] = []
    directshow_grid = router.grid_backend_name == "directshow"
    for index in range(4):
        if index < len(selection.cameras):
            filter_parts.append(
                f"[{index}:v]setpts=PTS-STARTPTS,fps={preview_rate},"
                f"scale={tile_dimensions}:force_original_aspect_ratio=decrease,"
                f"pad={tile_dimensions}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"format=yuv420p[cam{index}]"
            )
        elif not directshow_grid:
            filter_parts.append(
                f"color=c=black:size={tile_size}:rate={preview_rate},format=yuv420p[cam{index}]"
            )
    microphone_index = len(selection.cameras)
    raw_audio_filter = f"{RAW_AUDIO_FILTER}," if purpose is CaptureInputPurpose.DEVICE_CHECK else ""
    filter_parts.extend(
        (
            f"[{microphone_index}:a]{raw_audio_filter}aresample=48000:async=1:first_pts=0,"
            f"{_MICROPHONE_PEAK_FILTER},anullsink",
            *_camera_grid_filters(
                backend_name=router.grid_backend_name,
                camera_count=len(selection.cameras),
                grid_width=preview_spec.width,
                grid_height=preview_spec.height,
                tile_width=preview_spec.tile_width,
                tile_height=preview_spec.tile_height,
                frame_rate=preview_rate,
            ),
            f"[grid]fps={preview_spec.fps},"
            f"scale={preview_spec.width}:{preview_spec.height},"
            "format=bgr24[preview]",
        )
    )
    arguments.extend(
        (
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[preview]",
            "-an",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "pipe:1",
        )
    )
    return tuple(arguments)


def build_physical_capacity_check_command(
    ffmpeg: Path,
    selection: PhysicalInputSelection,
    encoder: str,
    *,
    preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
    source_spec: PreviewSpec | None = None,
    router: CaptureInputResolver | None = None,
) -> tuple[str, ...]:
    """Exercise the recording graph while discarding encoded media."""
    source_spec = source_spec or source_spec_for_selection(selection)
    if source_spec.width % 2 or source_spec.height % 2:
        raise ValueError("Source-grid dimensions must divide evenly into four tiles.")
    if len(selection.cameras) > source_spec.grid_columns * source_spec.grid_rows:
        raise ValueError("Source-grid layout cannot omit a selected camera.")

    router = router or media_input_router_for_selection(selection)
    router.validate_selection(selection)
    arguments: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
    ]
    for camera in selection.cameras:
        arguments.extend(
            router.input_arguments(
                camera,
                purpose=CaptureInputPurpose.CAPACITY_CHECK,
            )
        )

    microphone = selection.microphone
    arguments.extend(
        router.input_arguments(
            microphone,
            purpose=CaptureInputPurpose.CAPACITY_CHECK,
        )
    )

    tile_size = f"{source_spec.tile_width}x{source_spec.tile_height}"
    tile_dimensions = f"{source_spec.tile_width}:{source_spec.tile_height}"
    filter_parts: list[str] = []
    directshow_grid = router.grid_backend_name == "directshow"
    for index in range(source_spec.grid_columns * source_spec.grid_rows):
        if index < len(selection.cameras):
            filter_parts.append(
                f"[{index}:v]setpts=PTS-STARTPTS,fps={source_spec.fps},"
                f"scale={tile_dimensions}:force_original_aspect_ratio=decrease,"
                f"pad={tile_dimensions}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"format=yuv420p[cam{index}]"
            )
        elif not directshow_grid:
            filter_parts.append(
                f"color=c=black:size={tile_size}:rate={source_spec.fps},format=yuv420p[cam{index}]"
            )
    microphone_index = len(selection.cameras)
    filter_parts.extend(
        (
            f"[{microphone_index}:a]{RAW_AUDIO_FILTER},aresample=48000:async=1:first_pts=0,"
            f"{_MICROPHONE_PEAK_FILTER}[audio]",
            *_camera_grid_filters(
                backend_name=router.grid_backend_name,
                camera_count=len(selection.cameras),
                grid_width=source_spec.width,
                grid_height=source_spec.height,
                tile_width=source_spec.tile_width,
                tile_height=source_spec.tile_height,
                frame_rate=_format_rate(source_spec.fps),
                grid_columns=source_spec.grid_columns,
                grid_rows=source_spec.grid_rows,
            ),
            "[grid]split=2[master][preview_source]",
            f"[preview_source]fps={preview_spec.fps},"
            f"{_source_preview_scale(source_spec, preview_spec)},"
            "format=bgr24,realtime[preview]",
        )
    )
    arguments.extend(
        (
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[master]",
            "-map",
            "[audio]",
            *source_encoder_arguments(encoder, source_spec),
            "-fps_mode",
            "cfr",
            "-r",
            str(source_spec.fps),
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-f",
            "null",
            os.devnull,
            "-map",
            "[preview]",
            "-an",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "pipe:1",
        )
    )
    return tuple(arguments)


def microphone_timestamp_mode(backend_name: str) -> AudioTimestampMode:
    """Return how the readiness check reads this microphone backend's timestamps."""
    # Pulse and DirectShow stamp audio blocks from a wall clock, so block
    # spacing jitters around the sample count without losing audio.
    if backend_name in {"v4l2-pulse", "directshow"}:
        return AudioTimestampMode.FILTERED_WALLCLOCK
    return AudioTimestampMode.SAMPLE_CLOCK


class PhysicalPreviewSession(SyntheticPreviewSession):
    """Own a no-media platform device check behind the bounded preview frame pipe."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        selection: PhysicalInputSelection,
        *,
        router: CaptureInputResolver | None = None,
        encoder: str | None = None,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        frame_observer: Callable[[PreviewFrame], None] | None = None,
    ) -> None:
        self.selection = selection
        self._microphone_levels = _MicrophoneLevelTracker()
        self._audio_timestamp_mode = microphone_timestamp_mode(
            selection.microphone.device.backend_name
        )
        self._audio_continuity = AudioContinuityTracker(timestamp_mode=self._audio_timestamp_mode)
        redact_endpoints = _selection_endpoint_redactor(selection, router=router)

        def observe_stderr(text: str) -> None:
            self._microphone_levels.observe(text)
            self._audio_continuity.observe(text)

        def redact_stderr(text: str) -> str:
            numeric = redact_raw_audio_diagnostic(text)
            if numeric.startswith("ashowinfo@raw_audio "):
                return numeric
            return redact_endpoints(text)

        def command_builder(ffmpeg: Path, spec: PreviewSpec) -> tuple[str, ...]:
            if encoder is not None:
                return build_physical_capacity_check_command(
                    ffmpeg,
                    selection,
                    encoder,
                    preview_spec=spec,
                    router=router,
                )
            return build_physical_preview_command(
                ffmpeg,
                selection,
                preview_spec=spec,
                router=router,
            )

        super().__init__(
            executables,
            preview_spec,
            command_builder=command_builder,
            frame_observer=frame_observer,
            stderr_observer=observe_stderr,
            stderr_redactor=redact_stderr,
            operation_label="physical capacity check" if encoder else "physical device check",
        )

    def start(self) -> None:
        if not self.is_running:
            self._audio_continuity = AudioContinuityTracker(
                timestamp_mode=self._audio_timestamp_mode
            )
            self._microphone_levels = _MicrophoneLevelTracker()
        super().start()

    @property
    def audio_continuity(self) -> AudioContinuityAssessment:
        return self._audio_continuity.assessment()

    def reset_microphone_peak(self) -> None:
        self._microphone_levels.reset_peak()

    @property
    def microphone_peak_dbfs(self) -> float | None:
        return self._microphone_levels.peak_dbfs

    @property
    def microphone_level_dbfs(self) -> float | None:
        return self._microphone_levels.current_dbfs


class PhysicalSyncSession(SyntheticPreviewSession):
    """Run an ephemeral physical preview that retains numeric sync features only."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        selection: PhysicalInputSelection,
        collector: SyncFeatureCollector,
        *,
        router: CaptureInputResolver | None = None,
    ) -> None:
        if collector.preview_spec != SYNC_PREVIEW_SPEC:
            raise ValueError("The physical sync collector must use the bounded sync preview.")
        self._microphone_levels = _MicrophoneLevelTracker()

        def command_builder(ffmpeg: Path, spec: PreviewSpec) -> tuple[str, ...]:
            return build_physical_preview_command(
                ffmpeg,
                selection,
                preview_spec=spec,
                router=router,
                purpose=CaptureInputPurpose.SYNCHRONIZATION,
            )

        def observe_stderr(text: str) -> None:
            self._microphone_levels.observe(text)
            collector.observe_audio_diagnostic(text)

        super().__init__(
            executables,
            SYNC_PREVIEW_SPEC,
            command_builder=command_builder,
            frame_observer=collector.observe_frame,
            stderr_observer=observe_stderr,
            stderr_redactor=_selection_endpoint_redactor(selection, router=router),
            operation_label="physical synchronization test",
        )

    @property
    def microphone_peak_dbfs(self) -> float | None:
        return self._microphone_levels.peak_dbfs

    @property
    def microphone_level_dbfs(self) -> float | None:
        return self._microphone_levels.current_dbfs


def build_physical_recording_command(
    ffmpeg: Path,
    setup: PhysicalRecordingSetup,
    source_master: Path,
    encoder: str,
    *,
    preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
    source_spec: PreviewSpec | None = None,
    router: CaptureInputResolver | None = None,
    screen_capture_source: ScreenCaptureSource | None = None,
    screen_capture_backend: ScreenCaptureBackend | None = None,
    screen_spec: PreviewSpec = PRESENTATION_SOURCE_SPEC,
) -> tuple[str, ...]:
    """Build one source-first physical capture with a bounded preview branch."""
    source_spec = source_spec or source_spec_for_selection(setup.input_selection)
    if source_spec.width % 2 or source_spec.height % 2:
        raise ValueError("Source-grid dimensions must divide evenly into four tiles.")
    if len(setup.cameras) > source_spec.grid_columns * source_spec.grid_rows:
        raise ValueError("Source-grid layout cannot omit a selected camera.")
    timestamp_sync = setup.sync_method == CAPTURE_TIMESTAMP_SYNC_METHOD
    if timestamp_sync and source_spec.fps != SOURCE_SYNC_FPS:
        raise ValueError("Timestamp frame corrections require the 30 fps source timeline.")
    if (screen_capture_source is None) != (screen_capture_backend is None):
        raise ValueError("Screen-capture source and backend must be provided together.")
    if screen_capture_source is not None and screen_spec.fps != source_spec.fps:
        raise ValueError("The screen and camera source timelines must use the same frame rate.")

    selection = setup.input_selection
    router = router or media_input_router_for_selection(selection)
    router.validate_selection(selection)
    arguments: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostats",
        "-y",
    ]
    if timestamp_sync:
        arguments.extend(("-copyts", "-start_at_zero"))
    for index, camera in enumerate(setup.cameras):
        source = camera.input
        if timestamp_sync and index:
            arguments.extend(("-isync", "0"))
        arguments.extend(
            router.input_arguments(
                source,
                purpose=CaptureInputPurpose.RECORDING,
            )
        )

    microphone = setup.microphone
    if timestamp_sync:
        arguments.extend(("-isync", "0"))
    arguments.extend(
        router.input_arguments(
            microphone,
            purpose=CaptureInputPurpose.RECORDING,
        )
    )
    screen_index = len(setup.cameras) + 1
    if screen_capture_source is not None and screen_capture_backend is not None:
        if timestamp_sync and getattr(
            screen_capture_backend,
            "uses_capture_clock_timestamps",
            False,
        ):
            arguments.extend(("-isync", "0"))
        arguments.extend(
            screen_capture_backend.input_arguments(
                screen_capture_source,
                fps=screen_spec.fps,
            )
        )

    tile_size = f"{source_spec.tile_width}x{source_spec.tile_height}"
    tile_dimensions = f"{source_spec.tile_width}:{source_spec.tile_height}"
    filter_parts: list[str] = []
    directshow_grid = router.grid_backend_name == "directshow"
    for index in range(source_spec.grid_columns * source_spec.grid_rows):
        if index < len(setup.cameras):
            camera = setup.cameras[index]
            transforms = _camera_transforms(camera.rotation_degrees, camera.mirror_horizontal)
            timeline = "settb=AVTB," if timestamp_sync else "setpts=PTS-STARTPTS,"
            synchronization = (
                _video_frame_sync_filter(camera.sync_delay_frames)
                if timestamp_sync
                else _video_sync_filter(camera.sync_delay_ms)
            )
            filter_parts.append(
                f"[{index}:v]{timeline}{transforms}"
                f"fps={source_spec.fps},"
                f"scale={tile_dimensions}:force_original_aspect_ratio=decrease,"
                f"pad={tile_dimensions}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"format=yuv420p{synchronization}[cam{index}]"
            )
        elif not directshow_grid:
            filter_parts.append(
                f"color=c=black:size={tile_size}:rate={source_spec.fps},format=yuv420p[cam{index}]"
            )
    microphone_index = len(setup.cameras)
    audio_synchronization = (
        _audio_frame_sync_filter(setup.audio_sync_delay_frames)
        if timestamp_sync
        else _audio_sync_filter(setup.audio_sync_delay_ms)
    )
    audio_timeline = (
        "aresample=48000:async=1" if timestamp_sync else "aresample=48000:async=1:first_pts=0"
    )
    filter_parts.extend(
        (
            f"[{microphone_index}:a]{audio_timeline},{audio_synchronization},"
            f"{_MICROPHONE_PEAK_FILTER}[audio]",
            *_camera_grid_filters(
                backend_name=router.grid_backend_name,
                camera_count=len(setup.cameras),
                grid_width=source_spec.width,
                grid_height=source_spec.height,
                tile_width=source_spec.tile_width,
                tile_height=source_spec.tile_height,
                frame_rate=_format_rate(source_spec.fps),
                grid_columns=source_spec.grid_columns,
                grid_rows=source_spec.grid_rows,
            ),
            "[grid]split=2[master][preview_source]",
            f"[preview_source]fps={preview_spec.fps},"
            f"{_source_preview_scale(source_spec, preview_spec)},"
            "format=bgr24[preview]",
        )
    )
    if screen_capture_source is not None:
        screen_timeline = (
            "settb=AVTB,"
            if timestamp_sync
            and screen_capture_backend is not None
            and getattr(screen_capture_backend, "uses_capture_clock_timestamps", False)
            else "setpts=PTS-STARTPTS,"
        )
        filter_parts.append(
            f"[{screen_index}:v]{screen_timeline}fps={screen_spec.fps},"
            f"scale={screen_spec.width}:{screen_spec.height}:"
            "force_original_aspect_ratio=decrease,"
            f"pad={screen_spec.width}:{screen_spec.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            "setsar=1,format=yuv420p[screen]"
        )
    master_maps = ["-map", "[master]"]
    if screen_capture_source is not None:
        master_maps.extend(("-map", "[screen]"))
    master_maps.extend(("-map", "[audio]"))
    arguments.extend(
        (
            "-filter_complex",
            ";".join(filter_parts),
            *master_maps,
            *source_encoder_arguments(encoder, source_spec),
            "-fps_mode",
            "cfr",
            "-r",
            str(source_spec.fps),
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-f",
            "matroska",
            str(source_master),
            "-map",
            "[preview]",
            "-an",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "pipe:1",
        )
    )
    return tuple(arguments)


class PhysicalRecordingSession(RecordingPreviewSession):
    """Own a physical source master and its capacity-one preview publication."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        setup: PhysicalRecordingSetup,
        *,
        source_master: Path,
        capture_log: Path,
        encoder: str,
        router: CaptureInputResolver | None = None,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        source_spec: PreviewSpec | None = None,
        screen_capture_source: ScreenCaptureSource | None = None,
        screen_capture_backend: ScreenCaptureBackend | None = None,
        screen_spec: PreviewSpec = PRESENTATION_SOURCE_SPEC,
        frame_observer: Callable[[PreviewFrame], None] | None = None,
    ) -> None:
        self.setup = setup
        self.source_master = source_master
        source_spec = source_spec or source_spec_for_selection(setup.input_selection)
        self.source_spec = source_spec
        self.encoder = encoder
        self._capture_router = router or media_input_router_for_selection(setup.input_selection)
        self._screen_capture_source = screen_capture_source
        self._screen_capture_backend = screen_capture_backend
        self._microphone_levels = _MicrophoneLevelTracker()

        def command_builder(ffmpeg: Path, spec: PreviewSpec) -> tuple[str, ...]:
            return build_physical_recording_command(
                ffmpeg,
                setup,
                source_master,
                encoder,
                preview_spec=spec,
                source_spec=source_spec,
                router=self._capture_router,
                screen_capture_source=screen_capture_source,
                screen_capture_backend=screen_capture_backend,
                screen_spec=screen_spec,
            )

        redact_endpoints = _endpoint_redactor(setup, router=self._capture_router)

        def redact_capture(value: str) -> str:
            value = redact_endpoints(value)
            if screen_capture_source is not None and screen_capture_backend is not None:
                value = screen_capture_backend.redact_diagnostic(value, screen_capture_source)
            return value

        def observe_capture(text: str) -> None:
            self._microphone_levels.observe(text)
            if screen_capture_source is None:
                return
            if "frame duplication too large" not in text.casefold():
                return
            with self._lock:
                if not self._shutdown_requested:
                    self._error = (
                        "Screen recording could not establish a usable media timeline. "
                        "Recording was stopped before more unusable media was captured."
                    )

        super().__init__(
            executables,
            preview_spec,
            command_builder=command_builder,
            frame_observer=frame_observer,
            stderr_log_path=capture_log,
            stderr_redactor=redact_capture,
            stderr_observer=observe_capture,
            operation_label="physical recording",
        )

    def start(self) -> None:
        """Start provider capture helpers, then the recording process.

        The phone camera relay must listen before the recording process opens
        its bridge input, so the phone reconnects during process startup and
        honest arrival stamps exist by the time the bridge accepts.
        """
        if not self.is_running:
            self._microphone_levels = _MicrophoneLevelTracker()
        begin = getattr(self._capture_router, "begin_recording_capture", None)
        if begin is not None:
            begin(self.setup.input_selection, self.executables.ffmpeg)
        try:
            super().start()
        except Exception:
            self._end_capture_helpers()
            raise

    def begin_microphone_check(self) -> None:
        self._microphone_levels.begin_recording_check()

    @property
    def microphone_gate_summary(self) -> str:
        return self._microphone_levels.gate_summary()

    @property
    def microphone_signal_confirmed(self) -> bool:
        return self._microphone_levels.signal_confirmed

    @property
    def microphone_level_dbfs(self) -> float | None:
        return self._microphone_levels.current_dbfs

    def stop(
        self,
        *,
        graceful_timeout_seconds: float = 8.0,
        terminate_timeout_seconds: float = 1.0,
    ) -> None:
        try:
            super().stop(
                graceful_timeout_seconds=graceful_timeout_seconds,
                terminate_timeout_seconds=terminate_timeout_seconds,
            )
        finally:
            self._end_capture_helpers()

    def _end_capture_helpers(self) -> None:
        end = getattr(self._capture_router, "end_recording_capture", None)
        if end is not None:
            end(self.setup.input_selection)
        if self._screen_capture_backend is not None:
            self._screen_capture_backend.end_recording_input()

    def screen_failure_message(self) -> str | None:
        """Attribute a failed process to screen capture without exposing its endpoint."""
        source = self._screen_capture_source
        backend = self._screen_capture_backend
        if source is None or backend is None:
            return None
        diagnostic = "\n".join(self.snapshot().stderr_tail)
        safe_diagnostic = backend.redact_diagnostic(diagnostic, source)
        lowered = safe_diagnostic.casefold()
        if "frame duplication too large" in lowered:
            return (
                "Screen recording could not establish a usable media timeline. "
                "Recording stopped before more unusable media was captured."
            )
        if "gdigrab" not in lowered and source.label.casefold() not in lowered:
            return None
        return backend.failure_message(safe_diagnostic, source)


def assess_device_check(
    snapshot: PreviewSnapshot,
    *,
    elapsed_seconds: float,
    starting_published_frames: int = 0,
    cleanup_confirmed: bool,
    microphone_peak_dbfs: float | None,
    capture_load: CaptureLoadAssessment | None = None,
    audio_continuity: AudioContinuityAssessment | None = None,
    expected_fps: float = 10.0,
    cadence_tolerance: float = 0.20,
) -> DeviceCheckAssessment:
    """Assess minimum throughput; output pacing owns the upper cadence bound."""
    if elapsed_seconds <= 0:
        raise ValueError("Device-check duration must be positive.")
    if starting_published_frames < 0:
        raise ValueError("Starting frame count cannot be negative.")
    if expected_fps <= 0 or not 0 <= cadence_tolerance < 1:
        raise ValueError("Cadence target and tolerance are invalid.")

    published_frames = max(snapshot.published_frames - starting_published_frames, 0)
    average_fps = published_frames / elapsed_seconds
    minimum_fps = expected_fps * (1 - cadence_tolerance)
    issues: list[str] = []
    cadence_passed = True
    if published_frames == 0:
        cadence_passed = False
        issues.append("The combined camera pipeline produced no complete preview frames.")
    elif average_fps < minimum_fps:
        cadence_passed = False
        issues.append(
            f"Preview cadence was {average_fps:.2f} fps; minimum required is {minimum_fps:.2f} fps."
        )
    pipeline_error = snapshot.error is not None
    if snapshot.error:
        issues.append(snapshot.error)
    fatal_diagnostic = any(_FATAL_DIAGNOSTIC_PATTERN.search(line) for line in snapshot.stderr_tail)
    if fatal_diagnostic:
        issues.append("FFmpeg reported a fatal device diagnostic.")
    microphone_passed = True
    if microphone_peak_dbfs is None:
        microphone_passed = False
        issues.append(
            "The selected microphone source produced no measurable signal. Speak during "
            "the check, confirm the intended source is selected, and check that it is not muted."
        )
    elif microphone_peak_dbfs < MINIMUM_MICROPHONE_PEAK_DBFS:
        microphone_passed = False
        issues.append(
            f"The microphone was effectively silent at {microphone_peak_dbfs:.1f} dBFS. "
            "Choose another microphone source, or check that the selected source is not "
            "muted and its input level is raised."
        )
    if audio_continuity is not None and (
        not audio_continuity.passed or audio_continuity.sample_seconds < elapsed_seconds - 1.0
    ):
        microphone_passed = False
        issues.append(
            "The microphone stream did not provide continuous audio during the check. "
            "Finish other recording apps, reconnect the microphone, and retry Test my setup. "
            "A short or stalled stream cannot establish audio readiness."
        )
    if not cleanup_confirmed:
        issues.append("The owned FFmpeg device process did not clean up.")
    constrained = capture_load is not None and capture_load.level is CaptureLoadLevel.CONSTRAINED
    if constrained:
        issues.append(
            "The full recording check left too little processor headroom. "
            "Choose a lower quality preset in camera setup or close other "
            "demanding applications."
        )

    optimization_retry_recommended = (
        (not cadence_passed or constrained)
        and microphone_passed
        and cleanup_confirmed
        and not pipeline_error
        and not fatal_diagnostic
    )

    return DeviceCheckAssessment(
        passed=not issues,
        elapsed_seconds=elapsed_seconds,
        published_frames=published_frames,
        average_fps=average_fps,
        replaced_frames=snapshot.replaced_frames,
        microphone_peak_dbfs=microphone_peak_dbfs,
        cleanup_confirmed=cleanup_confirmed,
        capture_load=capture_load,
        optimization_retry_recommended=optimization_retry_recommended,
        issues=tuple(issues),
        audio_continuity=audio_continuity,
        minimum_fps=minimum_fps,
    )


def physical_failure_message(
    snapshot: PreviewSnapshot,
    selection: PhysicalInputSelection,
    *,
    router: CaptureInputResolver | None = None,
) -> str | None:
    """Explain available device evidence without inferring a cause from missing frames."""
    diagnostic = "\n".join((*snapshot.stderr_tail, snapshot.error or ""))
    selected_router = router or media_input_router_for_selection(selection)
    input_message = selected_router.failure_message(diagnostic, selection)
    if input_message is not None:
        return input_message
    if re.search(
        r"permission denied|access (?:is )?denied|not authorized", diagnostic, re.IGNORECASE
    ):
        return (
            "Access to a selected camera or microphone was denied. Allow GazeCut to use "
            "these devices in system settings, then check again."
        )
    if re.search(
        r"device or resource busy|device is busy|already in use", diagnostic, re.IGNORECASE
    ):
        return (
            "A selected camera or microphone is already in use. Close the other app "
            "using it, then check again."
        )
    if re.search(
        r"bandwidth|not enough resources|no space left on device", diagnostic, re.IGNORECASE
    ):
        return (
            "The selected camera combination could not start: the driver reported "
            "insufficient device resources or USB bandwidth. Choose a lower resolution "
            "or frame rate, use fewer cameras, or move a camera to a separate USB "
            "controller, then check again."
        )
    if re.search(
        r"unknown encoder|error (?:while opening|initializing).*encoder|"
        r"error initializing output stream|(?:width|height).*not supported|"
        r"no capable devices found|unsupported device|low power mode is unsupported",
        diagnostic,
        re.IGNORECASE,
    ):
        recording = (
            "4K recording" if source_spec_for_selection(selection).width > 4096 else "recording"
        )
        return (
            f"This computer could not encode the selected {recording}. "
            "Choose 1080p camera modes in Advanced capture settings and check again."
        )
    if snapshot.error or _FATAL_DIAGNOSTIC_PATTERN.search(diagnostic):
        return (
            "The selected camera and microphone setup could not start. "
            "The driver did not identify a specific cause. Check device connections, "
            "close other apps using them, and try each camera with Identify. "
            "If they work individually, try fewer cameras or lower camera settings "
            "and check the full setup again."
        )
    return None


def _format_rate(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _camera_transforms(rotation_degrees: int, mirror_horizontal: bool) -> str:
    rotation = {
        0: "",
        90: "transpose=clock,",
        180: "hflip,vflip,",
        270: "transpose=cclock,",
    }.get(rotation_degrees)
    if rotation is None:
        raise ValueError("Camera rotation must be 0, 90, 180, or 270 degrees.")
    mirror = "hflip," if mirror_horizontal else ""
    return rotation + mirror


def _video_sync_filter(delay_ms: int) -> str:
    if delay_ms == 0:
        return ""
    return f",tpad=start_duration={delay_ms / 1000:.3f}:start_mode=clone"


def _video_frame_sync_filter(delay_frames: int) -> str:
    if delay_frames == 0:
        return ""
    return f",tpad=start={delay_frames}:start_mode=clone"


def _source_preview_scale(source_spec: PreviewSpec, preview_spec: PreviewSpec) -> str:
    """Restore compact source tiles to their unchanged live-preview slots."""
    width = preview_spec.tile_width * source_spec.grid_columns
    height = preview_spec.tile_height * source_spec.grid_rows
    scale = f"scale={width}:{height}"
    if (width, height) != (preview_spec.width, preview_spec.height):
        scale += f",pad={preview_spec.width}:{preview_spec.height}:0:0:color=black"
    return scale


def _camera_grid_filters(
    *,
    backend_name: str | None,
    camera_count: int,
    grid_width: int,
    grid_height: int,
    tile_width: int,
    tile_height: int,
    frame_rate: str,
    grid_columns: int = 2,
    grid_rows: int = 2,
) -> tuple[str, ...]:
    """Compose a complete grid while preserving each backend's stable capture path."""
    if (grid_columns, grid_rows) == (1, 1):
        return ("[cam0]null[grid]",)
    if (grid_columns, grid_rows) == (2, 1):
        return ("[cam0][cam1]hstack=inputs=2[grid]",)
    if backend_name != "directshow":
        return (
            "[cam0][cam1][cam2][cam3]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0:fill=black[grid]",
        )

    filters = [
        f"color=c=black:size={grid_width}x{grid_height}:rate={frame_rate},"
        "format=yuv420p[grid_canvas]"
    ]
    positions = (
        (0, 0),
        (tile_width, 0),
        (0, tile_height),
        (tile_width, tile_height),
    )
    previous = "grid_canvas"
    for index, (x, y) in enumerate(positions[:camera_count]):
        output = "grid" if index == camera_count - 1 else f"grid_stage{index}"
        filters.append(
            f"[{previous}][cam{index}]overlay=x={x}:y={y}:"
            f"shortest=1:eof_action=endall:repeatlast=0[{output}]"
        )
        previous = output
    return tuple(filters)


def _audio_sync_filter(delay_ms: int) -> str:
    if delay_ms == 0:
        return "anull"
    return f"adelay={delay_ms}:all=1"


def _audio_frame_sync_filter(delay_frames: int) -> str:
    if delay_frames == 0:
        return "anull"
    samples = delay_frames * 48_000 // SOURCE_SYNC_FPS
    return f"adelay={samples}S:all=1"


def _endpoint_redactor(
    setup: PhysicalRecordingSetup,
    *,
    router: CaptureInputResolver | None = None,
) -> Callable[[str], str]:
    return _selection_endpoint_redactor(setup.input_selection, router=router)


def _selection_endpoint_redactor(
    selection: PhysicalInputSelection,
    *,
    router: CaptureInputResolver | None = None,
) -> Callable[[str], str]:
    selected_router = router or media_input_router_for_selection(selection)

    def redact(value: str) -> str:
        return selected_router.redact_diagnostic(value, selection)

    return redact
