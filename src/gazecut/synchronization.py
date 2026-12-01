from __future__ import annotations

import math
import re
import threading
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations
from statistics import median

import numpy as np

from gazecut.media.preview import PreviewFrame, PreviewSpec

SYNC_PREVIEW_SPEC = PreviewSpec(width=640, height=360, fps=20)
SYNC_TEST_DURATION_MS = 10_500
SYNC_HOLD_STILL_DURATION_MS = 2_000
SYNC_CLAP_WINDOW_DURATION_MS = 1_300
SYNC_BETWEEN_CLAPS_DURATION_MS = 700
SYNC_REQUIRED_CLAP_COUNT = 3
SYNC_CLAP_PROMPT_GRACE_MS = 400
MAX_SYNC_DELAY_MS = 2_000
MIN_VIDEO_LAG_MS = -500
MIN_ANALYSIS_TIME_MS = 1_000
END_GUARD_MS = 500
MAX_FEATURE_SAMPLES = 1_024
MIN_AUDIO_PEAK_DBFS = -66.0
MIN_AUDIO_PROMINENCE_DB = 4.0
AUDIO_EVENT_RADIUS_MS = 500
MIN_MOTION_SCORE = 6.0
MIN_MOTION_PROMINENCE = 3.0
MIN_SYNC_CONFIDENCE = 0.35
MOTION_STRONG_PIXEL_FRACTION = 0.02
MOTION_CONTACT_HOLD_SAMPLES = 3
MAX_CLAP_LAG_SPREAD_MS = 100

_AUDIO_TIME_PATTERN = re.compile(r"\bpts_time:(?P<seconds>-?\d+(?:\.\d+)?)")
_AUDIO_PEAK_PATTERN = re.compile(
    r"lavfi\.astats\.Overall\.Peak_level=(?P<peak>-?(?:inf|\d+(?:\.\d+)?))",
    re.IGNORECASE,
)


class SyncMeasurementError(ValueError):
    """Raised when a guided synchronization test cannot support a safe correction."""

    def __init__(self, message: str, *, operator_heading: str = "SYNC NOT MEASURED") -> None:
        super().__init__(message)
        self.operator_heading = operator_heading


class SyncGuidePhase(StrEnum):
    """Operator-facing phases within the bounded clap capture window."""

    HOLD_STILL = "hold_still"
    CLAP_NOW = "clap_now"
    RESET_HANDS = "reset_hands"
    FINISHING = "finishing"
    ANALYZING = "analyzing"


@dataclass(frozen=True)
class SyncGuideState:
    phase: SyncGuidePhase
    progress_percent: int
    countdown_seconds: int | None = None
    clap_number: int | None = None


def _clap_windows_ms() -> tuple[tuple[int, int], ...]:
    cycle_ms = SYNC_CLAP_WINDOW_DURATION_MS + SYNC_BETWEEN_CLAPS_DURATION_MS
    return tuple(
        (
            SYNC_HOLD_STILL_DURATION_MS + index * cycle_ms,
            SYNC_HOLD_STILL_DURATION_MS + index * cycle_ms + SYNC_CLAP_WINDOW_DURATION_MS,
        )
        for index in range(SYNC_REQUIRED_CLAP_COUNT)
    )


def sync_guide_state_at(elapsed_ms: int) -> SyncGuideState:
    """Return deterministic operator guidance for elapsed capture time."""
    if elapsed_ms < 0:
        raise ValueError("Synchronization guide time cannot be negative.")

    bounded_elapsed_ms = min(elapsed_ms, SYNC_TEST_DURATION_MS)
    progress_percent = bounded_elapsed_ms * 100 // SYNC_TEST_DURATION_MS
    if elapsed_ms < SYNC_HOLD_STILL_DURATION_MS:
        remaining_ms = SYNC_HOLD_STILL_DURATION_MS - elapsed_ms
        countdown_seconds = max(1, math.ceil(remaining_ms / 1_000))
        return SyncGuideState(
            SyncGuidePhase.HOLD_STILL,
            progress_percent,
            countdown_seconds,
        )
    for index, (window_start_ms, window_end_ms) in enumerate(_clap_windows_ms()):
        clap_number = index + 1
        if elapsed_ms < window_start_ms:
            return SyncGuideState(
                SyncGuidePhase.RESET_HANDS,
                progress_percent,
                clap_number=clap_number,
            )
        if elapsed_ms < window_end_ms:
            return SyncGuideState(
                SyncGuidePhase.CLAP_NOW,
                progress_percent,
                clap_number=clap_number,
            )
    if elapsed_ms < SYNC_TEST_DURATION_MS:
        return SyncGuideState(SyncGuidePhase.FINISHING, progress_percent)
    return SyncGuideState(SyncGuidePhase.ANALYZING, 100)


@dataclass(frozen=True)
class NumericFeature:
    at_ms: int
    value: float

    def __post_init__(self) -> None:
        if self.at_ms < 0 or not math.isfinite(self.value):
            raise ValueError("Synchronization features require finite values at nonnegative times.")


@dataclass(frozen=True)
class CameraSyncEstimate:
    camera_id: str
    video_lag_ms: int
    confidence: float

    def __post_init__(self) -> None:
        if not self.camera_id.strip():
            raise ValueError("A synchronization estimate requires a camera id.")
        if not MIN_VIDEO_LAG_MS <= self.video_lag_ms <= MAX_SYNC_DELAY_MS:
            raise ValueError("A measured camera lag is outside the supported range.")
        if not 0 <= self.confidence <= 1:
            raise ValueError("Synchronization confidence must be between zero and one.")


@dataclass(frozen=True)
class SyncDelayPlan:
    camera_delay_ms: tuple[tuple[str, int], ...]
    audio_delay_ms: int
    method: str = "guided_clap"

    def __post_init__(self) -> None:
        if self.method != "guided_clap":
            raise ValueError("The current synchronization method must be guided_clap.")
        camera_ids = [camera_id for camera_id, _delay in self.camera_delay_ms]
        if not camera_ids or len(camera_ids) != len(set(camera_ids)):
            raise ValueError("Synchronization delays require unique camera ids.")
        delays = [delay for _camera_id, delay in self.camera_delay_ms]
        if any(not 0 <= delay <= MAX_SYNC_DELAY_MS for delay in delays):
            raise ValueError("Camera synchronization delays must be between zero and two seconds.")
        if not 0 <= self.audio_delay_ms <= MAX_SYNC_DELAY_MS:
            raise ValueError("Audio synchronization delay must be between zero and two seconds.")

    def delay_for_camera(self, camera_id: str) -> int:
        try:
            return dict(self.camera_delay_ms)[camera_id]
        except KeyError as exc:
            raise ValueError(f"No synchronization delay exists for {camera_id}.") from exc


@dataclass(frozen=True)
class SyncMeasurement:
    cameras: tuple[CameraSyncEstimate, ...]
    audio_peak_at_ms: int
    audio_peak_dbfs: float

    def __post_init__(self) -> None:
        camera_ids = [camera.camera_id for camera in self.cameras]
        if not camera_ids or len(camera_ids) != len(set(camera_ids)):
            raise ValueError("A synchronization measurement requires unique cameras.")
        if self.audio_peak_at_ms < 0 or not math.isfinite(self.audio_peak_dbfs):
            raise ValueError("A synchronization measurement requires a finite audio peak.")

    @property
    def delay_plan(self) -> SyncDelayPlan:
        reference_lag_ms = max(0, *(camera.video_lag_ms for camera in self.cameras))
        camera_delays = tuple(
            (camera.camera_id, reference_lag_ms - camera.video_lag_ms) for camera in self.cameras
        )
        if any(delay > MAX_SYNC_DELAY_MS for _camera_id, delay in camera_delays):
            raise SyncMeasurementError(
                "The measured camera spread exceeds the supported two-second correction.",
                operator_heading="CAMERA TIMING SPREAD TOO LARGE",
            )
        return SyncDelayPlan(
            camera_delay_ms=camera_delays,
            audio_delay_ms=reference_lag_ms,
        )


def assess_sync_features(
    camera_ids: tuple[str, ...],
    audio_features: tuple[NumericFeature, ...],
    camera_motion: dict[str, tuple[NumericFeature, ...]],
    *,
    duration_ms: int,
) -> SyncMeasurement:
    """Turn local-only clap features into a conservative delay measurement."""
    if not camera_ids or len(camera_ids) != len(set(camera_ids)):
        raise ValueError("Synchronization assessment requires unique camera ids.")
    minimum_duration_ms = _clap_windows_ms()[-1][1] + MAX_SYNC_DELAY_MS + END_GUARD_MS
    if duration_ms < minimum_duration_ms:
        raise SyncMeasurementError(
            "The synchronization test ended before it could be assessed.",
            operator_heading="SYNC TEST INCOMPLETE",
        )
    if set(camera_motion) != set(camera_ids):
        raise ValueError("Camera motion features do not match the active camera ids.")

    analysis_end_ms = duration_ms - END_GUARD_MS
    audio = tuple(
        feature
        for feature in audio_features
        if MIN_ANALYSIS_TIME_MS <= feature.at_ms <= analysis_end_ms
    )
    if len(audio) < 5:
        raise SyncMeasurementError(
            "The selected microphone did not provide enough level samples for the sync test. "
            "Use Change hardware to confirm the intended microphone, then retry.",
            operator_heading="MICROPHONE SIGNAL MISSING",
        )
    audio_baseline = median(feature.value for feature in audio)
    audio_events = _event_peaks(
        audio,
        baseline=audio_baseline,
        minimum_value=MIN_AUDIO_PEAK_DBFS,
        minimum_prominence=MIN_AUDIO_PROMINENCE_DB,
        radius_ms=AUDIO_EVENT_RADIUS_MS,
    )
    if len(audio_events) < SYNC_REQUIRED_CLAP_COUNT:
        loudest = max(audio, key=lambda feature: (feature.value, -feature.at_ms))
        loudest_prominence = loudest.value - audio_baseline
        raise SyncMeasurementError(
            f"The selected microphone heard {len(audio_events)} of "
            f"{SYNC_REQUIRED_CLAP_COUNT} required clear claps. Its loudest sync sound was "
            f"{loudest.value:.1f} dBFS, {loudest_prominence:.1f} dB above the room level; "
            f"GazeCut needs at least {MIN_AUDIO_PEAK_DBFS:.1f} dBFS and "
            f"{MIN_AUDIO_PROMINENCE_DB:.1f} dB of separation for each clap. Clap once at each "
            "of the three prompts, closer to that microphone, or use Change hardware if its "
            "level does not respond.",
            operator_heading="THREE MICROPHONE CLAPS NEEDED",
        )
    selected_prompt_events = _select_prompt_events(audio_events)
    if selected_prompt_events is None:
        raise SyncMeasurementError(
            "GazeCut heard clear sounds, but it could not identify one around each numbered clap "
            "prompt. Wait for every CLAP prompt and retry.",
            operator_heading="CLAP PROMPTS MISSED",
        )

    motion_baselines: dict[str, float] = {}
    motion_events_by_camera: dict[str, tuple[NumericFeature, ...]] = {}
    for camera_id in camera_ids:
        motion = tuple(
            feature
            for feature in camera_motion[camera_id]
            if MIN_ANALYSIS_TIME_MS <= feature.at_ms <= analysis_end_ms
        )
        if len(motion) < 5:
            raise SyncMeasurementError(
                f"{_camera_label(camera_id)} did not provide enough motion samples. "
                "Retry the test.",
                operator_heading=f"{_camera_label(camera_id).upper()} SIGNAL MISSING",
            )
        motion_baseline = median(feature.value for feature in motion)
        motion_events = _motion_contact_events(
            motion,
            baseline=motion_baseline,
        )
        if len(motion_events) < SYNC_REQUIRED_CLAP_COUNT:
            raise SyncMeasurementError(
                f"{_camera_label(camera_id)} saw {len(motion_events)} of "
                f"{SYNC_REQUIRED_CLAP_COUNT} required clap-and-hold markers. Keep both hands "
                "visible, clap once at each numbered prompt, and hold them together until "
                "RESET HANDS.",
                operator_heading=f"{_camera_label(camera_id).upper()} CLAPS NOT DETECTED",
            )
        motion_baselines[camera_id] = motion_baseline
        motion_events_by_camera[camera_id] = motion_events

    selected_audio_events = _select_prompt_events(
        audio_events,
        camera_motion=motion_events_by_camera,
    )
    if selected_audio_events is None:
        raise RuntimeError("Prompt events disappeared during synchronization assessment.")
    audio_events = selected_audio_events

    audio_peak = max(audio_events, key=lambda feature: (feature.value, -feature.at_ms))
    audio_confidence = min(
        _feature_confidence(
            event,
            baseline=audio_baseline,
            minimum_value=MIN_AUDIO_PEAK_DBFS,
            minimum_prominence=MIN_AUDIO_PROMINENCE_DB,
        )
        for event in audio_events
    )

    estimates: list[CameraSyncEstimate] = []
    for camera_id in camera_ids:
        motion_baseline = motion_baselines[camera_id]
        motion_events = motion_events_by_camera[camera_id]

        matched_events = _best_motion_event_match(audio_events, motion_events)
        if matched_events is None:
            raise SyncMeasurementError(
                f"{_camera_label(camera_id)} motion did not line up with all three microphone "
                "claps inside the supported timing range. Hold still except at each numbered "
                "prompt and retry.",
                operator_heading=f"{_camera_label(camera_id).upper()} TIMING OUT OF RANGE",
            )
        lag_samples = tuple(
            motion_event.at_ms - audio_event.at_ms
            for audio_event, motion_event in zip(
                audio_events,
                matched_events,
                strict=True,
            )
        )
        lag_spread_ms = max(lag_samples) - min(lag_samples)
        if lag_spread_ms > MAX_CLAP_LAG_SPREAD_MS:
            raise SyncMeasurementError(
                f"{_camera_label(camera_id)} three clap timings did not agree closely enough "
                f"({lag_spread_ms} ms spread; {MAX_CLAP_LAG_SPREAD_MS} ms maximum). Keep both "
                "hands visible, clap only at each prompt, and hold them together until RESET "
                "HANDS.",
                operator_heading=f"{_camera_label(camera_id).upper()} TIMING UNCLEAR",
            )
        lag_ms = round(median(lag_samples))
        motion_confidence = min(
            _feature_confidence(
                event,
                baseline=motion_baseline,
                minimum_value=MIN_MOTION_SCORE,
                minimum_prominence=MIN_MOTION_PROMINENCE,
            )
            for event in matched_events
        )
        consistency_confidence = max(
            0.0,
            1.0 - lag_spread_ms / (MAX_CLAP_LAG_SPREAD_MS * 2),
        )
        confidence = round(
            min(audio_confidence, motion_confidence, consistency_confidence),
            3,
        )
        if confidence < MIN_SYNC_CONFIDENCE:
            raise SyncMeasurementError(
                f"{_camera_label(camera_id)} timing confidence was too low. "
                "Hold still, make all three claps sharper, and keep your hands together after "
                "each clap.",
                operator_heading=f"{_camera_label(camera_id).upper()} TIMING UNCLEAR",
            )
        estimates.append(
            CameraSyncEstimate(
                camera_id=camera_id,
                video_lag_ms=lag_ms,
                confidence=confidence,
            )
        )

    measurement = SyncMeasurement(
        cameras=tuple(estimates),
        audio_peak_at_ms=audio_peak.at_ms,
        audio_peak_dbfs=audio_peak.value,
    )
    _delay_plan = measurement.delay_plan
    return measurement


def _event_peaks(
    features: tuple[NumericFeature, ...],
    *,
    baseline: float,
    minimum_value: float,
    minimum_prominence: float,
    radius_ms: int,
) -> tuple[NumericFeature, ...]:
    strong = tuple(
        feature
        for feature in sorted(features, key=lambda candidate: candidate.at_ms)
        if feature.value >= minimum_value and feature.value - baseline >= minimum_prominence
    )
    if not strong:
        return ()

    selected: list[NumericFeature] = []
    for feature in sorted(
        strong,
        key=lambda candidate: (-candidate.value, candidate.at_ms),
    ):
        if all(abs(feature.at_ms - peak.at_ms) > radius_ms for peak in selected):
            selected.append(feature)
    return tuple(
        sorted(
            selected,
            key=lambda feature: feature.at_ms,
        )
    )


def _motion_contact_events(
    features: tuple[NumericFeature, ...],
    *,
    baseline: float,
) -> tuple[NumericFeature, ...]:
    """Locate clap contact at the end of motion before a brief still hold."""
    ordered = tuple(sorted(features, key=lambda feature: feature.at_ms))

    def is_strong(feature: NumericFeature) -> bool:
        return (
            feature.value >= MIN_MOTION_SCORE and feature.value - baseline >= MIN_MOTION_PROMINENCE
        )

    contacts: list[NumericFeature] = []
    for index, feature in enumerate(ordered):
        if not is_strong(feature):
            continue
        quiet = ordered[index + 1 : index + 1 + MOTION_CONTACT_HOLD_SAMPLES]
        if len(quiet) < MOTION_CONTACT_HOLD_SAMPLES or any(
            is_strong(candidate) for candidate in quiet
        ):
            continue

        burst_start = index
        while burst_start > 0 and is_strong(ordered[burst_start - 1]):
            burst_start -= 1
        burst_peak = max(
            ordered[burst_start : index + 1],
            key=lambda candidate: (candidate.value, -candidate.at_ms),
        )
        contacts.append(NumericFeature(feature.at_ms, burst_peak.value))
    return tuple(contacts)


def _select_prompt_events(
    events: tuple[NumericFeature, ...],
    *,
    camera_motion: dict[str, tuple[NumericFeature, ...]] | None = None,
) -> tuple[NumericFeature, ...] | None:
    """Choose the prompt triplet best corroborated by every camera."""
    windows = _clap_windows_ms()
    valid_triplets: list[tuple[int, int, float, int, tuple[NumericFeature, ...]]] = []
    for candidate in combinations(events, SYNC_REQUIRED_CLAP_COUNT):
        if any(
            not window_start_ms - SYNC_CLAP_PROMPT_GRACE_MS
            <= event.at_ms
            < window_end_ms + SYNC_CLAP_PROMPT_GRACE_MS
            for event, (window_start_ms, window_end_ms) in zip(
                candidate,
                windows,
                strict=True,
            )
        ):
            continue
        distance_from_prompt_centers = sum(
            abs(event.at_ms - (window_start_ms + window_end_ms) // 2)
            for event, (window_start_ms, window_end_ms) in zip(
                candidate,
                windows,
                strict=True,
            )
        )
        motion_rank, total_lag_spread_ms = _prompt_motion_rank(
            candidate,
            camera_motion or {},
        )
        valid_triplets.append(
            (
                motion_rank,
                total_lag_spread_ms,
                -sum(event.value for event in candidate),
                distance_from_prompt_centers,
                candidate,
            )
        )
    if not valid_triplets:
        return None
    return min(
        valid_triplets,
        key=lambda match: (match[0], match[1], match[2], match[3]),
    )[4]


def _prompt_motion_rank(
    audio_events: tuple[NumericFeature, ...],
    camera_motion: dict[str, tuple[NumericFeature, ...]],
) -> tuple[int, int]:
    total_lag_spread_ms = 0
    for motion_events in camera_motion.values():
        matched_events = _best_motion_event_match(audio_events, motion_events)
        if matched_events is None:
            return 1, MAX_CLAP_LAG_SPREAD_MS * max(len(camera_motion), 1) + 1
        lags = tuple(
            motion_event.at_ms - audio_event.at_ms
            for audio_event, motion_event in zip(
                audio_events,
                matched_events,
                strict=True,
            )
        )
        lag_spread_ms = max(lags) - min(lags)
        if lag_spread_ms > MAX_CLAP_LAG_SPREAD_MS:
            return 1, total_lag_spread_ms + lag_spread_ms
        total_lag_spread_ms += lag_spread_ms
    return 0, total_lag_spread_ms


def _best_motion_event_match(
    audio_events: tuple[NumericFeature, ...],
    motion_events: tuple[NumericFeature, ...],
) -> tuple[NumericFeature, ...] | None:
    valid_matches: list[tuple[int, float, int, float, tuple[NumericFeature, ...]]] = []
    for candidate in combinations(motion_events, len(audio_events)):
        lags = tuple(
            motion_event.at_ms - audio_event.at_ms
            for audio_event, motion_event in zip(audio_events, candidate, strict=True)
        )
        if any(not MIN_VIDEO_LAG_MS <= lag <= MAX_SYNC_DELAY_MS for lag in lags):
            continue
        lag_spread_ms = max(lags) - min(lags)
        valid_matches.append(
            (
                int(lag_spread_ms > MAX_CLAP_LAG_SPREAD_MS),
                sum(lags) / len(lags),
                lag_spread_ms,
                -sum(event.value for event in candidate),
                candidate,
            )
        )
    if not valid_matches:
        return None
    return min(valid_matches, key=lambda match: match[:-1])[-1]


def _feature_confidence(
    feature: NumericFeature,
    *,
    baseline: float,
    minimum_value: float,
    minimum_prominence: float,
) -> float:
    absolute_margin = max(feature.value - minimum_value, 0.0)
    prominence_margin = max(feature.value - baseline - minimum_prominence, 0.0)
    return min(
        1.0,
        MIN_SYNC_CONFIDENCE + max(absolute_margin, prominence_margin) / 20.0,
    )


class SyncFeatureCollector:
    """Collect bounded local motion/peak features without retaining a media file."""

    def __init__(
        self,
        camera_ids: tuple[str, ...],
        *,
        preview_spec: PreviewSpec = SYNC_PREVIEW_SPEC,
    ) -> None:
        if not camera_ids or len(camera_ids) > 4 or len(camera_ids) != len(set(camera_ids)):
            raise ValueError("A sync collector requires one through four unique camera ids.")
        self.camera_ids = camera_ids
        self.preview_spec = preview_spec
        self._lock = threading.Lock()
        self._audio_features: deque[NumericFeature] = deque(maxlen=MAX_FEATURE_SAMPLES)
        self._camera_motion = {
            camera_id: deque(maxlen=MAX_FEATURE_SAMPLES) for camera_id in camera_ids
        }
        self._pending_audio_at_ms: int | None = None
        self._latest_audio_at_ms: int | None = None
        self._audio_origin_at_ms: int | None = None
        self._first_frame_sequence: int | None = None
        self._previous_frame: bytes | None = None
        self._last_frame_at_ms = 0

    @property
    def retained_feature_count(self) -> int:
        with self._lock:
            return len(self._audio_features) + sum(
                len(features) for features in self._camera_motion.values()
            )

    def observe_frame(self, frame: PreviewFrame) -> None:
        if len(frame.data) != self.preview_spec.frame_size:
            raise ValueError("A synchronization frame does not match its preview specification.")
        with self._lock:
            if self._first_frame_sequence is None:
                self._first_frame_sequence = frame.sequence
                self._audio_origin_at_ms = self._latest_audio_at_ms
                self._pending_audio_at_ms = None
                self._audio_features.clear()
            at_ms = round(
                (frame.sequence - self._first_frame_sequence) * 1000 / self.preview_spec.fps
            )
            previous = self._previous_frame
            self._previous_frame = frame.data
            self._last_frame_at_ms = at_ms
        if previous is None:
            return

        current_array = np.frombuffer(frame.data, dtype=np.uint8).reshape(
            self.preview_spec.height,
            self.preview_spec.width,
            3,
        )
        previous_array = np.frombuffer(previous, dtype=np.uint8).reshape(
            self.preview_spec.height,
            self.preview_spec.width,
            3,
        )
        scores: dict[str, float] = {}
        for index, camera_id in enumerate(self.camera_ids):
            row, column = divmod(index, 2)
            y0 = row * self.preview_spec.tile_height
            y1 = y0 + self.preview_spec.tile_height
            x0 = column * self.preview_spec.tile_width
            x1 = x0 + self.preview_spec.tile_width
            current_tile = current_array[y0:y1:4, x0:x1:4]
            previous_tile = previous_array[y0:y1:4, x0:x1:4]
            pixel_change = np.max(
                np.abs(current_tile.astype(np.int16) - previous_tile.astype(np.int16)),
                axis=2,
            ).reshape(-1)
            # A distant pair of hands can be clear while occupying much less than
            # ten percent of a wide camera tile. Use a sparse high-percentile
            # score; the temporal baseline, audio correlation, and event checks
            # still reject isolated noise and unrelated motion.
            top_count = max(
                1,
                math.ceil(pixel_change.size * MOTION_STRONG_PIXEL_FRACTION),
            )
            strongest_changes = np.partition(pixel_change, pixel_change.size - top_count)[
                -top_count:
            ]
            scores[camera_id] = float(np.mean(strongest_changes))

        with self._lock:
            for camera_id, score in scores.items():
                self._camera_motion[camera_id].append(NumericFeature(at_ms, score))

    def observe_audio_diagnostic(self, line: str) -> None:
        time_match = _AUDIO_TIME_PATTERN.search(line)
        if time_match is not None:
            raw_at_ms = max(round(float(time_match.group("seconds")) * 1000), 0)
            with self._lock:
                self._latest_audio_at_ms = raw_at_ms
                if self._first_frame_sequence is None:
                    self._pending_audio_at_ms = None
                    return
                if self._audio_origin_at_ms is None:
                    self._audio_origin_at_ms = raw_at_ms
                self._pending_audio_at_ms = max(raw_at_ms - self._audio_origin_at_ms, 0)
            return
        peak_match = _AUDIO_PEAK_PATTERN.search(line)
        if peak_match is None:
            return
        raw_peak = peak_match.group("peak").lower()
        peak = -100.0 if raw_peak == "-inf" else float(raw_peak)
        with self._lock:
            if self._pending_audio_at_ms is not None:
                self._audio_features.append(NumericFeature(self._pending_audio_at_ms, peak))

    def assess(self) -> SyncMeasurement:
        with self._lock:
            audio = tuple(self._audio_features)
            motion = {
                camera_id: tuple(features) for camera_id, features in self._camera_motion.items()
            }
            duration_ms = self._last_frame_at_ms
            self._clear_locked()
        return assess_sync_features(
            self.camera_ids,
            audio,
            motion,
            duration_ms=duration_ms,
        )

    def clear(self) -> None:
        """Release the rolling frame and every feature on all exit paths."""
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        self._audio_features.clear()
        for features in self._camera_motion.values():
            features.clear()
        self._pending_audio_at_ms = None
        self._latest_audio_at_ms = None
        self._audio_origin_at_ms = None
        self._first_frame_sequence = None
        self._last_frame_at_ms = 0
        self._previous_frame = None


def _camera_label(camera_id: str) -> str:
    number = camera_id.removeprefix("camera_")
    return f"Camera {number}" if number.isdigit() else camera_id
