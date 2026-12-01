"""Record one real microphone's raw-audio block timing as a numeric test fixture.

Uses the app's own device discovery, preferred audio mode and device-check input
arguments, sends the audio to a null output, and keeps only frame numbers,
timestamps, sample counts and the sample rate. No audio and no device name is
written. Run it on each platform's real microphones so readiness checks are
tested against real clocks rather than idealized spacing:

    python scripts/capture_microphone_timing.py --list
    python scripts/capture_microphone_timing.py --microphone 1 --label c920-webcam
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from gazecut.device_setup import discover_device_inventory
from gazecut.media.audio_continuity import _FIELDS, _RAW_AUDIO_TAG, RAW_AUDIO_FILTER
from gazecut.media.backend import CaptureInputPurpose, media_backend_for_platform
from gazecut.media.devices import MicrophoneInput, select_preferred_audio_mode
from gazecut.media.ffmpeg import locate_ffmpeg

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIRECTORY = REPOSITORY_ROOT / "tests" / "fixtures" / "microphone-timing"
_LABEL = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="list microphones and exit")
    parser.add_argument("--microphone", type=int, help="microphone number from --list")
    parser.add_argument("--label", help="short generic fixture label, e.g. c920-webcam")
    parser.add_argument("--seconds", type=float, default=11.0)
    arguments = parser.parse_args(argv)

    executables = locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    backend = media_backend_for_platform()
    catalogs = discover_device_inventory(executables, backend).audio_catalogs
    if arguments.list or arguments.microphone is None:
        # Names go to this terminal only; they are never written to the fixture.
        for number, catalog in enumerate(catalogs, start=1):
            print(f"{number}: {catalog.device.display_label}")
        return 0
    if not 1 <= arguments.microphone <= len(catalogs):
        parser.error(f"--microphone must be between 1 and {len(catalogs)}")
    if not arguments.label or not _LABEL.match(arguments.label):
        parser.error("--label must be 2-41 lowercase letters, digits or hyphens")

    catalog = catalogs[arguments.microphone - 1]
    source = MicrophoneInput(catalog.device, select_preferred_audio_mode(catalog.audio_modes))
    command = (
        str(executables.ffmpeg),
        "-hide_banner",
        "-nostats",
        *backend.input_arguments(source, purpose=CaptureInputPurpose.DEVICE_CHECK),
        "-t",
        f"{arguments.seconds:g}",
        "-af",
        RAW_AUDIO_FILTER,
        "-f",
        "null",
        "-",
    )
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=arguments.seconds + 30,
        check=False,
    )
    frames: list[list[int]] = []
    rates: set[int] = set()
    for line in completed.stderr.splitlines():
        if _RAW_AUDIO_TAG not in line:
            continue
        fields = dict(_FIELDS.findall(line))
        if set(fields) == {"n", "pts", "rate", "nb_samples"}:
            frames.append([int(fields["n"]), int(fields["pts"]), int(fields["nb_samples"])])
            rates.add(int(fields["rate"]))
    if completed.returncode != 0 or not frames or len(rates) != 1:
        print(
            f"FFmpeg exit {completed.returncode}; {len(frames)} frames; rates {sorted(rates)}. "
            "Nothing was written.",
            file=sys.stderr,
        )
        return 1

    output = FIXTURE_DIRECTORY / f"{source.device.backend_name}-{arguments.label}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    trace = {"backend": source.device.backend_name, "sample_rate": rates.pop(), "frames": frames}
    output.write_text(
        json.dumps(trace, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"Wrote {len(frames)} frames to {output.relative_to(REPOSITORY_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
