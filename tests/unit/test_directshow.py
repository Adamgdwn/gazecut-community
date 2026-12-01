from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from gazecut.media.directshow import (
    AudioMode,
    CameraInput,
    DirectShowDevice,
    DirectShowModeError,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
    parse_audio_modes,
    parse_video_modes,
    probe_directshow_modes,
    select_preferred_audio_mode,
    select_preferred_video_mode,
    select_resource_efficient_video_mode,
)
from gazecut.media.ffmpeg import CommandResult

VIDEO_OPTIONS = """
[dshow @ 1] vcodec=mjpeg  min s=1280x720 fps=30 max s=1280x720 fps=30
[dshow @ 1] vcodec=mjpeg  min s=1920x1080 fps=29.97 max s=1920x1080 fps=29.97
[dshow @ 1] pixel_format=yuyv422 min s=640x480 fps=30 max s=640x480 fps=30
[dshow @ 1] vcodec=mjpeg  min s=1280x720 fps=30 max s=1280x720 fps=30
"""
AUDIO_OPTIONS = """
[dshow @ 1] ch= 1, bits=16, rate= 44100
[dshow @ 1] ch= 2, bits=16, rate= 48000
"""


def _device(kind: str, name: str, stable_id: str, duplicate_index: int = 0):
    return DirectShowDevice(kind, name, stable_id, duplicate_index)


def test_mode_parsers_return_typed_unique_explicit_options() -> None:
    video_modes = parse_video_modes(VIDEO_OPTIONS)
    audio_modes = parse_audio_modes(AUDIO_OPTIONS)

    assert video_modes == (
        VideoMode(1280, 720, 30.0, codec="mjpeg"),
        VideoMode(1920, 1080, 29.97, codec="mjpeg"),
        VideoMode(640, 480, 30.0, pixel_format="yuyv422"),
    )
    assert audio_modes == (
        AudioMode(1, 16, 44100),
        AudioMode(2, 16, 48000),
    )


def test_mode_preferences_follow_product_order() -> None:
    modes = (
        VideoMode(3840, 2160, 30.0, codec="mjpeg"),
        VideoMode(1280, 720, 30.0, codec="mjpeg"),
        VideoMode(1920, 1080, 30.0, pixel_format="yuyv422"),
        VideoMode(1920, 1080, 30.0, codec="mjpeg"),
    )

    assert select_preferred_video_mode(modes) == modes[3]
    assert select_preferred_audio_mode(parse_audio_modes(AUDIO_OPTIONS)) == AudioMode(2, 16, 48000)
    with pytest.raises(DirectShowModeError, match="no usable video modes"):
        select_preferred_video_mode(())


def test_resource_efficient_mode_prefers_compressed_720p_near_30_fps() -> None:
    modes = (
        VideoMode(3840, 2160, 30.0, codec="mjpeg"),
        VideoMode(1280, 720, 30.0, pixel_format="yuyv422"),
        VideoMode(1920, 1080, 30.0, codec="mjpeg"),
        VideoMode(1280, 720, 29.97, codec="mjpeg"),
    )

    assert select_resource_efficient_video_mode(modes) == modes[3]


def test_resource_efficient_mode_avoids_compressed_4k_when_raw_720p_is_available() -> None:
    modes = (
        VideoMode(3840, 2160, 30.0, codec="mjpeg"),
        VideoMode(1280, 720, 30.0, pixel_format="yuyv422"),
    )

    assert select_resource_efficient_video_mode(modes) == modes[1]
    with pytest.raises(DirectShowModeError, match="no usable video modes"):
        select_resource_efficient_video_mode(())


def test_physical_selection_rejects_duplicate_camera_identity() -> None:
    camera_device = _device("video", "Camera", "@camera")
    camera = CameraInput(camera_device, VideoMode(1280, 720, 30, codec="mjpeg"))
    microphone = MicrophoneInput(
        _device("audio", "Microphone", "@microphone"),
        AudioMode(2, 16, 48000),
    )

    with pytest.raises(ValueError, match="same physical camera"):
        PhysicalInputSelection((camera, camera), microphone)


def test_mode_probe_passes_duplicate_index_without_shell_interpolation() -> None:
    calls: list[tuple[str, ...]] = []

    def runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        assert timeout_seconds == 7
        calls.append(tuple(arguments))
        return CommandResult(1, "", VIDEO_OPTIONS)

    device = _device("video", "Repeated Camera", "@camera-b", duplicate_index=1)
    catalog = probe_directshow_modes(
        Path("ffmpeg.exe"),
        device,
        runner=runner,
        timeout_seconds=7,
    )

    assert len(catalog.video_modes) == 3
    assert calls == [
        (
            "ffmpeg.exe",
            "-hide_banner",
            "-f",
            "dshow",
            "-video_device_number",
            "1",
            "-list_options",
            "true",
            "-i",
            "video=Repeated Camera",
        )
    ]
