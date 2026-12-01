from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import pytest

from gazecut.media.backend import (
    CaptureInputPurpose,
    MediaInputRouter,
    RecordingTimestampDomain,
)
from gazecut.media.devices import (
    AudioMode,
    CameraInput,
    MediaDevice,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)
from gazecut.media.ffmpeg import FfmpegNotFoundError, locate_ffmpeg, probe_ffmpeg
from gazecut.media.physical import (
    PHYSICAL_SOURCE_SPEC,
    build_physical_preview_command,
    build_physical_recording_command,
)
from gazecut.media.preview import PreviewSpec
from gazecut.phone_camera import (
    PHONE_CAMERA_BACKEND_NAME,
    PROOF_MINIMUM_FRAMES,
    PROOF_PREVIEW_HEIGHT,
    PROOF_PREVIEW_WIDTH,
    RELIABLE_720P30,
    PhoneCameraFrameProof,
    PhoneCameraProofSnapshot,
    PhoneCameraProvider,
    PhoneCameraSession,
)
from gazecut.physical_setup import PhysicalRecordingSetup

if not sys.platform.startswith("win"):
    pytest.skip("the phone-camera transport contract is pinned to Windows", allow_module_level=True)


pytestmark = pytest.mark.integration

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
STREAM_DURATION_SECONDS = 61.0
FRAME_RATE = 30
FRAME_WIDTH = 1280
FRAME_HEIGHT = 720
H264_ENCODER = "libopenh264"
PROCESS_START_DELAY_SECONDS = 0.25


@dataclass(frozen=True)
class _ProcessResult:
    returncode: int
    timed_out: bool
    max_frame: int
    max_output_seconds: float


@pytest.fixture(scope="module")
def pinned_ffmpeg():
    manifest = json.loads(
        (REPOSITORY_ROOT / "third_party" / "ffmpeg" / "windows-x64.json").read_text(
            encoding="utf-8"
        )
    )
    try:
        executables = locate_ffmpeg(repository_root=REPOSITORY_ROOT)
    except FfmpegNotFoundError:
        pytest.skip("install the pinned development pair with scripts/install-ffmpeg.ps1")

    assert _sha256(executables.ffmpeg) == manifest["executable_sha256"]["ffmpeg.exe"]
    assert _sha256(executables.ffprobe) == manifest["executable_sha256"]["ffprobe.exe"]
    assert "--enable-libsrt" in manifest["required_build_configuration"]

    doctor = probe_ffmpeg(executables)
    assert manifest["source_revision"] in doctor.ffmpeg_version
    assert doctor.capabilities.srt_available
    assert H264_ENCODER in doctor.capabilities.available_h264_encoders
    return executables


def test_encrypted_srt_carries_sixty_seconds_to_null_sink_without_media(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    port = _available_udp_port()
    passphrase = _session_passphrase()
    listener = _start_process(
        _listener_arguments(pinned_ffmpeg.ffmpeg, port, passphrase),
        cwd=tmp_path,
    )
    caller: subprocess.Popen[str] | None = None
    started_at = time.monotonic()

    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        caller = _start_process(
            _caller_arguments(
                pinned_ffmpeg.ffmpeg,
                port,
                passphrase,
                duration_seconds=STREAM_DURATION_SECONDS,
            ),
            cwd=tmp_path,
        )
        caller_result = _collect_process(caller, timeout_seconds=75.0)
        listener_result = _collect_process(listener, timeout_seconds=12.0)
    finally:
        caller_clean = _stop_process(caller)
        listener_clean = _stop_process(listener)

    elapsed_seconds = time.monotonic() - started_at
    evidence = {
        "codec": "h264",
        "width": FRAME_WIDTH,
        "height": FRAME_HEIGHT,
        "frame_rate": FRAME_RATE,
        "frames_received": listener_result.max_frame,
        "stream_seconds": listener_result.max_output_seconds,
        "startup_overhead_seconds": max(0.0, elapsed_seconds - STREAM_DURATION_SECONDS),
        "sender_returncode": caller_result.returncode,
        "listener_returncode": listener_result.returncode,
        "cleanup_complete": caller_clean and listener_clean,
    }
    evidence_text = json.dumps(evidence, sort_keys=True)
    print(f"phone_camera_transport={evidence_text}")

    assert not caller_result.timed_out
    assert not listener_result.timed_out
    assert caller_result.returncode == 0
    assert listener_result.returncode == 0
    assert elapsed_seconds >= 60.0
    assert listener_result.max_frame >= 60 * FRAME_RATE
    assert listener_result.max_output_seconds >= 60.0
    assert evidence["cleanup_complete"]
    assert passphrase not in evidence_text
    assert "srt://" not in evidence_text
    assert list(tmp_path.iterdir()) == []


def test_wrong_passphrase_fails_bounded_and_cleans_processes(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    port = _available_udp_port()
    listener = _start_process(
        _listener_arguments(
            pinned_ffmpeg.ffmpeg,
            port,
            _session_passphrase(),
            listen_timeout_microseconds=4_000_000,
        ),
        cwd=tmp_path,
    )
    caller: subprocess.Popen[str] | None = None
    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        caller = _start_process(
            _caller_arguments(
                pinned_ffmpeg.ffmpeg,
                port,
                _session_passphrase(),
                duration_seconds=1.0,
                connect_timeout_milliseconds=2_000,
            ),
            cwd=tmp_path,
        )
        caller_result = _collect_process(caller, timeout_seconds=8.0)
        listener_result = _collect_process(listener, timeout_seconds=8.0)
    finally:
        caller_clean = _stop_process(caller)
        listener_clean = _stop_process(listener)

    assert not caller_result.timed_out
    assert not listener_result.timed_out
    assert caller_result.returncode != 0
    assert listener_result.returncode != 0
    assert caller_clean and listener_clean
    assert list(tmp_path.iterdir()) == []


def test_listener_fails_bounded_when_port_is_unavailable(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    occupied_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    occupied_socket.bind(("127.0.0.1", 0))
    port = occupied_socket.getsockname()[1]
    listener: subprocess.Popen[str] | None = None
    try:
        listener = _start_process(
            _listener_arguments(
                pinned_ffmpeg.ffmpeg,
                port,
                _session_passphrase(),
                listen_timeout_microseconds=2_000_000,
            ),
            cwd=tmp_path,
        )
        result = _collect_process(listener, timeout_seconds=5.0)
    finally:
        listener_clean = _stop_process(listener)
        occupied_socket.close()

    assert not result.timed_out
    assert result.returncode != 0
    assert listener_clean
    assert list(tmp_path.iterdir()) == []


def test_caller_without_listener_times_out_and_cleans_process(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    caller = _start_process(
        _caller_arguments(
            pinned_ffmpeg.ffmpeg,
            _available_udp_port(),
            _session_passphrase(),
            duration_seconds=1.0,
            connect_timeout_milliseconds=2_000,
        ),
        cwd=tmp_path,
    )
    try:
        result = _collect_process(caller, timeout_seconds=6.0)
    finally:
        caller_clean = _stop_process(caller)

    assert not result.timed_out
    assert result.returncode != 0
    assert caller_clean
    assert list(tmp_path.iterdir()) == []


def test_listener_close_stops_caller_bounded_and_cleans_processes(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    port = _available_udp_port()
    passphrase = _session_passphrase()
    listener = _start_process(
        _listener_arguments(pinned_ffmpeg.ffmpeg, port, passphrase),
        cwd=tmp_path,
    )
    caller: subprocess.Popen[str] | None = None
    listener_clean = False
    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        caller = _start_process(
            _caller_arguments(
                pinned_ffmpeg.ffmpeg,
                port,
                passphrase,
                duration_seconds=30.0,
            ),
            cwd=tmp_path,
        )
        time.sleep(2.0)
        listener_clean = _stop_process(listener)
        caller_result = _collect_process(caller, timeout_seconds=8.0)
    finally:
        caller_clean = _stop_process(caller)
        listener_clean = _stop_process(listener) and listener_clean

    assert listener_clean
    assert not caller_result.timed_out
    assert caller_result.returncode != 0
    assert caller_clean
    assert list(tmp_path.iterdir()) == []


CAMERA_LINK_PORT = 41_931
RELAY_BRIDGE_PORT = 41_932
CAMERA_LINK_URL = f"rtmp://127.0.0.1:{CAMERA_LINK_PORT}/live/gazecut"
_MIXED_PREVIEW_SPEC = PreviewSpec(width=320, height=180, fps=10)
_SYNTHETIC_INPUT_SECONDS = 12
_PUBLISH_SECONDS = 6.0
_RELAY_BACKLOG_SECONDS = 2.5


class _SyntheticDirectShowHost:
    """Host-backend stand-in that keeps the DirectShow grid policy but feeds
    bounded synthetic inputs, so the routed mixed graph runs without hardware."""

    name = "directshow"
    recording_timestamp_domain = RecordingTimestampDomain.MONOTONIC

    def input_arguments(self, source, *, purpose) -> tuple[str, ...]:
        # The stand-ins stay on their raw zero-based lavfi timeline, paced by
        # -re. Under recording's -copyts, -isync re-anchors the phone stream
        # onto input 0's timeline exactly as it does for real captures, so the
        # routed graph composites on one coherent timeline. Fidelity of the
        # real DirectShow monotonic clock domain is owner-verified live in the
        # plan evidence log; wallclock-stamping lavfi here defeats -re pacing
        # and fabricates a timeline no real capture produces.
        recording = purpose is CaptureInputPurpose.RECORDING
        if source.device.kind == "video":
            return (
                "-re",
                "-t",
                str(_SYNTHETIC_INPUT_SECONDS),
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=30",
            )
        return (
            *(("-re",) if recording else ()),
            "-t",
            str(_SYNTHETIC_INPUT_SECONDS),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=48000",
        )

    def redact_diagnostic(self, value, selection) -> str:
        del selection
        return value

    def failure_message(self, diagnostic, selection) -> str | None:
        del diagnostic, selection
        return None


def _mixed_phone_selection() -> tuple[PhoneCameraProvider, MediaInputRouter, object]:
    provider = PhoneCameraProvider(PhoneCameraSession())
    router = MediaInputRouter(
        _SyntheticDirectShowHost(),
        {PHONE_CAMERA_BACKEND_NAME: provider},
    )
    # The host camera comes first, matching how the setup dialog offers local
    # cameras before the connected phone joins. Recording anchors -isync on
    # input 0, so a phone listener in the first slot is a different, untested
    # timeline shape.
    selection = PhysicalInputSelection(
        (
            CameraInput(
                MediaDevice("video", "Synthetic Camera", "directshow", "synthetic:video"),
                VideoMode(640, 360, 30, pixel_format="yuv420p"),
            ),
            provider.camera_input(),
        ),
        MicrophoneInput(
            MediaDevice("audio", "Synthetic Microphone", "directshow", "synthetic:audio"),
            AudioMode(2, 16, 48000),
        ),
    )
    return provider, router, selection


def _require_free_camera_link_port() -> None:
    if not _tcp_port_free(CAMERA_LINK_PORT) or not _tcp_port_free(RELAY_BRIDGE_PORT):
        pytest.skip("the fixed Camera Link development ports are in use on this machine")


def _tcp_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _wait_for_tcp_port_release(port: int, *, timeout_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _tcp_port_free(port):
            return True
        time.sleep(0.2)
    return _tcp_port_free(port)


def _phone_publisher_arguments(ffmpeg: Path) -> list[str]:
    return [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-re",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={FRAME_WIDTH}x{FRAME_HEIGHT}:rate={FRAME_RATE}",
        "-t",
        str(_PUBLISH_SECONDS),
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        H264_ENCODER,
        "-b:v",
        "4M",
        "-g",
        str(FRAME_RATE * 2),
        "-bf",
        "0",
        "-an",
        "-f",
        "flv",
        CAMERA_LINK_URL,
    ]


def _start_binary_process(arguments: list[str], *, cwd: Path) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            arguments,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            shell=False,
        )
    except OSError:
        pytest.fail("The routed mixed capture process could not start.", pytrace=False)


def _stop_binary_process(process: subprocess.Popen[bytes] | None) -> bool:
    if process is None:
        return True
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3.0)
        except OSError:
            return False
    return process.poll() is not None


def test_routed_mixed_preview_receives_synthetic_phone_frames(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    _require_free_camera_link_port()
    _provider, router, selection = _mixed_phone_selection()
    command = build_physical_preview_command(
        pinned_ffmpeg.ffmpeg,
        selection,
        preview_spec=_MIXED_PREVIEW_SPEC,
        router=router,
    )

    capture = _start_binary_process(list(command), cwd=tmp_path)
    publisher: subprocess.Popen[str] | None = None
    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        publisher = _start_process(_phone_publisher_arguments(pinned_ffmpeg.ffmpeg), cwd=tmp_path)
        stdout, _stderr = capture.communicate(timeout=40.0)
        publisher.communicate(timeout=15.0)
    finally:
        capture_clean = _stop_binary_process(capture)
        publisher_clean = _stop_process(publisher)

    preview_frames = len(stdout) // _MIXED_PREVIEW_SPEC.frame_size
    evidence_text = json.dumps(
        {
            "preview_frames": preview_frames,
            "capture_returncode": capture.returncode,
            "publisher_returncode": publisher.returncode,
            "cleanup_complete": capture_clean and publisher_clean,
        },
        sort_keys=True,
    )
    print(f"phone_camera_mixed_preview={evidence_text}")

    assert capture.returncode == 0
    assert publisher.returncode == 0
    assert preview_frames >= 20
    assert capture_clean and publisher_clean
    assert "rtmp://" not in evidence_text
    assert _wait_for_tcp_port_release(CAMERA_LINK_PORT)
    assert list(tmp_path.iterdir()) == []


def test_routed_mixed_recording_writes_and_probes_temporary_master(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    _require_free_camera_link_port()
    _provider, router, selection = _mixed_phone_selection()
    # The harness records on the plain normalized timeline: lavfi stand-ins
    # cannot carry the DirectShow monotonic arrival stamps the -copyts
    # timestamp-sync timeline is built from (wallclock stamping defeats -re
    # pacing, and -isync anchors from raw demuxer starts), so the timestamp
    # domain itself is owner-verified live in the plan evidence log. This
    # test keeps the routed listener lifecycle, the mixed graph, and the
    # composited phone tile honest without hardware.
    setup = dataclasses.replace(
        PhysicalRecordingSetup.from_selection(selection),
        sync_method=None,
    )
    source_master = tmp_path / "source_grid.mkv"
    command = build_physical_recording_command(
        pinned_ffmpeg.ffmpeg,
        setup,
        source_master,
        H264_ENCODER,
        preview_spec=_MIXED_PREVIEW_SPEC,
        router=router,
    )

    router.begin_recording_capture(selection, pinned_ffmpeg.ffmpeg)
    capture: subprocess.Popen[bytes] | None = None
    publisher: subprocess.Popen[str] | None = None
    try:
        capture = _start_binary_process(list(command), cwd=tmp_path)
        time.sleep(PROCESS_START_DELAY_SECONDS)
        publisher = _start_process(_phone_publisher_arguments(pinned_ffmpeg.ffmpeg), cwd=tmp_path)
        stdout, _stderr = capture.communicate(timeout=45.0)
        publisher.communicate(timeout=15.0)
    finally:
        capture_clean = _stop_binary_process(capture)
        publisher_clean = _stop_process(publisher)
        router.end_recording_capture(selection)

    assert capture is not None
    assert publisher is not None
    assert capture.returncode == 0
    # When the recording stops, the capture drops the phone connection exactly
    # as the desktop drops the real phone, so the publisher either finishes
    # its bounded stream or reports the dropped connection - never any other
    # failure. 4294957242 is Windows WSAECONNRESET (-10054) as an exit status.
    assert publisher.returncode in (0, 4294957242)
    assert capture_clean and publisher_clean
    assert source_master.is_file() and source_master.stat().st_size > 0
    assert len(stdout) // _MIXED_PREVIEW_SPEC.frame_size >= 20

    probe = subprocess.run(
        [
            str(pinned_ffmpeg.ffprobe),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(source_master),
        ],
        capture_output=True,
        text=True,
        timeout=20.0,
        check=True,
    )
    facts = json.loads(probe.stdout)
    codecs = {stream["codec_name"] for stream in facts["streams"]}
    video = next(stream for stream in facts["streams"] if stream["codec_type"] == "video")
    duration_seconds = float(facts["format"]["duration"])

    # The phone occupies the second grid tile (top-right). A clock-domain
    # mismatch keeps the overlay from ever compositing the phone frames, which
    # records the tile as canvas black while the master still probes as a
    # valid file, so assert the tile carries decoded frames rather than black.
    tile_stats = subprocess.run(
        [
            str(pinned_ffmpeg.ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(source_master),
            "-vf",
            (
                f"crop={PHYSICAL_SOURCE_SPEC.tile_width}:{PHYSICAL_SOURCE_SPEC.tile_height}"
                f":{PHYSICAL_SOURCE_SPEC.tile_width}:0,"
                "signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG:file=-"
            ),
            "-f",
            "null",
            os.devnull,
        ],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=True,
    )
    tile_luma_averages = [
        float(line.rsplit("=", 1)[1])
        for line in tile_stats.stdout.splitlines()
        if "lavfi.signalstats.YAVG=" in line
    ]
    phone_tile_peak_luma = max(tile_luma_averages, default=0.0)

    source_master.unlink()
    evidence_text = json.dumps(
        {
            "codecs": sorted(codecs),
            "grid_width": video["width"],
            "grid_height": video["height"],
            "duration_seconds": duration_seconds,
            "capture_returncode": capture.returncode,
            "phone_tile_peak_luma": phone_tile_peak_luma,
        },
        sort_keys=True,
    )
    print(f"phone_camera_mixed_recording={evidence_text}")

    assert codecs == {"h264", "aac"}
    assert (video["width"], video["height"]) == (
        PHYSICAL_SOURCE_SPEC.width,
        PHYSICAL_SOURCE_SPEC.height,
    )
    assert duration_seconds >= 4.0
    assert phone_tile_peak_luma > 32.0
    assert "rtmp://" not in evidence_text
    assert _wait_for_tcp_port_release(CAMERA_LINK_PORT)
    assert _wait_for_tcp_port_release(RELAY_BRIDGE_PORT)
    assert not source_master.exists()
    assert list(tmp_path.iterdir()) == []


def test_recording_relay_preserves_buffered_packet_age(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    """Recorder startup backlog keeps its age instead of becoming current video."""
    _require_free_camera_link_port()
    _provider, router, selection = _mixed_phone_selection()
    publisher: subprocess.Popen[str] | None = None
    router.begin_recording_capture(selection, pinned_ffmpeg.ffmpeg)
    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        publisher = _start_process(
            _phone_publisher_arguments(pinned_ffmpeg.ffmpeg),
            cwd=tmp_path,
        )
        time.sleep(_RELAY_BACKLOG_SECONDS)
        sampled_at_wallclock = time.time()
        probe = subprocess.run(
            [
                str(pinned_ffmpeg.ffprobe),
                "-v",
                "error",
                "-f",
                "nut",
                "-listen",
                "1",
                "-read_intervals",
                "%+#1",
                "-show_entries",
                "packet=pts_time",
                "-of",
                "csv=p=0",
                f"tcp://127.0.0.1:{RELAY_BRIDGE_PORT}",
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=True,
        )
    finally:
        router.end_recording_capture(selection)
        publisher_clean = _stop_process(publisher)

    packet_timestamps = [
        float(line.split(",", 1)[0]) for line in probe.stdout.splitlines() if line.strip()
    ]
    assert packet_timestamps
    first_packet_age_seconds = sampled_at_wallclock - packet_timestamps[0]
    evidence_text = json.dumps(
        {
            "first_packet_age_seconds": round(first_packet_age_seconds, 3),
            "publisher_cleanup_complete": publisher_clean,
        },
        sort_keys=True,
    )
    print(f"phone_camera_relay_backlog={evidence_text}")

    # The old in-recorder listener stamped this first buffered packet at probe
    # time, reducing its apparent age to nearly zero and making stale content
    # current forever. The relay stamps while it continuously reads the phone.
    assert first_packet_age_seconds >= _RELAY_BACKLOG_SECONDS - 1.0
    assert first_packet_age_seconds < _RELAY_BACKLOG_SECONDS + 5.0
    assert publisher_clean
    assert _wait_for_tcp_port_release(CAMERA_LINK_PORT)
    assert _wait_for_tcp_port_release(RELAY_BRIDGE_PORT)
    assert list(tmp_path.iterdir()) == []


def test_routed_capture_without_phone_stops_bounded_and_releases_port(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    _require_free_camera_link_port()
    _provider, router, selection = _mixed_phone_selection()
    command = build_physical_preview_command(
        pinned_ffmpeg.ffmpeg,
        selection,
        preview_spec=_MIXED_PREVIEW_SPEC,
        router=router,
    )

    capture = _start_binary_process(list(command), cwd=tmp_path)
    try:
        time.sleep(3.0)
        assert capture.poll() is None
        stopped_at = time.monotonic()
        capture_clean = _stop_binary_process(capture)
        stop_seconds = time.monotonic() - stopped_at
    finally:
        capture_clean = _stop_binary_process(capture) and capture_clean

    assert capture_clean
    assert stop_seconds < 8.0
    assert _wait_for_tcp_port_release(CAMERA_LINK_PORT)
    assert list(tmp_path.iterdir()) == []


def _listener_arguments(
    ffmpeg: Path,
    port: int,
    passphrase: str,
    *,
    listen_timeout_microseconds: int = 8_000_000,
) -> list[str]:
    return [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        _srt_url(
            port,
            passphrase,
            mode="listener",
            timeout_name="listen_timeout",
            timeout_value=listen_timeout_microseconds,
        ),
        "-map",
        "0:v:0",
        "-an",
        "-f",
        "null",
        "-",
        "-progress",
        "pipe:1",
        "-stats_period",
        "1",
        "-nostats",
    ]


def _caller_arguments(
    ffmpeg: Path,
    port: int,
    passphrase: str,
    *,
    duration_seconds: float,
    connect_timeout_milliseconds: int = 4_000,
) -> list[str]:
    return [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-re",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={FRAME_WIDTH}x{FRAME_HEIGHT}:rate={FRAME_RATE}",
        "-t",
        str(duration_seconds),
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        H264_ENCODER,
        "-b:v",
        "4M",
        "-g",
        str(FRAME_RATE * 2),
        "-bf",
        "0",
        "-an",
        "-f",
        "mpegts",
        _srt_url(
            port,
            passphrase,
            mode="caller",
            timeout_name="connect_timeout",
            timeout_value=connect_timeout_milliseconds,
        ),
    ]


def _srt_url(
    port: int,
    passphrase: str,
    *,
    mode: str,
    timeout_name: str,
    timeout_value: int,
) -> str:
    query = urlencode(
        {
            "mode": mode,
            "transtype": "live",
            "latency": 120_000,
            "pbkeylen": 32,
            "passphrase": passphrase,
            "enforced_encryption": 1,
            timeout_name: timeout_value,
        }
    )
    return f"srt://127.0.0.1:{port}?{query}"


def _start_process(arguments: list[str], *, cwd: Path) -> subprocess.Popen[str]:
    try:
        return subprocess.Popen(
            arguments,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            encoding="utf-8",
            errors="replace",
            shell=False,
            text=True,
        )
    except OSError:
        pytest.fail("The bundled FFmpeg transport process could not start.", pytrace=False)


def _collect_process(
    process: subprocess.Popen[str],
    *,
    timeout_seconds: float,
) -> _ProcessResult:
    timed_out = False
    try:
        stdout, _ = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _stop_process(process)
        try:
            stdout, _ = process.communicate(timeout=2.0)
        except subprocess.SubprocessError:
            stdout = ""

    frame_values = [int(value) for value in re.findall(r"^frame=(\d+)$", stdout, re.MULTILINE)]
    output_values = [
        int(value) / 1_000_000 for value in re.findall(r"^out_time_us=(\d+)$", stdout, re.MULTILINE)
    ]
    return _ProcessResult(
        returncode=process.returncode if process.returncode is not None else -1,
        timed_out=timed_out,
        max_frame=max(frame_values, default=0),
        max_output_seconds=max(output_values, default=0.0),
    )


def _stop_process(process: subprocess.Popen[str] | None) -> bool:
    if process is None:
        return True
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3.0)
        except OSError:
            return False
    return process.poll() is not None


def _available_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _session_passphrase() -> str:
    return secrets.token_urlsafe(24)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def test_in_app_frame_proof_verifies_the_synthetic_phone_stream(
    pinned_ffmpeg,
    tmp_path: Path,
) -> None:
    """The W6 connection dialog's proof capture verifies real decoded frames.

    A real FFmpeg publisher plays the phone role against the actual
    `PhoneCameraFrameProof` listener; the proof must verify the Reliable
    profile, keep the session alive for the following capture phases, and
    release the fixed development port when stopped.
    """
    _require_free_camera_link_port()
    session = PhoneCameraSession()
    frame_sizes: list[int] = []
    snapshots: list[PhoneCameraProofSnapshot] = []
    proof = PhoneCameraFrameProof(
        pinned_ffmpeg.ffmpeg,
        session,
        on_frame=lambda frame: frame_sizes.append(len(frame)),
        on_snapshot=snapshots.append,
    )
    proof.start()
    publisher: subprocess.Popen[bytes] | None = None
    try:
        time.sleep(PROCESS_START_DELAY_SECONDS)
        publisher = _start_binary_process(
            _phone_publisher_arguments(pinned_ffmpeg.ffmpeg),
            cwd=tmp_path,
        )
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proof.snapshot().proves_profile(RELIABLE_720P30):
                break
            time.sleep(0.2)
    finally:
        final = proof.stop()
        _stop_binary_process(publisher)

    assert final.proves_profile(RELIABLE_720P30)
    assert final.mismatch_reason(RELIABLE_720P30) is None
    assert final.frames_received >= PROOF_MINIMUM_FRAMES
    assert (final.input_codec, final.input_width, final.input_height) == ("h264", 1280, 720)
    assert not final.input_has_audio
    expected_frame_bytes = PROOF_PREVIEW_WIDTH * PROOF_PREVIEW_HEIGHT * 3
    assert frame_sizes and all(size == expected_frame_bytes for size in frame_sizes)
    assert _wait_for_tcp_port_release(CAMERA_LINK_PORT)

    session.mark_streaming()
    provider = PhoneCameraProvider(session)
    arguments = provider.input_arguments(
        provider.camera_input(),
        purpose=CaptureInputPurpose.DEVICE_CHECK,
    )
    assert "-listen" in arguments

    print(
        json.dumps(
            {
                "test": "in_app_frame_proof",
                "frames_received": final.frames_received,
                "first_frame_seconds": final.first_frame_seconds,
                "preview_frames_delivered": len(frame_sizes),
                "snapshots_observed": len(snapshots),
                "port_released": True,
            }
        )
    )
