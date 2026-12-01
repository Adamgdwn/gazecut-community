from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import asdict, dataclass
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from gazecut import __version__
from gazecut.describe import (
    DescribeError,
    TranscriptionRuntime,
    verify_transcription_inference,
)
from gazecut.media.ffmpeg import locate_ffmpeg, probe_ffmpeg
from gazecut.media.preview import PreviewSpec
from gazecut.media.probe import probe_media
from gazecut.runtime_paths import face_landmarker_model_path
from gazecut.session import SwitchEvent
from gazecut.vision.mediapipe_adapter import MediaPipeVideoObserver
from gazecut.vision.observation import ObservationConfig
from gazecut.workflow import CompletedSession, SyntheticDemoWorkflow

SELF_TEST_SOURCE_SPEC = PreviewSpec(width=640, height=360, fps=30)
SELF_TEST_PREVIEW_SPEC = PreviewSpec(width=640, height=360, fps=10)
SELF_TEST_FINAL_SPEC = PreviewSpec(width=320, height=180, fps=30)
SELF_TEST_MINIMUM_PREVIEW_FRAMES = 65


class SelfTestError(RuntimeError):
    """Raised when the packaged synthetic media path cannot prove its contract."""


@dataclass(frozen=True)
class SelfTestResult:
    app_version: str
    ffmpeg_version: str
    ffprobe_version: str
    encoder: str
    source_duration_seconds: float
    final_duration_seconds: float
    switch_events: tuple[SwitchEvent, ...]
    sampled_shots: int
    vision_runtime_ready: bool
    transcription_runtime_ready: bool
    transcription_inference_ready: bool
    transcription_engine: str
    transcription_engine_version: str
    transcription_model: str
    transcription_backend: str
    transcription_backend_version: str
    source_preserved: bool
    capture_process_cleaned: bool

    def to_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "switch_events": [asdict(event) for event in self.switch_events],
        }


def run_self_test() -> SelfTestResult:
    """Exercise discovery, capture, directing, rendering, validation, and cleanup."""
    transcription = _validate_local_transcription()
    _validate_local_vision()
    executables = locate_ffmpeg()
    report = probe_ffmpeg(executables)
    encoder = report.capabilities.selected_h264_encoder
    if not report.synthetic_ready or encoder is None:
        problems = "; ".join(report.synthetic_problems)
        raise SelfTestError(f"The packaged media toolchain is not ready. {problems}")

    with TemporaryDirectory(prefix="GazeCut-self-test-") as temporary:
        output_root = Path(temporary)
        workflow = SyntheticDemoWorkflow(
            executables,
            ffmpeg_version=report.ffmpeg_version,
            encoder=encoder,
            output_root=output_root,
            source_spec=SELF_TEST_SOURCE_SPEC,
            preview_spec=SELF_TEST_PREVIEW_SPEC,
            final_spec=SELF_TEST_FINAL_SPEC,
        )
        session = workflow.start_recording()
        try:
            if session.frames.wait_for_frame(8.0) is None:
                raise SelfTestError("The synthetic recording did not publish a preview frame.")
            _wait_for_preview_frames(session, SELF_TEST_MINIMUM_PREVIEW_FRAMES, 15.0)
            workflow.stop_recording()
            source = workflow.finish_source_recording()
            source_hash = _sha256(source.paths.source_master)
            completed = CompletedSession(source, workflow.render_current())
        finally:
            if session.is_running:
                session.stop()

        final_info = probe_media(executables.ffprobe, completed.render.output_path)
        shot_hashes = _sample_shot_hashes(
            executables.ffmpeg,
            completed.render.output_path,
            final_info.duration_seconds,
            completed.source.events,
        )
        if len(completed.source.events) < 3 or len(set(shot_hashes)) < 3:
            raise SelfTestError(
                "The final video did not prove three distinct directed synthetic shots."
            )
        return SelfTestResult(
            app_version=__version__,
            ffmpeg_version=report.ffmpeg_version,
            ffprobe_version=report.ffprobe_version,
            encoder=encoder,
            source_duration_seconds=completed.source.media_info.duration_seconds,
            final_duration_seconds=completed.render.duration_seconds,
            switch_events=completed.source.events,
            sampled_shots=len(set(shot_hashes)),
            vision_runtime_ready=True,
            transcription_runtime_ready=True,
            transcription_inference_ready=True,
            transcription_engine=transcription.engine_name,
            transcription_engine_version=transcription.engine_version,
            transcription_model=transcription.model_name,
            transcription_backend=transcription.backend_name,
            transcription_backend_version=transcription.backend_version,
            source_preserved=(_sha256(completed.source.paths.source_master) == source_hash),
            capture_process_cleaned=not session.is_running,
        )


def _validate_local_transcription() -> TranscriptionRuntime:
    try:
        return verify_transcription_inference()
    except DescribeError as exc:
        raise SelfTestError(str(exc)) from exc


def _validate_local_vision() -> None:
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    try:
        with MediaPipeVideoObserver(
            face_landmarker_model_path(),
            ObservationConfig(smoothing_alpha=0.30),
        ) as observer:
            sample = observer.observe_rgb_frame(frame, 0)
    except Exception as exc:
        raise SelfTestError(f"The bundled local vision runtime failed: {exc}") from exc
    if sample.face_detected or sample.direction_vector is not None:
        raise SelfTestError("The local vision runtime reported a face in the blank test frame.")


def _wait_for_preview_frames(session, minimum_frames: int, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if session.frames.published_frames >= minimum_frames:
            return
        if session.error_message is not None:
            raise SelfTestError(f"Synthetic recording stopped early. {session.error_message}")
        time.sleep(0.05)
    raise SelfTestError(
        f"Synthetic recording published fewer than {minimum_frames} preview frames."
    )


def _sample_shot_hashes(
    ffmpeg: Path,
    media_path: Path,
    duration_seconds: float,
    events: tuple[SwitchEvent, ...],
) -> tuple[str, ...]:
    boundaries = [event.at_ms / 1000 for event in events] + [duration_seconds]
    sample_times = [(start + end) / 2 for start, end in pairwise(boundaries) if end > start]
    hashes: list[str] = []
    for sample_time in sample_times:
        completed = subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{sample_time:.3f}",
                "-i",
                str(media_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=64:36",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            check=False,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        )
        if completed.returncode != 0 or not completed.stdout:
            raise SelfTestError(
                f"Could not sample the directed output at {sample_time:.3f} seconds."
            )
        hashes.append(hashlib.sha256(completed.stdout).hexdigest())
    return tuple(hashes)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()
