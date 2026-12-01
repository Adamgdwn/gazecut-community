from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from gazecut import __version__
from gazecut.media.backend import (
    MediaBackendDiagnostic,
    MediaBackendUnavailableError,
    media_backend_for_platform,
)
from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg

EXIT_PREREQUISITE_MISSING = 2
LAUNCHER_SMOKE_ENVIRONMENT = "GAZECUT_LAUNCHER_SMOKE_TEST"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gazecut",
        description="GazeCut local multi-camera desktop application.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--macos-physical-preview",
        action="store_true",
        help="Mac development only: enable camera/microphone setup for local hardware validation",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run the complete local synthetic media check without opening the desktop",
    )
    parser.add_argument(
        "--self-test-report",
        type=Path,
        help="write the self-test JSON result to this file (requires --self-test)",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("demo", help="open an isolated walkthrough with sample cameras")

    doctor = subparsers.add_parser("doctor", help="validate local FFmpeg prerequisites")
    doctor.add_argument(
        "--ffmpeg-dir",
        type=Path,
        help="directory containing a matching ffmpeg/ffprobe executable pair",
    )
    doctor.add_argument(
        "--devices",
        action="store_true",
        help="also enumerate platform media devices without opening or recording them",
    )
    doctor.add_argument("--json", action="store_true", help="emit machine-readable JSON")

    describe = subparsers.add_parser(
        "describe",
        help="transcribe a session and generate a YouTube description",
    )
    describe.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=None,
        help="session directory or MP4 file to transcribe",
    )
    describe.add_argument(
        "--latest",
        action="store_true",
        help="use the most recently rendered GazeCut session",
    )
    describe.add_argument(
        "--model",
        dest="transcription_model",
        default=None,
        metavar="PATH",
        help=(
            "advanced: path to a compatible local transcription model; "
            "omit to use the included offline model"
        ),
    )
    describe.add_argument(
        "--provider",
        dest="force_provider",
        choices=[
            "none",
            "claude_subscription",
            "chatgpt_subscription",
            "openai",
            "anthropic",
            "openrouter",
            "generic",
            "ollama",
        ],
        default=None,
        help=(
            "select a subscription connection, explicit local/API provider, or none "
            "(default: saved choice; otherwise no AI connection)"
        ),
    )
    describe.add_argument(
        "--confirm-destination",
        metavar="URL",
        default=None,
        help=(
            "consent to sending this transcript to the exact selected URL; "
            "otherwise prompts on a terminal"
        ),
    )
    describe.add_argument(
        "--llm-model",
        dest="llm_model",
        default=None,
        metavar="MODEL",
        help="override the LLM model (e.g. gpt-4o, claude-sonnet-5, openai/gpt-4o)",
    )
    describe.add_argument(
        "--srt",
        action="store_true",
        help="save reviewable captions beside the final MP4; keeps existing caption files",
    )
    describe.add_argument(
        "--no-chapters",
        action="store_true",
        help="skip the YouTube chapters block",
    )
    describe.add_argument(
        "--chapter-gap",
        dest="chapter_gap",
        type=int,
        default=30,
        metavar="SECONDS",
        help="minimum seconds between chapter markers (default: 30)",
    )
    describe.add_argument(
        "--no-stream",
        action="store_true",
        help="wait for full transcription before printing (useful when piping output)",
    )
    describe.add_argument(
        "--no-local",
        action="store_true",
        help="skip the Ollama auto-probe (useful if Ollama is running for unrelated work)",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.macos_physical_preview:
        if sys.platform != "darwin" or args.command or args.self_test or args.smoke_test:
            build_parser().error("--macos-physical-preview requires the normal macOS desktop")
        if args.self_test_report is not None:
            build_parser().error("--self-test-report requires --self-test")
        from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

        previous = os.environ.get(PHYSICAL_PREVIEW_ENVIRONMENT)
        os.environ[PHYSICAL_PREVIEW_ENVIRONMENT] = "1"
        try:
            return _launch_desktop()
        finally:
            if previous is None:
                os.environ.pop(PHYSICAL_PREVIEW_ENVIRONMENT, None)
            else:
                os.environ[PHYSICAL_PREVIEW_ENVIRONMENT] = previous
    if args.self_test:
        if args.command is not None or args.smoke_test:
            build_parser().error("--self-test cannot be combined with other commands")
        return _run_self_test(args.self_test_report)
    if args.self_test_report is not None:
        build_parser().error("--self-test-report requires --self-test")
    if args.command is None:
        launcher_smoke_test = os.environ.get(LAUNCHER_SMOKE_ENVIRONMENT) == "1"
        smoke_test = args.smoke_test or launcher_smoke_test
        if smoke_test:
            from gazecut.application_directories import temporary_demonstration_directories

            with temporary_demonstration_directories():
                return _launch_desktop(smoke_test=True)
        return _launch_desktop(smoke_test=False)
    if args.command == "demo":
        from gazecut.demonstration import run_demonstration

        return run_demonstration()
    if args.command == "doctor":
        return _run_doctor(
            ffmpeg_directory=args.ffmpeg_dir,
            include_devices=args.devices,
            json_output=args.json,
        )
    if args.command == "describe":
        return _run_describe(args)
    raise AssertionError(f"Unhandled command: {args.command}")


def _launch_desktop(*, smoke_test: bool = False) -> int:
    from gazecut.desktop import launch_desktop

    return launch_desktop(["gazecut"], smoke_test=smoke_test)


def _run_self_test(report_path: Path | None) -> int:
    from gazecut.runtime_contract import runtime_contract_payload, runtime_contract_sha256
    from gazecut.self_test import SelfTestError, run_self_test

    try:
        result = run_self_test()
    except (OSError, SelfTestError) as exc:
        payload = {"ready": False, "problems": [str(exc)]}
        _emit_json(payload, report_path)
        return EXIT_PREREQUISITE_MISSING
    _emit_json(
        {
            "ready": True,
            "runtime_contract": runtime_contract_payload(),
            "runtime_contract_sha256": runtime_contract_sha256(),
            **result.to_dict(),
        },
        report_path,
    )
    return 0


def _emit_json(payload: dict[str, object], report_path: Path | None) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered, encoding="utf-8")
    if sys.stdout is not None:
        print(rendered, end="")


def _run_doctor(
    *,
    ffmpeg_directory: Path | None,
    include_devices: bool,
    json_output: bool,
) -> int:
    try:
        executables = locate_ffmpeg(ffmpeg_directory)
    except FfmpegNotFoundError as exc:
        problem = str(exc)
        if json_output:
            print(json.dumps({"ready": False, "problems": [problem]}, indent=2))
        else:
            print("GazeCut prerequisite check: NOT READY")
            print(f"- {problem}")
        return EXIT_PREREQUISITE_MISSING

    try:
        backend = media_backend_for_platform()
        report = backend.capability_diagnostic(
            executables,
            include_devices=include_devices,
        )
    except MediaBackendUnavailableError as exc:
        problem = str(exc)
        if json_output:
            print(json.dumps({"ready": False, "problems": [problem]}, indent=2))
        else:
            print("GazeCut prerequisite check: NOT READY")
            print(f"- {problem}")
        return EXIT_PREREQUISITE_MISSING
    if json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_human_report(report)
    return 0 if report.ready else EXIT_PREREQUISITE_MISSING


def _print_human_report(report: MediaBackendDiagnostic) -> None:
    status = "READY" if report.ready else "NOT READY"
    print(f"GazeCut prerequisite check: {status}")
    print(f"- FFmpeg: {report.ffmpeg.executables.ffmpeg} ({report.ffmpeg.ffmpeg_version})")
    print(f"- FFprobe: {report.ffmpeg.executables.ffprobe} ({report.ffmpeg.ffprobe_version})")
    print(f"- Media backend: {report.backend_name}")
    print(f"- H.264 encoder: {report.selected_h264_encoder or 'missing'}")
    video_count = sum(device.kind == "video" for device in report.devices)
    audio_count = sum(device.kind == "audio" for device in report.devices)
    print(f"- Devices enumerated: {video_count} camera(s), {audio_count} microphone(s)")

    for warning in report.warnings:
        print(f"- Warning: {warning}")
    for problem in report.problems:
        print(f"- Problem: {problem}")


def _run_describe(args: argparse.Namespace) -> int:
    from gazecut.describe import run_describe

    return run_describe(
        args.path,
        latest=args.latest,
        transcription_model=args.transcription_model,
        force_provider=args.force_provider,
        llm_model=args.llm_model,
        no_chapters=args.no_chapters,
        chapter_gap=args.chapter_gap,
        no_stream=args.no_stream,
        no_local=args.no_local,
        confirmed_destination=args.confirm_destination,
        srt=args.srt,
    )


if __name__ == "__main__":
    sys.exit(main())
