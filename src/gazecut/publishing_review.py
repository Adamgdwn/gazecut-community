"""Private, resumable publishing review beside the finished video.

The timed speech stays available for diagnosis. Free prose edits never guess new
caption alignment. Credentials and provider endpoints are never persisted here.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from gazecut.application_directories import write_private_application_text
from gazecut.describe import (
    DescribeError,
    DescribeResult,
    TranscriptionOptions,
    _save_describe_txt,
    _text_save_action,
    describe_video,
    validate_publishing_context,
)
from gazecut.publishing_research import validate_saved_sources


def _review_path(video: Path) -> Path:
    return video.with_name(video.stem + "_publishing_review.json")


def _source_stamp(video: Path) -> dict[str, int]:
    stat = video.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _signature(video: Path) -> tuple[int, int]:
    stamp = _source_stamp(video)
    return stamp["size"], stamp["mtime_ns"]


def load_review(video: Path) -> DescribeResult | None:
    path = _review_path(video)
    if not path.exists():
        return None
    try:
        if path.stat().st_size > 20_000_000:
            raise ValueError("review too large")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["version"] != 1 or payload["source"] != _source_stamp(video):
            raise ValueError("review does not match video")
        data = payload["result"]
        allowed = set(DescribeResult._fields) - {"video_path"}
        optional = {
            "publishing_context",
            "description_source_hash",
            "transcription_language",
            "transcription_vocabulary",
            "video_duration_seconds",
            "chapter_kind",
            "research_sources",
            "research_topic",
            "research_notice",
            "style_notes",
            "publishing_prompt_version",
        }
        if (
            not isinstance(data, dict)
            or not set(data) <= allowed
            or not allowed - optional <= set(data)
        ):
            raise ValueError("invalid review fields")
        for key in optional:
            data.setdefault(key, DescribeResult._field_defaults[key])
        for key, value in data.items():
            if key not in (
                "segments",
                "titles",
                "provider_name",
                "source_signature",
                "video_duration_seconds",
                "research_sources",
            ) and not isinstance(value, str):
                raise ValueError("invalid text")
        if data["provider_name"] is not None and not isinstance(data["provider_name"], str):
            raise ValueError("invalid provider")
        if not isinstance(data["titles"], list) or any(
            not isinstance(title, str) for title in data["titles"]
        ):
            raise ValueError("invalid titles")
        if not isinstance(data["segments"], list) or any(
            not isinstance(segment, dict) for segment in data["segments"]
        ):
            raise ValueError("invalid segments")
        data["titles"] = tuple(data["titles"])
        data["segments"] = tuple(data["segments"])
        data["research_sources"] = validate_saved_sources(data["research_sources"])
        _validate_package_metadata(data)
        signature = data["source_signature"]
        if (
            not isinstance(signature, list)
            or len(signature) != 2
            or any(type(value) is not int for value in signature)
            or tuple(signature) != _signature(video)
        ):
            raise ValueError("invalid source signature")
        data["source_signature"] = tuple(signature)
        validate_publishing_context(data["publishing_context"])
        TranscriptionOptions(
            None if data["transcription_language"] == "auto" else data["transcription_language"],
            data["transcription_vocabulary"],
        )
        if data["description_source_hash"] and not re.fullmatch(
            r"[a-f0-9]{64}", data["description_source_hash"]
        ):
            raise ValueError("invalid publishing source hash")
        return DescribeResult(**data, video_path=video)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, DescribeError) as exc:
        raise DescribeError(
            "The saved publishing review cannot be opened or does not match this video. "
            "Keep it for recovery, then move or rename its _publishing_review.json file "
            "to transcribe again. Your video and earlier text are unchanged."
        ) from exc


def save_review(result: DescribeResult, *, export_text: bool = True) -> DescribeResult:
    """Atomically save review first, then its human-readable export when requested."""
    if result.video_path is None:
        raise DescribeError("Choose a saved video before saving a publishing review.")
    validate_publishing_context(result.publishing_context)
    try:
        _validate_package_metadata(result._asdict())
        validate_saved_sources(result.research_sources)
    except ValueError as exc:
        raise DescribeError("The publishing metadata is invalid. Review was not saved.") from exc
    try:
        signature = _signature(result.video_path)
        if result.source_signature and result.source_signature != signature:
            raise DescribeError(
                "The video changed during review. Edits were not saved to a different video. "
                "Use Copy All to keep your work, then reopen the correct video."
            )
        result = result._replace(source_signature=signature)
        data = result._asdict()
        data.pop("video_path")
        payload = {"version": 1, "source": _source_stamp(result.video_path), "result": data}
        write_private_application_text(
            _review_path(result.video_path),
            json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n",
        )
    except (OSError, ValueError, TypeError) as exc:
        action = _text_save_action(exc) if isinstance(exc, OSError) else "Check transcription data."
        raise DescribeError(
            f"Review was not saved. {action} Use Copy All to keep your edits."
        ) from exc
    if export_text:
        try:
            _save_describe_txt(result.video_path, result)
        except OSError as exc:
            raise DescribeError(
                f"Review saved, but the text export was not saved. {_text_save_action(exc)} "
                "Use Copy All or retry Save review."
            ) from exc
    return result._replace(
        save_notice="Review saved beside your video. Reopen to continue editing."
    )


def _validate_package_metadata(data: dict) -> None:
    duration = data["video_duration_seconds"]
    if type(duration) not in (float, int) or not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid duration")
    if data["chapter_kind"] not in ("excerpts", "topics", "none"):
        raise ValueError("invalid chapter kind")
    for field, limit in (
        ("research_topic", 200),
        ("research_notice", 1500),
        ("style_notes", 1500),
        ("publishing_prompt_version", 100),
    ):
        value = data[field]
        if (
            not isinstance(value, str)
            or len(value) > limit
            or any(not c.isprintable() and c != "\n" for c in value)
        ):
            raise ValueError("invalid publishing metadata")


def open_review(
    video: Path, *, progress=None, speech_options: TranscriptionOptions | None = None
) -> DescribeResult:
    """Resume without retranscription or any provider request."""
    saved = load_review(video)
    if saved is not None:
        return saved._replace(save_notice="Saved review reopened. No transcription or text sent.")
    signature = _signature(video)
    kwargs = {"speech_options": speech_options} if speech_options is not None else {}
    result = describe_video(video, provider=None, progress=progress, **kwargs)._replace(
        source_signature=signature
    )
    try:
        # Preserve any pre-existing description export until an explicit Save review.
        return save_review(result, export_text=False)
    except DescribeError as exc:
        return result._replace(save_notice=str(exc))
