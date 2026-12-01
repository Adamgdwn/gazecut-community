from __future__ import annotations

import errno
import fcntl
import json
import os
import struct
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

_V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
_V4L2_FMT_FLAG_COMPRESSED = 0x0001
_V4L2_FRMSIZE_TYPE_DISCRETE = 1
_V4L2_FRMIVAL_TYPE_DISCRETE = 1
_VIDIOC_ENUM_FMT = 0xC0405602
_VIDIOC_ENUM_FRAMESIZES = 0xC02C564A
_VIDIOC_ENUM_FRAMEINTERVALS = 0xC034564B
_MAX_FORMATS = 64
_MAX_SIZES_PER_FORMAT = 256
_MAX_INTERVALS_PER_SIZE = 256

_FFMPEG_FORMAT_NAMES = {
    "BGR3": "bgr24",
    "H264": "h264",
    "HEVC": "hevc",
    "MJPG": "mjpeg",
    "NV12": "nv12",
    "NV21": "nv21",
    "RGB3": "rgb24",
    "UYVY": "uyvy422",
    "Y16 ": "gray16le",
    "YU12": "yuv420p",
    "YUYV": "yuyv422",
    "YV12": "yuv420p",
}


class V4L2ProbeError(RuntimeError):
    """Raised when a V4L2 endpoint cannot provide discrete capture modes."""


@dataclass(frozen=True)
class V4L2ModeRecord:
    width: int
    height: int
    fps: float
    codec: str | None = None
    pixel_format: str | None = None


Ioctl = Callable[[int, int, bytearray, bool], object]


def enumerate_v4l2_modes(
    device_path: Path,
    *,
    ioctl: Ioctl = fcntl.ioctl,
) -> tuple[V4L2ModeRecord, ...]:
    """Read discrete format, frame-size, and frame-interval metadata without frames."""
    try:
        descriptor = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
    except PermissionError as exc:
        raise V4L2ProbeError("Permission was denied while reading camera capabilities.") from exc
    except OSError as exc:
        raise V4L2ProbeError("The camera capability endpoint could not be opened.") from exc

    try:
        return _enumerate_from_descriptor(descriptor, ioctl=ioctl)
    finally:
        os.close(descriptor)


def _enumerate_from_descriptor(
    descriptor: int,
    *,
    ioctl: Ioctl,
) -> tuple[V4L2ModeRecord, ...]:
    modes: list[V4L2ModeRecord] = []
    seen: set[V4L2ModeRecord] = set()
    for format_index in range(_MAX_FORMATS):
        format_buffer = bytearray(64)
        struct.pack_into("=II", format_buffer, 0, format_index, _V4L2_BUF_TYPE_VIDEO_CAPTURE)
        if not _try_ioctl(descriptor, _VIDIOC_ENUM_FMT, format_buffer, ioctl):
            break
        flags = struct.unpack_from("=I", format_buffer, 8)[0]
        fourcc = bytes(format_buffer[44:48]).decode("latin-1")
        format_name = _FFMPEG_FORMAT_NAMES.get(fourcc, fourcc.strip().casefold())
        if not format_name:
            continue
        for size_index in range(_MAX_SIZES_PER_FORMAT):
            size_buffer = bytearray(44)
            struct.pack_into("=II", size_buffer, 0, size_index, _fourcc_value(fourcc))
            if not _try_ioctl(descriptor, _VIDIOC_ENUM_FRAMESIZES, size_buffer, ioctl):
                break
            size_type, width, height = struct.unpack_from("=III", size_buffer, 8)
            if size_type != _V4L2_FRMSIZE_TYPE_DISCRETE or width <= 0 or height <= 0:
                continue
            for interval_index in range(_MAX_INTERVALS_PER_SIZE):
                interval_buffer = bytearray(52)
                struct.pack_into(
                    "=IIII",
                    interval_buffer,
                    0,
                    interval_index,
                    _fourcc_value(fourcc),
                    width,
                    height,
                )
                if not _try_ioctl(
                    descriptor,
                    _VIDIOC_ENUM_FRAMEINTERVALS,
                    interval_buffer,
                    ioctl,
                ):
                    break
                interval_type, numerator, denominator = struct.unpack_from(
                    "=III", interval_buffer, 16
                )
                if (
                    interval_type != _V4L2_FRMIVAL_TYPE_DISCRETE
                    or numerator <= 0
                    or denominator <= 0
                ):
                    continue
                mode = V4L2ModeRecord(
                    width,
                    height,
                    denominator / numerator,
                    codec=format_name if flags & _V4L2_FMT_FLAG_COMPRESSED else None,
                    pixel_format=None if flags & _V4L2_FMT_FLAG_COMPRESSED else format_name,
                )
                if mode not in seen:
                    seen.add(mode)
                    modes.append(mode)
    if not modes:
        raise V4L2ProbeError("The camera reported no discrete size and frame-rate modes.")
    return tuple(modes)


def _try_ioctl(
    descriptor: int,
    request: int,
    buffer: bytearray,
    ioctl: Ioctl,
) -> bool:
    try:
        ioctl(descriptor, request, buffer, True)
    except OSError as exc:
        if exc.errno == errno.EINVAL:
            return False
        raise V4L2ProbeError("The camera capability query failed.") from exc
    return True


def _fourcc_value(value: str) -> int:
    encoded = value.encode("latin-1")
    if len(encoded) != 4:
        raise V4L2ProbeError("The camera reported an invalid pixel format.")
    return int.from_bytes(encoded, "little")


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("A single V4L2 capability endpoint is required.", file=sys.stderr)
        return 2
    try:
        modes = enumerate_v4l2_modes(Path(arguments[0]))
    except V4L2ProbeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps([asdict(mode) for mode in modes], separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
