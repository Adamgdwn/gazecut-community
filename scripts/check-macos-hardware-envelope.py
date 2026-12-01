"""Bounded generated-input check, not USB or other-Mac compatibility certification.

Run from the project venv with --runtime-dir pointing at the reviewed Mac pair.
No devices are opened. Temporary generated media is removed on exit.
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from gazecut.media.backend import CaptureInputPurpose
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MediaInput,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.physical import build_physical_recording_command, source_spec_for_selection
from gazecut.media.probe import probe_media
from gazecut.physical_setup import PhysicalRecordingSetup


class GeneratedInputs:
    grid_backend_name = "avfoundation"

    def validate_selection(self, selection: PhysicalInputSelection) -> None:
        if len(selection.cameras) != 2:
            raise ValueError("This assessment requires exactly two generated cameras.")

    def input_arguments(
        self, source: MediaInput, *, purpose: CaptureInputPurpose
    ) -> tuple[str, ...]:
        del purpose
        if isinstance(source, MicrophoneInput):
            pattern = "sine=frequency=880:sample_rate=48000"
        else:
            mode = source.mode
            pattern = f"testsrc2=size={mode.width}x{mode.height}:rate=30"
            if source.device.backend_identifier == "camera-2":
                pattern += ",hflip"
        return ("-re", "-f", "lavfi", "-i", pattern)


def check_idle() -> None:
    processes = subprocess.run(
        ["ps", "-axo", "comm"], capture_output=True, text=True, check=True, timeout=5
    ).stdout.splitlines()
    if any(Path(name.strip()).name in {"GazeCut", "ffmpeg"} for name in processes):
        raise RuntimeError("Close GazeCut and finish other FFmpeg work before this load test.")


def run_case(runtime: Path, width: int, height: int, seconds: int) -> dict[str, object]:
    check_idle()
    selection = PhysicalInputSelection(
        tuple(
            CameraInput(
                MediaDevice("video", f"Pattern {i}", "avfoundation", f"camera-{i}"),
                VideoMode(width, height, 30, pixel_format="yuv420p"),
            )
            for i in (1, 2)
        ),
        MicrophoneInput(
            MediaDevice("audio", "Tone", "avfoundation", "tone"), AudioMode(2, 16, 48000)
        ),
    )
    setup = PhysicalRecordingSetup.from_selection(selection)
    spec = source_spec_for_selection(selection)
    with tempfile.TemporaryDirectory(prefix="gazecut-envelope-") as temporary:
        source = Path(temporary) / "generated.mkv"
        progress = Path(temporary) / "progress.txt"
        command = list(
            build_physical_recording_command(
                runtime / "ffmpeg", setup, source, "h264_videotoolbox", router=GeneratedInputs()
            )
        )
        command[1:1] = ["-progress", str(progress)]
        for output in (str(source), "pipe:1"):
            index = command.index(output)
            command[index:index] = ["-t", str(seconds)]
        started = time.monotonic()
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
            timeout=seconds * 3 + 30,
        )
        elapsed = time.monotonic() - started
        progress_fields = dict(
            line.split("=", 1) for line in progress.read_text().splitlines() if "=" in line
        )
        duplicated_frames = int(progress_fields["dup_frames"])
        dropped_frames = int(progress_fields["drop_frames"])
        info = probe_media(runtime / "ffprobe", source)
        packets = subprocess.run(
            [
                str(runtime / "ffprobe"),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_packets",
                "-show_entries",
                "stream=nb_read_packets,avg_frame_rate",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        stream = json.loads(packets.stdout)["streams"][0]
        video_packets = int(stream["nb_read_packets"])
        decoded = subprocess.run(
            [
                str(runtime / "ffmpeg"),
                "-v",
                "error",
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-f",
                "s16le",
                "-ac",
                "2",
                "-ar",
                "48000",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
        audio_seconds = len(decoded) / (48000 * 2 * 2)
        passed = (
            (info.video_width, info.video_height) == (spec.width, spec.height)
            and info.video_codec == ("hevc" if spec.width > 4096 else "h264")
            and stream["avg_frame_rate"] == "30/1"
            and video_packets == seconds * 30
            and abs(info.duration_seconds - seconds) < 0.15
            and abs(audio_seconds - seconds) < 0.15
            and elapsed <= seconds + 5
            and duplicated_frames == 0
            and dropped_frames == 0
        )
        report = {
            "generated_camera_size": [width, height],
            "source_size": [spec.width, spec.height],
            "seconds_requested": seconds,
            "elapsed_seconds": round(elapsed, 3),
            "duration_seconds": info.duration_seconds,
            "video_packets": video_packets,
            "decoded_audio_seconds": round(audio_seconds, 4),
            "codec": info.video_codec,
            "generated_size_bytes": info.size_bytes,
            "encoder_duplicated_frames": duplicated_frames,
            "encoder_dropped_frames": dropped_frames,
            "bounded_check_passed": passed,
        }
        print(json.dumps(report), flush=True)
        if not passed:
            raise RuntimeError("Generated recording did not meet the bounded envelope checks.")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("--seconds", type=int, default=60)
    arguments = parser.parse_args()
    if sys.platform != "darwin" or platform.machine() != "arm64":
        parser.error("Run on native Apple Silicon macOS.")
    if not 1 <= arguments.seconds <= 600:
        parser.error("Choose a bounded duration between 1 and 600 seconds.")
    for executable in ("ffmpeg", "ffprobe"):
        if not (arguments.runtime_dir / executable).is_file():
            parser.error(f"Runtime directory lacks {executable}.")
    for width, height in ((1920, 1080), (3840, 2160)):
        run_case(arguments.runtime_dir, width, height, arguments.seconds)
    check_idle()


if __name__ == "__main__":
    main()
