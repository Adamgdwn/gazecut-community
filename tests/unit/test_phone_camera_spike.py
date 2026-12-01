from __future__ import annotations

from pathlib import Path

import pytest

from gazecut.phone_camera_spike import (
    DEVELOPMENT_LOOPBACK_ADDRESS,
    DEVELOPMENT_LOOPBACK_PORT,
    ReceiverFacts,
    ReceiverSession,
    ReceiverState,
    build_listener_arguments,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def test_receiver_session_is_fixed_to_the_development_loopback() -> None:
    session = ReceiverSession()

    endpoint = session.with_endpoint(lambda address, port: (address, port))
    rendered = repr(session)

    assert endpoint == (DEVELOPMENT_LOOPBACK_ADDRESS, DEVELOPMENT_LOOPBACK_PORT)
    assert DEVELOPMENT_LOOPBACK_ADDRESS not in rendered
    assert str(DEVELOPMENT_LOOPBACK_PORT) not in rendered
    assert "endpoint=development-loopback" in rendered


@pytest.mark.parametrize(
    ("address", "port"),
    [
        ("0.0.0.0", DEVELOPMENT_LOOPBACK_PORT),
        ("192.168.42.1", DEVELOPMENT_LOOPBACK_PORT),
        (DEVELOPMENT_LOOPBACK_ADDRESS, 42_000),
    ],
)
def test_receiver_rejects_any_nonfixed_endpoint(address: str, port: int) -> None:
    with pytest.raises(ValueError, match="fixed loopback"):
        ReceiverSession(address, port)


def test_listener_arguments_are_tcp_loopback_video_only_and_memory_output() -> None:
    session = ReceiverSession()

    arguments = build_listener_arguments(Path("ffmpeg.exe"), session)
    rendered = " ".join(arguments)

    assert f"rtmp://127.0.0.1:{DEVELOPMENT_LOOPBACK_PORT}/live/gazecut" in rendered
    assert arguments[arguments.index("-listen") + 1] == "1"
    assert "srt://" not in rendered
    assert "passphrase" not in rendered
    assert "0.0.0.0" not in rendered
    assert "-an" in arguments
    assert "rawvideo" in arguments
    assert "pipe:1" in arguments
    assert "setpts=PTS-STARTPTS,fps=10" in rendered
    assert arguments[arguments.index("-fps_mode") + 1] == "passthrough"
    assert not any(argument.lower().endswith((".mp4", ".mkv", ".ts")) for argument in arguments)


def test_receiver_facts_parse_only_aggregate_input_properties() -> None:
    facts = ReceiverFacts()

    facts.ingest_diagnostic_line(
        "  Stream #0:0: Video: h264 (High), yuv420p, 1280x720, 30 fps, 90k tbn"
    )
    facts.ingest_diagnostic_line("Output #0, rawvideo, to 'pipe:1':")
    facts.ingest_diagnostic_line("out_time_us=2500000")
    first = facts.record_frame()
    second = facts.record_frame()

    snapshot = facts.snapshot()
    assert first
    assert not second
    assert snapshot.state is ReceiverState.RECEIVING
    assert snapshot.frames_received == 2
    assert snapshot.input_codec == "h264"
    assert snapshot.input_width == 1280
    assert snapshot.input_height == 720
    assert snapshot.input_frame_rate == 30.0
    assert not snapshot.input_has_audio
    assert snapshot.output_seconds == 2.5


def test_receiver_facts_detect_unexpected_phone_audio() -> None:
    facts = ReceiverFacts()

    facts.ingest_diagnostic_line("  Stream #0:1: Audio: aac, 48000 Hz, stereo")

    assert facts.snapshot().input_has_audio


def test_closed_receiver_session_refuses_endpoint_access() -> None:
    session = ReceiverSession()
    session.close()

    with pytest.raises(RuntimeError, match="already closed"):
        session.with_endpoint(lambda *_: None)


def test_development_harness_owns_only_its_fixed_reverse_mapping() -> None:
    harness = (REPOSITORY_ROOT / "scripts" / "run-phone-camera-receiver.ps1").read_text(
        encoding="utf-8"
    )
    android_spec = (
        REPOSITORY_ROOT
        / "mobile"
        / "android-camera"
        / "app"
        / "src"
        / "main"
        / "java"
        / "com"
        / "gazecut"
        / "camera"
        / "domain"
        / "ConnectionSpec.kt"
    ).read_text(encoding="utf-8")

    watcher = (REPOSITORY_ROOT / "scripts" / "watch-phone-camera-link.ps1").read_text(
        encoding="utf-8"
    )

    assert "$developmentPort = 41931" in harness
    assert 'reverse "tcp:$developmentPort" "tcp:$developmentPort"' in harness
    assert 'reverse --remove "tcp:$developmentPort"' in harness
    assert "const val DEVELOPMENT_LOOPBACK_PORT = 41_931" in android_spec
    assert "$developmentPort = 41931" in watcher
    assert 'reverse "tcp:$developmentPort" "tcp:$developmentPort"' in watcher
    assert "-StartWhenAvailable" in watcher
    assert "-RestartCount 3" in watcher
    assert "-RestartInterval (New-TimeSpan -Minutes 1)" in watcher
    assert "-RepetitionInterval (New-TimeSpan -Minutes 1)" in watcher
    assert "-MultipleInstances IgnoreNew" in watcher
    for forbidden in ("kill-server", "start-server", "--remove-all", " logcat", " devices"):
        assert forbidden not in harness
        assert forbidden not in watcher
