"""Real microphone clocks from every platform must pass the mode the app selects.

Fixtures are numeric traces recorded with scripts/capture_microphone_timing.py
on real devices. A readiness change tuned for one platform is checked here
against the other platforms' real timing without needing their hardware.
"""

import json
from pathlib import Path

import pytest

from gazecut.media.audio_continuity import AudioContinuityTracker
from gazecut.media.physical import microphone_timestamp_mode

FIXTURES = Path(__file__).parents[1] / "fixtures"
APP_MICROPHONE_BACKENDS = {"directshow", "v4l2-pulse", "avfoundation"}
# Platforms without a recorded trace yet. Remove an entry when its trace lands.
PENDING_PLATFORM_TRACES: set[str] = set()


def _traces():
    for path in sorted((FIXTURES / "microphone-timing").glob("*.json")):
        trace = json.loads(path.read_text(encoding="utf-8"))
        yield pytest.param(trace, id=path.stem)
    # Earlier Pulse traces predate the shared fixture format.
    pulse = json.loads((FIXTURES / "pulse-clock-settling.json").read_text(encoding="utf-8"))
    samples = pulse["samples_per_frame"]
    for index, timestamps in enumerate(pulse["pts"]):
        frames = [[number, pts, samples] for number, pts in enumerate(timestamps)]
        trace = {"backend": "v4l2-pulse", "sample_rate": pulse["sample_rate"], "frames": frames}
        yield pytest.param(trace, id=f"v4l2-pulse-clock-settling-{index}")


TRACES = list(_traces())


@pytest.mark.parametrize("trace", TRACES)
def test_real_microphone_timing_passes_the_mode_the_app_selects(trace):
    tracker = AudioContinuityTracker(timestamp_mode=microphone_timestamp_mode(trace["backend"]))
    for number, pts, samples in trace["frames"]:
        tracker.observe(
            f"[ashowinfo@raw_audio @ 0x1] n:{number} pts:{pts} pts_time:0 "
            f"fmt:s16 channels:2 rate:{trace['sample_rate']} nb_samples:{samples}"
        )
    evidence = tracker.assessment()
    assert evidence.invalid_frames == 0
    assert evidence.frames == len(trace["frames"])
    assert evidence.passed, evidence


def test_every_app_microphone_backend_has_a_real_trace_or_is_listed_pending():
    recorded = {trace.values[0]["backend"] for trace in TRACES}
    assert recorded <= APP_MICROPHONE_BACKENDS
    assert not recorded & PENDING_PLATFORM_TRACES, "remove the platform from pending"
    assert recorded | PENDING_PLATFORM_TRACES == APP_MICROPHONE_BACKENDS
