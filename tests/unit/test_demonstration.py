import pytest

from gazecut.application_directories import (
    resolve_application_directories,
    temporary_demonstration_directories,
)
from gazecut.demonstration import create_demonstration_window


def test_demo_directories_are_temporary_and_restore_normal_paths():
    original = resolve_application_directories()
    with temporary_demonstration_directories() as directories:
        for platform in ("linux", "win32", "darwin"):
            assert resolve_application_directories(platform_name=platform) == directories
        root = directories.config.parent
        assert directories != original
        with pytest.raises(RuntimeError), temporary_demonstration_directories():
            pass
    assert not root.exists()
    assert resolve_application_directories() == original


def test_demo_launcher_starts_a_separate_process(monkeypatch):
    import sys

    from PySide6.QtCore import QProcess

    from gazecut.desktop import GazeCutWindow

    launches = []
    monkeypatch.setattr(
        QProcess, "startDetached", lambda exe, args: launches.append((exe, args)) or (True, 123)
    )
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    GazeCutWindow._open_demonstration(object())
    assert launches == [(sys.executable, ["-m", "gazecut", "demo"])]
    monkeypatch.setattr(sys, "frozen", True)
    GazeCutWindow._open_demonstration(object())
    assert launches[-1] == (sys.executable, ["demo"])


def test_demo_cli_routes_without_normal_desktop(monkeypatch):
    from gazecut import cli, demonstration

    monkeypatch.setattr(demonstration, "run_demonstration", lambda: 7)
    assert cli.main(["demo"]) == 7


def test_demo_preview_does_not_launch_a_process(qapp, monkeypatch):
    import subprocess

    from gazecut.demonstration import SamplePreview, sample_frames

    def forbidden(*args, **kwargs):
        raise AssertionError("Preview attempted to start a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    preview = SamplePreview(sample_frames())
    try:
        preview.start()
        assert preview.frames.wait_for_frame(2) is not None
        assert preview.snapshot().process_id is None
    finally:
        preview.stop()
    assert not preview.is_running


@pytest.mark.parametrize("encoder", ["libx264", "libopenh264"])
def test_demo_hardware_and_storage_boundaries(qtbot, monkeypatch, tmp_path, encoder):
    from gazecut import desktop
    from gazecut.demonstration import (
        SampleObserver,
        SampleWorkflow,
        sample_calibration,
        sample_frames,
        sample_inventory,
    )
    from gazecut.director import STABLE_PRESET
    from gazecut.media.ffmpeg import CommandResult, FfmpegExecutables
    from gazecut.workflow import SyntheticDemoWorkflow

    def forbidden(*args, **kwargs):
        raise AssertionError("Demonstration attempted to discover real hardware")

    monkeypatch.setattr(desktop, "discover_device_inventory", forbidden)
    monkeypatch.setattr(desktop, "screen_capture_backend_for_platform", forbidden)
    monkeypatch.setattr(
        "gazecut.demonstration.run_command",
        lambda *_: CommandResult(0, f" V..... {encoder} software H.264\n", ""),
    )
    exe = FfmpegExecutables(tmp_path / "ffmpeg", tmp_path / "ffprobe", "fixture")
    with temporary_demonstration_directories() as directories:
        window = create_demonstration_window(directories, exe)
        qtbot.addWidget(window)
        window.show()
        qtbot.wait(50)
        try:
            inventory, selection = sample_inventory(encoder)
            assert window._device_discovery(exe) == inventory
            assert window._workflow.encoder == encoder
            assert window._screen_capture_backend.enumerate_sources() == ()
            base = SyntheticDemoWorkflow(
                exe, ffmpeg_version="demo", encoder=encoder, output_root=directories.recordings
            )
            workflow = SampleWorkflow(
                base,
                selection,
                sample_calibration(3),
                SampleObserver(),
                STABLE_PRESET,
                sample_frames(),
            )
            try:
                assert workflow.encoder == encoder
                from types import SimpleNamespace

                preview = workflow._create_recording_session(
                    SimpleNamespace(source_master=tmp_path / "sample.mkv")
                )
                assert preview._command[preview._command.index("-c:v") + 1] == encoder
                assert ("-preset" in preview._command) == (encoder == "libx264")
                with pytest.raises(ValueError, match="temporary"):
                    workflow.configure_output(tmp_path, "escape")
                assert not (tmp_path / "escape.mp4").exists()
            finally:
                workflow.close()
        finally:
            preview = window._session
            window.shutdown_demonstration()
            assert not preview.is_running


def test_demo_cannot_be_constructed_against_normal_storage(tmp_path):
    from gazecut.media.ffmpeg import FfmpegExecutables

    exe = FfmpegExecutables(tmp_path / "ffmpeg", tmp_path / "ffprobe", "fixture")
    with pytest.raises(RuntimeError, match="isolated process"):
        create_demonstration_window(resolve_application_directories(), exe)


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (" V..... libx264 H.264\n V..... libopenh264 H.264\n", "libx264"),
        (" V..... h264_qsv Hardware\n V..... libopenh264 H.264\n", "libopenh264"),
        (" V..... h264_qsv Hardware\n", None),
    ],
)
def test_demo_selects_only_available_software_encoder(monkeypatch, tmp_path, listing, expected):
    from gazecut.demonstration import _sample_encoder
    from gazecut.media.ffmpeg import CommandResult, FfmpegExecutables

    exe = FfmpegExecutables(tmp_path / "ffmpeg", tmp_path / "ffprobe", "fixture")
    calls = []

    def run(arguments, timeout):
        calls.append((arguments, timeout))
        return CommandResult(0, listing, "")

    monkeypatch.setattr("gazecut.demonstration.run_command", run)
    if expected is None:
        with pytest.raises(RuntimeError, match=r"software H\.264 encoder"):
            _sample_encoder(exe)
    else:
        assert _sample_encoder(exe) == expected
    assert calls == [((str(exe.ffmpeg), "-hide_banner", "-encoders"), 10.0)]


@pytest.mark.parametrize("usable", [True, False])
def test_demo_uses_apple_encoder_only_after_real_capability_probe(monkeypatch, tmp_path, usable):
    from types import SimpleNamespace

    from gazecut.demonstration import _sample_encoder
    from gazecut.media.ffmpeg import CommandResult, FfmpegExecutables

    monkeypatch.setattr(
        "gazecut.demonstration.run_command",
        lambda *_: CommandResult(0, " V..... h264_videotoolbox Apple H.264\n", ""),
    )
    monkeypatch.setattr(
        "gazecut.demonstration.probe_ffmpeg",
        lambda *_: SimpleNamespace(
            synthetic_ready=usable,
            capabilities=SimpleNamespace(
                selected_h264_encoder="h264_videotoolbox" if usable else None
            ),
        ),
    )
    executables = FfmpegExecutables(tmp_path / "ffmpeg", tmp_path / "ffprobe", "fixture")
    if usable:
        assert _sample_encoder(executables) == "h264_videotoolbox"
    else:
        with pytest.raises(RuntimeError, match="validated Apple encoder"):
            _sample_encoder(executables)


@pytest.mark.parametrize("failure", ["exit", "timeout", "missing"])
def test_demo_reports_encoder_inspection_failure(monkeypatch, tmp_path, failure):
    import subprocess

    from gazecut.demonstration import _sample_encoder
    from gazecut.media.ffmpeg import CommandResult, FfmpegExecutables

    def run(*_):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("ffmpeg", 10)
        if failure == "missing":
            raise FileNotFoundError("ffmpeg")
        return CommandResult(1, "", "failed")

    monkeypatch.setattr("gazecut.demonstration.run_command", run)
    exe = FfmpegExecutables(tmp_path / "ffmpeg", tmp_path / "ffprobe", "fixture")
    with pytest.raises(RuntimeError, match=r"inspect.*encoder"):
        _sample_encoder(exe)
