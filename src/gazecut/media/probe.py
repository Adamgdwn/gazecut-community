from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class MediaProbeError(RuntimeError):
    """Raised when FFprobe cannot prove that a media artifact is usable."""


MINIMUM_MICROPHONE_PEAK_DBFS = -60.0


_MAX_VOLUME_PATTERN = re.compile(
    r"max_volume:\s*(?P<peak>-?(?:inf|\d+(?:\.\d+)?))\s+dB",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VideoStreamInfo:
    width: int | None
    height: int | None
    codec: str | None
    start_time_seconds: float | None = None
    end_time_seconds: float | None = None


@dataclass(frozen=True)
class MediaInfo:
    path: Path
    duration_seconds: float
    size_bytes: int
    video_width: int | None
    video_height: int | None
    video_codec: str | None
    audio_codec: str | None
    audio_sample_rate_hz: int | None
    audio_channels: int | None
    video_streams: tuple[VideoStreamInfo, ...] = ()
    video_start_time_seconds: float | None = None
    audio_start_time_seconds: float | None = None

    @property
    def has_video(self) -> bool:
        return self.video_width is not None and self.video_height is not None

    @property
    def has_audio(self) -> bool:
        return self.audio_codec is not None

    @property
    def video_end_time_seconds(self) -> float | None:
        """Return the camera-grid endpoint, independently of audio or screen tails."""
        return self.video_streams[0].end_time_seconds if self.video_streams else None

    @property
    def render_end_time_seconds(self) -> float:
        """Exclude an audio-only tail when the camera endpoint is known."""
        video_end = self.video_end_time_seconds
        return (
            min(self.duration_seconds, video_end)
            if video_end is not None
            else self.duration_seconds
        )

    @property
    def synchronized_start_time_seconds(self) -> float:
        """Return the first source time at which every retained stream exists."""
        starts = [
            start
            for start in (
                self.video_start_time_seconds,
                self.audio_start_time_seconds,
                *(stream.start_time_seconds for stream in self.video_streams),
            )
            if start is not None and math.isfinite(start)
        ]
        return max([0.0, *starts])


def probe_media(ffprobe: Path, media_path: Path, *, timeout_seconds: float = 15.0) -> MediaInfo:
    if timeout_seconds <= 0:
        raise ValueError("FFprobe timeout must be positive.")
    if not media_path.is_file():
        raise MediaProbeError(f"Media file does not exist: {media_path}")

    arguments = [
        str(ffprobe),
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration,size:"
            "stream=codec_type,codec_name,width,height,sample_rate,channels,start_time,duration:"
            "stream_tags=DURATION"
        ),
        "-of",
        "json",
        str(media_path),
    ]
    try:
        result = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaProbeError(f"FFprobe could not inspect {media_path.name}: {exc}") from exc

    if result.returncode != 0:
        detail = _last_line(result.stderr)
        raise MediaProbeError(
            f"FFprobe rejected {media_path.name} with exit code {result.returncode}: {detail}"
        )

    try:
        payload = json.loads(result.stdout)
        streams = payload["streams"]
        format_data = payload["format"]
        if not isinstance(streams, list) or not isinstance(format_data, dict):
            raise TypeError("unexpected FFprobe JSON shape")
        duration = float(format_data["duration"])
        size = int(format_data.get("size", media_path.stat().st_size))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, OSError) as exc:
        raise MediaProbeError(
            f"FFprobe returned invalid metadata for {media_path.name}: {exc}"
        ) from exc

    video_streams = tuple(
        VideoStreamInfo(
            width=_optional_int(stream, "width"),
            height=_optional_int(stream, "height"),
            codec=_optional_text(stream, "codec_name"),
            start_time_seconds=_optional_float(stream, "start_time"),
            end_time_seconds=_stream_end_time_seconds(stream),
        )
        for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == "video"
    )
    video = _first_stream(streams, "video")
    audio = _first_stream(streams, "audio")
    return MediaInfo(
        path=media_path,
        duration_seconds=duration,
        size_bytes=size,
        video_width=_optional_int(video, "width"),
        video_height=_optional_int(video, "height"),
        video_codec=_optional_text(video, "codec_name"),
        audio_codec=_optional_text(audio, "codec_name"),
        audio_sample_rate_hz=_optional_int(audio, "sample_rate"),
        audio_channels=_optional_int(audio, "channels"),
        video_streams=video_streams,
        video_start_time_seconds=_optional_float(video, "start_time"),
        audio_start_time_seconds=_optional_float(audio, "start_time"),
    )


def probe_audio_peak_dbfs(
    ffmpeg: Path,
    media_path: Path,
    *,
    timeout_seconds: float = 60.0,
    kept_segments: tuple[tuple[float, float], ...] = (),
) -> float:
    """Measure only kept audio, without retaining decoded samples."""
    if timeout_seconds <= 0:
        raise ValueError("Audio-signal probe timeout must be positive.")
    if not media_path.is_file():
        raise MediaProbeError(f"Media file does not exist: {media_path}")

    previous_end = 0.0
    for start, end in kept_segments:
        if not (math.isfinite(start) and math.isfinite(end) and previous_end <= start < end):
            raise ValueError("Audio segments must be finite, ordered and non-overlapping.")
        previous_end = end
    if len(kept_segments) > 1:
        parts = [
            f"[0:a:0]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]"
            for index, (start, end) in enumerate(kept_segments)
        ]
        inputs = "".join(f"[a{index}]" for index in range(len(kept_segments)))
        parts.append(f"{inputs}concat=n={len(kept_segments)}:v=0:a=1,volumedetect[measured]")
        measurement = ["-filter_complex", ";".join(parts), "-map", "[measured]"]
    else:
        trim = (
            f"atrim=start={kept_segments[0][0]:.3f}:end={kept_segments[0][1]:.3f},"
            if kept_segments
            else ""
        )
        measurement = ["-map", "0:a:0", "-af", f"{trim}volumedetect"]
    arguments = [
        str(ffmpeg),
        "-hide_banner",
        "-nostats",
        "-i",
        str(media_path),
        *measurement,
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaProbeError(f"FFmpeg could not assess audio in {media_path.name}: {exc}") from exc

    if result.returncode != 0:
        detail = _last_line(result.stderr)
        raise MediaProbeError(
            f"FFmpeg rejected audio in {media_path.name} with exit code "
            f"{result.returncode}: {detail}"
        )
    match = _MAX_VOLUME_PATTERN.search(result.stderr)
    if match is None:
        raise MediaProbeError(f"FFmpeg returned no measurable audio level for {media_path.name}.")
    value = match.group("peak").lower()
    return -math.inf if value == "-inf" else float(value)


def validate_source_master(
    info: MediaInfo,
    *,
    width: int,
    height: int,
    screen_dimensions: tuple[int, int] | None = None,
) -> None:
    problems = _base_media_problems(info)
    if info.video_codec not in {"h264", "hevc"}:
        problems.append(f"expected H.264 or HEVC video, found {info.video_codec or 'unknown'}")
    if info.audio_codec != "aac":
        problems.append(f"expected AAC audio, found {info.audio_codec or 'unknown'}")
    if (info.video_width, info.video_height) != (width, height):
        problems.append(
            f"expected {width} x {height} video, found "
            f"{info.video_width or 'unknown'} x {info.video_height or 'unknown'}"
        )
    if info.audio_sample_rate_hz != 48_000:
        problems.append(f"expected 48000 Hz audio, found {info.audio_sample_rate_hz or 'unknown'}")
    if info.audio_channels != 2:
        problems.append(f"expected stereo audio, found {info.audio_channels or 'unknown'} channels")
    if screen_dimensions is not None:
        if len(info.video_streams) != 2:
            problems.append(
                f"expected camera-grid and screen video streams, found {len(info.video_streams)}"
            )
        else:
            screen = info.video_streams[1]
            if screen.codec not in {"h264", "hevc"}:
                problems.append(
                    f"expected H.264 or HEVC screen video, found {screen.codec or 'unknown'}"
                )
            if (screen.width, screen.height) != screen_dimensions:
                problems.append(
                    f"expected {screen_dimensions[0]} x {screen_dimensions[1]} screen video, "
                    f"found {screen.width or 'unknown'} x {screen.height or 'unknown'}"
                )
    if problems:
        raise MediaProbeError(f"Source master validation failed: {'; '.join(problems)}.")


def validate_final_output(
    info: MediaInfo,
    *,
    source_duration_seconds: float,
    width: int,
    height: int,
) -> None:
    problems = _base_media_problems(info)
    if info.video_codec != "h264":
        problems.append(f"expected H.264 video, found {info.video_codec or 'unknown'}")
    if info.audio_codec != "aac":
        problems.append(f"expected AAC audio, found {info.audio_codec or 'unknown'}")
    if (info.video_width, info.video_height) != (width, height):
        problems.append(
            f"expected {width} x {height} video, found "
            f"{info.video_width or 'unknown'} x {info.video_height or 'unknown'}"
        )
    if abs(info.duration_seconds - source_duration_seconds) > 0.5:
        problems.append(
            f"duration differs from source by "
            f"{abs(info.duration_seconds - source_duration_seconds):.3f} seconds"
        )
    if (
        info.video_end_time_seconds is not None
        and abs(info.video_end_time_seconds - source_duration_seconds) > 0.5
    ):
        problems.append("video stream does not cover the expected final duration")
    if info.audio_sample_rate_hz != 48_000:
        problems.append(f"expected 48000 Hz audio, found {info.audio_sample_rate_hz or 'unknown'}")
    if info.audio_channels != 2:
        problems.append(f"expected stereo audio, found {info.audio_channels or 'unknown'} channels")
    if problems:
        raise MediaProbeError(f"Final output validation failed: {'; '.join(problems)}.")


def _base_media_problems(info: MediaInfo) -> list[str]:
    problems: list[str] = []
    if not info.has_video:
        problems.append("video stream is missing")
    if not info.has_audio:
        problems.append("audio stream is missing")
    if info.duration_seconds <= 0:
        problems.append("duration is not positive")
    if info.size_bytes < 4_096:
        problems.append("file is unexpectedly small")
    return problems


def _first_stream(streams: list[Any], kind: str) -> dict[str, Any]:
    return next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == kind
        ),
        {},
    )


def _optional_int(payload: dict[str, Any], name: str) -> int | None:
    value = payload.get(name)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_text(payload: dict[str, Any], name: str) -> str | None:
    value = payload.get(name)
    return value if isinstance(value, str) and value else None


def _optional_float(payload: dict[str, Any], name: str) -> float | None:
    value = payload.get(name)
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _stream_end_time_seconds(stream: dict[str, Any]) -> float | None:
    """Read stream timing without substituting the container's longest stream.

    FFmpeg's Matroska DURATION tag stores the last packet endpoint, including
    the start offset. Numeric stream duration instead needs its start added.
    """
    start = _optional_float(stream, "start_time")
    tags = stream.get("tags")
    tag = tags.get("DURATION") if isinstance(tags, dict) else None
    if isinstance(tag, str):
        match = re.fullmatch(r"(\d{2,}):([0-5]\d):([0-5]\d(?:\.\d+)?)", tag)
        if match is not None:
            hours, minutes, seconds = (float(part) for part in match.groups())
            end = hours * 3600 + minutes * 60 + seconds
            if math.isfinite(end) and end > max(0.0, start or 0.0):
                return end
    duration = _optional_float(stream, "duration")
    if start is not None and duration is not None and duration > 0:
        end = start + duration
        if math.isfinite(end) and end > 0:
            return end
    return None


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else "no diagnostic output"
