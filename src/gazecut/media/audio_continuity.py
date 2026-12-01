from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from enum import StrEnum

# Fix the time base without resampling so integer PTS differences count samples.
RAW_AUDIO_FILTER = "asettb=1/sr,ashowinfo@raw_audio"
_RAW_AUDIO_TAG = "ashowinfo@raw_audio"
_FIELDS = re.compile(r"\b(n|pts|rate|nb_samples):(-?\d+)(?=\s|$)")
_FIELD_MARKERS = re.compile(r"\b(?:n|pts|rate|nb_samples):")
MINIMUM_AUDIO_SECONDS = 2.0
MAXIMUM_AUDIO_GAP_SECONDS = 0.050
MAXIMUM_MISSING_AUDIO_FRACTION = 0.01
MAXIMUM_AUDIO_STALE_SECONDS = 1.0


class AudioTimestampMode(StrEnum):
    SAMPLE_CLOCK = "sample_clock"
    FILTERED_WALLCLOCK = "filtered_wallclock"


def redact_raw_audio_diagnostic(text: str) -> str:
    """Discard checksums, memory addresses and format metadata before any sink."""
    if _RAW_AUDIO_TAG not in text:
        return text
    fields = dict(_FIELDS.findall(text))
    if not fields and _FIELD_MARKERS.search(text):
        # Preserve malformed frame classification without retaining raw values.
        return _RAW_AUDIO_TAG + " invalid_frame"
    return _RAW_AUDIO_TAG + " " + " ".join(f"{key}:{value}" for key, value in fields.items())


@dataclass(frozen=True)
class AudioContinuityAssessment:
    frames: int
    sample_seconds: float
    missing_seconds: float
    maximum_gap_seconds: float
    invalid_frames: int
    stale: bool

    @property
    def missing_fraction(self) -> float:
        span = self.sample_seconds + self.missing_seconds
        return self.missing_seconds / span if span else 0.0

    @property
    def passed(self) -> bool:
        return (
            self.frames >= 2
            and self.sample_seconds >= MINIMUM_AUDIO_SECONDS
            and not self.invalid_frames
            and not self.stale
            and self.maximum_gap_seconds <= MAXIMUM_AUDIO_GAP_SECONDS
            and self.missing_fraction <= MAXIMUM_MISSING_AUDIO_FRACTION
        )


class AudioContinuityTracker:
    """Bounded aggregate evidence before resampling, independent of sound level."""

    def __init__(
        self, *, timestamp_mode: AudioTimestampMode = AudioTimestampMode.SAMPLE_CLOCK
    ) -> None:
        self._timestamp_mode = timestamp_mode
        self._lock = threading.Lock()
        self._frames = 0
        self._samples = 0
        self._missing_samples = 0
        self._maximum_gap_samples = 0
        self._invalid_frames = 0
        self._rate: int | None = None
        self._next_pts: int | None = None
        self._first_pts: int | None = None
        self._previous_pts: int | None = None
        self._next_frame = 0
        self._observed_at: float | None = None

    def observe(self, text: str) -> None:
        if _RAW_AUDIO_TAG not in text:
            return
        if text.strip() == _RAW_AUDIO_TAG:
            # A redacted logger prefix contains no frame. Real missing frames
            # still fail through numbering, timestamps, coverage and staleness.
            return
        fields = dict(_FIELDS.findall(text))
        with self._lock:
            if set(fields) != {"n", "pts", "rate", "nb_samples"}:
                self._invalid_frames += 1
                return
            frame, pts, rate, samples = (
                int(fields[key]) for key in ("n", "pts", "rate", "nb_samples")
            )
            if (
                not 0 < rate <= 768000
                or not 0 < samples <= rate * 10
                or frame != self._next_frame
                or (self._rate is not None and rate != self._rate)
            ):
                self._invalid_frames += 1
                return
            gap = 0 if self._next_pts is None else pts - self._next_pts
            filtered_clock = self._timestamp_mode is AudioTimestampMode.FILTERED_WALLCLOCK
            # Pulse's timefilter varies packet spacing while its wallclock
            # estimate settles, and DirectShow stamps blocks from its reference
            # clock with about 1 ms of jitter. Intervals may overlap without
            # timestamps going backwards. AVFoundation keeps the strict rule.
            if (
                filtered_clock and self._previous_pts is not None and pts <= self._previous_pts
            ) or (not filtered_clock and gap < -2):
                self._invalid_frames += 1
                return
            if self._first_pts is None:
                self._first_pts = pts
            if gap > 2:
                self._maximum_gap_samples = max(self._maximum_gap_samples, gap)
                if not filtered_clock:
                    self._missing_samples += gap
            if filtered_clock:
                # Clock stretching and later compression must compensate, not
                # count as independently lost audio. Real sustained deficits
                # and individual large gaps still fail the existing limits.
                self._missing_samples = max(0, pts - self._first_pts - self._samples)
            self._rate = rate
            self._previous_pts = pts
            self._next_pts = pts + samples
            self._next_frame = frame + 1
            self._frames += 1
            self._samples += samples
            self._observed_at = time.monotonic()

    def assessment(self) -> AudioContinuityAssessment:
        with self._lock:
            rate = self._rate or 1
            return AudioContinuityAssessment(
                frames=self._frames,
                sample_seconds=self._samples / rate,
                missing_seconds=self._missing_samples / rate,
                maximum_gap_seconds=self._maximum_gap_samples / rate,
                invalid_frames=self._invalid_frames,
                stale=(
                    self._observed_at is None
                    or time.monotonic() - self._observed_at >= MAXIMUM_AUDIO_STALE_SECONDS
                ),
            )
