import json
from dataclasses import replace

from gazecut.customer_support import device_check_guidance, diagnostic_report
from gazecut.media.audio_continuity import AudioContinuityAssessment
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.physical import DeviceCheckAssessment


def assessment(**changes):
    value = DeviceCheckAssessment(
        passed=False,
        elapsed_seconds=10,
        published_frames=76,
        average_fps=7.6,
        replaced_frames=0,
        microphone_peak_dbfs=-12,
        cleanup_confirmed=True,
        capture_load=None,
        optimization_retry_recommended=False,
        issues=("private error: /home/private/video secret_token",),
        audio_continuity=AudioContinuityAssessment(22, 11, 0.02, 0.02, 0, True),
    )
    return replace(value, **changes)


def test_slow_preview_and_stale_healthy_samples_do_not_blame_hardware():
    result = device_check_guidance(assessment())
    assert result.categories == ("preview_slow", "audio_timing_unconfirmed")
    assert "software problem" in result.explanation
    assert "does not establish a broken microphone" in result.explanation
    assert "Review diagnostic report" in result.explanation
    assert "Check for updates" in result.explanation
    assert "private" not in result.explanation


def test_no_frames_does_not_diagnose_a_silent_microphone():
    result = device_check_guidance(assessment(published_frames=0, microphone_peak_dbfs=None))
    assert "preview_unavailable" in result.categories
    assert "microphone_quiet" not in result.categories
    assert "readiness is unconfirmed" in result.explanation


def test_quiet_microphone_gets_mute_and_level_instructions():
    result = device_check_guidance(assessment(average_fps=10, microphone_peak_dbfs=-90))
    assert "effectively silent" in result.explanation
    assert "system input level" in result.explanation


def test_custom_cadence_threshold_is_reported_without_a_second_rule():
    result = device_check_guidance(assessment(average_fps=9, minimum_fps=12))
    assert "(12 required)" in result.explanation


def test_report_uses_allowlist_instead_of_redacting_arbitrary_text():
    secret = "PRIVATE_DEVICE_user@example.com_/videos/session_TOKEN"  # pragma: allowlist secret
    camera = CameraInput(
        MediaDevice("video", secret, secret, secret, secret),
        VideoMode(3840, 2160, 30, codec=secret),
    )
    mic = MicrophoneInput(
        MediaDevice("audio", secret, "directshow", secret, secret), AudioMode(2, 16, 48000)
    )
    selection = PhysicalInputSelection((camera,), mic)
    raw = diagnostic_report(selection, assessment(issues=(secret,)))
    assert secret not in raw
    assert "private error" not in raw
    data = json.loads(raw)
    assert data["cameras"] == [
        {"slot": 1, "backend": "other", "width": 3840, "height": 2160, "fps": 30}
    ]
    assert data["audio_timing"]["stale"] is True
    assert data["check"]["preview_fps"] == 7.6
    assert data["check"]["categories"] == ["preview_slow", "audio_timing_unconfirmed"]
    assert data["microphone_mode"]["sample_rate_hz"] == 48000


def test_report_before_any_check_is_honest():
    data = json.loads(diagnostic_report(None, None))
    assert data["setup_check"] == "not_run"
    assert "check" not in data
    assert "cameras" not in data
