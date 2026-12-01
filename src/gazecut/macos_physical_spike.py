from __future__ import annotations

import argparse
import platform
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from gazecut.device_setup import DeviceDiscoveryError, discover_device_inventory
from gazecut.media.backend import MediaInputRouter
from gazecut.media.devices import (
    CameraInput,
    DeviceInventory,
    DeviceModeCatalog,
    MediaModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    select_preferred_audio_mode,
    select_resource_efficient_video_mode,
)
from gazecut.media.ffmpeg import FfmpegExecutables, FfmpegNotFoundError, locate_ffmpeg
from gazecut.media.macos_media import MacMediaBackend
from gazecut.media.physical import (
    DeviceCheckAssessment,
    PhysicalPreviewSession,
    assess_device_check,
    physical_failure_message,
)
from gazecut.media.preview import PreviewProcessError, PreviewSnapshot

EXIT_FAILED = 1
EXIT_PREREQUISITE_MISSING = 2
EXIT_CANCELLED = 130
PHYSICAL_CONFIRMATION_FLAG = "--confirm-physical-device-access"
DEVICE_CHECK_SECONDS = 10.0
FIRST_FRAME_TIMEOUT_SECONDS = 8.0
METER_REFRESH_SECONDS = 1.0

Writer = Callable[[str], None]
Reader = Callable[[str], str]
Clock = Callable[[], float]


class MacPhysicalSpikeCancelled(RuntimeError):
    """Raised when the operator stops before the no-media check begins."""


@dataclass(frozen=True)
class MacPhysicalSpikeResult:
    """Privacy-safe aggregate evidence from one ephemeral real-Mac check."""

    discovered_cameras: int
    discovered_microphones: int
    unavailable_cameras: int
    unavailable_microphones: int
    selected_cameras: int
    assessment: DeviceCheckAssessment
    attributed_failure: str | None

    @property
    def passed(self) -> bool:
        return self.assessment.passed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gazecut.macos_physical_spike",
        description=(
            "Run GazeCut's bounded real-Mac AVFoundation discovery and no-media device check."
        ),
    )
    parser.add_argument(
        "--ffmpeg-dir",
        type=Path,
        help="directory containing a matching ffmpeg/ffprobe executable pair",
    )
    parser.add_argument(
        PHYSICAL_CONFIRMATION_FLAG,
        action="store_true",
        help=(
            "confirm that this local diagnostic may briefly open every discovered Mac camera "
            "and microphone while probing modes"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.confirm_physical_device_access:
        print(
            "Physical Mac access remains disabled. Read the physical-spike runbook, then "
            f"rerun with {PHYSICAL_CONFIRMATION_FLAG}.",
            file=sys.stderr,
        )
        return EXIT_PREREQUISITE_MISSING
    if sys.platform != "darwin" or platform.machine() != "arm64":
        print(
            "The real-Mac physical spike requires an Apple Silicon macOS host.",
            file=sys.stderr,
        )
        return EXIT_PREREQUISITE_MISSING

    try:
        executables = locate_ffmpeg(args.ffmpeg_dir)
        result = run_macos_physical_spike(executables)
    except MacPhysicalSpikeCancelled:
        print("Mac physical spike cancelled; no media was saved.")
        return EXIT_CANCELLED
    except KeyboardInterrupt:
        print("\nMac physical spike interrupted; owned media helpers were asked to stop.")
        return EXIT_CANCELLED
    except (
        DeviceDiscoveryError,
        FfmpegNotFoundError,
        MediaModeError,
        PreviewProcessError,
        OSError,
        ValueError,
    ) as exc:
        print(f"Mac physical spike failed safely: {exc}", file=sys.stderr)
        return EXIT_FAILED

    _print_result(result, write=print)
    return 0 if result.passed else EXIT_FAILED


def run_macos_physical_spike(
    executables: FfmpegExecutables,
    *,
    backend: MacMediaBackend | None = None,
    read: Reader = input,
    write: Writer = print,
    session_factory: Callable[..., PhysicalPreviewSession] = PhysicalPreviewSession,
    clock: Clock = time.monotonic,
) -> MacPhysicalSpikeResult:
    """Run one explicit, ephemeral M2 spike without persisting endpoint identities or media."""
    selected_backend = backend or MacMediaBackend(physical_operations_enabled=True)
    write("GazeCut real-Mac physical spike")
    write(
        "This diagnostic briefly opens every discovered endpoint to query modes, then opens "
        "only your selection together for a ten-second recording-load check."
    )
    write(
        "Camera and microphone names are shown only in this terminal. Nothing is recorded, "
        "and no device name, selector, profile, manifest, or report is written."
    )
    write("macOS may ask for Camera and Microphone permission now.")

    inventory = discover_device_inventory(executables, selected_backend)
    selection = prompt_for_physical_selection(inventory, read=read, write=write)
    if inventory.selected_h264_encoder is None:
        raise DeviceDiscoveryError("No validated H.264 encoder is available for the load check.")

    confirmation = _read_response(
        read,
        "Open the selected endpoints for the ten-second no-media check? [y/N] ",
    )
    if confirmation.casefold() not in {"y", "yes"}:
        raise MacPhysicalSpikeCancelled

    write("Starting the all-selected check. Speak normally while the microphone meter runs.")
    input_router = MediaInputRouter(selected_backend)
    session = session_factory(
        executables,
        selection,
        router=input_router,
        encoder=inventory.selected_h264_encoder,
    )
    assessment, snapshot = run_bounded_no_media_check(
        session,
        clock=clock,
        progress=lambda current, peak: _print_microphone_level(
            current,
            peak,
            write=write,
        ),
    )
    attributed_failure = None
    if not assessment.passed:
        attributed_failure = physical_failure_message(
            snapshot,
            selection,
            router=input_router,
        )
    return MacPhysicalSpikeResult(
        discovered_cameras=len(inventory.video_catalogs),
        discovered_microphones=len(inventory.audio_catalogs),
        unavailable_cameras=inventory.unavailable_video_devices,
        unavailable_microphones=inventory.unavailable_audio_devices,
        selected_cameras=len(selection.cameras),
        assessment=assessment,
        attributed_failure=attributed_failure,
    )


def prompt_for_physical_selection(
    inventory: DeviceInventory,
    *,
    read: Reader = input,
    write: Writer = print,
) -> PhysicalInputSelection:
    """Show transient local labels and return an in-memory selection."""
    if not inventory.video_catalogs or not inventory.audio_catalogs:
        raise DeviceDiscoveryError("A usable camera and microphone are required.")

    write("")
    write(f"Usable cameras ({len(inventory.video_catalogs)} discovered; choose one through four):")
    for ordinal, catalog in enumerate(inventory.video_catalogs, start=1):
        preferred = select_resource_efficient_video_mode(catalog.video_modes)
        write(f"  {ordinal}. {_transient_device_label(catalog)} · {preferred.label}")
    camera_ordinals = _prompt_for_camera_ordinals(
        len(inventory.video_catalogs),
        read=read,
        write=write,
    )

    write("")
    write(f"Usable microphones ({len(inventory.audio_catalogs)} discovered; choose one):")
    for ordinal, catalog in enumerate(inventory.audio_catalogs, start=1):
        preferred = select_preferred_audio_mode(catalog.audio_modes)
        write(f"  {ordinal}. {_transient_device_label(catalog)} · {preferred.label}")
    microphone_ordinal = _prompt_for_microphone_ordinal(
        len(inventory.audio_catalogs),
        read=read,
        write=write,
    )

    cameras = tuple(
        CameraInput(
            inventory.video_catalogs[ordinal - 1].device,
            select_resource_efficient_video_mode(inventory.video_catalogs[ordinal - 1].video_modes),
        )
        for ordinal in camera_ordinals
    )
    microphone_catalog = inventory.audio_catalogs[microphone_ordinal - 1]
    microphone = MicrophoneInput(
        microphone_catalog.device,
        select_preferred_audio_mode(microphone_catalog.audio_modes),
    )
    return PhysicalInputSelection(cameras, microphone)


def run_bounded_no_media_check(
    session: PhysicalPreviewSession,
    *,
    duration_seconds: float = DEVICE_CHECK_SECONDS,
    first_frame_timeout_seconds: float = FIRST_FRAME_TIMEOUT_SECONDS,
    meter_refresh_seconds: float = METER_REFRESH_SECONDS,
    clock: Clock = time.monotonic,
    progress: Callable[[float | None, float | None], None] | None = None,
) -> tuple[DeviceCheckAssessment, PreviewSnapshot]:
    """Exercise one owned capacity-check process and always attempt bounded cleanup."""
    if duration_seconds <= 0 or first_frame_timeout_seconds <= 0 or meter_refresh_seconds <= 0:
        raise ValueError("Mac physical-spike time bounds must be positive.")

    wait_started_at = clock()
    check_started_at: float | None = None
    starting_published_frames = 0
    cleanup_error: str | None = None
    try:
        session.start()
        first_frame = session.frames.wait_for_frame(first_frame_timeout_seconds)
        if first_frame is not None:
            check_started_at = clock()
            starting_published_frames = max(session.snapshot().published_frames - 1, 0)
            deadline = check_started_at + duration_seconds
            next_meter_at = check_started_at
            while session.is_running:
                now = clock()
                if now >= deadline:
                    break
                session.frames.wait_for_frame(min(meter_refresh_seconds, deadline - now))
                now = clock()
                if progress is not None and now >= next_meter_at:
                    progress(session.microphone_level_dbfs, session.microphone_peak_dbfs)
                    next_meter_at = now + meter_refresh_seconds
    finally:
        try:
            session.stop()
        except PreviewProcessError as exc:
            cleanup_error = str(exc)

    finished_at = clock()
    elapsed_seconds = max(
        finished_at - (check_started_at if check_started_at is not None else wait_started_at),
        0.001,
    )
    snapshot = session.snapshot()
    assessment = assess_device_check(
        snapshot,
        elapsed_seconds=elapsed_seconds,
        starting_published_frames=starting_published_frames,
        cleanup_confirmed=not session.is_running and cleanup_error is None,
        microphone_peak_dbfs=session.microphone_peak_dbfs,
        audio_continuity=getattr(session, "audio_continuity", None),
    )
    if cleanup_error is not None:
        assessment = replace(
            assessment,
            passed=False,
            cleanup_confirmed=False,
            optimization_retry_recommended=False,
            issues=(*assessment.issues, f"Preview cleanup failed. {cleanup_error}"),
        )
    return assessment, snapshot


def _prompt_for_camera_ordinals(
    maximum: int,
    *,
    read: Reader,
    write: Writer,
) -> tuple[int, ...]:
    while True:
        raw = _read_response(
            read,
            "Camera numbers in tile order, separated by commas (example: 1,2,3): ",
        )
        try:
            ordinals = tuple(int(value.strip()) for value in raw.split(",") if value.strip())
        except ValueError:
            ordinals = ()
        if (
            1 <= len(ordinals) <= 4
            and len(set(ordinals)) == len(ordinals)
            and all(1 <= ordinal <= maximum for ordinal in ordinals)
        ):
            return ordinals
        write("Choose one through four unique camera numbers from the displayed inventory.")


def _prompt_for_microphone_ordinal(
    maximum: int,
    *,
    read: Reader,
    write: Writer,
) -> int:
    while True:
        raw = _read_response(read, "Microphone number: ")
        try:
            ordinal = int(raw)
        except ValueError:
            ordinal = 0
        if 1 <= ordinal <= maximum:
            return ordinal
        write("Choose one microphone number from the displayed inventory.")


def _read_response(read: Reader, prompt: str) -> str:
    try:
        return read(prompt).strip()
    except EOFError as exc:
        raise MacPhysicalSpikeCancelled from exc


def _transient_device_label(catalog: DeviceModeCatalog) -> str:
    device = catalog.device
    duplicate = f" ({device.duplicate_index + 1})" if device.duplicate_index else ""
    return f"{device.display_label}{duplicate}"


def _print_microphone_level(
    current_dbfs: float | None,
    peak_dbfs: float | None,
    *,
    write: Writer,
) -> None:
    current = "waiting" if current_dbfs is None else f"{current_dbfs:.1f} dBFS"
    peak = "waiting" if peak_dbfs is None else f"{peak_dbfs:.1f} dBFS"
    write(f"Microphone activity · current {current} · peak {peak}")


def _print_result(result: MacPhysicalSpikeResult, *, write: Writer) -> None:
    assessment = result.assessment
    write("")
    write("Mac physical spike result: " + ("PASSED" if result.passed else "FAILED"))
    write(
        f"- Inventory: {result.discovered_cameras} usable camera(s), "
        f"{result.discovered_microphones} usable microphone(s)"
    )
    write(
        f"- Unavailable during probing: {result.unavailable_cameras} camera(s), "
        f"{result.unavailable_microphones} microphone(s)"
    )
    write(f"- Concurrent selection: {result.selected_cameras} camera(s) and one microphone")
    write(
        f"- No-media check: {assessment.published_frames} frame(s) at "
        f"{assessment.average_fps:.2f} fps"
    )
    microphone_peak = (
        "not measured"
        if assessment.microphone_peak_dbfs is None
        else f"{assessment.microphone_peak_dbfs:.1f} dBFS"
    )
    write(f"- Microphone peak: {microphone_peak}")
    if assessment.audio_continuity is not None:
        audio = assessment.audio_continuity
        write(
            f"- Raw audio: {audio.sample_seconds:.3f} sample seconds, "
            f"{audio.missing_fraction:.2%} missing, "
            f"{audio.maximum_gap_seconds * 1000:.1f} ms maximum gap"
        )

    write(f"- Owned FFmpeg cleanup: {'confirmed' if assessment.cleanup_confirmed else 'FAILED'}")
    if result.attributed_failure is not None:
        write(f"- Operator guidance: {result.attributed_failure}")
    for issue in assessment.issues:
        write(f"- Issue: {issue}")
    write("- Media and endpoint-identity files created: none")


if __name__ == "__main__":
    raise SystemExit(main())
