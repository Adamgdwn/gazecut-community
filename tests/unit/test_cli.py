from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gazecut import cli
from gazecut.media.backend import MediaBackendDiagnostic
from gazecut.media.devices import MediaDevice
from gazecut.media.ffmpeg import (
    REQUIRED_FILTERS,
    CapabilityReport,
    DoctorReport,
    FfmpegExecutables,
    FfmpegNotFoundError,
)
from gazecut.runtime_contract import runtime_contract_payload, runtime_contract_sha256


def test_doctor_json_reports_missing_prerequisite(
    monkeypatch,
    capsys,
) -> None:
    def missing_ffmpeg(*_args, **_kwargs):
        raise FfmpegNotFoundError("Install the paired tools.")

    monkeypatch.setattr(cli, "locate_ffmpeg", missing_ffmpeg)

    exit_code = cli.main(["doctor", "--json"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == cli.EXIT_PREREQUISITE_MISSING
    assert output == {
        "ready": False,
        "problems": ["Install the paired tools."],
    }


def test_doctor_outputs_counts_without_endpoint_identities(monkeypatch, capsys) -> None:
    executables = FfmpegExecutables(Path("ffmpeg"), Path("ffprobe"), "test")
    ffmpeg_report = DoctorReport(
        executables,
        "ffmpeg version test",
        "ffprobe version test",
        CapabilityReport(
            dshow_available=False,
            available_filters=tuple(sorted(REQUIRED_FILTERS)),
            missing_filters=(),
            available_h264_encoders=("libx264",),
            tested_h264_encoders=("libx264",),
            h264_encoder_test_failures=(),
            selected_h264_encoder="libx264",
            aac_available=True,
            available_input_formats=("pulse", "v4l2"),
        ),
        (),
        (),
    )
    diagnostic = MediaBackendDiagnostic(
        "v4l2-pulse",
        ffmpeg_report,
        (
            MediaDevice(
                "video",
                "Private Camera Label",
                "v4l2-pulse",
                "linux:v4l2:private-id",
                "/dev/v4l/by-id/private-selector",
            ),
            MediaDevice(
                "audio",
                "Private Microphone Label",
                "v4l2-pulse",
                "linux:pulse:private-id",
                "private-pulse-selector",
            ),
        ),
    )
    backend = SimpleNamespace(capability_diagnostic=lambda *_args, **_kwargs: diagnostic)
    monkeypatch.setattr(cli, "locate_ffmpeg", lambda *_args, **_kwargs: executables)
    monkeypatch.setattr(cli, "media_backend_for_platform", lambda: backend)

    assert cli.main(["doctor", "--devices", "--json"]) == 0
    json_output = capsys.readouterr().out
    assert json.loads(json_output)["device_counts"] == {"video": 1, "audio": 1}
    assert "Private" not in json_output
    assert "private-" not in json_output

    assert cli.main(["doctor", "--devices"]) == 0
    human_output = capsys.readouterr().out
    assert "1 camera(s), 1 microphone(s)" in human_output
    assert "Private" not in human_output
    assert "private-" not in human_output


def test_default_command_opens_desktop_application(monkeypatch) -> None:
    observed: list[bool] = []

    def fake_desktop(*, smoke_test: bool = False):
        assert not smoke_test
        observed.append(True)
        return 7

    monkeypatch.setattr(cli, "_launch_desktop", fake_desktop)

    assert cli.main([]) == 7
    assert observed == [True]


def test_mac_physical_preview_is_explicit_and_restores_process_opt_in(monkeypatch):
    from gazecut.media.macos_media import PHYSICAL_PREVIEW_ENVIRONMENT

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.delenv(PHYSICAL_PREVIEW_ENVIRONMENT, raising=False)

    def desktop():
        assert os.environ[PHYSICAL_PREVIEW_ENVIRONMENT] == "1"
        raise RuntimeError("fixture launch failure")

    monkeypatch.setattr(cli, "_launch_desktop", desktop)
    with pytest.raises(RuntimeError, match="fixture launch failure"):
        cli.main(["--macos-physical-preview"])
    assert PHYSICAL_PREVIEW_ENVIRONMENT not in os.environ


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_mac_physical_preview_rejects_other_platforms(monkeypatch, platform):
    monkeypatch.setattr(cli.sys, "platform", platform)
    with pytest.raises(SystemExit) as result:
        cli.main(["--macos-physical-preview"])
    assert result.value.code == 2


def test_hidden_smoke_flag_reaches_desktop_launcher(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "_launch_desktop",
        lambda *, smoke_test: 9 if smoke_test else 0,
    )

    assert cli.main(["--smoke-test"]) == 9


def test_launcher_smoke_environment_reaches_desktop_launcher(monkeypatch) -> None:
    monkeypatch.setenv(cli.LAUNCHER_SMOKE_ENVIRONMENT, "1")
    monkeypatch.setattr(
        cli,
        "_launch_desktop",
        lambda *, smoke_test: 9 if smoke_test else 0,
    )

    assert cli.main([]) == 9


@pytest.mark.parametrize("use_environment", [False, True])
def test_smoke_uses_disposable_application_settings(monkeypatch, use_environment) -> None:
    from gazecut.application_directories import resolve_application_directories

    original = resolve_application_directories()
    seen = []

    def launch(*, smoke_test=False):
        assert smoke_test
        directories = resolve_application_directories()
        assert directories.settings != original.settings
        assert not directories.settings.exists()
        seen.append(directories.config)
        return 0

    monkeypatch.setattr(cli, "_launch_desktop", launch)
    if use_environment:
        monkeypatch.setenv(cli.LAUNCHER_SMOKE_ENVIRONMENT, "1")
    assert cli.main([] if use_environment else ["--smoke-test"]) == 0
    assert len(seen) == 1
    assert not seen[0].exists()
    assert resolve_application_directories() == original


def test_self_test_emits_machine_readable_success(monkeypatch, capsys) -> None:
    result = SimpleNamespace(to_dict=lambda: {"sampled_shots": 3})
    monkeypatch.setattr("gazecut.self_test.run_self_test", lambda: result)

    assert cli.main(["--self-test"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ready": True,
        "runtime_contract": runtime_contract_payload(),
        "runtime_contract_sha256": runtime_contract_sha256(),
        "sampled_shots": 3,
    }


def test_runtime_contract_names_current_sync_and_transcription_capabilities() -> None:
    features = runtime_contract_payload()["features"]

    assert "automatic_capture_timeline_synchronization" in features
    assert "offline_transcription" in features
    assert "local_only_recording_and_directing" in features
    assert "guided_clap_synchronization" not in features
    assert "local_only_processing" not in features


def test_self_test_can_write_report_for_windowed_package(monkeypatch, tmp_path) -> None:
    result = SimpleNamespace(to_dict=lambda: {"sampled_shots": 3})
    monkeypatch.setattr("gazecut.self_test.run_self_test", lambda: result)
    report = tmp_path / "self-test.json"

    assert cli.main(["--self-test", "--self-test-report", str(report)]) == 0
    assert json.loads(report.read_text(encoding="utf-8"))["ready"] is True
