from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import wave
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol
from urllib.parse import urlsplit

import numpy as np

from gazecut.application_directories import write_private_application_text
from gazecut.media.probe import MINIMUM_MICROPHONE_PEAK_DBFS, MediaProbeError, probe_media
from gazecut.publishing_package import SYSTEM_PROMPT as _DESCRIPTION_SYSTEM
from gazecut.publishing_package import end_within_video
from gazecut.runtime_paths import (
    whisper_base_model_manifest_path,
    whisper_base_model_path,
)
from gazecut.settings import ApplicationSettings

if TYPE_CHECKING:
    from gazecut.publishing_package import TimedSpeech
    from gazecut.publishing_research import ResearchBundle

WHISPER_DEFAULT_MODEL = "base"
SESSION_FOLDER_PREFIX = "GazeCut_"

_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
_OPENAI_URL = "https://api.openai.com/v1/chat/completions"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DESCRIPTION_PROVIDER_URLS = {
    "openai": _OPENAI_URL,
    "anthropic": _ANTHROPIC_URL,
    "openrouter": _OPENROUTER_URL,
}

_DEFAULT_LLM_MODELS: dict[str, str] = {
    "anthropic": "claude-haiku-4-5-20251001",
    "openai": "gpt-4o-mini",
    "openrouter": "openai/gpt-4o-mini",
}

_OLLAMA_BASE_URL = "http://localhost:11434"
_OLLAMA_MODEL_PREFS = ["llama3.2", "mistral", "llama3.1", "llama3", "gemma2", "qwen2.5"]


class DescribeError(Exception):
    pass


class TranscriptionBlockedError(DescribeError):
    """Windows application control prevented the local speech runtime loading."""


class TranscriptionAudioError(DescribeError):
    """The extracted recording is too quiet for useful local transcription."""


def _transcription_failure(cause: Exception, message: str) -> DescribeError:
    if sys.platform == "win32":
        current: BaseException | None = cause
        for _ in range(8):
            if current is None:
                break
            detail = str(current).lower()
            if getattr(current, "winerror", None) in (577, 1260, 4551) or any(
                wording in detail
                for wording in (
                    "application control policy has blocked this file",
                    "windows cannot verify the digital signature",
                )
            ):
                return TranscriptionBlockedError(
                    "Windows blocked a local speech-recognition component. "
                    "Your video is saved and can still be played or uploaded. "
                    "Use Help > Check for updates. If the block continues, use "
                    "Help > Help and diagnostic report for support. "
                    "You do not need to record the video again."
                )
            current = current.__cause__ or current.__context__
    return DescribeError(message)


SPEECH_LANGUAGES = (
    ("Automatic detection", None),
    ("English", "en"),
    ("French", "fr"),
    ("Spanish", "es"),
    ("German", "de"),
    ("Italian", "it"),
    ("Portuguese", "pt"),
    ("Dutch", "nl"),
    ("Japanese", "ja"),
    ("Korean", "ko"),
    ("Chinese", "zh"),
)


@dataclass(frozen=True)
class TranscriptionOptions:
    language: str | None = None
    vocabulary: str = ""

    def __post_init__(self) -> None:
        if self.language is not None and (
            not isinstance(self.language, str)
            or self.language not in {code for _, code in SPEECH_LANGUAGES}
        ):
            raise DescribeError("Choose a supported speech language or automatic detection.")
        if (
            not isinstance(self.vocabulary, str)
            or len(self.vocabulary) > 1000
            or any(not char.isprintable() and char not in "\n\t" for char in self.vocabulary)
        ):
            raise DescribeError("Use up to 1,000 plain-text characters for names and terms.")


class ProviderConfig(NamedTuple):
    name: str
    api_key: str
    base_url: str
    model: str

    def __repr__(self) -> str:
        return (
            f"ProviderConfig(name={self.name!r}, api_key=<redacted>, "
            f"base_url={self.base_url!r}, model={self.model!r})"
        )


class DescribeResult(NamedTuple):
    transcript: str
    chapters: str  # empty if not generated
    description: str  # empty if no LLM provider
    provider_name: str | None
    description_notice: str = ""
    save_notice: str = ""
    captions: str = ""
    caption_notice: str = ""
    video_path: Path | None = None
    titles: tuple[str, ...] = ()
    title_notice: str = ""
    chapter_notice: str = ""
    segments: tuple[dict, ...] = ()
    transcription_model: str = "Whisper base (included, automatic language detection)"
    description_model: str = ""
    source_signature: tuple[int, ...] = ()
    publishing_context: str = ""
    description_source_hash: str = ""
    transcription_language: str = "auto"
    transcription_vocabulary: str = ""
    video_duration_seconds: float = 0.0
    chapter_kind: str = "excerpts"
    research_sources: tuple[dict, ...] = ()
    research_topic: str = ""
    research_notice: str = ""
    style_notes: str = ""
    publishing_prompt_version: str = ""


class PublishingText(NamedTuple):
    description: str
    titles: tuple[str, ...] = ()
    title_notice: str = ""
    chapters: str = ""
    chapter_notice: str = ""
    research_sources: tuple[dict, ...] = ()
    research_notice: str = ""
    style_notes: str = ""
    prompt_version: str = ""


class CaptionResult(NamedTuple):
    text: str
    notice: str
    failed: bool = False


class ChapterResult(NamedTuple):
    text: str
    notice: str


class TranscriptionRuntime(NamedTuple):
    engine_name: str
    engine_version: str
    model_name: str
    backend_name: str
    backend_version: str


class TranscriptionResult(NamedTuple):
    text: str
    segments: list[dict]


class TranscriptionEngine(Protocol):
    """Local speech-to-text capability used by the description workflow."""

    def verify_runtime(self) -> TranscriptionRuntime: ...

    def transcribe(
        self,
        wav_path: Path,
        model_reference: str | Path | None = None,
        *,
        stream: bool = True,
        progress: Callable[[str], None] | None = None,
        options: TranscriptionOptions | None = None,
    ) -> TranscriptionResult: ...


# ── Session / file resolution ────────────────────────────────────────────────


def resolve_mp4(path: Path) -> Path:
    """Return the absolute path to the final MP4 from a session dir or direct file."""
    if path.suffix.lower() == ".mp4":
        if not path.is_file():
            raise DescribeError(f"MP4 not found: {path}")
        return path.resolve()
    if not path.is_dir():
        raise DescribeError(f"Not a file or directory: {path}")
    candidates = sorted(path.glob("*.mp4"))
    if not candidates:
        raise DescribeError(f"No MP4 files found in {path}")
    if len(candidates) == 1:
        return candidates[0].resolve()
    for c in candidates:
        if c.name == "final_gazecut.mp4":
            return c.resolve()
    names = ", ".join(c.name for c in candidates)
    raise DescribeError(f"Multiple MP4s found in {path} ({names}). Pass the MP4 path directly.")


def resolve_latest_session(session_root: Path | None = None) -> Path:
    """Return the most recently modified GazeCut session directory."""
    if session_root is None:
        from gazecut.session import default_session_root

        session_root = default_session_root()
    dirs = sorted(
        (
            d
            for d in session_root.iterdir()
            if d.is_dir() and d.name.startswith(SESSION_FOLDER_PREFIX)
        ),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    if not dirs:
        raise DescribeError(f"No GazeCut session folders found in {session_root}")
    return dirs[0]


# ── Audio extraction ─────────────────────────────────────────────────────────


def extract_audio_wav(ffmpeg_path: Path, mp4_path: Path, wav_path: Path) -> None:
    """Extract mono 16 kHz PCM audio from an MP4 to a WAV file."""
    result = subprocess.run(
        [
            str(ffmpeg_path),
            "-y",
            "-i",
            str(mp4_path),
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(wav_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )
    if result.returncode != 0:
        raise DescribeError(
            f"FFmpeg audio extraction failed (exit {result.returncode}):\n{result.stderr[-500:]}"
        )


# ── Transcription ────────────────────────────────────────────────────────────

_WHISPER_REQUIRED_ASSETS = (
    Path("assets/gpt2.tiktoken"),
    Path("assets/mel_filters.npz"),
    Path("assets/multilingual.tiktoken"),
    Path("normalizers/english.json"),
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _verify_bundled_whisper_model() -> Path:
    try:
        manifest = json.loads(whisper_base_model_manifest_path().read_text(encoding="utf-8"))
        model_path = whisper_base_model_path()
        expected_size = int(manifest["size_bytes"])
        expected_hash = str(manifest["sha256"]).lower()
        if manifest.get("model") != WHISPER_DEFAULT_MODEL:
            raise ValueError("the transcription model manifest names an unexpected model")
        if not model_path.is_file() or model_path.stat().st_size != expected_size:
            raise ValueError("the bundled transcription model is missing or incomplete")
        if _sha256(model_path) != expected_hash:
            raise ValueError("the bundled transcription model checksum does not match")
    except Exception as exc:
        raise DescribeError(
            "Local transcription is unavailable because this GazeCut installation is "
            "incomplete. Reinstall or repair GazeCut, then try again."
        ) from exc
    return model_path


class WhisperTranscriptionEngine:
    """Offline speech-to-text adapter for the currently packaged engine."""

    def verify_runtime(self) -> TranscriptionRuntime:
        try:
            import torch
            import whisper

            whisper_root = Path(whisper.__file__).resolve().parent
            missing_assets = [
                asset for asset in _WHISPER_REQUIRED_ASSETS if not (whisper_root / asset).is_file()
            ]
            if missing_assets:
                raise RuntimeError("required transcription data files are missing")
            probe = torch.zeros(1, dtype=torch.float32)
            if probe.numel() != 1:
                raise RuntimeError("the transcription backend did not complete its runtime probe")
            _verify_bundled_whisper_model()
        except Exception as exc:
            raise _transcription_failure(
                exc,
                "Local transcription is unavailable because this GazeCut installation is "
                "incomplete. Reinstall or repair GazeCut, then try again.",
            ) from exc
        return TranscriptionRuntime(
            engine_name="openai-whisper",
            engine_version=str(whisper.__version__),
            model_name=WHISPER_DEFAULT_MODEL,
            backend_name="pytorch",
            backend_version=str(torch.__version__),
        )

    def transcribe(
        self,
        wav_path: Path,
        model_reference: str | Path | None = None,
        *,
        stream: bool = True,
        progress: Callable[[str], None] | None = None,
        options: TranscriptionOptions | None = None,
    ) -> TranscriptionResult:
        selected = options or TranscriptionOptions()
        self.verify_runtime()
        import whisper

        if progress is not None:
            progress("Preparing local transcription model…")
        if model_reference in (None, "", WHISPER_DEFAULT_MODEL):
            model_source = whisper_base_model_path()
            model_label = "included"
        else:
            requested_model = Path(model_reference).expanduser()
            if not requested_model.is_file():
                raise DescribeError(
                    f"The optional transcription model path '{model_reference}' does not exist. "
                    "Use the included offline model or choose an existing compatible model file."
                )
            model_source = requested_model.resolve()
            model_label = model_source.name
        audio = _load_transcription_wav(wav_path)
        print(f"Loading local transcription model '{model_label}'…", file=sys.stderr)
        try:
            model = whisper.load_model(str(model_source))
        except Exception as exc:
            raise _transcription_failure(
                exc,
                "The local transcription model could not be loaded. Reinstall or repair "
                "GazeCut, then try again.",
            ) from exc
        if progress is not None:
            progress("Transcribing locally…")

        try:
            decode_options: dict = {"fp16": False}
            if selected.language is not None:
                decode_options["language"] = selected.language
            if selected.vocabulary.strip():
                decode_options["initial_prompt"] = selected.vocabulary.strip()
            if stream:
                print("Transcribing…", file=sys.stderr)
                saved_stdout = sys.stdout
                sys.stdout = _SegmentForwarder()
                try:
                    result = model.transcribe(audio, **decode_options, verbose=True)
                finally:
                    sys.stdout = saved_stdout
            else:
                print("Transcribing (this may take a few minutes on CPU)…", file=sys.stderr)
                result = model.transcribe(audio, **decode_options)
        except Exception as exc:
            raise _transcription_failure(
                exc,
                "Local transcription could not process the extracted audio. Try again or "
                "repair this GazeCut installation.",
            ) from exc

        text = str(result["text"]).strip()
        segments: list[dict] = list(result.get("segments", []))
        return TranscriptionResult(text, segments)


def default_transcription_engine() -> TranscriptionEngine:
    """Return the local engine selected for this packaged release."""
    return WhisperTranscriptionEngine()


def verify_transcription_runtime(
    engine: TranscriptionEngine | None = None,
) -> TranscriptionRuntime:
    """Fail clearly when the installed local transcription capability is incomplete."""
    return (engine or default_transcription_engine()).verify_runtime()


def _load_transcription_wav(wav_path: Path) -> np.ndarray:
    """Load the exact mono PCM format created by ``extract_audio_wav``."""
    try:
        with wave.open(str(wav_path), "rb") as stream:
            channels = stream.getnchannels()
            sample_width = stream.getsampwidth()
            sample_rate = stream.getframerate()
            compression = stream.getcomptype()
            frames = stream.readframes(stream.getnframes())
    except (OSError, EOFError, wave.Error) as exc:
        raise DescribeError("The extracted audio could not be read for transcription.") from exc
    if (channels, sample_width, sample_rate, compression) != (1, 2, 16_000, "NONE"):
        raise DescribeError("The extracted audio format is not valid for local transcription.")
    audio = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak < 10 ** (MINIMUM_MICROPHONE_PEAK_DBFS / 20):
        raise TranscriptionAudioError(
            "The recording's audio is empty or effectively silent, so GazeCut cannot "
            "create a useful transcript. Your video is saved. Open the video to check "
            "its sound. If speech is missing, check or change the microphone and "
            "record a short test. Play that test before recording again."
        )
    return audio


# Matches both MM:SS.mmm (sub-hour) and HH:MM:SS.mmm (over-hour) segment lines
# emitted by Whisper's verbose=True mode, e.g.:
#   [00:05.000 --> 00:10.000] Hello world
#   [01:02:05.000 --> 01:02:10.000] Late segment
_WHISPER_SEGMENT_RE = re.compile(r"^\[(?:(\d+):)?(\d{2}):(\d{2}\.\d+)\s*-->\s*[\d:.]+\]\s*(.*)$")


class _SegmentForwarder:
    """Captures Whisper's verbose stdout; reformats segment lines to stderr."""

    def __init__(self) -> None:
        self._buf = ""

    def write(self, text: str) -> int:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            m = _WHISPER_SEGMENT_RE.match(line.strip())
            if m:
                h_s, m_s, s_s, txt = m.groups()
                secs = (int(h_s) if h_s else 0) * 3600 + int(m_s) * 60 + float(s_s)
                if txt.strip():
                    ts = _format_timestamp(secs, secs >= 3600)
                    print(f"  {ts} {txt.strip()}", file=sys.stderr, flush=True)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def transcribe_wav_with_segments(
    wav_path: Path,
    model_reference: str | Path | None = None,
    *,
    stream: bool = True,
    progress: Callable[[str], None] | None = None,
    engine: TranscriptionEngine | None = None,
    options: TranscriptionOptions | None = None,
) -> tuple[str, list[dict]]:
    """Transcribe a WAV file with the selected local speech-to-text engine."""
    kwargs = {"options": options} if options is not None else {}
    result = (engine or default_transcription_engine()).transcribe(
        wav_path,
        model_reference,
        stream=stream,
        progress=progress,
        **kwargs,
    )
    return result.text, result.segments


def transcribe_wav(
    wav_path: Path,
    model_reference: str | Path | None = None,
    *,
    engine: TranscriptionEngine | None = None,
) -> str:
    """Transcribe a WAV file with the selected local speech-to-text engine."""
    text, _ = transcribe_wav_with_segments(wav_path, model_reference, engine=engine)
    return text


def verify_transcription_inference(
    engine: TranscriptionEngine | None = None,
) -> TranscriptionRuntime:
    """Run a bounded offline decoder call for package and installation acceptance."""
    selected_engine = engine or default_transcription_engine()
    runtime = selected_engine.verify_runtime()
    with tempfile.TemporaryDirectory(prefix="GazeCut-transcription-check-") as temporary:
        wav_path = Path(temporary) / "local-check.wav"
        sample_count = 4_000
        phase = np.arange(sample_count, dtype=np.float32) / 16_000
        samples = (np.sin(2 * np.pi * 440 * phase) * 0.08 * 32767).astype("<i2")
        with wave.open(str(wav_path), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16_000)
            stream.writeframes(samples.tobytes())
        result = selected_engine.transcribe(wav_path, stream=False)
    if not isinstance(result.text, str) or not isinstance(result.segments, list):
        raise DescribeError("The local transcription engine returned an invalid result.")
    if any(not isinstance(segment, dict) for segment in result.segments):
        raise DescribeError("The local transcription engine returned invalid timing data.")
    return runtime


# ── Chapter generation ───────────────────────────────────────────────────────


def _format_timestamp(seconds: float, use_hours: bool) -> str:
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if use_hours:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def generate_chapters(segments: list[dict], min_gap_seconds: int = 30) -> str:
    """Return chapter candidates; final timing eligibility belongs to prepare_chapters."""
    if not segments:
        return ""
    use_hours = any(float(seg["start"]) >= 3600 for seg in segments)
    selected: list[dict] = []
    last_start = -min_gap_seconds
    for seg in segments:
        start = float(seg["start"])
        if start - last_start >= min_gap_seconds:
            selected.append(seg)
            last_start = start
    lines = []
    for seg in selected:
        ts = _format_timestamp(float(seg["start"]), use_hours)
        text = " ".join(str(seg["text"]).split())
        if text:
            lines.append(f"{ts} {text}")
    return "\n".join(lines)


def prepare_chapters(
    mp4_path: Path, segments: list[dict], ffprobe: Path, *, min_gap_seconds: int = 30
) -> ChapterResult:
    """Offer only candidates meeting YouTube's timing rules on the final's clock."""
    unavailable = ChapterResult(
        "", "Chapters unavailable. Check the finished video and its timing. Transcript retained."
    )
    try:
        info = probe_media(ffprobe, mp4_path)
        if (
            not info.has_video
            or not info.has_audio
            or info.audio_start_time_seconds != 0
            or not math.isfinite(info.duration_seconds)
            or info.duration_seconds <= 0
        ):
            return unavailable
        chapters = generate_chapters(segments, min_gap_seconds)
        starts: list[int] = []
        for line in chapters.splitlines():
            timestamp, title = line.split(" ", 1)
            if not title.isprintable():
                return unavailable
            seconds = 0
            for component in timestamp.split(":"):
                seconds = seconds * 60 + int(component)
            starts.append(seconds)
    except (MediaProbeError, OSError, KeyError, TypeError, ValueError, OverflowError):
        return unavailable
    if (
        len(starts) < 3
        or starts[0] != 0
        or any(end - start < 10 for start, end in pairwise(starts))
        or info.duration_seconds - starts[-1] < 10
    ):
        return ChapterResult(
            "",
            "No qualifying chapter block. YouTube needs a zero start, at least three "
            "ascending timestamps, and chapters of at least 10 seconds, including the last. "
            "Short clips may not qualify. Your transcript is kept.",
        )
    return ChapterResult(
        chapters,
        "Timestamped excerpts from speech, not topic chapters. Rewrite the fragments into "
        "useful topic titles before publishing. Timing checked against the finished video; "
        "chapter availability also depends on your YouTube account.",
    )


# ── Caption export ──────────────────────────────────────────────────────────


def generate_srt(segments: list[dict], duration_seconds: float) -> str:
    """Validate final-video timing and format plain, sequential SubRip cues.

    Reject invalid timing instead of sorting, shifting or guessing speech times. The one
    exception: a final cue running past the video's end ends with the video.
    Empty speech produces no file. Millisecond rounding never extends the final.
    """
    if (
        not math.isfinite(duration_seconds)
        or duration_seconds <= 0
        or not math.isfinite(duration_seconds * 1000)
    ):
        raise DescribeError("The finished video's duration could not be checked.")
    segments = end_within_video(segments, duration_seconds)
    duration_ms = math.floor(duration_seconds * 1000)
    cues: list[str] = []
    previous_end = 0.0
    cue_number = 0
    try:
        for cue_number, segment in enumerate(segments, start=1):  # noqa: B007 (used on rejection)
            start, end, text = segment["start"], segment["end"], segment["text"]
            if (
                type(start) not in (int, float)
                or type(end) not in (int, float)
                or not isinstance(text, str)
                or not math.isfinite(start)
                or not math.isfinite(end)
            ):
                raise ValueError("missing or non-finite timing, or invalid text type")
            if not 0 <= start < end:
                raise ValueError(
                    f"start {start:.3f}s must be nonnegative and before end {end:.3f}s"
                )
            if end > duration_seconds:
                raise ValueError(f"end {end:.3f}s exceeds video duration {duration_seconds:.3f}s")
            if start < previous_end:
                raise ValueError(
                    f"start {start:.3f}s overlaps the previous end {previous_end:.3f}s"
                )
            previous_end = end
            text = " ".join(text.split()).replace("-->", "->")
            if not text:
                continue
            if any(not character.isprintable() for character in text):
                raise ValueError("invalid caption text")
            start_ms = round(start * 1000)
            end_ms = min(round(end * 1000), duration_ms)
            if start_ms >= end_ms:
                raise ValueError("caption shorter than a millisecond")
            cues.append(
                f"{len(cues) + 1}\n{_srt_timestamp(start_ms)} --> "
                f"{_srt_timestamp(end_ms)}\n{text}\n\n"
            )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "missing or invalid cue fields"
        raise DescribeError(
            f"Caption cue {cue_number} rejected: {reason}. "
            "Transcript retained. Retry transcription or correct timing in a subtitle editor."
        ) from exc
    return "".join(cues)


def _srt_timestamp(milliseconds: int) -> str:
    seconds, millis = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def prepare_captions(mp4_path: Path, segments: list[dict], ffprobe: Path) -> CaptionResult:
    """Keep optional caption failures separate from usable transcript text."""
    try:
        info = probe_media(ffprobe, mp4_path)
        if not info.has_video or not info.has_audio:
            raise DescribeError("Use a finished video with a sound track.")
        # WAV extraction starts its own clock. Its audio must start at media time zero.
        if info.audio_start_time_seconds != 0:
            raise DescribeError(
                "Audio and video start times could not be aligned. Use the finished GazeCut video."
            )
        captions = generate_srt(segments, info.duration_seconds)
    except (MediaProbeError, OSError):
        return CaptionResult(
            "", "Captions unavailable. Check the finished video and its drive, then retry.", True
        )
    except DescribeError as exc:
        return CaptionResult("", f"Captions unavailable. {exc}", True)
    if not captions:
        return CaptionResult("", "No captioned speech detected. No caption file was saved.")
    return CaptionResult(
        captions, "Captions ready to save. Review the words and timing with your video."
    )


def save_srt(mp4_path: Path, captions: str) -> Path:
    """Save prepared captions beside a final without replacing earlier captions."""
    if mp4_path.suffix.lower() != ".mp4" or not captions:
        raise DescribeError("No captions are available to save for this video.")
    target = mp4_path.with_suffix(".srt")
    try:
        if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
            raise DescribeError("Video unavailable. Reconnect its drive, then try again.")
        if target.exists() or target.is_symlink():
            raise DescribeError(
                "A caption file already exists. Rename it to keep a copy, then try again."
            )
        write_private_application_text(target, captions)
    except OSError as exc:
        raise DescribeError(
            f"Captions were not saved. {_text_save_action(exc)} "
            "Your video and any earlier captions were kept. Try Save captions again."
        ) from exc
    return target


def _text_save_action(exc: OSError) -> str:
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "Check folder permissions and close any app locking the text file."
    if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "Free some space on the output drive."
    return "Check that the output drive is connected and writable."


# ── LLM provider detection ───────────────────────────────────────────────────


def _probe_ollama() -> ProviderConfig | None:
    """Probe local installed models using a one-second socket timeout."""
    try:
        req = urllib.request.Request(f"{_OLLAMA_BASE_URL}/v1/models")
        with _description_opener(req.full_url).open(req, timeout=1) as resp:
            data = json.loads(resp.read())
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            return None
        models = [m["id"] for m in data["data"]]
        if not models or any(not isinstance(model, str) or not model for model in models):
            return None
        chosen = None
        for pref in _OLLAMA_MODEL_PREFS:
            match = next((m for m in models if m == pref or m.startswith(pref + ":")), None)
            if match:
                chosen = match
                break
        if chosen is None:
            return None
        return ProviderConfig("ollama", "ollama", f"{_OLLAMA_BASE_URL}/v1/chat/completions", chosen)
    except (OSError, ValueError, KeyError, TypeError, DescribeError):
        return None


def detect_provider(
    force_provider: str | None = None,
    llm_model: str | None = None,
    *,
    no_local: bool = False,
    saved_settings: ApplicationSettings | None = None,
) -> ProviderConfig | None:
    """Resolve one route without network I/O or availability-based fallback.

    Explicit CLI choice wins over saved settings. Auto/unset selects no route.
    Environment values supply only an explicitly selected API provider.
    An empty Ollama model requires an explicit model choice before generation.
    """
    saved_settings = saved_settings or ApplicationSettings()
    saved_preset = saved_settings.llm_preset
    preset = force_provider or saved_preset or "auto"
    use_saved = force_provider is None
    saved_key = saved_settings.llm_api_key if use_saved else None
    saved_model = saved_settings.llm_model if use_saved else None

    if preset in ("none", "auto"):
        return None
    from gazecut.subscriptions import SUBSCRIPTION_ROUTES

    if preset in SUBSCRIPTION_ROUTES:
        _, _, destination, default_model = SUBSCRIPTION_ROUTES[preset]
        return ProviderConfig(preset, "", destination, llm_model or saved_model or default_model)
    if preset == "ollama":
        if no_local:
            raise DescribeError(
                "Ollama is selected, but local descriptions were disabled. "
                "Choose transcript only or explicitly select another provider."
            )
        return ProviderConfig(
            "ollama",
            "ollama",
            f"{_OLLAMA_BASE_URL}/v1/chat/completions",
            llm_model or (saved_model if preset == "ollama" else None) or "",
        )

    if use_saved and (
        saved_settings.llm_key_migration_required
        or (saved_settings.llm_credential_ref and not saved_key)
    ):
        raise DescribeError(
            "The saved key needs credential-store access or migration. "
            "Open AI Description Settings, or use transcript only."
        )

    if preset in DESCRIPTION_PROVIDER_URLS:
        key = saved_key or os.environ.get(f"{preset.upper()}_API_KEY")
        if not key:
            raise DescribeError(
                f"Provider '{preset}' has no matching API key. "
                "Open AI Description Settings or use transcript only."
            )
        return ProviderConfig(
            preset,
            key,
            DESCRIPTION_PROVIDER_URLS[preset],
            llm_model or saved_model or _DEFAULT_LLM_MODELS[preset],
        )
    if preset in ("custom", "generic"):
        if preset == "custom":
            url = saved_settings.llm_base_url if use_saved else None
            key = saved_key or ""
            model = llm_model or saved_model
        else:
            url = os.environ.get("LLM_BASE_URL")
            key = os.environ.get("LLM_API_KEY", "")
            model = llm_model or os.environ.get("LLM_MODEL")
        if not url or not model:
            raise DescribeError(
                "Custom descriptions need a full endpoint URL and model name. "
                "Check AI Description Settings (CLI: LLM_BASE_URL and LLM_MODEL)."
            )
        requires_confirmation = destination_requires_confirmation(url)
        if requires_confirmation and not key:
            raise DescribeError("The selected hosted endpoint needs an API key.")
        return ProviderConfig(preset, key, url, model)
    raise DescribeError("Unknown description provider. Open AI Description Settings.")


def destination_requires_confirmation(url: str) -> bool:
    """Validate the endpoint; only literal loopback destinations are local."""
    try:
        parsed = urlsplit(url)
        if (
            any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid endpoint")
        # Accessing port validates its numeric range and syntax.
        _ = parsed.port
        local = parsed.hostname.lower() in ("localhost", "127.0.0.1", "::1")
        if not local and parsed.scheme != "https":
            raise ValueError("hosted endpoint requires TLS")
    except ValueError as exc:
        raise DescribeError(
            "Use an HTTPS description endpoint without credentials, query parameters "
            "or fragments. HTTP is allowed only for localhost, 127.0.0.1 or ::1."
        ) from exc
    return not local


class _NoDescriptionRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise DescribeError(
            "The description service requested a redirect. Check its endpoint in "
            "AI Description Settings; no redirected request was sent."
        )


def _description_opener(url: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_NoDescriptionRedirects()]
    if not destination_requires_confirmation(url):
        # A workstation proxy must never receive a local transcript or model probe.
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


# ── LLM description generation ───────────────────────────────────────────────


def _http_post(url: str, headers: dict[str, str], body: dict) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _description_opener(url).open(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        raise DescribeError(
            f"Description service returned HTTP {exc.code}. Check the selected "
            "provider, key and model in AI Description Settings."
        ) from exc
    except TimeoutError as exc:
        raise DescribeError(
            "Description request timed out. Try the selected provider again."
        ) from exc
    except OSError as exc:
        raise DescribeError(
            "Could not reach the selected description service. Check that it is available "
            "and try again. GazeCut did not switch providers."
        ) from exc
    except ValueError as exc:
        raise DescribeError("The description service returned an unreadable response.") from exc


def generate_description(
    transcript: str,
    provider: ProviderConfig,
    *,
    confirmed_destination: str | None = None,
) -> str:
    """Retain the description-only API for existing callers."""
    return generate_publishing_text(
        transcript, provider, confirmed_destination=confirmed_destination
    ).description


def generate_publishing_text(
    transcript: str,
    provider: ProviderConfig,
    *,
    confirmed_destination: str | None = None,
    context: str = "",
    segments: tuple[dict, ...] = (),
    duration_seconds: float = 0.0,
    research_topic: str | None = None,
    complete_package: bool = False,
    progress: Callable[[str], None] | None = None,
    cancel: threading.Event | None = None,
) -> PublishingText:
    """Send only to the selected endpoint, after consent for non-loopback text."""
    if (
        destination_requires_confirmation(provider.base_url)
        and confirmed_destination != provider.base_url
    ):
        raise DescribeError("Please confirm the selected destination before sending text.")
    if provider.name == "ollama" and not provider.model:
        raise DescribeError(
            "Choose an installed Ollama chat model in AI Description Settings first. "
            "GazeCut no longer selects an arbitrary installed model. Your transcript is kept."
        )
    validate_publishing_context(context)
    from gazecut.publishing_package import source_data, timed_speech
    from gazecut.publishing_research import ResearchError, research_video_styles
    from gazecut.subscriptions import (
        SUBSCRIPTION_ROUTES,
        SubscriptionError,
        generate_subscription_text,
    )

    if (
        provider.name in SUBSCRIPTION_ROUTES
        and provider.base_url != SUBSCRIPTION_ROUTES[provider.name][2]
    ):
        raise DescribeError("The subscription destination does not match the selected account.")
    speech = timed_speech(segments, duration_seconds)
    bundle = None
    if research_topic is not None:
        try:
            bundle = research_video_styles(
                provider.name, provider.model, research_topic, cancel=cancel, progress=progress
            )
        except (ResearchError, SubscriptionError) as exc:
            raise DescribeError(str(exc)) from None
    if cancel is not None and cancel.is_set():
        raise DescribeError("Publishing cancelled. Your earlier draft is kept.")
    user_message = source_data(
        transcript,
        context,
        speech,
        duration_seconds,
        [video.style_example() for video in bundle.videos] if bundle else (),
    )
    if progress:
        progress("Writing your description, important points, chapters and titles…")
    supported_source = transcript + "\n" + context

    if provider.name in SUBSCRIPTION_ROUTES:
        if provider.base_url != SUBSCRIPTION_ROUTES[provider.name][2]:
            raise DescribeError("The subscription destination does not match the selected account.")
        try:
            text = generate_subscription_text(
                provider.name,
                provider.model,
                _DESCRIPTION_SYSTEM,
                user_message,
                **({"cancel": cancel} if cancel is not None else {}),
            )
        except (SubscriptionError, OSError) as exc:
            message = (
                str(exc)
                if isinstance(exc, SubscriptionError)
                else ("The subscription component could not start. Your review is kept.")
            )
            raise DescribeError(message) from None
        return _prepare_publishing_response(
            text, supported_source, speech, duration_seconds, complete_package, bundle
        )

    if provider.name == "anthropic":
        headers = {
            "Content-Type": "application/json",
            "x-api-key": provider.api_key,
            "anthropic-version": "2023-06-01",
        }
        body: dict = {
            "model": provider.model,
            "max_tokens": 4096,
            "system": _DESCRIPTION_SYSTEM,
            "messages": [{"role": "user", "content": user_message}],
        }
        response = _http_post(provider.base_url, headers, body)
        return _prepare_publishing_response(
            _description_text(response, anthropic=True),
            supported_source,
            speech,
            duration_seconds,
            complete_package,
            bundle,
        )

    # OpenAI-compatible: openai, openrouter, generic
    headers = {"Content-Type": "application/json"}
    if provider.api_key:
        headers["Authorization"] = f"Bearer {provider.api_key}"
    if provider.name == "openrouter":
        headers["HTTP-Referer"] = "https://gazecut.com"
        headers["X-Title"] = "GazeCut"
    body = {
        "model": provider.model,
        "messages": [
            {"role": "system", "content": _DESCRIPTION_SYSTEM},
            {"role": "user", "content": user_message},
        ],
        "max_tokens": 4096,
    }
    response = _http_post(provider.base_url, headers, body)
    return _prepare_publishing_response(
        _description_text(response),
        supported_source,
        speech,
        duration_seconds,
        complete_package,
        bundle,
    )


def _prepare_publishing_response(
    text: str,
    supported_source: str,
    speech: tuple[TimedSpeech, ...],
    duration: float,
    complete: bool,
    bundle: ResearchBundle | None,
) -> PublishingText:
    from gazecut.publishing_package import PROMPT_VERSION, PublishingPackageError, compose_package

    publishing = _parse_publishing_text(text)
    structured = text.strip()
    if structured.startswith("```"):
        structured = structured.split("\n", 1)[-1].removesuffix("```").strip()
    try:
        payload = json.loads(structured)
    except (ValueError, RecursionError):
        payload = {}
    rich = isinstance(payload, dict) and any(
        key in payload for key in ("key_points", "chapters", "hashtags", "style_notes")
    )
    if complete and not rich:
        raise DescribeError(
            "The selected AI returned a basic description instead of the complete publishing "
            "package. Retry; your earlier draft is kept."
        )
    if rich:
        try:
            description, chapters, notes = compose_package(payload, speech, duration)
        except PublishingPackageError as exc:
            raise DescribeError(str(exc)) from None
        publishing = publishing._replace(
            description=description,
            chapters=chapters,
            chapter_notice=(
                "Topic chapters use recorded speech boundaries and meet timing rules. "
                "Check the topic changes against your video before publishing."
                if chapters
                else "No qualifying topic chapters returned. Timing may be unavailable "
                "or the video may have too few distinct topics. You can add chapters manually."
            ),
            research_sources=tuple(video.source_record() for video in bundle.videos)
            if bundle
            else (),
            research_notice=bundle.notice if bundle else "Drafted without public-video research.",
            style_notes=notes,
            prompt_version=PROMPT_VERSION,
        )
    return _check_publishing_dates(publishing, supported_source)


def validate_publishing_context(context: str) -> None:
    if (
        not isinstance(context, str)
        or len(context) > 4000
        or any(not char.isprintable() and char not in "\n\t" for char in context)
    ):
        raise DescribeError("Use up to 4,000 plain-text characters for reviewed context.")


def publishing_source_hash(transcript: str, context: str) -> str:
    source = json.dumps([transcript, context], ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(source).hexdigest()


def publishing_draft_notice(result: DescribeResult) -> str:
    if not result.description.strip() and not result.titles:
        return ""
    if not result.description_source_hash:
        return (
            "Description and titles need review. Their source inputs were not saved. "
            "Check them against the transcript and context before publishing."
        )
    if result.description_source_hash != publishing_source_hash(
        result.transcript, result.publishing_context
    ):
        return (
            "Transcript or context changed. The description and titles use earlier inputs. "
            "Generate again, or update them and confirm you have checked them before publishing."
        )
    return ""


def _check_publishing_dates(publishing: PublishingText, transcript: str) -> PublishingText:
    """Catch unsupported calendar months/years, without claiming full fact checking."""
    months = (
        "january jan",
        "february feb",
        "march mar",
        "april apr",
        "june jun",
        "july jul",
        "august aug",
        "september sept sep",
        "october oct",
        "november nov",
        "december dec",
    )

    def dates(text: str) -> set[str]:
        words = set(re.findall(r"\b[a-z]+\b", text.casefold()))
        found = {group.split()[0] for group in months if words.intersection(group.split())} | set(
            re.findall(r"\b(?:19|20)\d{2}\b", text)
        )
        # Lowercase 'may' is usually a modal verb, not a calendar claim.
        if re.search(r"\bMay\b", text):
            found.add("may")
        return found

    supported = dates(transcript)
    if dates(publishing.description) - supported:
        raise DescribeError(
            "The description introduced a month or year absent from the reviewed transcript "
            "and context. Review those inputs, retry, or write your own description."
        )
    titles = tuple(title for title in publishing.titles if not dates(title) - supported)
    notice = publishing.title_notice
    if len(titles) != len(publishing.titles):
        notice = (
            "Removed title suggestions containing a month or year absent from the transcript "
            "and context."
        )
    return publishing._replace(titles=titles, title_notice=notice)


def _parse_publishing_text(text: str) -> PublishingText:
    """Validate optional titles independently; accept legacy description-only text."""
    unavailable = "No usable title suggestions returned. You can write your own title."
    structured = text.strip()
    if structured.startswith("```json\n") and structured.endswith("\n```"):
        structured = structured[8:-4].strip()
    elif structured.startswith("```\n") and structured.endswith("\n```"):
        structured = structured[4:-4].strip()
    try:
        payload = json.loads(structured)
    except (ValueError, RecursionError) as exc:
        if not structured or structured.startswith(("{", "[", '"', "```")):
            raise DescribeError(
                "The selected service returned unreadable publishing text. "
                "You can write your own description and title."
            ) from exc
        return PublishingText(text.strip(), title_notice=unavailable)
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("description"), str)
        or not payload["description"].strip()
    ):
        raise DescribeError("The selected service did not return a usable description.")
    description = payload["description"].strip()
    try:
        description.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise DescribeError("The selected service did not return a usable description.") from exc
    raw_titles = payload.get("titles")
    if not isinstance(raw_titles, list):
        return PublishingText(description, title_notice=unavailable)
    titles: list[str] = []
    seen: set[str] = set()
    for candidate in raw_titles:
        if not isinstance(candidate, str):
            continue
        title = candidate.strip()
        if (
            not 1 <= len(title) <= 100
            or not title.isprintable()
            or "<" in title
            or ">" in title
            or title.casefold() in seen
        ):
            continue
        seen.add(title.casefold())
        titles.append(title)
        if len(titles) == 3:
            break
    return PublishingText(description, tuple(titles), "" if titles else unavailable)


def _description_text(response: dict, *, anthropic: bool = False) -> str:
    try:
        text = (
            response["content"][0]["text"]
            if anthropic
            else response["choices"][0]["message"]["content"]
        )
        if not isinstance(text, str) or not text.strip():
            raise ValueError("missing description")
        return text.strip()
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise DescribeError("The selected service did not return a usable description.") from exc


# ── Top-level orchestrator ───────────────────────────────────────────────────


def run_describe(
    path: Path | None,
    *,
    latest: bool = False,
    transcription_model: str | Path | None = None,
    force_provider: str | None = None,
    llm_model: str | None = None,
    no_chapters: bool = False,
    chapter_gap: int = 30,
    no_stream: bool = False,
    no_local: bool = False,
    confirmed_destination: str | None = None,
    srt: bool = False,
) -> int:
    from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg

    # Resolve the MP4 to transcribe
    try:
        if latest:
            session_dir = resolve_latest_session()
            mp4 = resolve_mp4(session_dir)
        elif path is None:
            print(
                "gazecut describe: specify a session directory, MP4 file, or --latest",
                file=sys.stderr,
            )
            return 2
        else:
            mp4 = resolve_mp4(path)
    except DescribeError as exc:
        print(f"gazecut describe: {exc}", file=sys.stderr)
        return 2

    # Locate FFmpeg
    try:
        ffmpeg_bins = locate_ffmpeg()
    except FfmpegNotFoundError as exc:
        print(f"gazecut describe: FFmpeg not found - {exc}", file=sys.stderr)
        return 2

    # Extract audio to a temp WAV beside the MP4, delete unconditionally after
    wav_fd, wav_str = tempfile.mkstemp(suffix=".wav", dir=mp4.parent)
    wav_path = Path(wav_str)
    os.close(wav_fd)
    try:
        print(f"Extracting audio from {mp4.name}…", file=sys.stderr)
        try:
            extract_audio_wav(ffmpeg_bins.ffmpeg, mp4, wav_path)
        except DescribeError as exc:
            print(f"gazecut describe: {exc}", file=sys.stderr)
            return 1

        try:
            transcript, segments = transcribe_wav_with_segments(
                wav_path, transcription_model, stream=not no_stream
            )
        except DescribeError as exc:
            print(f"gazecut describe: {exc}", file=sys.stderr)
            return 1
    finally:
        wav_path.unlink(missing_ok=True)

    _divider("TRANSCRIPT")
    print(transcript)

    caption_status = 0
    if srt:
        caption_result = prepare_captions(mp4, segments, ffmpeg_bins.ffprobe)
        notice = caption_result.notice
        caption_status = int(caption_result.failed)
        if caption_result.text:
            try:
                saved_path = save_srt(mp4, caption_result.text)
                notice = f"Captions saved: {saved_path}. Review words and timing before use."
            except DescribeError as exc:
                notice, caption_status = str(exc), 1
        print(notice, file=sys.stderr)

    if not no_chapters:
        chapter_result = prepare_chapters(
            mp4, segments, ffmpeg_bins.ffprobe, min_gap_seconds=chapter_gap
        )
        print(chapter_result.notice, file=sys.stderr)
        if chapter_result.text:
            _divider("TIMESTAMPED EXCERPTS (REWRITE AS TOPIC CHAPTERS)")
            print(chapter_result.text)

    # Generate description if any LLM key is available
    from gazecut.credentials import CredentialStoreError
    from gazecut.settings import load_settings as _load_settings
    from gazecut.settings import resolve_llm_settings

    try:
        _saved = _load_settings().settings
    except Exception:
        print(
            "Could not read AI settings. Transcript retained; no description request sent.",
            file=sys.stderr,
        )
        return 1
    try:
        if force_provider is None:
            _saved = resolve_llm_settings(_saved)
        provider = detect_provider(
            force_provider, llm_model, no_local=no_local, saved_settings=_saved
        )
    except (DescribeError, CredentialStoreError) as exc:
        print(f"\ngazecut describe: {exc}", file=sys.stderr)
        return 1

    if provider is None:
        print("Transcript only. No description request sent.", file=sys.stderr)
        return caption_status

    try:
        if destination_requires_confirmation(provider.base_url):
            print(
                f"\nSend transcript text to {provider.name}?\n"
                f"Destination: {provider.base_url}\nModel: {provider.model}\n"
                "The service receives your transcript and description instructions, "
                "not the video or audio. Its data terms and charges apply.",
                file=sys.stderr,
            )
            if confirmed_destination != provider.base_url:
                if confirmed_destination is not None or not sys.stdin.isatty():
                    print(
                        "No text sent. For a deliberate noninteractive transfer, pass "
                        "--confirm-destination with this exact URL. Transcript retained.",
                        file=sys.stderr,
                    )
                    return caption_status
                print(
                    "Send this transcript? Type yes [default: no]: ",
                    file=sys.stderr,
                    end="",
                    flush=True,
                )
                if sys.stdin.readline().strip().lower() != "yes":
                    print("Transcript retained. No text sent.", file=sys.stderr)
                    return caption_status
                confirmed_destination = provider.base_url
        print(f"\nGenerating description via {provider.name}…", file=sys.stderr)
        publishing = generate_publishing_text(
            transcript, provider, confirmed_destination=confirmed_destination
        )
    except DescribeError as exc:
        print(f"gazecut describe: {exc} Transcript retained above.", file=sys.stderr)
        return 1

    _divider("YOUTUBE DESCRIPTION")
    print(publishing.description)
    if publishing.titles:
        _divider("TITLE SUGGESTIONS (REVIEW BEFORE USE)")
        print("\n".join(publishing.titles))
    elif publishing.title_notice:
        print(publishing.title_notice, file=sys.stderr)
    return caption_status


def _divider(label: str) -> None:
    pad = "─" * max(0, 68 - len(label) - 2)
    print(f"\n── {label} {pad}\n")


def publishing_duration(mp4_path: Path, ffprobe: Path) -> float:
    try:
        info = probe_media(ffprobe, mp4_path)
        if (
            info.has_video
            and info.has_audio
            and info.audio_start_time_seconds == 0
            and math.isfinite(info.duration_seconds)
            and info.duration_seconds > 0
        ):
            return info.duration_seconds
    except (MediaProbeError, OSError):
        pass
    return 0.0


def describe_video(
    mp4_path: Path,
    *,
    transcription_model: str | Path | None = None,
    chapter_gap: int = 30,
    provider: ProviderConfig | None = None,
    confirmed_destination: str | None = None,
    description_notice: str = "",
    progress: Callable[[str], None] | None = None,
    speech_options: TranscriptionOptions | None = None,
) -> DescribeResult:
    """Run the describe pipeline silently and return structured results.

    Provider selection/consent belongs to the caller. None means transcript only.
    Raises DescribeError for transcription failure; optional description or save
    errors return the generated text with an actionable notice.
    """
    from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg

    def _progress(msg: str) -> None:
        if progress is not None:
            progress(msg)

    try:
        ffmpeg_bins = locate_ffmpeg()
    except FfmpegNotFoundError as exc:
        raise DescribeError(f"FFmpeg not found - {exc}") from exc

    wav_fd, wav_str = tempfile.mkstemp(suffix=".wav", dir=mp4_path.parent)
    wav_path = Path(wav_str)
    os.close(wav_fd)
    try:
        _progress("Extracting audio…")
        extract_audio_wav(ffmpeg_bins.ffmpeg, mp4_path, wav_path)
        _progress("Checking local transcription…")
        transcript, segments = transcribe_wav_with_segments(
            wav_path,
            transcription_model,
            stream=False,
            progress=_progress,
            **({"options": speech_options} if speech_options is not None else {}),
        )
    finally:
        wav_path.unlink(missing_ok=True)

    caption_result = prepare_captions(mp4_path, segments, ffmpeg_bins.ffprobe)
    chapter_result = prepare_chapters(
        mp4_path, segments, ffmpeg_bins.ffprobe, min_gap_seconds=chapter_gap
    )
    publishing = PublishingText("")
    if provider is not None:
        _progress(f"Generating description via {provider.name}…")
        try:
            publishing = generate_publishing_text(
                transcript, provider, confirmed_destination=confirmed_destination
            )
        except DescribeError as exc:
            description_notice = f"{exc} Your transcript is available below."
    result = DescribeResult(
        transcript,
        chapter_result.text,
        publishing.description,
        provider.name if provider else None,
        description_notice,
        captions=caption_result.text,
        caption_notice=caption_result.notice,
        video_path=mp4_path,
        titles=publishing.titles,
        title_notice=publishing.title_notice,
        chapter_notice=chapter_result.notice,
        segments=tuple(segments),
        video_duration_seconds=publishing_duration(mp4_path, ffmpeg_bins.ffprobe),
        transcription_model=(
            f"Whisper model file: {Path(transcription_model).name}"
            if transcription_model not in (None, "", WHISPER_DEFAULT_MODEL)
            else DescribeResult._field_defaults["transcription_model"]
        ),
        description_model=provider.model if provider else "",
        description_source_hash=publishing_source_hash(transcript, "") if provider else "",
        transcription_language=(speech_options.language or "auto") if speech_options else "auto",
        transcription_vocabulary=speech_options.vocabulary if speech_options else "",
    )
    if (
        speech_options
        and speech_options.language
        and transcription_model in (None, "", WHISPER_DEFAULT_MODEL)
    ):
        result = result._replace(transcription_model="Whisper base (included)")

    try:
        if not result.description and mp4_path.with_name(mp4_path.stem + "_describe.txt").exists():
            return result._replace(
                save_notice="New text was not saved. The earlier text file was kept. "
                "Use Copy All to save this text separately."
            )
        _save_describe_txt(mp4_path, result)
    except OSError as exc:
        return result._replace(
            save_notice=f"Text was not saved. {_text_save_action(exc)} "
            "Any earlier text file was kept. Use Copy All to save this text separately."
        )
    return result._replace(save_notice="Text saved beside your video.")


def _fmt_divider(label: str) -> str:
    pad = "─" * max(0, 68 - len(label) - 2)
    return f"── {label} {pad}"


def _save_describe_txt(mp4_path: Path, result: DescribeResult) -> None:
    out_path = mp4_path.with_name(mp4_path.stem + "_describe.txt")
    parts: list[str] = [
        _fmt_divider("TRANSCRIPT"),
        "",
        result.transcript,
    ]
    if result.publishing_context:
        parts += ["", _fmt_divider("REVIEWED CONTEXT"), "", result.publishing_context]
    draft_notice = publishing_draft_notice(result)
    if draft_notice:
        parts += ["", _fmt_divider("PUBLISHING DRAFT REVIEW"), "", draft_notice]
    if result.chapters:
        parts += [
            "",
            _fmt_divider(
                "TOPIC CHAPTERS"
                if result.chapter_kind == "topics"
                else "TIMESTAMPED EXCERPTS (REWRITE AS TOPIC CHAPTERS)"
            ),
            "",
            result.chapters,
        ]
    if result.chapter_notice:
        parts += ["", _fmt_divider("CHAPTER REVIEW"), "", result.chapter_notice]
    if result.description:
        parts += ["", _fmt_divider("YOUTUBE DESCRIPTION"), "", result.description]
    if result.titles:
        parts += ["", _fmt_divider("TITLE SUGGESTIONS (REVIEW BEFORE USE)"), "", *result.titles]
    if result.research_notice or result.research_sources:
        parts += ["", _fmt_divider("DESCRIPTION STYLE RESEARCH"), "", result.research_notice]
        for source in result.research_sources:
            parts += [f"{source['title']} ({source['views']:,} views): {source['url']}"]
    if result.style_notes:
        parts += ["", _fmt_divider("DESCRIPTION STRUCTURE"), "", result.style_notes]
    if result.caption_notice:
        parts += ["", _fmt_divider("CAPTION REVIEW"), "", result.caption_notice]
    parts += ["", _fmt_divider("MODELS"), "", result.transcription_model]
    parts += [f"Speech language: {result.transcription_language}"]
    if result.transcription_vocabulary:
        parts += ["Speech spelling hints: " + result.transcription_vocabulary]
    if result.description_model:
        parts += [f"Description: {result.provider_name} / {result.description_model}"]
    write_private_application_text(out_path, "\n".join(parts) + "\n")
