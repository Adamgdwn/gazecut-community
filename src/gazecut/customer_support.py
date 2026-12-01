"""Customer guidance and an allowlisted report, never a log or media collector."""

from __future__ import annotations

import json
import platform
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from gazecut import __version__
from gazecut.capture_optimization import CaptureLoadLevel
from gazecut.media.audio_continuity import (
    MAXIMUM_AUDIO_GAP_SECONDS,
    MAXIMUM_MISSING_AUDIO_FRACTION,
)
from gazecut.media.devices import PhysicalInputSelection
from gazecut.media.physical import MINIMUM_MICROPHONE_PEAK_DBFS, DeviceCheckAssessment

SETUP_URL = "https://gazecut.com/setup"
UPDATE_HELP_URL = "https://gazecut.com/setup#updates"
ORDER_RECOVERY_URL = "https://delivery.gazecut.com/recover"
SUPPORT_EMAIL = "support@gazecut.com"


@dataclass(frozen=True)
class DeviceCheckGuidance:
    categories: tuple[str, ...]
    explanation: str


def device_check_guidance(assessment: DeviceCheckAssessment) -> DeviceCheckGuidance:
    """Describe evidence without treating an unproven diagnosis as a hardware fault."""
    categories: list[str] = []
    messages: list[str] = []
    if assessment.passed:
        return DeviceCheckGuidance(("passed",), "Cameras and microphone passed this setup check.")
    if not assessment.cleanup_confirmed:
        categories.append("cleanup_incomplete")
        messages.append(
            "GazeCut could not confirm that it released the devices. Save any other work, "
            "then close and reopen GazeCut before another check."
        )
    if assessment.published_frames == 0:
        categories.append("preview_unavailable")
        messages.append(
            "The selected cameras did not produce a complete preview. Follow any device-access "
            "message in the main window. Check the devices and system camera/microphone "
            "permissions. "
            "Close other apps using them before checking again. "
            "Microphone readiness is unconfirmed."
        )
    else:
        if assessment.average_fps < assessment.minimum_fps:
            categories.append("preview_slow")
            messages.append(
                f"The combined preview averaged {assessment.average_fps:.2f} frames per second "
                f"({assessment.minimum_fps:g} required). This result does not identify a faulty "
                "camera. Close demanding apps, or deliberately choose a lighter preset in "
                "Change cameras or microphone, "
                "then check the complete setup again."
            )
        peak = assessment.microphone_peak_dbfs
        if peak is None or peak < MINIMUM_MICROPHONE_PEAK_DBFS:
            categories.append("microphone_quiet")
            messages.append(
                "The microphone was effectively silent or produced no measurable signal. Speak "
                "at normal volume during the check. Confirm the selected microphone, its mute "
                "switch and system input level before checking again."
            )
        audio = assessment.audio_continuity
        if audio is not None and (
            not audio.passed or audio.sample_seconds < assessment.elapsed_seconds - 1.0
        ):
            categories.append("audio_timing_unconfirmed")
            continuous_samples = (
                audio.frames >= 2
                and audio.invalid_frames == 0
                and audio.maximum_gap_seconds <= MAXIMUM_AUDIO_GAP_SECONDS
                and audio.missing_fraction <= MAXIMUM_MISSING_AUDIO_FRACTION
            )
            if audio.stale and continuous_samples and peak is not None:
                messages.append(
                    "GazeCut could not confirm continuous audio: sound arrived, but timing "
                    "evidence stopped arriving during the check. Capture load or a software "
                    "problem can cause this. It does not establish a broken microphone."
                )
            else:
                messages.append(
                    "GazeCut could not confirm continuous audio for the whole check. Check "
                    "the microphone connection and close other recording apps. A timing "
                    "or software problem is also possible."
                )
    if (
        assessment.capture_load is not None
        and assessment.capture_load.level is CaptureLoadLevel.CONSTRAINED
    ):
        categories.append("processor_constrained")
        messages.append(
            "The check measured too little processor headroom. Close demanding apps or choose "
            "a lighter capture preset before checking again."
        )
    if not categories:
        categories.append("check_inconclusive")
        messages.append(
            "GazeCut could not confirm this setup is ready. Review the reported reason."
        )
    messages.append(
        "If the problem continues, use Review diagnostic report and Check for updates. "
        "Do not buy replacement hardware based on this check alone. Your saved work is preserved."
    )
    return DeviceCheckGuidance(tuple(categories), "\n\n".join(messages))


def diagnostic_report(
    selection: PhysicalInputSelection | None,
    assessment: DeviceCheckAssessment | None,
) -> str:
    """Construct fresh facts explicitly. Free-form errors and device labels are excluded."""
    report: dict[str, object] = {
        "report_schema": 1,
        "created_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "application_version": __version__,
        "installation": "packaged" if getattr(sys, "frozen", False) else "source",
        "system": platform.system(),
        "system_release": platform.release(),
        "architecture": platform.machine(),
        "privacy": "No logs, media, transcripts, paths, device identities or credentials included.",
        "setup_check": "not_run"
        if assessment is None
        else "passed"
        if assessment.passed
        else "failed",
    }
    if selection is not None:
        # Backend identifiers are controlled application names, never endpoint strings.
        backends = {"directshow", "avfoundation", "v4l2", "pulse", "phone", "fixture"}
        report["cameras"] = [
            {
                "slot": index + 1,
                "backend": camera.device.backend_name
                if camera.device.backend_name in backends
                else "other",
                "width": camera.mode.width,
                "height": camera.mode.height,
                "fps": round(camera.mode.fps, 4),
            }
            for index, camera in enumerate(selection.cameras)
        ]
        mode = selection.microphone.mode
        report["microphone_mode"] = {
            "channels": mode.channels,
            "bits_per_sample": mode.bits_per_sample,
            "sample_rate_hz": mode.sample_rate_hz,
        }
    if assessment is not None:
        report["check"] = {
            "categories": device_check_guidance(assessment).categories,
            "elapsed_seconds": round(assessment.elapsed_seconds, 3),
            "preview_frames": assessment.published_frames,
            "preview_fps": round(assessment.average_fps, 3),
            "minimum_preview_fps": assessment.minimum_fps,
            "replaced_frames": assessment.replaced_frames,
            "microphone_peak_dbfs": assessment.microphone_peak_dbfs,
            "cleanup_confirmed": assessment.cleanup_confirmed,
        }
        audio = assessment.audio_continuity
        if audio is not None:
            report["audio_timing"] = {
                "frames": audio.frames,
                "sample_seconds": round(audio.sample_seconds, 3),
                "missing_seconds": round(audio.missing_seconds, 3),
                "maximum_gap_seconds": round(audio.maximum_gap_seconds, 3),
                "invalid_frames": audio.invalid_frames,
                "stale": audio.stale,
            }
        load = assessment.capture_load
        if load is not None:
            report["processor_load"] = {
                "level": load.level.value,
                "system_cpu_percent": round(load.system_cpu_percent, 2),
                "app_and_capture_cpu_percent": round(load.gazecut_and_ffmpeg_cpu_percent, 2),
            }
    return json.dumps(report, indent=2, allow_nan=False) + "\n"
