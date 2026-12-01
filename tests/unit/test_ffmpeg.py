from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from gazecut.media.ffmpeg import (
    REQUIRED_FILTERS,
    CommandResult,
    FfmpegExecutables,
    FfmpegNotFoundError,
    locate_ffmpeg,
    parse_capabilities,
    probe_ffmpeg,
    run_command,
)
from gazecut.media.windows_media import WindowsMediaBackend, parse_directshow_devices

DEVICES_OUTPUT = """
Devices:
 D  dshow           DirectShow capture
 DE video4linux2,v4l2 Video4Linux2 capture
 .E matroska        Matroska
"""
FILTERS_OUTPUT = "\n".join(
    f" T.. {filter_name:<16} V->V       required test filter"
    for filter_name in sorted(REQUIRED_FILTERS)
)
CURRENT_FILTERS_OUTPUT = "\n".join(
    f" .. {filter_name:<16} V->V       required current-format test filter"
    for filter_name in sorted(REQUIRED_FILTERS)
)
ENCODERS_OUTPUT = """
Encoders:
 V....D h264_qsv        Intel Quick Sync Video acceleration
 V..... libx264         H.264 / AVC
 V..... libopenh264      OpenH264 H.264 / AVC
 A....D aac             AAC
"""
PROTOCOLS_OUTPUT = """
Supported file protocols:
Input:
  file
  srt
Output:
  file
  srt
"""
DIRECTSHOW_OUTPUT = """
[dshow @ 000001] "USB Camera" (video)
[dshow @ 000001]   Alternative name "@device_pnp_camera_a"
[dshow @ 000001] "USB Camera" (video)
[dshow @ 000001]   Alternative name "@device_pnp_camera_b"
[dshow @ 000001] "USB Microphone" (audio)
[dshow @ 000001]   Alternative name "@device_cm_microphone"
"""
CURRENT_DIRECTSHOW_OUTPUT = DIRECTSHOW_OUTPUT.replace("[dshow @", "[in#0 @")


def test_run_command_decodes_non_ascii_ffmpeg_output_as_utf8(monkeypatch) -> None:
    endpoint_label = "Integrated Microphone\N{REGISTERED SIGN}"
    directshow_output = f'[dshow @ fixture] "{endpoint_label}" (audio)'
    captured: dict[str, object] = {}

    def run(arguments, **kwargs):
        captured["arguments"] = arguments
        captured["kwargs"] = kwargs
        return CommandResult(1, "", directshow_output)

    monkeypatch.setattr("gazecut.media.ffmpeg.subprocess.run", run)

    result = run_command(("ffmpeg.exe", "-list_devices", "true"), 5)
    devices = parse_directshow_devices(result.combined_output)

    assert devices[0].display_label == endpoint_label
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["errors"] == "replace"


def test_locate_ffmpeg_prefers_explicit_paired_directory(tmp_path: Path) -> None:
    explicit_directory = tmp_path / "media-tools"
    explicit_directory.mkdir()
    (explicit_directory / "ffmpeg.exe").touch()
    (explicit_directory / "ffprobe.exe").touch()

    executables = locate_ffmpeg(
        explicit_directory,
        environment={"PATH": ""},
        repository_root=tmp_path / "repository",
    )

    assert executables.source == "command line"
    assert executables.ffmpeg == (explicit_directory / "ffmpeg.exe").resolve()
    assert executables.ffprobe == (explicit_directory / "ffprobe.exe").resolve()


def test_locate_ffmpeg_rejects_unpaired_executable(tmp_path: Path) -> None:
    explicit_directory = tmp_path / "media-tools"
    explicit_directory.mkdir()
    (explicit_directory / "ffmpeg.exe").touch()

    with pytest.raises(FfmpegNotFoundError, match="matching FFmpeg and FFprobe pair"):
        locate_ffmpeg(
            explicit_directory,
            environment={"PATH": ""},
            repository_root=tmp_path / "repository",
        )


def test_parse_capabilities_orders_available_encoders_without_selecting_one() -> None:
    report = parse_capabilities(
        DEVICES_OUTPUT,
        FILTERS_OUTPUT,
        ENCODERS_OUTPUT,
        PROTOCOLS_OUTPUT,
    )

    assert not report.ready
    assert report.dshow_available
    assert {"dshow", "v4l2", "video4linux2"} <= set(report.available_input_formats)
    assert report.missing_filters == ()
    assert report.selected_h264_encoder is None
    assert report.available_h264_encoders == ("h264_qsv", "libx264", "libopenh264")
    assert report.tested_h264_encoders == ()
    assert report.aac_available
    assert report.srt_available
    assert "srt" in report.available_input_protocols
    assert "srt" in report.available_output_protocols


@pytest.mark.parametrize(
    "protocols_output",
    (
        "Supported file protocols:\nInput:\n  srt\nOutput:\n  file",
        "Supported file protocols:\nInput:\n  file\nOutput:\n  srt",
        "",
    ),
)
def test_parse_capabilities_requires_srt_in_both_protocol_directions(
    protocols_output: str,
) -> None:
    report = parse_capabilities(
        DEVICES_OUTPUT,
        FILTERS_OUTPUT,
        ENCODERS_OUTPUT,
        protocols_output,
    )

    assert not report.srt_available


def test_parse_capabilities_accepts_current_two_character_filter_flags() -> None:
    report = parse_capabilities(DEVICES_OUTPUT, CURRENT_FILTERS_OUTPUT, ENCODERS_OUTPUT)

    assert report.missing_filters == ()
    assert report.available_filters == tuple(sorted(REQUIRED_FILTERS))


def test_parse_capabilities_explains_every_missing_requirement() -> None:
    report = parse_capabilities("", " ... scale V->V", "")

    assert not report.ready
    assert "FFmpeg does not expose the DirectShow" in report.problems[0]
    assert any("Missing required filters" in problem for problem in report.problems)
    assert any("No supported H.264 encoder" in problem for problem in report.problems)
    assert any("AAC audio encoder" in problem for problem in report.problems)


@pytest.mark.parametrize("output", [DIRECTSHOW_OUTPUT, CURRENT_DIRECTSHOW_OUTPUT])
def test_parse_directshow_devices_retains_stable_identity_and_duplicate_index(
    output: str,
) -> None:
    devices = parse_directshow_devices(output)

    assert [(device.kind, device.friendly_name) for device in devices] == [
        ("video", "USB Camera"),
        ("video", "USB Camera"),
        ("audio", "USB Microphone"),
    ]
    assert [device.duplicate_index for device in devices] == [0, 1, 0]
    assert [device.stable_id for device in devices] == [
        "@device_pnp_camera_a",
        "@device_pnp_camera_b",
        "@device_cm_microphone",
    ]
    fallback_devices = parse_directshow_devices(
        '[dshow @ fixture] "Repeated Camera" (video)\n[dshow @ fixture] "Repeated Camera" (video)'
    )
    assert [device.stable_id for device in fallback_devices] == [
        "video:Repeated Camera:0",
        "video:Repeated Camera:1",
    ]


def test_probe_accepts_expected_nonzero_directshow_listing_exit() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        command = tuple(arguments)
        calls.append(command)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in command:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in command:
            return CommandResult(0, "", "")
        if "-list_devices" in command:
            return CommandResult(1, "", DIRECTSHOW_OUTPUT)
        raise AssertionError(f"Unexpected command: {command}")

    report = WindowsMediaBackend().capability_diagnostic(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        include_devices=True,
        runner=fake_runner,
    )

    assert report.ready
    assert report.problems == ()
    assert report.selected_h264_encoder == "h264_qsv"
    assert report.ffmpeg.capabilities.tested_h264_encoders == ("h264_qsv",)
    assert report.ffmpeg.capabilities.h264_encoder_test_failures == ()
    assert len(report.devices) == 3
    assert any("-list_devices" in call for call in calls)
    assert report.to_dict()["ready"] is True
    assert "USB Camera" not in repr(report.to_dict())


def test_probe_surfaces_command_failure() -> None:
    def failing_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        if "-version" in arguments:
            return CommandResult(0, "version test", "")
        return CommandResult(9, "", "synthetic failure")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=failing_runner,
    )

    assert not report.ready
    assert any("exit code 9" in error for error in report.errors)
    assert any("synthetic failure" in error for error in report.errors)


def test_probe_can_ready_synthetic_media_without_directshow() -> None:
    def synthetic_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        if "-version" in arguments:
            executable = Path(arguments[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in arguments:
            return CommandResult(0, "Devices:\n D  lavfi synthetic input", "")
        if "-filters" in arguments:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in arguments:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in arguments:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in arguments:
            return CommandResult(0, "", "")
        raise AssertionError(f"Unexpected command: {arguments}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test"),
        runner=synthetic_runner,
    )

    assert not report.ready
    assert report.synthetic_ready
    assert report.synthetic_problems == ()


def test_probe_rejects_mismatched_ffmpeg_and_ffprobe_versions() -> None:
    def mismatched_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        executable = Path(arguments[0]).stem
        if "-version" in arguments:
            version = "7.1" if executable == "ffmpeg" else "6.0"
            return CommandResult(0, f"{executable} version {version}", "")
        if "-devices" in arguments:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in arguments:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in arguments:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in arguments:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in arguments:
            return CommandResult(0, "", "")
        raise AssertionError(f"Unexpected command: {arguments}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=mismatched_runner,
    )

    assert not report.ready
    assert "FFmpeg and FFprobe versions do not match: 7.1 != 6.0." in report.errors


def test_optional_protocol_probe_failure_does_not_block_existing_readiness() -> None:
    def protocol_failure_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        command = tuple(arguments)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in command:
            return CommandResult(9, PROTOCOLS_OUTPUT, "protocol listing unavailable")
        if "lavfi" in command:
            return CommandResult(0, "", "")
        raise AssertionError(f"Unexpected command: {command}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=protocol_failure_runner,
    )

    assert report.ready
    assert not report.capabilities.srt_available
    assert report.errors == ()
    assert any("optional FFmpeg protocol probe" in warning for warning in report.warnings)


def test_probe_skips_listed_encoder_that_fails_synthetic_test() -> None:
    def encoder_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        command = tuple(arguments)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            listed = ENCODERS_OUTPUT.replace(
                " V....D h264_qsv",
                " V....D h264_nvenc    NVIDIA test encoder\n V....D h264_qsv",
            )
            return CommandResult(0, listed, "")
        if "-protocols" in command:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in command:
            encoder = command[command.index("-c:v") + 1]
            if encoder == "h264_nvenc":
                return CommandResult(1, "", "No capable devices found")
            return CommandResult(0, "", "")
        raise AssertionError(f"Unexpected command: {command}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=encoder_runner,
    )

    assert report.ready
    assert report.capabilities.selected_h264_encoder == "h264_qsv"
    assert report.capabilities.tested_h264_encoders == ("h264_nvenc", "h264_qsv")
    assert report.capabilities.h264_encoder_test_failures == (
        "h264_nvenc: No capable devices found",
    )
    assert report.warnings == ("H.264 encoder test failed: h264_nvenc: No capable devices found",)


def test_probe_uses_openh264_when_lgpl_build_has_no_working_hardware_encoder() -> None:
    def encoder_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        command = tuple(arguments)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            listed = ENCODERS_OUTPUT.replace(" V..... libx264         H.264 / AVC\n", "")
            return CommandResult(0, listed, "")
        if "-protocols" in command:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in command:
            encoder = command[command.index("-c:v") + 1]
            if encoder == "h264_qsv":
                return CommandResult(1, "", "No capable devices found")
            return CommandResult(0, "", "")
        raise AssertionError(f"Unexpected command: {command}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=encoder_runner,
    )

    assert report.ready
    assert report.capabilities.selected_h264_encoder == "libopenh264"
    assert report.capabilities.tested_h264_encoders == ("h264_qsv", "libopenh264")


def test_probe_is_not_ready_when_every_listed_encoder_test_fails() -> None:
    def encoder_runner(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
        del timeout_seconds
        command = tuple(arguments)
        if "-version" in command:
            executable = Path(command[0]).stem
            return CommandResult(0, f"{executable} version test", "")
        if "-devices" in command:
            return CommandResult(0, DEVICES_OUTPUT, "")
        if "-filters" in command:
            return CommandResult(0, FILTERS_OUTPUT, "")
        if "-encoders" in command:
            return CommandResult(0, ENCODERS_OUTPUT, "")
        if "-protocols" in command:
            return CommandResult(0, PROTOCOLS_OUTPUT, "")
        if "lavfi" in command:
            encoder = command[command.index("-c:v") + 1]
            return CommandResult(1, "", f"{encoder} unavailable")
        raise AssertionError(f"Unexpected command: {command}")

    report = probe_ffmpeg(
        FfmpegExecutables(Path("ffmpeg.exe"), Path("ffprobe.exe"), "test"),
        runner=encoder_runner,
    )

    assert not report.ready
    assert report.capabilities.selected_h264_encoder is None
    assert report.capabilities.tested_h264_encoders == (
        "h264_qsv",
        "libx264",
        "libopenh264",
    )
    assert "Every listed H.264 encoder failed" in report.problems[0]
