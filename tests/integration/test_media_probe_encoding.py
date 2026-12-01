from __future__ import annotations

import subprocess

import pytest

from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg
from gazecut.media.probe import MediaProbeError, probe_audio_peak_dbfs, probe_media

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "probe,executable", [(probe_media, "ffprobe"), (probe_audio_peak_dbfs, "ffmpeg")]
)
def test_invalid_media_with_unicode_path_returns_probe_error(tmp_path, probe, executable) -> None:
    try:
        executables = locate_ffmpeg()
    except FfmpegNotFoundError:
        pytest.skip("FFmpeg and FFprobe are not installed")

    media = tmp_path / "October café 東京.mp4"
    media.write_bytes(b"not a video")

    with pytest.raises(MediaProbeError, match="exit code"):
        probe(getattr(executables, executable), media)


def test_valid_audio_with_unicode_path_can_be_probed(tmp_path) -> None:
    try:
        executables = locate_ffmpeg()
    except FfmpegNotFoundError:
        pytest.skip("FFmpeg and FFprobe are not installed")

    media = tmp_path / "October café 東京.wav"
    subprocess.run(
        [
            str(executables.ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.2",
            str(media),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )

    assert probe_media(executables.ffprobe, media).duration_seconds == pytest.approx(0.2, abs=0.01)
    assert -30 < probe_audio_peak_dbfs(executables.ffmpeg, media) < 0
