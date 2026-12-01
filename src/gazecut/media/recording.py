from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from gazecut.capture_optimization import sample_capture_resources
from gazecut.media.ffmpeg import FfmpegExecutables
from gazecut.media.preview import (
    DEFAULT_PREVIEW_SPEC,
    PreviewFrame,
    PreviewProcessError,
    PreviewSpec,
    SyntheticPreviewSession,
)

DEMO_SOURCE_SPEC = PreviewSpec(width=1280, height=720, fps=30)
DEMO_FINAL_SPEC = PreviewSpec(width=1920, height=1080, fps=30)
UHD_FINAL_SPEC = PreviewSpec(width=3840, height=2160, fps=30)

logger = logging.getLogger(__name__)


def final_video_bitrate(spec: PreviewSpec) -> str:
    return "40M" if spec.width >= 3840 or spec.height >= 2160 else "8M"


def source_encoder_arguments(encoder: str, spec: PreviewSpec) -> tuple[str, ...]:
    """Preserve full-size tiles without exceeding hardware H.264 dimensions.

    The capacity check must run these same arguments at the selected grid size.
    An unavailable HEVC encoder fails that check instead of reducing resolution.
    Software encoders retain their existing quality policy and are also checked.
    """
    oversized = spec.width > 4096 or spec.height > 4096
    if oversized and encoder == "h264_qsv":
        # The low-power HEVC engine sustains the UHD grid on Intel hardware
        # where the default engine cannot. Keep the full bitrate and pixels;
        # the real capacity check still rejects unsupported or slow hardware.
        return (
            "-c:v",
            "hevc_qsv",
            "-b:v",
            "200M",
            "-g",
            "60",
            "-preset",
            "veryfast",
            "-low_power",
            "1",
            "-pix_fmt",
            "nv12",
        )
    arguments = h264_encoder_arguments(encoder, bitrate="200M" if oversized else "50M")
    hevc_encoder = {
        "h264_nvenc": "hevc_nvenc",
        "h264_qsv": "hevc_qsv",
        "h264_amf": "hevc_amf",
        "h264_videotoolbox": "hevc_videotoolbox",
    }.get(encoder)
    if oversized and hevc_encoder is not None:
        arguments = tuple(
            hevc_encoder if argument == encoder else argument for argument in arguments
        )
    if encoder == "h264_videotoolbox":
        # Capture must sustain the source clock; offline rendering keeps its
        # separate encoder policy. Keep the same pixels, bitrate and GOP.
        return (*arguments, "-realtime", "1")
    return arguments


def h264_encoder_arguments(encoder: str, *, bitrate: str) -> tuple[str, ...]:
    common = ("-c:v", encoder, "-b:v", bitrate, "-g", "60")
    if encoder == "h264_qsv":
        return (*common, "-preset", "medium", "-pix_fmt", "nv12")
    if encoder == "h264_nvenc":
        return (*common, "-preset", "p4", "-pix_fmt", "yuv420p")
    if encoder == "h264_amf":
        return (*common, "-quality", "balanced", "-pix_fmt", "yuv420p")
    if encoder == "h264_videotoolbox":
        return (*common, "-pix_fmt", "yuv420p")
    if encoder == "libx264":
        return ("-c:v", encoder, "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p")
    if encoder == "libopenh264":
        return (*common, "-pix_fmt", "yuv420p")
    raise ValueError(f"Unsupported H.264 encoder: {encoder}")


def build_synthetic_recording_command(
    ffmpeg: Path,
    source_master: Path,
    encoder: str,
    *,
    preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
    source_spec: PreviewSpec = DEMO_SOURCE_SPEC,
) -> tuple[str, ...]:
    if source_spec.width % 2 or source_spec.height % 2:
        raise ValueError("Source-grid dimensions must divide evenly into four tiles.")
    tile_size = f"{source_spec.tile_width}x{source_spec.tile_height}"
    filter_graph = (
        "[0:v]format=yuv420p[cam0];"
        "[1:v]format=yuv420p[cam1];"
        "[2:v]format=yuv420p[cam2];"
        f"color=c=black:size={tile_size}:rate={source_spec.fps},format=yuv420p[cam3];"
        "[cam0][cam1][cam2][cam3]"
        "xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0:fill=black,"
        "realtime[grid];"
        "[grid]split=2[master][preview_source];"
        f"[preview_source]fps={preview_spec.fps},"
        f"scale={preview_spec.width}:{preview_spec.height},"
        "format=bgr24[preview]"
    )

    arguments: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-y",
    ]
    for source in (
        f"testsrc2=size={tile_size}:rate={source_spec.fps}",
        f"smptebars=size={tile_size}:rate={source_spec.fps}",
        f"testsrc=size={tile_size}:rate={source_spec.fps}",
    ):
        arguments.extend(("-f", "lavfi", "-i", source))
    arguments.extend(
        (
            "-re",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=48000",
            "-filter_complex",
            filter_graph,
            "-map",
            "[master]",
            "-map",
            "3:a:0",
            *h264_encoder_arguments(encoder, bitrate="5M"),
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


class RecordingPreviewSession(SyntheticPreviewSession):
    """Give FFmpeg time to finalize the master and reject an unclean exit."""

    # A slow or contended host can still be encoding buffered frames when the
    # graceful window ends; terminating then loses the Matroska trailer. Keep
    # waiting while CPU use or source-file growth shows progress, up to a hard
    # ceiling. File growth also works on platforms without a CPU sampler.
    source_master: Path
    finalize_ceiling_seconds = 30.0
    finalize_progress_interval_seconds = 2.0
    finalize_min_cpu_seconds = 0.05

    def stop(
        self,
        *,
        graceful_timeout_seconds: float = 8.0,
        terminate_timeout_seconds: float = 1.0,
    ) -> None:
        owned_process = self.process_id is not None
        super().stop(
            graceful_timeout_seconds=graceful_timeout_seconds,
            terminate_timeout_seconds=terminate_timeout_seconds,
        )
        if owned_process:
            returncode = self.snapshot().last_returncode
            if returncode != 0:
                raise PreviewProcessError(
                    f"FFmpeg did not finalize the recording cleanly (exit code {returncode})."
                )

    def _wait_for_graceful_exit(
        self, process: subprocess.Popen[bytes], timeout_seconds: float
    ) -> None:
        if timeout_seconds == 0:
            process.wait(timeout=0)
            return
        started = time.monotonic()
        ceiling = started + max(timeout_seconds, self.finalize_ceiling_seconds)
        interval = min(self.finalize_progress_interval_seconds, timeout_seconds)
        # Take the CPU baseline one interval before the graceful window ends.
        try:
            process.wait(timeout=timeout_seconds - interval)
            return
        except subprocess.TimeoutExpired:
            pass
        baseline = _process_cpu_seconds(process.pid)
        source_size = self._source_size()
        deadline = started + timeout_seconds
        while True:
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
                return
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                current = _process_cpu_seconds(process.pid)
                current_size = self._source_size()
                cpu_progress = (
                    baseline is not None
                    and current is not None
                    and current - baseline >= self.finalize_min_cpu_seconds
                )
                file_progress = (
                    source_size is not None
                    and current_size is not None
                    and current_size > source_size
                )
                if now >= ceiling or not (cpu_progress or file_progress):
                    raise
                logger.info(
                    "FFmpeg is still finalizing the %s after %.1f s; waiting",
                    self._operation_label,
                    now - started,
                )
                baseline = current
                source_size = current_size
                deadline = min(ceiling, now + interval)

    def _source_size(self) -> int | None:
        try:
            return self.source_master.stat().st_size
        except OSError:
            return None


def _process_cpu_seconds(process_id: int) -> float | None:
    sample = sample_capture_resources(process_id)
    return None if sample is None else sample.ffmpeg_cpu_seconds


class SyntheticRecordingSession(RecordingPreviewSession):
    """Own the recording FFmpeg process while retaining the bounded preview contract."""

    def __init__(
        self,
        executables: FfmpegExecutables,
        *,
        source_master: Path,
        capture_log: Path,
        encoder: str,
        preview_spec: PreviewSpec = DEFAULT_PREVIEW_SPEC,
        source_spec: PreviewSpec = DEMO_SOURCE_SPEC,
        frame_observer: Callable[[PreviewFrame], None] | None = None,
    ) -> None:
        self.source_master = source_master
        self.source_spec = source_spec
        self.encoder = encoder

        def command_builder(ffmpeg: Path, spec: PreviewSpec) -> tuple[str, ...]:
            return build_synthetic_recording_command(
                ffmpeg,
                source_master,
                encoder,
                preview_spec=spec,
                source_spec=source_spec,
            )

        super().__init__(
            executables,
            preview_spec,
            command_builder=command_builder,
            frame_observer=frame_observer,
            stderr_log_path=capture_log,
            operation_label="synthetic recording",
        )
