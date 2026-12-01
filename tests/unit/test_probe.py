from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut.media.probe import (
    MediaInfo,
    MediaProbeError,
    VideoStreamInfo,
    probe_audio_peak_dbfs,
    probe_media,
    validate_final_output,
    validate_source_master,
)


def _valid_media() -> MediaInfo:
    return MediaInfo(
        path=Path("media.mkv"),
        duration_seconds=5.0,
        size_bytes=100_000,
        video_width=1280,
        video_height=720,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate_hz=48_000,
        audio_channels=2,
    )


def test_source_validation_accepts_required_media_contract() -> None:
    validate_source_master(_valid_media(), width=1280, height=720)


def test_media_probe_preserves_stream_start_times_for_common_start(tmp_path, monkeypatch) -> None:
    media_path = tmp_path / "source.mkv"
    media_path.write_bytes(b"source")
    payload = """{
      "streams": [
        {"codec_type":"video","codec_name":"h264","width":1280,"height":720,"start_time":"0.000000"},
        {"codec_type":"video","codec_name":"h264","width":1920,"height":1080,"start_time":"0.125000"},
        {"codec_type":"audio","codec_name":"aac","sample_rate":"48000","channels":2,"start_time":"3.366000"}
      ],
      "format": {"duration":"10.000000","size":"100000"}
    }"""
    monkeypatch.setattr(
        "gazecut.media.probe.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=payload, stderr=""),
    )

    info = probe_media(Path("ffprobe"), media_path)

    assert info.video_start_time_seconds == 0.0
    assert info.audio_start_time_seconds == 3.366
    assert info.video_streams[1].start_time_seconds == 0.125
    assert info.synchronized_start_time_seconds == 3.366


def test_source_validation_reports_missing_audio_and_dimensions() -> None:
    invalid = MediaInfo(
        path=Path("invalid.mkv"),
        duration_seconds=5.0,
        size_bytes=100_000,
        video_width=640,
        video_height=360,
        video_codec="h264",
        audio_codec=None,
        audio_sample_rate_hz=None,
        audio_channels=None,
    )

    with pytest.raises(MediaProbeError) as error:
        validate_source_master(invalid, width=1280, height=720)

    assert "audio stream is missing" in str(error.value)
    assert "expected 1280 x 720" in str(error.value)


@pytest.mark.parametrize(
    ("timing", "expected_end"),
    [
        ({"start_time": "0", "tags": {"DURATION": "00:00:17.366000000"}}, 17.366),
        ({"start_time": "3", "tags": {"DURATION": "00:00:17.366000000"}}, 17.366),
        ({"start_time": "3", "duration": "14.366"}, 17.366),
        ({"start_time": "0", "duration": "N/A"}, None),
        ({"start_time": "0", "duration": "nan"}, None),
        ({"start_time": "0", "tags": {"DURATION": "00:99:01"}}, None),
        ({"start_time": "3", "tags": {"DURATION": "00:00:02"}}, None),
        ({"start_time": "0", "duration": "-1"}, None),
        ({"duration": "17.366"}, None),
    ],
)
def test_probe_distinguishes_camera_endpoint_from_longer_audio(
    tmp_path, monkeypatch, timing, expected_end
) -> None:
    media_path = tmp_path / "source.mkv"
    media_path.write_bytes(b"fixture")
    payload = {
        "streams": [
            {"codec_type": "video", "width": 1280, "height": 720, **timing},
            {"codec_type": "audio", "codec_name": "aac", "duration": "20.562"},
        ],
        "format": {"duration": "20.562", "size": "100000"},
    }

    def run(arguments, **_kwargs):
        entries = arguments[arguments.index("-show_entries") + 1]
        assert "stream_tags=DURATION" in entries
        assert "start_time,duration" in entries
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("gazecut.media.probe.subprocess.run", run)
    info = probe_media(Path("ffprobe"), media_path)

    assert info.duration_seconds == 20.562
    assert info.video_end_time_seconds == expected_end
    assert info.render_end_time_seconds == (expected_end if expected_end is not None else 20.562)


def test_presentation_source_requires_exact_normalized_second_video_stream() -> None:
    media = MediaInfo(
        **{
            **_valid_media().__dict__,
            "video_streams": (
                VideoStreamInfo(1280, 720, "h264"),
                VideoStreamInfo(1920, 1080, "h264"),
            ),
        }
    )

    validate_source_master(
        media,
        width=1280,
        height=720,
        screen_dimensions=(1920, 1080),
    )


def test_presentation_source_rejects_missing_screen_stream() -> None:
    with pytest.raises(MediaProbeError, match="camera-grid and screen video streams"):
        validate_source_master(
            _valid_media(),
            width=1280,
            height=720,
            screen_dimensions=(1920, 1080),
        )


def test_final_validation_rejects_duration_drift() -> None:
    final = _valid_media()

    with pytest.raises(MediaProbeError, match="duration differs"):
        validate_final_output(
            final,
            source_duration_seconds=5.75,
            width=1280,
            height=720,
        )


def test_final_validation_rejects_audio_hiding_a_truncated_picture() -> None:
    final = replace(_valid_media(), video_streams=(VideoStreamInfo(1280, 720, "h264", 0.0, 2.0),))
    with pytest.raises(MediaProbeError, match="video stream does not cover"):
        validate_final_output(final, source_duration_seconds=5.0, width=1280, height=720)


def test_audio_peak_probe_extracts_ffmpeg_level_without_retaining_samples(
    tmp_path,
    monkeypatch,
) -> None:
    media = tmp_path / "source_grid.mkv"
    media.write_bytes(b"test")
    captured: dict[str, object] = {}

    def run(arguments, **kwargs):
        captured["arguments"] = arguments
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="[Parsed_volumedetect] max_volume: -18.4 dB\n",
        )

    monkeypatch.setattr("gazecut.media.probe.subprocess.run", run)

    assert probe_audio_peak_dbfs(Path("ffmpeg.exe"), media) == -18.4
    assert "volumedetect" in captured["arguments"]
    assert captured["kwargs"]["capture_output"] is True


def test_audio_peak_probe_rejects_missing_level(tmp_path, monkeypatch) -> None:
    media = tmp_path / "source_grid.mkv"
    media.write_bytes(b"test")
    monkeypatch.setattr(
        "gazecut.media.probe.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    with pytest.raises(MediaProbeError, match="no measurable audio level"):
        probe_audio_peak_dbfs(Path("ffmpeg.exe"), media)


@pytest.mark.parametrize(
    "segments,expected",
    [
        (((3.566, 100.666),), "atrim=start=3.566:end=100.666,volumedetect"),
        (((1.0, 2.0), (4.0, 5.0)), "concat=n=2:v=0:a=1,volumedetect[measured]"),
    ],
)
def test_audio_peak_probe_measures_only_kept_segments(tmp_path, monkeypatch, segments, expected):
    media = tmp_path / "source_grid.mkv"
    media.write_bytes(b"test")
    captured = []

    def run(arguments, **_kwargs):
        captured.extend(arguments)
        return SimpleNamespace(returncode=0, stdout="", stderr="max_volume: -84.3 dB")

    monkeypatch.setattr("gazecut.media.probe.subprocess.run", run)
    assert probe_audio_peak_dbfs(Path("ffmpeg"), media, kept_segments=segments) == -84.3
    assert any(expected in argument for argument in captured)
    if len(segments) > 1:
        assert "[measured]" in captured
        assert any("atrim=start=4.000:end=5.000" in argument for argument in captured)


@pytest.mark.parametrize(
    "segments",
    [((-1, 2),), ((2, 1),), ((0, float("inf")),), ((float("nan"), 2),), ((0, 2), (1, 3))],
)
def test_audio_peak_probe_rejects_invalid_segments(tmp_path, segments):
    media = tmp_path / "source.mkv"
    media.write_bytes(b"test")
    with pytest.raises(ValueError, match="finite, ordered"):
        probe_audio_peak_dbfs(Path("must-not-run"), media, kept_segments=segments)


@pytest.mark.parametrize("probe", [probe_media, probe_audio_peak_dbfs])
def test_probe_reports_unicode_and_invalid_diagnostic_bytes(tmp_path, monkeypatch, probe) -> None:
    media = tmp_path / "café 東京.mp4"
    media.write_bytes(b"invalid media")
    run = subprocess.run

    def emit_diagnostic(_arguments, **kwargs):
        return run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.buffer.write('café 東京'.encode('utf-8') + b'\\xff'); "
                "sys.exit(1)",
            ],
            **kwargs,
        )

    monkeypatch.setattr("gazecut.media.probe.subprocess.run", emit_diagnostic)

    with pytest.raises(MediaProbeError) as error:
        probe(Path("ffmpeg"), media)

    assert "café 東京\ufffd" in str(error.value)
