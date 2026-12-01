"""Transient desktop provider for the Camera Link phone camera.

The provider speaks the W3-accepted development transport: one H.264
video-only RTMP/FLV stream over TCP on the fixed loopback endpoint. Preview
phases receive it inside their owned capture process. Recording uses a
dedicated owned relay so the stream is drained and arrival-stamped while the
main recorder opens its other inputs; the relay then forwards timestamped NUT
packets to the recorder over a second fixed loopback endpoint. The already-
authorized physical USB-debugging session plus the ADB reverse mapping form
the trust boundary (on Linux the desktop prepares it; on Windows an external
script does), so no address, port, passphrase, or pairing field exists.

The session object holds the only copy of the connection endpoint. No
endpoint, stream path, port, or phone hardware identity may enter selections,
setups, calibration profiles, settings, logs, or object representations. The
phone device keeps a fresh transport-session pseudonym as its stable id. A
separate random app-owned installation identity may enter only the one-way
calibration compatibility digest so an explicitly selected profile can survive
a fresh connection without identifying the phone.
"""

from __future__ import annotations

import logging
import re
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import IO

from gazecut.media.backend import (
    CaptureInputPurpose,
    MediaBackendUnavailableError,
    RecordingTimestampDomain,
)
from gazecut.media.devices import (
    CameraInput,
    MediaDevice,
    MediaInput,
    MicrophoneInput,
    PhysicalInputSelection,
    VideoMode,
)

logger = logging.getLogger("gazecut.phone_camera")

PHONE_CAMERA_BACKEND_NAME = "camera-link"
PHONE_CAMERA_DISPLAY_LABEL = "GazeCut Camera"
CAMERA_LINK_PROTOCOL_VERSION = 1
_DEVELOPMENT_LOOPBACK_ADDRESS = "127.0.0.1"
_DEVELOPMENT_LOOPBACK_PORT = 41_931
_DEVELOPMENT_STREAM_PATH = "live/gazecut"
_RELAY_BRIDGE_PORT = 41_932
_ENDPOINT_TOKEN = "[phone camera link]"
_PHONE_DIAGNOSTIC_MARKERS = (
    "rtmp",
    "flv",
    f"{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_DEVELOPMENT_LOOPBACK_PORT}",
    f"{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_RELAY_BRIDGE_PORT}",
    _ENDPOINT_TOKEN,
)
_LISTENER_FAILURE_MARKERS = (
    "address already in use",
    "cannot listen",
    "failed to bind",
    "bind failed",
    "permission denied",
)
_DISCONNECT_FAILURE_MARKERS = (
    "connection reset",
    "connection closed",
    "broken pipe",
    "end of file",
    "eof",
    "timed out",
    "timeout",
)
LISTENER_FAILURE_MESSAGE = (
    "GazeCut could not open the local phone camera receiver. Close any other "
    "GazeCut phone camera window, then reconnect the phone camera."
)
DISCONNECT_FAILURE_MESSAGE = (
    "The phone camera connection ended. Keep the USB cable attached, then tap "
    "Start camera on the phone to reconnect."
)
STREAM_FAILURE_MESSAGE = (
    "The phone camera stream stopped unexpectedly. Restart the phone camera "
    "connection, then tap Start camera on the phone."
)


class PhoneCameraError(MediaBackendUnavailableError):
    """Raised when the phone camera session or provider refuses an operation."""


def _redact_endpoint(value: str) -> str:
    """Replace every phone endpoint and relay-bridge identity with one token."""
    url = (
        f"rtmp://{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_DEVELOPMENT_LOOPBACK_PORT}/"
        f"{_DEVELOPMENT_STREAM_PATH}"
    )
    bridge_url = f"tcp://{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_RELAY_BRIDGE_PORT}"
    for sensitive in (
        url,
        bridge_url,
        f"{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_DEVELOPMENT_LOOPBACK_PORT}",
        f"{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_RELAY_BRIDGE_PORT}",
        _DEVELOPMENT_STREAM_PATH,
        str(_DEVELOPMENT_LOOPBACK_PORT),
        str(_RELAY_BRIDGE_PORT),
        _DEVELOPMENT_LOOPBACK_ADDRESS,
    ):
        value = value.replace(sensitive, _ENDPOINT_TOKEN)
    return value


class PhoneCameraState(StrEnum):
    READY = "ready"
    STREAMING = "streaming"
    CLOSED = "closed"


@dataclass(frozen=True)
class PhoneCameraProfile:
    """One fixed Camera Link quality profile shared with the companion."""

    profile_id: str
    operator_label: str
    width: int
    height: int
    frame_rate: int
    starting_bitrate_bits_per_second: int

    def __post_init__(self) -> None:
        if not self.profile_id.strip() or not self.operator_label.strip():
            raise ValueError("A phone camera profile requires an id and operator label.")
        if min(self.width, self.height, self.frame_rate) <= 0:
            raise ValueError("Phone camera profile dimensions and rate must be positive.")
        if self.starting_bitrate_bits_per_second <= 0:
            raise ValueError("A phone camera profile requires a positive starting bitrate.")


RELIABLE_720P30 = PhoneCameraProfile(
    profile_id="reliable-720p30",
    operator_label="Reliable",
    width=1280,
    height=720,
    frame_rate=30,
    starting_bitrate_bits_per_second=4_000_000,
)

# 1080p profiles stay held until sustained live proof; do not add them here to
# make a chooser look complete.
PHONE_CAMERA_PROFILES: dict[str, PhoneCameraProfile] = {
    RELIABLE_720P30.profile_id: RELIABLE_720P30,
}


class PhoneCameraSession:
    """One transient Camera Link session pinned to the development loopback.

    The session starts `ready` because the no-fields USB interaction has no
    pairing entry step. `streaming` is set once decoded frames are proven,
    `failed` keeps one actionable recovery path, and `closed` is terminal:
    a fresh connection requires a fresh session with a fresh pseudonym.
    """

    def __init__(
        self,
        *,
        protocol_version: int = CAMERA_LINK_PROTOCOL_VERSION,
        profile_id: str = RELIABLE_720P30.profile_id,
    ) -> None:
        if protocol_version != CAMERA_LINK_PROTOCOL_VERSION:
            raise PhoneCameraError(
                "This phone camera connection uses Camera Link protocol version "
                f"{protocol_version}, which this GazeCut build does not support. "
                "Update GazeCut and GazeCut Camera together, then reconnect."
            )
        profile = PHONE_CAMERA_PROFILES.get(profile_id)
        if profile is None:
            raise PhoneCameraError(
                f"The phone camera profile '{profile_id}' is not available in this "
                "GazeCut build. Choose the Reliable profile on the phone."
            )
        self._profile = profile
        self._state = PhoneCameraState.READY
        self._session_pseudonym = f"{PHONE_CAMERA_BACKEND_NAME}:{secrets.token_urlsafe(6)}"

    @property
    def profile(self) -> PhoneCameraProfile:
        return self._profile

    @property
    def state(self) -> PhoneCameraState:
        return self._state

    @property
    def session_pseudonym(self) -> str:
        return self._session_pseudonym

    def mark_streaming(self) -> None:
        if self._state is not PhoneCameraState.READY:
            raise PhoneCameraError(
                "The phone camera session cannot start streaming from the "
                f"'{self._state}' state. Create a fresh phone connection."
            )
        self._state = PhoneCameraState.STREAMING

    def close(self) -> None:
        self._state = PhoneCameraState.CLOSED

    def with_endpoint(self, operation: Callable[[str, int, str], tuple[str, ...]]):
        if self._state not in (PhoneCameraState.READY, PhoneCameraState.STREAMING):
            raise PhoneCameraError(
                "The phone camera session has ended. Create a fresh phone "
                "connection before starting another capture."
            )
        return operation(
            _DEVELOPMENT_LOOPBACK_ADDRESS,
            _DEVELOPMENT_LOOPBACK_PORT,
            _DEVELOPMENT_STREAM_PATH,
        )

    def __repr__(self) -> str:
        return (
            f"PhoneCameraSession(profile_id='{self._profile.profile_id}', "
            f"state='{self._state}', endpoint=camera-link-loopback)"
        )


_RELAY_BUFFER_LIMIT_BYTES = 64 * 1024 * 1024
_RELAY_STOP_TIMEOUT_SECONDS = 3.0


class PhoneCameraRecordingRelay:
    """Own the phone connection for one recording and stamp arrival honestly.

    A single-input FFmpeg RTMP listener owns the session endpoint for the
    whole recording, stamps every packet with its arrival wallclock, and
    stream-copies the video into NUT on stdout. A pump buffers those bytes
    without back-pressure and forwards them to the recording process's
    loopback bridge input, so neither recorder startup races nor recorder
    stalls can ever delay the relay's reads - which is what keeps the arrival
    stamps honest. Direct in-recorder listening let the connect-time backlog
    be relabeled as current, holding the phone tile seconds behind all take.
    """

    def __init__(self, ffmpeg: Path, session: PhoneCameraSession) -> None:
        self._ffmpeg = ffmpeg
        self._session = session
        self._process: subprocess.Popen[bytes] | None = None
        self._stop_requested = threading.Event()
        self._threads: list[threading.Thread] = []
        self._buffer = bytearray()
        self._buffer_overflowed = False
        self._relay_ended = False
        self._buffer_state = threading.Condition()
        self._bridge_socket: socket.socket | None = None
        self._socket_lock = threading.Lock()

    def start(self) -> None:
        if self._process is not None:
            raise PhoneCameraError("The phone camera recording relay is already active.")
        arguments = self._relay_arguments()
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                shell=False,
            )
        except OSError as exc:
            raise PhoneCameraError(LISTENER_FAILURE_MESSAGE) from exc
        finally:
            for index in range(len(arguments)):
                arguments[index] = "<redacted>"

        process.args = ("<redacted>",)
        self._process = process
        self._threads = [
            threading.Thread(target=self._pump_reader, name="phone-relay-reader", daemon=True),
            threading.Thread(target=self._pump_sender, name="phone-relay-sender", daemon=True),
            threading.Thread(
                target=self._drain_diagnostics,
                name="phone-relay-diagnostics",
                daemon=True,
            ),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop_requested.set()
        with self._buffer_state:
            self._buffer_state.notify_all()
        with self._socket_lock:
            bridge = self._bridge_socket
            self._bridge_socket = None
        if bridge is not None:
            with suppress(OSError):
                bridge.close()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=_RELAY_STOP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=_RELAY_STOP_TIMEOUT_SECONDS)
            except OSError:
                pass
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._threads = []
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()

    @property
    def is_running(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    def _relay_arguments(self) -> list[str]:
        # No `+nobuffer`/`low_delay`: on the pinned FFmpeg those flags abort a
        # single-input RTMP listener with a demux I/O error. The bounded probe
        # keeps the first relayed packet fast without them.
        def build(address: str, port: int, path: str) -> tuple[str, ...]:
            return (
                str(self._ffmpeg),
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-nostdin",
                "-probesize",
                "500000",
                "-analyzeduration",
                "500000",
                "-use_wallclock_as_timestamps",
                "1",
                "-listen",
                "1",
                "-i",
                f"rtmp://{address}:{port}/{path}",
                "-map",
                "0:v:0",
                "-an",
                "-c",
                "copy",
                "-copyts",
                "-f",
                "nut",
                "pipe:1",
            )

        return list(self._session.with_endpoint(build))

    def _pump_reader(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        while not self._stop_requested.is_set():
            try:
                chunk = process.stdout.read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with self._buffer_state:
                if len(self._buffer) + len(chunk) > _RELAY_BUFFER_LIMIT_BYTES:
                    # The recorder stopped consuming long ago; keeping stale
                    # bytes would only replay dishonest history on reconnect.
                    self._buffer_overflowed = True
                    logger.error("Phone camera recording relay buffer reached its safety limit")
                    self._buffer_state.notify_all()
                    break
                self._buffer.extend(chunk)
                self._buffer_state.notify_all()
        with self._buffer_state:
            self._relay_ended = True
            self._buffer_state.notify_all()

    def _pump_sender(self) -> None:
        bridge: socket.socket | None = None
        # Wait for the first relayed bytes so the recorder's bridge input only
        # sees a connection once real phone data exists behind it.
        with self._buffer_state:
            while not self._buffer and not self._relay_ended:
                if self._stop_requested.is_set():
                    return
                self._buffer_state.wait(timeout=0.5)
        while bridge is None and not self._stop_requested.is_set():
            try:
                bridge = socket.create_connection(
                    (_DEVELOPMENT_LOOPBACK_ADDRESS, _RELAY_BRIDGE_PORT),
                    timeout=0.25,
                )
                # The short timeout bounds only the connect retry. Leaving it
                # on the established socket lets sendall() time out after a
                # partial write when the recorder briefly back-pressures its
                # input. That truncates a NUT packet and surfaces downstream
                # as an invalid H.264 NAL followed by a permanent frame stall.
                # A blocking send is safe here: the independent reader keeps
                # draining the phone, and stop() closes this socket to unblock
                # the sender during cleanup.
                bridge.settimeout(None)
            except OSError:
                self._stop_requested.wait(0.1)
        if bridge is None:
            return
        with self._socket_lock:
            self._bridge_socket = bridge
        try:
            while not self._stop_requested.is_set():
                with self._buffer_state:
                    while (
                        not self._buffer
                        and not self._relay_ended
                        and not self._stop_requested.is_set()
                    ):
                        self._buffer_state.wait(timeout=0.5)
                    data = bytes(self._buffer)
                    self._buffer.clear()
                    ended = self._relay_ended or self._buffer_overflowed
                if data:
                    bridge.sendall(data)
                elif ended:
                    break
        except OSError as exc:
            if not self._stop_requested.is_set():
                logger.warning(
                    "Phone camera recording bridge stopped while forwarding: %s",
                    _redact_endpoint(str(exc)),
                )
        finally:
            with self._socket_lock:
                if self._bridge_socket is bridge:
                    self._bridge_socket = None
            with suppress(OSError):
                bridge.close()

    def _drain_diagnostics(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while not self._stop_requested.is_set():
            try:
                raw_line = process.stderr.readline()
            except (OSError, ValueError):
                return
            if not raw_line:
                return
            text = _redact_endpoint(raw_line.decode("utf-8", errors="replace").strip())
            if text:
                logger.warning("Phone camera recording relay: %s", text)


class PhoneCameraProvider:
    """Resolve the one transient phone camera slot into capture input arguments.

    Registered on `MediaInputRouter` under `PHONE_CAMERA_BACKEND_NAME`. The
    router keeps the microphone on the host platform backend, so this provider
    only ever resolves its own single camera slot. During recording the
    provider also owns the recording relay that holds the phone connection
    and re-stamps its packets honestly for the bridge input.
    """

    backend_name = PHONE_CAMERA_BACKEND_NAME

    def __init__(
        self,
        session: PhoneCameraSession,
        *,
        calibration_identity: str | None = None,
        proven_width: int | None = None,
        proven_height: int | None = None,
    ) -> None:
        profile = session.profile
        actual_width = proven_width if proven_width is not None else profile.width
        actual_height = proven_height if proven_height is not None else profile.height
        self._session = session
        self._recording_relay: PhoneCameraRecordingRelay | None = None
        self._device = MediaDevice(
            "video",
            PHONE_CAMERA_DISPLAY_LABEL,
            PHONE_CAMERA_BACKEND_NAME,
            session.session_pseudonym,
            calibration_identity=calibration_identity or secrets.token_hex(32),
        )
        self._camera_input = CameraInput(
            self._device,
            VideoMode(actual_width, actual_height, profile.frame_rate, codec="h264"),
        )

    def begin_recording_capture(self, ffmpeg: Path) -> None:
        """Start the recording relay that owns the phone endpoint for one take."""
        if self._recording_relay is not None:
            self.end_recording_capture()
        relay = PhoneCameraRecordingRelay(ffmpeg, self._session)
        relay.start()
        self._recording_relay = relay

    def end_recording_capture(self) -> None:
        """Stop and release the recording relay; safe to call repeatedly."""
        relay = self._recording_relay
        self._recording_relay = None
        if relay is not None:
            relay.stop()

    @property
    def session(self) -> PhoneCameraSession:
        return self._session

    def camera_input(self) -> CameraInput:
        return self._camera_input

    def input_arguments(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
    ) -> tuple[str, ...]:
        """Resolve standalone arguments using the original Windows clock contract."""
        return self.input_arguments_for_timestamp_domain(
            source,
            purpose=purpose,
            timestamp_domain=RecordingTimestampDomain.MONOTONIC,
        )

    def input_arguments_for_timestamp_domain(
        self,
        source: MediaInput,
        *,
        purpose: CaptureInputPurpose,
        timestamp_domain: RecordingTimestampDomain,
    ) -> tuple[str, ...]:
        if isinstance(source, MicrophoneInput):
            raise PhoneCameraError(
                "The phone camera never supplies audio; keep the selected desktop microphone."
            )
        if source.device.backend_name != PHONE_CAMERA_BACKEND_NAME:
            raise PhoneCameraError(
                "The phone camera provider received an input from another backend."
            )
        if source.device.stable_id != self._device.stable_id:
            raise PhoneCameraError(
                "Only one phone camera can join the grid in one checked session."
            )

        if purpose is CaptureInputPurpose.RECORDING:
            # Recording never reads the phone RTMP endpoint directly: the
            # recording relay owns that connection, stamps every packet with
            # its arrival wallclock, and feeds honest epoch-domain NUT bytes
            # to this loopback bridge input. Direct in-recorder listening let
            # the connect-time backlog be relabeled as current, which held the
            # phone tile seconds behind for the whole take. The epoch stamps
            # shift by the (monotonic - epoch) delta only when the host inputs
            # use DirectShow's monotonic clock. Linux V4L2/Pulse recording
            # inputs already use the same epoch wallclock carried by NUT, so a
            # second domain shift would place every phone frame decades in the
            # past and prevent the synchronized grid from emitting.
            if self._session.state not in (PhoneCameraState.READY, PhoneCameraState.STREAMING):
                raise PhoneCameraError(
                    "The phone camera session has ended. Create a fresh phone "
                    "connection before starting another capture."
                )
            timestamp_arguments = ()
            if timestamp_domain is RecordingTimestampDomain.MONOTONIC:
                domain_shift = time.monotonic() - time.time()
                timestamp_arguments = ("-itsoffset", f"{domain_shift:.6f}")
            return (
                "-thread_queue_size",
                "512",
                "-f",
                "nut",
                *timestamp_arguments,
                "-listen",
                "1",
                "-i",
                f"tcp://{_DEVELOPMENT_LOOPBACK_ADDRESS}:{_RELAY_BRIDGE_PORT}",
            )

        def build(address: str, port: int, path: str) -> tuple[str, ...]:
            # The bounded probe matches the frame proof: default probing holds
            # the first decoded phone frame back around five seconds, which
            # pushes the grid's first preview frame past the desktop
            # first-frame watchdog.
            return (
                "-thread_queue_size",
                "512",
                "-probesize",
                "500000",
                "-analyzeduration",
                "500000",
                "-fflags",
                "+nobuffer",
                "-flags",
                "low_delay",
                "-listen",
                "1",
                "-i",
                f"rtmp://{address}:{port}/{path}",
            )

        return self._session.with_endpoint(build)

    def redact_diagnostic(
        self,
        value: str,
        selection: PhysicalInputSelection,
    ) -> str:
        del selection  # the endpoint is fixed; redaction never needs selection identities
        return _redact_endpoint(value)

    def failure_message(
        self,
        diagnostic: str,
        selection: PhysicalInputSelection,
    ) -> str | None:
        if not any(
            camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME for camera in selection.cameras
        ):
            return None
        lowered = diagnostic.casefold()
        if not any(marker in lowered for marker in _PHONE_DIAGNOSTIC_MARKERS):
            return None
        if any(marker in lowered for marker in _LISTENER_FAILURE_MARKERS):
            return LISTENER_FAILURE_MESSAGE
        if any(marker in lowered for marker in _DISCONNECT_FAILURE_MARKERS):
            return DISCONNECT_FAILURE_MESSAGE
        return STREAM_FAILURE_MESSAGE


PROOF_PREVIEW_WIDTH = 640
PROOF_PREVIEW_HEIGHT = 360
PROOF_PREVIEW_FRAME_RATE = 10
PROOF_MINIMUM_FRAMES = 10
_PROOF_FRAME_RATE_TOLERANCE = 2.0
_VIDEO_STREAM_LINE = re.compile(r"Stream #\d+:\d+.*Video:\s*(?P<codec>[a-zA-Z0-9_]+)")
_VIDEO_STREAM_RESOLUTION = re.compile(r"(?P<width>\d{2,5})x(?P<height>\d{2,5})")
_VIDEO_STREAM_FRAME_RATE = re.compile(r"(?P<fps>\d+(?:\.\d+)?)\s+fps")


class PhoneCameraProofState(StrEnum):
    WAITING = "waiting"
    RECEIVING = "receiving"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class PhoneCameraProofSnapshot:
    """Identity-free facts about one in-app frame-proof capture."""

    state: PhoneCameraProofState
    frames_received: int
    input_codec: str | None
    input_width: int | None
    input_height: int | None
    input_frame_rate: float | None
    input_has_audio: bool
    first_frame_seconds: float | None

    def facts_complete(self) -> bool:
        return (
            self.input_codec is not None
            and self.input_width is not None
            and self.input_height is not None
        )

    def proves_profile(self, profile: PhoneCameraProfile) -> bool:
        """Decoded moving frames at the chosen codec and mode, portrait or landscape, video only."""
        return (
            self.frames_received >= PROOF_MINIMUM_FRAMES
            and self.input_codec == "h264"
            and (self.input_width, self.input_height)
            in (
                (profile.width, profile.height),
                (profile.height, profile.width),
            )
            and (
                self.input_frame_rate is None
                or abs(self.input_frame_rate - profile.frame_rate) <= _PROOF_FRAME_RATE_TOLERANCE
            )
            and not self.input_has_audio
        )

    def has_transposed_profile_frame(self, profile: PhoneCameraProfile) -> bool:
        """Return whether the phone sent the chosen frame in portrait orientation."""
        return (self.input_width, self.input_height) == (profile.height, profile.width)

    def mismatch_reason(self, profile: PhoneCameraProfile) -> str | None:
        """Plain-language reason a received stream cannot enter the camera grid."""
        if not self.facts_complete():
            return None
        if self.input_has_audio:
            return "the phone sent audio, which GazeCut never accepts from the phone camera"
        if self.input_codec != "h264":
            return "the phone sent an unsupported video format"
        if (self.input_width, self.input_height) not in (
            (profile.width, profile.height),
            (profile.height, profile.width),
        ):
            return (
                f"the phone sent {self.input_width} x {self.input_height} instead of "
                f"the {profile.operator_label} quality "
                f"({profile.width} x {profile.height} or portrait)"
            )
        if (
            self.input_frame_rate is not None
            and abs(self.input_frame_rate - profile.frame_rate) > _PROOF_FRAME_RATE_TOLERANCE
        ):
            return "the phone sent an unexpected frame rate"
        return None


class _ProofFacts:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = PhoneCameraProofState.WAITING
        self._frames_received = 0
        self._input_codec: str | None = None
        self._input_width: int | None = None
        self._input_height: int | None = None
        self._input_frame_rate: float | None = None
        self._input_has_audio = False
        self._first_frame_seconds: float | None = None
        self._started_at = time.monotonic()
        self._reading_input_description = True

    def record_frame(self) -> None:
        with self._lock:
            if self._frames_received == 0:
                self._first_frame_seconds = time.monotonic() - self._started_at
                self._state = PhoneCameraProofState.RECEIVING
            self._frames_received += 1

    def ingest_diagnostic_line(self, line: str) -> None:
        with self._lock:
            if line.startswith("Output #"):
                self._reading_input_description = False
            if self._reading_input_description and "Stream #" in line:
                if "Audio:" in line:
                    self._input_has_audio = True
                match = _VIDEO_STREAM_LINE.search(line)
                if match:
                    self._input_codec = match.group("codec").lower()
                    resolution = _VIDEO_STREAM_RESOLUTION.search(line)
                    if resolution:
                        self._input_width = int(resolution.group("width"))
                        self._input_height = int(resolution.group("height"))
                    frame_rate = _VIDEO_STREAM_FRAME_RATE.search(line)
                    if frame_rate:
                        self._input_frame_rate = float(frame_rate.group("fps"))

    def set_state(self, state: PhoneCameraProofState) -> None:
        with self._lock:
            self._state = state

    def snapshot(self) -> PhoneCameraProofSnapshot:
        with self._lock:
            return PhoneCameraProofSnapshot(
                state=self._state,
                frames_received=self._frames_received,
                input_codec=self._input_codec,
                input_width=self._input_width,
                input_height=self._input_height,
                input_frame_rate=self._input_frame_rate,
                input_has_audio=self._input_has_audio,
                first_frame_seconds=self._first_frame_seconds,
            )


class PhoneCameraFrameProof:
    """Prove decoded moving phone frames in-app before the chooser lists the camera.

    The proof owns one bounded FFmpeg listener on the session's private
    endpoint, decodes the phone stream to small preview frames, and reports
    identity-free snapshots. Stopping the proof releases the endpoint for the
    normal capture phases without ending the phone camera session.
    """

    def __init__(
        self,
        ffmpeg: Path,
        session: PhoneCameraSession,
        *,
        on_frame: Callable[[bytes], None],
        on_snapshot: Callable[[PhoneCameraProofSnapshot], None],
    ) -> None:
        self._ffmpeg = ffmpeg
        self._session = session
        self._on_frame = on_frame
        self._on_snapshot = on_snapshot
        self._facts = _ProofFacts()
        self._process: subprocess.Popen[bytes] | None = None
        self._stop_requested = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self._process is not None:
            raise PhoneCameraError("The phone camera frame proof is already active.")
        arguments = self._listener_arguments()
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                shell=False,
            )
        except OSError as exc:
            self._facts.set_state(PhoneCameraProofState.FAILED)
            raise PhoneCameraError(LISTENER_FAILURE_MESSAGE) from exc
        finally:
            for index in range(len(arguments)):
                arguments[index] = "<redacted>"

        process.args = ("<redacted>",)
        self._process = process
        self._threads = [
            threading.Thread(target=self._read_frames, name="phone-proof-frames", daemon=True),
            threading.Thread(target=self._read_diagnostics, name="phone-proof-facts", daemon=True),
            threading.Thread(target=self._watch_process, name="phone-proof-watch", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> PhoneCameraProofSnapshot:
        self._stop_requested.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=3.0)
            except OSError:
                pass
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
        self._facts.set_state(PhoneCameraProofState.STOPPED)
        return self._facts.snapshot()

    def snapshot(self) -> PhoneCameraProofSnapshot:
        return self._facts.snapshot()

    def _listener_arguments(self) -> list[str]:
        # Unlike the capture-phase listener, the proof runs without
        # `+nobuffer`/`low_delay`: on the pinned FFmpeg those flags abort a
        # single-input RTMP listener with a demux I/O error. The bounded probe
        # keeps the first live preview frame under one second instead.
        def build(address: str, port: int, path: str) -> list[str]:
            return [
                str(self._ffmpeg),
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "info",
                "-nostdin",
                "-probesize",
                "500000",
                "-analyzeduration",
                "500000",
                "-listen",
                "1",
                "-i",
                f"rtmp://{address}:{port}/{path}",
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                (
                    f"setpts=PTS-STARTPTS,fps={PROOF_PREVIEW_FRAME_RATE},"
                    f"scale={PROOF_PREVIEW_WIDTH}:{PROOF_PREVIEW_HEIGHT}:"
                    "force_original_aspect_ratio=decrease,"
                    f"pad={PROOF_PREVIEW_WIDTH}:{PROOF_PREVIEW_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black"
                ),
                "-fps_mode",
                "passthrough",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ]

        return self._session.with_endpoint(build)

    def _read_frames(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        frame_size = PROOF_PREVIEW_WIDTH * PROOF_PREVIEW_HEIGHT * 3
        last_preview_at = 0.0
        while not self._stop_requested.is_set():
            frame = _read_exactly(process.stdout, frame_size)
            if frame is None:
                return
            self._facts.record_frame()
            now = time.monotonic()
            if now - last_preview_at >= 0.1:
                last_preview_at = now
                self._on_frame(frame)
            self._on_snapshot(self._facts.snapshot())

    def _read_diagnostics(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while not self._stop_requested.is_set():
            raw_line = process.stderr.readline()
            if not raw_line:
                return
            self._facts.ingest_diagnostic_line(raw_line.decode("utf-8", errors="replace").strip())

    def _watch_process(self) -> None:
        process = self._process
        if process is None:
            return
        while process.poll() is None:
            self._on_snapshot(self._facts.snapshot())
            self._stop_requested.wait(0.5)
        if self._stop_requested.is_set():
            return
        self._facts.set_state(PhoneCameraProofState.FAILED)
        self._on_snapshot(self._facts.snapshot())


def _read_exactly(stream: IO[bytes], byte_count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < byte_count:
        chunk = stream.read(byte_count - len(chunks))
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)
