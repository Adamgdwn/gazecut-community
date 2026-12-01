import pytest

from gazecut.media.audio_continuity import (
    AudioContinuityTracker,
    redact_raw_audio_diagnostic,
)
from gazecut.media.physical import assess_device_check
from gazecut.media.preview import PreviewSnapshot


def diagnostic(frame, pts, *, samples=480, rate=48000):
    return (
        f"[ashowinfo@raw_audio @ 0x123] n:{frame} pts:{pts} pts_time:0 "
        f"fmt:s16 channels:1 rate:{rate} nb_samples:{samples} checksum:DEADBEEF"
    )


def continuous_tracker(*, gap=0, epoch=0):
    tracker = AudioContinuityTracker()
    for n in range(300):
        tracker.observe(diagnostic(n, epoch + n * 480 + (gap if n >= 150 else 0)))
    return tracker


def test_continuous_samples_pass_without_using_sound_level():
    result = continuous_tracker(epoch=10**15).assessment()
    assert result.passed
    assert result.sample_seconds == 3
    assert result.missing_seconds == 0
    assert result.maximum_gap_seconds == 0


@pytest.mark.parametrize("gap", (4800, 2400))
def test_timestamp_gaps_fail_even_when_later_audio_is_continuous(gap):
    result = continuous_tracker(gap=gap).assessment()
    assert not result.passed
    assert result.maximum_gap_seconds == gap / 48000
    assert result.missing_fraction > 0.01


def test_small_isolated_gap_within_provisional_tolerances_passes():
    assert continuous_tracker(gap=240).assessment().passed


def test_missing_and_short_startup_evidence_fail():
    tracker = AudioContinuityTracker()
    assert not tracker.assessment().passed
    tracker.observe(diagnostic(0, 0))
    assert not tracker.assessment().passed


@pytest.mark.parametrize(
    "bad_line",
    (
        "ashowinfo@raw_audio n:0 pts:NOPTS rate:48000 nb_samples:480",
        diagnostic(0, 0, rate=0),
        diagnostic(0, 0, samples=0),
        diagnostic(1, 0),
    ),
)
def test_malformed_or_missing_frame_evidence_fails(bad_line):
    tracker = AudioContinuityTracker()
    tracker.observe(bad_line)
    assert tracker.assessment().invalid_frames == 1
    assert not tracker.assessment().passed


@pytest.mark.parametrize("line", (diagnostic(300, 0), diagnostic(300, 144000, rate=44100)))
def test_clock_reset_and_rate_change_fail(line):
    tracker = continuous_tracker()
    tracker.observe(line)
    assert tracker.assessment().invalid_frames == 1
    assert not tracker.assessment().passed


def test_stalled_stream_expires(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("gazecut.media.audio_continuity.time.monotonic", lambda: now[0])
    tracker = continuous_tracker()
    assert tracker.assessment().passed
    now[0] += 1
    tracker.observe("unrelated diagnostics do not refresh audio")
    assert tracker.assessment().stale
    assert not tracker.assessment().passed


def test_raw_diagnostic_redaction_preserves_only_numeric_evidence():
    text = redact_raw_audio_diagnostic(diagnostic(0, 0))
    assert text == "ashowinfo@raw_audio n:0 pts:0 rate:48000 nb_samples:480"
    tracker = AudioContinuityTracker()
    tracker.observe(text)
    assert tracker.assessment().frames == 1
    assert redact_raw_audio_diagnostic("ordinary error") == "ordinary error"


def test_tag_only_logging_prefix_does_not_reject_contiguous_audio():
    tracker = AudioContinuityTracker()
    for n in range(300):
        if n == 14:
            tracker.observe("ashowinfo@raw_audio ")
        tracker.observe(redact_raw_audio_diagnostic(diagnostic(n, n * 480)))
    result = tracker.assessment()
    assert result.frames == 300
    assert result.sample_seconds == 3
    assert result.invalid_frames == 0
    assert result.passed


def test_tag_only_diagnostics_cannot_supply_samples_or_refresh_stalled_audio(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("gazecut.media.audio_continuity.time.monotonic", lambda: now[0])
    tracker = continuous_tracker()
    now[0] += 1
    tracker.observe("ashowinfo@raw_audio ")
    assert tracker.assessment().frames == 300
    assert tracker.assessment().stale
    assert not tracker.assessment().passed
    empty = AudioContinuityTracker()
    empty.observe("ashowinfo@raw_audio ")
    assert empty.assessment().frames == 0
    assert not empty.assessment().passed


def test_redaction_preserves_fully_malformed_frame_failure_without_raw_values():
    raw = "[ashowinfo@raw_audio @ 0x123] n:BAD pts:NOPTS rate:BAD nb_samples:BAD"
    text = redact_raw_audio_diagnostic(raw)
    assert text == "ashowinfo@raw_audio invalid_frame"
    tracker = AudioContinuityTracker()
    tracker.observe(text)
    assert tracker.assessment().invalid_frames == 1
    assert not tracker.assessment().passed


def test_logging_prefix_cannot_hide_a_missing_numbered_frame():
    tracker = AudioContinuityTracker()
    tracker.observe(diagnostic(0, 0))
    tracker.observe("ashowinfo@raw_audio ")
    tracker.observe(diagnostic(2, 960))
    assert tracker.assessment().invalid_frames == 1
    assert not tracker.assessment().passed


@pytest.mark.parametrize("gap,peak,passed", ((0, -12, True), (4800, -12, False), (0, -91, False)))
def test_setup_requires_both_continuity_and_audible_signal(gap, peak, passed):
    snapshot = PreviewSnapshot(
        running=False,
        process_id=None,
        slot_depth=0,
        last_returncode=0,
        reader_alive=False,
        stderr_reader_alive=False,
        frame_observer_alive=False,
        published_frames=30,
        replaced_frames=0,
        error=None,
        stderr_tail=(),
    )
    result = assess_device_check(
        snapshot,
        elapsed_seconds=3,
        cleanup_confirmed=True,
        microphone_peak_dbfs=peak,
        audio_continuity=continuous_tracker(gap=gap).assessment(),
    )
    assert result.passed is passed
    if gap:
        assert not result.optimization_retry_recommended
        assert any("continuous audio" in issue for issue in result.issues)


def test_setup_rejects_audio_that_only_covers_the_end_of_the_check():
    snapshot = PreviewSnapshot(
        running=False,
        process_id=None,
        published_frames=100,
        replaced_frames=0,
        slot_depth=0,
        reader_alive=False,
        stderr_reader_alive=False,
        frame_observer_alive=False,
        last_returncode=0,
        error=None,
        stderr_tail=(),
    )
    result = assess_device_check(
        snapshot,
        elapsed_seconds=10,
        cleanup_confirmed=True,
        microphone_peak_dbfs=-12,
        audio_continuity=continuous_tracker().assessment(),
    )
    assert not result.passed
    assert not result.optimization_retry_recommended


def test_captured_pulse_clock_settling_is_not_sample_loss():
    import json
    from pathlib import Path

    from gazecut.media.audio_continuity import AudioTimestampMode

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/pulse-clock-settling.json").read_text()
    )
    for timestamps in fixture["pts"]:
        strict = AudioContinuityTracker()
        pulse = AudioContinuityTracker(timestamp_mode=AudioTimestampMode.FILTERED_WALLCLOCK)
        for number, pts in enumerate(timestamps):
            text = diagnostic(number, pts, samples=fixture["samples_per_frame"])
            strict.observe(text)
            pulse.observe(text)
        assert not strict.assessment().passed
        evidence = pulse.assessment()
        assert evidence.passed
        assert evidence.frames == len(timestamps)
        assert evidence.invalid_frames == 0
        assert evidence.sample_seconds == pytest.approx(len(timestamps) * 0.05)


def test_captured_directshow_reference_clock_jitter_is_not_sample_loss():
    from gazecut.media.audio_continuity import AudioTimestampMode

    # Webcam microphone, 44.1 kHz in 0.5-second blocks: a 29 ms start-up gap,
    # then +/-44 samples of reference-clock jitter around the sample count.
    timestamps = (0, 23329, 45379, 67429, 89435, 111529, 133535, 155673)
    timestamps += (177723, 199729, 221779, 243785, 265835)
    strict = AudioContinuityTracker()
    directshow = AudioContinuityTracker(timestamp_mode=AudioTimestampMode.FILTERED_WALLCLOCK)
    for number, pts in enumerate(timestamps):
        text = diagnostic(number, pts, samples=22050, rate=44100)
        strict.observe(text)
        directshow.observe(text)
    assert not strict.assessment().passed
    evidence = directshow.assessment()
    assert evidence.passed
    assert evidence.frames == len(timestamps)
    assert evidence.invalid_frames == 0
    assert evidence.missing_seconds == pytest.approx(1235 / 44100)


@pytest.mark.parametrize("mode", ("sample_clock", "filtered_wallclock"))
@pytest.mark.parametrize(
    "failure", ("gap", "many_small_gaps", "reset", "rate", "number", "malformed")
)
def test_both_timestamp_modes_reject_real_loss_and_invalid_evidence(mode, failure):
    from gazecut.media.audio_continuity import AudioTimestampMode

    tracker = AudioContinuityTracker(timestamp_mode=AudioTimestampMode(mode))
    for n in range(300):
        gap = 4800 if failure == "gap" and n >= 150 else 0
        if failure == "many_small_gaps":
            gap = (n // 40) * 480
        pts = 0 if failure == "reset" and n == 150 else n * 480 + gap
        frame = n + 1 if failure == "number" and n == 150 else n
        rate = 44100 if failure == "rate" and n == 150 else 48000
        text = diagnostic(frame, pts, rate=rate)
        if failure == "malformed" and n == 150:
            text = "ashowinfo@raw_audio invalid_frame"
        tracker.observe(text)
    assert not tracker.assessment().passed


@pytest.mark.parametrize("mode", ("sample_clock", "filtered_wallclock"))
def test_both_timestamp_modes_expire_and_require_duration(monkeypatch, mode):
    from gazecut.media.audio_continuity import AudioTimestampMode

    now = [10.0]
    monkeypatch.setattr("gazecut.media.audio_continuity.time.monotonic", lambda: now[0])
    tracker = AudioContinuityTracker(timestamp_mode=AudioTimestampMode(mode))
    tracker.observe(diagnostic(0, 0))
    assert not tracker.assessment().passed
    for n in range(1, 300):
        tracker.observe(diagnostic(n, n * 480))
    assert tracker.assessment().passed
    now[0] += 1
    assert not tracker.assessment().passed
