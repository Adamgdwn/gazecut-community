from __future__ import annotations

import subprocess
import time

import pytest

from gazecut.media.audio_continuity import AudioContinuityTracker, redact_raw_audio_diagnostic
from gazecut.media.backend import CaptureInputPurpose
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import locate_ffmpeg
from gazecut.media.physical import PhysicalPreviewSession, PhysicalRecordingSession
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import probe_audio_peak_dbfs
from gazecut.physical_setup import PhysicalRecordingSetup

pytestmark = pytest.mark.integration


class GeneratedRouter:
    grid_backend_name = "fixture"

    def __init__(self, audio):
        self.audio = audio

    def validate_selection(self, selection):
        assert len(selection.cameras) == 1

    def redact_diagnostic(self, text, selection):
        return text

    def input_arguments(self, source, *, purpose):
        assert purpose in (
            CaptureInputPurpose.DEVICE_CHECK,
            CaptureInputPurpose.CAPACITY_CHECK,
            CaptureInputPurpose.RECORDING,
        )
        pattern = self.audio if isinstance(source, MicrophoneInput) else "color=size=64x64:rate=10"
        return ("-re", "-f", "lavfi", "-i", pattern)


def selection():
    return PhysicalInputSelection(
        (
            CameraInput(
                MediaDevice("video", "Pattern", "fixture", "pattern"),
                VideoMode(64, 64, 10, pixel_format="yuv420p"),
            ),
        ),
        MicrophoneInput(
            MediaDevice("audio", "Generated audio", "fixture", "audio"), AudioMode(1, 16, 48000)
        ),
    )


@pytest.mark.parametrize(
    "pattern,expected_signal",
    (
        ("sine=frequency=880:sample_rate=48000", True),
        ("anullsrc=r=48000:cl=mono", False),
        ("sine=sample_rate=48000,volume='if(lt(t,0.2),1,0)':eval=frame", False),
        ("sine=sample_rate=48000,volume='if(lt(t,1.5),0,1)':eval=frame", True),
    ),
)
def test_recording_gate_uses_live_encoded_capture_after_startup(tmp_path, pattern, expected_signal):
    executables = locate_ffmpeg()
    available = subprocess.run(
        [str(executables.ffmpeg), "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    encoder = next(
        (name for name in ("libx264", "libopenh264", "h264_videotoolbox") if name in available),
        None,
    )
    if encoder is None:
        pytest.skip("An H.264 encoder is required for the generated recording graph")
    session = PhysicalRecordingSession(
        executables,
        PhysicalRecordingSetup.from_selection(selection()),
        source_master=tmp_path / "generated.mkv",
        capture_log=tmp_path / "capture.log",
        encoder=encoder,
        router=GeneratedRouter(pattern),
        source_spec=PreviewSpec(128, 128, 30),
        preview_spec=PreviewSpec(128, 128, 10),
    )
    try:
        session.start()
        assert session.frames.wait_for_frame(10) is not None, session.snapshot()
        session.begin_microphone_check()
        assert not session.microphone_signal_confirmed
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not session.microphone_signal_confirmed:
            session.frames.wait_for_frame(0.1)
        assert session.microphone_signal_confirmed is expected_signal, session.snapshot()
        assert session.microphone_level_dbfs is not None
    finally:
        session.stop()
    assert session.source_master.stat().st_size > 0
    assert not session.snapshot().stderr_reader_alive
    if expected_signal:
        assert probe_audio_peak_dbfs(executables.ffmpeg, session.source_master) > -60


@pytest.mark.parametrize("encoder", (None, "available"))
@pytest.mark.parametrize(
    "pattern,continuous,signal",
    (
        ("sine=frequency=880:sample_rate=48000", True, True),
        ("anullsrc=r=48000:cl=mono", True, False),
        ("sine=frequency=880:sample_rate=48000,aselect='not(between(t,1,1.2))'", False, True),
    ),
)
def test_generated_setup_audio_before_resampling_and_owned_cleanup(
    pattern, continuous, signal, encoder, monkeypatch
):
    rejected_audio = []
    observe_audio = AudioContinuityTracker.observe

    def observe_with_failure_evidence(tracker, text):
        before = tracker.assessment()
        observe_audio(tracker, text)
        after = tracker.assessment()
        if after.invalid_frames > before.invalid_frames:
            numeric = redact_raw_audio_diagnostic(text)
            rejected_audio.append((numeric, before, after))
            # Pytest abbreviates the tuple in the assertion message. Captured
            # stdout retains each generated-input numeric record without that loss.
            print(f"Rejected raw audio: {numeric!r}; before={before}; after={after}")

    monkeypatch.setattr(AudioContinuityTracker, "observe", observe_with_failure_evidence)
    monkeypatch.setattr("gazecut.media.physical.PHYSICAL_SOURCE_SPEC", PreviewSpec(128, 128, 30))
    if encoder is not None:
        available = subprocess.run(
            [str(locate_ffmpeg().ffmpeg), "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
        encoder = next(
            (name for name in ("libx264", "libopenh264", "h264_videotoolbox") if name in available),
            None,
        )
        if encoder is None:
            pytest.skip("An H.264 encoder is required for the generated capacity graph")

    session = PhysicalPreviewSession(
        locate_ffmpeg(),
        selection(),
        router=GeneratedRouter(pattern),
        encoder=encoder,
        preview_spec=PreviewSpec(128, 128, 10),
    )
    try:
        session.start()
        assert session.frames.wait_for_frame(10) is not None, session.snapshot()
        deadline = time.monotonic() + 6
        while session.audio_continuity.sample_seconds < 2.5 and time.monotonic() < deadline:
            session.frames.wait_for_frame(0.1)
        assert session.is_running
        result = session.audio_continuity
        assert result.sample_seconds >= 2.5
        assert result.passed is continuous, (result, rejected_audio)
        assert (session.microphone_peak_dbfs is not None) is signal
        if not continuous:
            assert result.maximum_gap_seconds > 0.1
    finally:
        session.stop()
    assert not session.is_running
    assert session.audio_continuity.passed is continuous, (session.audio_continuity, rejected_audio)
    snapshot = session.snapshot()
    assert not snapshot.reader_alive
    assert not snapshot.stderr_reader_alive
    assert all(
        "checksum" not in text and "0x" not in text
        for text in snapshot.stderr_tail
        if "raw_audio" in text
    )


def test_cancelled_check_does_not_claim_readiness_and_can_restart():
    session = PhysicalPreviewSession(
        locate_ffmpeg(),
        selection(),
        router=GeneratedRouter("sine=sample_rate=48000"),
        preview_spec=PreviewSpec(128, 128, 10),
    )
    for _ in range(2):
        try:
            session.start()
            assert session.frames.wait_for_frame(10) is not None
            assert not session.audio_continuity.passed
            assert session.audio_continuity.invalid_frames == 0
        finally:
            session.stop()
        assert not session.is_running
        assert not session.snapshot().stderr_reader_alive


def test_raw_integer_timestamps_preserve_non_48khz_input():
    tracker = AudioContinuityTracker()
    result = subprocess.run(
        [
            str(locate_ffmpeg().ffmpeg),
            "-hide_banner",
            "-loglevel",
            "info",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=44100",
            "-t",
            "3",
            "-af",
            "asettb=1/sr,ashowinfo@raw_audio,aresample=48000:async=1",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    for text in result.stderr.splitlines():
        tracker.observe(redact_raw_audio_diagnostic(text))
    assessment = tracker.assessment()
    assert assessment.passed
    assert 3 <= assessment.sample_seconds < 3.1
    assert assessment.maximum_gap_seconds == 0
