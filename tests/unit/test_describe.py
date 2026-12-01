from __future__ import annotations

import json
import os
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from gazecut.describe import (
    _ANTHROPIC_URL,
    _DEFAULT_LLM_MODELS,
    _OPENAI_URL,
    _OPENROUTER_URL,
    DescribeError,
    DescribeResult,
    ProviderConfig,
    PublishingText,
    TranscriptionResult,
    TranscriptionRuntime,
    WhisperTranscriptionEngine,
    _format_timestamp,
    _load_transcription_wav,
    _probe_ollama,
    _SegmentForwarder,
    describe_video,
    detect_provider,
    generate_chapters,
    generate_description,
    resolve_latest_session,
    resolve_mp4,
    verify_transcription_inference,
)


def test_transcription_wav_loader_avoids_a_second_ffmpeg_dependency(tmp_path: Path) -> None:
    wav_path = tmp_path / "extracted.wav"
    with wave.open(str(wav_path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        stream.writeframes(b"\x00\x00\xff\x7f\x00\x80")

    samples = _load_transcription_wav(wav_path)

    assert samples.tolist() == pytest.approx([0.0, 32767 / 32768, -1.0])


@pytest.mark.parametrize("peak", [0, 1, 2, 32])
def test_silent_extracted_audio_cannot_become_a_successful_transcript(
    tmp_path, monkeypatch, peak
) -> None:
    from gazecut import describe

    wav_path = tmp_path / "quiet.wav"
    with wave.open(str(wav_path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        stream.writeframes(np.array([peak, -peak] * 16_000, dtype="<i2").tobytes())
    monkeypatch.setattr(WhisperTranscriptionEngine, "verify_runtime", lambda self: None)
    load_model = MagicMock(side_effect=AssertionError("Do not decode silent audio"))
    monkeypatch.setattr("whisper.load_model", load_model)
    original = wav_path.read_bytes()

    with pytest.raises(describe.TranscriptionAudioError, match="effectively silent") as failure:
        describe.transcribe_wav_with_segments(wav_path, stream=False)

    assert "video is saved" in str(failure.value)
    assert "Open the video" in str(failure.value)
    assert "short test" in str(failure.value)
    assert wav_path.read_bytes() == original
    load_model.assert_not_called()


def test_empty_transcription_audio_is_rejected_and_just_above_existing_floor_passes(
    tmp_path,
) -> None:
    from gazecut import describe

    wav_path = tmp_path / "audio.wav"
    for frames in (b"", np.array([33, -33], dtype="<i2").tobytes()):
        with wave.open(str(wav_path), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16_000)
            stream.writeframes(frames)
        if not frames:
            with pytest.raises(describe.TranscriptionAudioError):
                _load_transcription_wav(wav_path)
        else:
            assert _load_transcription_wav(wav_path).tolist() == pytest.approx(
                [33 / 32768, -33 / 32768]
            )


# ── _format_timestamp ─────────────────────────────────────────────────────────


def test_format_timestamp_sub_hour() -> None:
    assert _format_timestamp(92.7, False) == "1:32"
    assert _format_timestamp(0.0, False) == "0:00"
    assert _format_timestamp(3599.9, False) == "59:59"


def test_format_timestamp_over_hour() -> None:
    assert _format_timestamp(3725.0, True) == "1:02:05"
    assert _format_timestamp(3600.0, True) == "1:00:00"
    assert _format_timestamp(7384.0, True) == "2:03:04"


# ── generate_chapters ─────────────────────────────────────────────────────────


def _seg(start: float, text: str) -> dict:
    return {"start": start, "end": start + 5.0, "text": text}


def test_generate_chapters_empty() -> None:
    assert generate_chapters([]) == ""


def test_generate_chapters_single_segment() -> None:
    result = generate_chapters([_seg(0.0, "Introduction")])
    assert result == "0:00 Introduction"


def test_generate_chapters_filters_by_gap() -> None:
    segs = [_seg(0, "Intro"), _seg(10, "Skipped"), _seg(40, "Setup"), _seg(70, "Demo")]
    result = generate_chapters(segs, min_gap_seconds=30)
    lines = result.splitlines()
    assert len(lines) == 3
    assert lines[0] == "0:00 Intro"
    assert lines[1] == "0:40 Setup"
    assert lines[2] == "1:10 Demo"


def test_generate_chapters_over_hour_uses_hmmss() -> None:
    segs = [_seg(0, "Start"), _seg(3700, "Late section")]
    result = generate_chapters(segs, min_gap_seconds=30)
    assert result.startswith("0:00:00")
    assert "1:01:40" in result


def test_generate_chapters_empty_text_segments_skipped() -> None:
    segs = [_seg(0, ""), _seg(40, "Real content")]
    result = generate_chapters(segs, min_gap_seconds=30)
    assert "Real content" in result
    lines = result.splitlines()
    assert all(line.strip() for line in lines)


# ── _SegmentForwarder ─────────────────────────────────────────────────────────


def test_segment_forwarder_sub_hour(capsys: pytest.CaptureFixture[str]) -> None:
    fw = _SegmentForwarder()
    fw.write("[00:05.000 --> 00:10.000]  Hello world\n")
    captured = capsys.readouterr()
    assert "0:05" in captured.err
    assert "Hello world" in captured.err


def test_segment_forwarder_over_hour(capsys: pytest.CaptureFixture[str]) -> None:
    fw = _SegmentForwarder()
    fw.write("[01:02:05.000 --> 01:02:10.000]  Late segment\n")
    captured = capsys.readouterr()
    assert "1:02:05" in captured.err
    assert "Late segment" in captured.err


def test_segment_forwarder_ignores_non_segment_lines(capsys: pytest.CaptureFixture[str]) -> None:
    fw = _SegmentForwarder()
    fw.write("Detected language: English\n")
    fw.write("100%|████| 10/10 [00:01<00:00]\n")
    captured = capsys.readouterr()
    assert captured.err == ""


def test_segment_forwarder_handles_partial_writes(capsys: pytest.CaptureFixture[str]) -> None:
    fw = _SegmentForwarder()
    fw.write("[00:01.000 --> 00:03.000]  Partial")
    assert capsys.readouterr().err == ""  # no newline yet
    fw.write(" write\n")
    assert "Partial write" in capsys.readouterr().err


def test_segment_forwarder_skips_empty_text(capsys: pytest.CaptureFixture[str]) -> None:
    fw = _SegmentForwarder()
    fw.write("[00:05.000 --> 00:10.000]  \n")
    assert capsys.readouterr().err == ""


def test_cli_no_stream_flag_parsed() -> None:
    from gazecut.cli import build_parser

    args = build_parser().parse_args(["describe", "--no-stream", "video.mp4"])
    assert args.no_stream is True


def test_cli_no_stream_default_false() -> None:
    from gazecut.cli import build_parser

    args = build_parser().parse_args(["describe", "video.mp4"])
    assert args.no_stream is False


def test_cli_uses_included_transcription_model_unless_local_path_is_supplied() -> None:
    from gazecut.cli import build_parser

    included = build_parser().parse_args(["describe", "video.mp4"])
    custom = build_parser().parse_args(
        ["describe", "--model", "C:/Models/local-model.pt", "video.mp4"]
    )

    assert included.transcription_model is None
    assert custom.transcription_model == "C:/Models/local-model.pt"


# ── resolve_mp4 ───────────────────────────────────────────────────────────────


def test_resolve_mp4_direct_file(tmp_path: Path) -> None:
    mp4 = tmp_path / "video.mp4"
    mp4.touch()
    assert resolve_mp4(mp4) == mp4.resolve()


def test_resolve_mp4_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(DescribeError, match="MP4 not found"):
        resolve_mp4(tmp_path / "missing.mp4")


def test_resolve_mp4_single_mp4_in_dir(tmp_path: Path) -> None:
    mp4 = tmp_path / "render.mp4"
    mp4.touch()
    assert resolve_mp4(tmp_path) == mp4.resolve()


def test_resolve_mp4_prefers_final_gazecut(tmp_path: Path) -> None:
    (tmp_path / "other.mp4").touch()
    final = tmp_path / "final_gazecut.mp4"
    final.touch()
    assert resolve_mp4(tmp_path) == final.resolve()


def test_resolve_mp4_ambiguous_raises(tmp_path: Path) -> None:
    (tmp_path / "a.mp4").touch()
    (tmp_path / "b.mp4").touch()
    with pytest.raises(DescribeError, match="Multiple MP4s"):
        resolve_mp4(tmp_path)


def test_resolve_mp4_no_mp4_raises(tmp_path: Path) -> None:
    with pytest.raises(DescribeError, match="No MP4"):
        resolve_mp4(tmp_path)


def test_resolve_mp4_not_file_or_dir(tmp_path: Path) -> None:
    with pytest.raises(DescribeError, match="Not a file or directory"):
        resolve_mp4(tmp_path / "nonexistent_dir")


# ── resolve_latest_session ────────────────────────────────────────────────────


def test_resolve_latest_session_picks_newest(tmp_path: Path) -> None:
    old = tmp_path / "GazeCut_2026-01-01_aabbccdd"
    new = tmp_path / "GazeCut_2026-08-25_11223344"
    old.mkdir()
    new.mkdir()
    # Force mtime ordering
    os.utime(old, (1000, 1000))
    os.utime(new, (9000, 9000))
    assert resolve_latest_session(tmp_path) == new


def test_resolve_latest_session_ignores_non_gazecut_dirs(tmp_path: Path) -> None:
    (tmp_path / "SomeOtherFolder").mkdir()
    with pytest.raises(DescribeError, match="No GazeCut session folders"):
        resolve_latest_session(tmp_path)


# ── detect_provider ───────────────────────────────────────────────────────────


def test_detect_provider_none_when_no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert detect_provider(no_local=True) is None


def test_detect_provider_explicit_openrouter_ignores_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")  # pragma: allowlist secret
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")  # pragma: allowlist secret
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    provider = detect_provider(force_provider="openrouter", no_local=True)
    assert provider is not None
    assert provider.name == "openrouter"
    assert provider.api_key == "or-key"  # pragma: allowlist secret
    assert provider.base_url == _OPENROUTER_URL
    assert provider.model == _DEFAULT_LLM_MODELS["openrouter"]


def test_detect_provider_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")  # pragma: allowlist secret
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    provider = detect_provider(force_provider="openai", no_local=True)
    assert provider is not None
    assert provider.name == "openai"
    assert provider.base_url == _OPENAI_URL


def test_detect_provider_explicit_anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")  # pragma: allowlist secret
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    provider = detect_provider(force_provider="anthropic", no_local=True)
    assert provider is not None
    assert provider.name == "anthropic"
    assert provider.base_url == _ANTHROPIC_URL
    assert provider.model == _DEFAULT_LLM_MODELS["anthropic"]


def test_detect_provider_force_overrides_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")  # pragma: allowlist secret
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")  # pragma: allowlist secret
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    provider = detect_provider(force_provider="anthropic")
    assert provider is not None
    assert provider.name == "anthropic"


def test_detect_provider_force_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(DescribeError, match="no matching API key"):
        detect_provider(force_provider="openai")


def test_detect_provider_llm_model_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")  # pragma: allowlist secret
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    provider = detect_provider(force_provider="openai", llm_model="gpt-4o", no_local=True)
    assert provider is not None
    assert provider.model == "gpt-4o"


def test_detect_provider_generic_requires_llm_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "custom-key")  # pragma: allowlist secret
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(DescribeError, match="LLM_MODEL"):
        detect_provider(force_provider="generic")


# ── _probe_ollama ─────────────────────────────────────────────────────────────


def _ollama_urlopen(model_ids: list[str]):
    """Return a mock context manager for urlopen yielding the given Ollama model list."""
    data = json.dumps({"data": [{"id": m} for m in model_ids]}).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = data
    mock_resp.__enter__ = lambda self: self
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


@patch("urllib.request.OpenerDirector.open")
def test_probe_ollama_returns_provider(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _ollama_urlopen(["llama3.2:latest"])
    provider = _probe_ollama()
    assert provider is not None
    assert provider.name == "ollama"
    assert provider.model == "llama3.2:latest"
    assert "/v1/chat/completions" in provider.base_url


@patch("urllib.request.OpenerDirector.open")
def test_probe_ollama_picks_preferred_model(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _ollama_urlopen(
        ["gemma2:latest", "llama3.2:latest", "mistral:latest"]
    )
    provider = _probe_ollama()
    assert provider is not None
    assert provider.model == "llama3.2:latest"


@patch("urllib.request.OpenerDirector.open")
def test_probe_ollama_does_not_fall_back_to_an_unqualified_model(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _ollama_urlopen(["custom-model:v1", "another-model"])
    provider = _probe_ollama()
    assert provider is None


@patch("urllib.request.OpenerDirector.open")
def test_probe_ollama_no_models_returns_none(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _ollama_urlopen([])
    assert _probe_ollama() is None


@patch("urllib.request.OpenerDirector.open", side_effect=OSError("connection refused"))
def test_probe_ollama_not_running_returns_none(mock_urlopen: MagicMock) -> None:
    assert _probe_ollama() is None


@patch("urllib.request.OpenerDirector.open")
def test_detect_provider_unconfigured_never_selects_local_or_api(
    mock_urlopen: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_urlopen.return_value = _ollama_urlopen(["llama3.2:latest"])
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")  # pragma: allowlist secret
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    provider = detect_provider()
    assert provider is None


@patch("urllib.request.OpenerDirector.open")
def test_detect_provider_no_local_skips_probe(
    mock_urlopen: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_urlopen.return_value = _ollama_urlopen(["llama3.2:latest"])
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")  # pragma: allowlist secret
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    provider = detect_provider(no_local=True)
    assert provider is None
    mock_urlopen.assert_not_called()


@patch("urllib.request.OpenerDirector.open", side_effect=OSError("connection refused"))
def test_detect_provider_force_ollama_not_running_raises(
    mock_urlopen: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(DescribeError, match="Choose an installed Ollama chat model"):
        generate_description("Transcript.", detect_provider(force_provider="ollama"))


def test_cli_no_local_flag_parsed() -> None:
    from gazecut.cli import build_parser

    args = build_parser().parse_args(["describe", "--no-local", "video.mp4"])
    assert args.no_local is True


def test_cli_no_local_default_false() -> None:
    from gazecut.cli import build_parser

    args = build_parser().parse_args(["describe", "video.mp4"])
    assert args.no_local is False


# ── generate_description ──────────────────────────────────────────────────────


def _openai_response(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


def _anthropic_response(text: str) -> dict:
    return {"content": [{"text": text}]}


@patch("gazecut.describe._http_post")
def test_generate_description_openai(mock_post: MagicMock) -> None:
    mock_post.return_value = _openai_response("Great video about AI.")
    provider = ProviderConfig("openai", "key", _OPENAI_URL, "gpt-4o-mini")
    result = generate_description(
        "Hello world transcript.", provider, confirmed_destination=provider.base_url
    )
    assert result == "Great video about AI."
    call_args = mock_post.call_args
    assert call_args[0][0] == _OPENAI_URL
    headers = call_args[0][1]
    assert headers["Authorization"] == "Bearer key"
    body = call_args[0][2]
    assert body["model"] == "gpt-4o-mini"
    assert any(m["role"] == "user" for m in body["messages"])


@patch("gazecut.describe._http_post")
def test_generate_description_anthropic(mock_post: MagicMock) -> None:
    mock_post.return_value = _anthropic_response("AI initiatives fail 80%.")
    provider = ProviderConfig("anthropic", "key", _ANTHROPIC_URL, "claude-haiku-4-5-20251001")
    result = generate_description(
        "Some transcript.", provider, confirmed_destination=provider.base_url
    )
    assert result == "AI initiatives fail 80%."
    call_args = mock_post.call_args
    assert call_args[0][0] == _ANTHROPIC_URL
    headers = call_args[0][1]
    assert headers["x-api-key"] == "key"
    body = call_args[0][2]
    assert "system" in body


@patch("gazecut.describe._http_post")
def test_generate_description_openrouter_sets_referer(mock_post: MagicMock) -> None:
    mock_post.return_value = _openai_response("OpenRouter description.")
    provider = ProviderConfig("openrouter", "or-key", _OPENROUTER_URL, "openai/gpt-4o-mini")
    generate_description("Transcript.", provider, confirmed_destination=provider.base_url)
    headers = mock_post.call_args[0][1]
    assert "HTTP-Referer" in headers
    assert "X-Title" in headers


@patch("gazecut.describe._http_post")
def test_generate_description_http_error_raises(mock_post: MagicMock) -> None:
    mock_post.side_effect = DescribeError("LLM API error 401: unauthorized")
    provider = ProviderConfig("openai", "bad-key", _OPENAI_URL, "gpt-4o-mini")
    with pytest.raises(DescribeError, match="401"):
        generate_description("Transcript.", provider, confirmed_destination=provider.base_url)


# ── describe_video ────────────────────────────────────────────────────────────

_SEGMENTS = [{"start": 0.0, "text": "Hello"}, {"start": 45.0, "text": "World"}]


@patch("gazecut.describe.generate_publishing_text")
@patch("gazecut.describe.detect_provider")
@patch("gazecut.describe.transcribe_wav_with_segments")
@patch("gazecut.describe.extract_audio_wav")
@patch("gazecut.media.ffmpeg.locate_ffmpeg")
def test_describe_video_with_provider(
    mock_ffmpeg: MagicMock,
    mock_extract: MagicMock,
    mock_transcribe: MagicMock,
    mock_detect: MagicMock,
    mock_generate: MagicMock,
    tmp_path: Path,
) -> None:
    mp4 = tmp_path / "session.mp4"
    mp4.touch()
    mock_ffmpeg.return_value = MagicMock(ffmpeg=Path("/usr/bin/ffmpeg"))
    mock_extract.return_value = None
    mock_transcribe.return_value = ("Hello World transcript.", _SEGMENTS)
    provider = ProviderConfig("openai", "key", _OPENAI_URL, "gpt-4o-mini")
    mock_detect.return_value = provider
    mock_generate.return_value = PublishingText("Great description.")

    progress_calls: list[str] = []
    result = describe_video(
        mp4,
        provider=provider,
        confirmed_destination=provider.base_url,
        progress=progress_calls.append,
    )

    assert isinstance(result, DescribeResult)
    assert result.transcript == "Hello World transcript."
    assert result.description == "Great description."
    assert result.provider_name == "openai"
    assert progress_calls  # at least one progress message emitted


@patch("gazecut.describe.detect_provider")
@patch("gazecut.describe.transcribe_wav_with_segments")
@patch("gazecut.describe.extract_audio_wav")
@patch("gazecut.media.ffmpeg.locate_ffmpeg")
def test_describe_video_no_provider(
    mock_ffmpeg: MagicMock,
    mock_extract: MagicMock,
    mock_transcribe: MagicMock,
    mock_detect: MagicMock,
    tmp_path: Path,
) -> None:
    mp4 = tmp_path / "session.mp4"
    mp4.touch()
    mock_ffmpeg.return_value = MagicMock(ffmpeg=Path("/usr/bin/ffmpeg"))
    mock_extract.return_value = None
    mock_transcribe.return_value = ("Hello World.", _SEGMENTS)
    mock_detect.return_value = None

    result = describe_video(mp4)

    assert result.description == ""
    assert result.provider_name is None
    assert result.transcript == "Hello World."


@patch("gazecut.media.ffmpeg.locate_ffmpeg")
def test_describe_video_ffmpeg_missing(mock_ffmpeg: MagicMock, tmp_path: Path) -> None:
    from gazecut.media.ffmpeg import FfmpegNotFoundError

    mp4 = tmp_path / "session.mp4"
    mp4.touch()
    mock_ffmpeg.side_effect = FfmpegNotFoundError("not found")

    with pytest.raises(DescribeError, match="FFmpeg"):
        describe_video(mp4)


@patch("gazecut.describe.detect_provider")
@patch("gazecut.describe.transcribe_wav_with_segments")
@patch("gazecut.describe.extract_audio_wav")
@patch("gazecut.media.ffmpeg.locate_ffmpeg")
def test_describe_video_transcription_runtime_missing(
    mock_ffmpeg: MagicMock,
    mock_extract: MagicMock,
    mock_transcribe: MagicMock,
    mock_detect: MagicMock,
    tmp_path: Path,
) -> None:
    mp4 = tmp_path / "session.mp4"
    mp4.touch()
    mock_ffmpeg.return_value = MagicMock(ffmpeg=Path("/usr/bin/ffmpeg"))
    mock_extract.return_value = None
    mock_transcribe.side_effect = DescribeError(
        "Local transcription is unavailable because this GazeCut installation is incomplete."
    )

    with pytest.raises(DescribeError, match="installation is incomplete"):
        describe_video(mp4)


def test_transcription_runtime_is_available_after_bootstrap() -> None:
    from gazecut.describe import verify_transcription_runtime

    runtime = verify_transcription_runtime()

    assert runtime.engine_name == "openai-whisper"
    assert runtime.engine_version == "20250625"
    assert runtime.model_name == "base"
    assert runtime.backend_name == "pytorch"
    assert runtime.backend_version


@pytest.mark.parametrize("winerror", [577, 1260, 4551])
def test_windows_policy_block_has_safe_specific_recovery(monkeypatch, winerror) -> None:
    from gazecut import describe

    monkeypatch.setattr(describe.sys, "platform", "win32")
    cause = OSError("private component path")
    cause.winerror = winerror
    wrapper = ImportError("private import detail")
    wrapper.__cause__ = cause
    error = describe._transcription_failure(wrapper, "incomplete installation")
    assert isinstance(error, describe.TranscriptionBlockedError)
    assert "Windows blocked" in str(error)
    assert "Check for updates" in str(error)
    assert "do not need to record" in str(error)
    assert "private" not in str(error)
    assert "incomplete" not in str(error)


@pytest.mark.parametrize(
    "detail",
    [
        "DLL load failed: An Application Control policy has blocked this file.",
        "Windows cannot verify the digital signature for this file.",
    ],
)
def test_windows_import_policy_message_is_recognized(monkeypatch, detail) -> None:
    from gazecut import describe

    monkeypatch.setattr(describe.sys, "platform", "win32")
    error = describe._transcription_failure(ImportError(detail), "fallback")
    assert isinstance(error, describe.TranscriptionBlockedError)


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_missing_dependency_is_not_misreported_as_windows_policy(monkeypatch, platform) -> None:
    from gazecut import describe

    monkeypatch.setattr(describe.sys, "platform", platform)
    error = describe._transcription_failure(ImportError("DLL not found"), "repair installation")
    assert type(error) is DescribeError
    assert str(error) == "repair installation"


def test_runtime_verification_preserves_windows_block_classification(monkeypatch) -> None:
    import builtins

    from gazecut import describe

    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "torch":
            error = OSError("private blocked component path")
            error.winerror = 577
            raise error
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(describe.sys, "platform", "win32")
    monkeypatch.setattr(builtins, "__import__", blocked_import)
    with pytest.raises(describe.TranscriptionBlockedError, match="Windows blocked") as failure:
        WhisperTranscriptionEngine().verify_runtime()
    assert failure.value.__cause__.winerror == 577


@patch("whisper.load_model")
@patch.object(WhisperTranscriptionEngine, "verify_runtime")
def test_optional_transcription_model_never_downloads_implicitly(
    mock_verify: MagicMock,
    mock_load_model: MagicMock,
    tmp_path: Path,
) -> None:
    from gazecut.describe import transcribe_wav_with_segments

    with pytest.raises(DescribeError, match="optional transcription model path"):
        transcribe_wav_with_segments(tmp_path / "unused.wav", "medium", stream=False)

    mock_verify.assert_called_once_with()
    mock_load_model.assert_not_called()


def test_transcription_inference_probe_runs_selected_engine_on_valid_local_audio() -> None:
    runtime = TranscriptionRuntime(
        engine_name="test-engine",
        engine_version="1",
        model_name="included",
        backend_name="test-backend",
        backend_version="1",
    )

    class FakeTranscriptionEngine:
        def __init__(self) -> None:
            self.wav_contract: tuple[int, int, int, str] | None = None

        def verify_runtime(self) -> TranscriptionRuntime:
            return runtime

        def transcribe(
            self,
            wav_path: Path,
            model_reference=None,
            *,
            stream=True,
            progress=None,
        ) -> TranscriptionResult:
            del model_reference, stream, progress
            with wave.open(str(wav_path), "rb") as wav_stream:
                self.wav_contract = (
                    wav_stream.getnchannels(),
                    wav_stream.getsampwidth(),
                    wav_stream.getframerate(),
                    wav_stream.getcomptype(),
                )
                assert wav_stream.getnframes() == 4_000
            return TranscriptionResult("", [])

    engine = FakeTranscriptionEngine()

    assert verify_transcription_inference(engine) == runtime
    assert engine.wav_contract == (1, 2, 16_000, "NONE")
