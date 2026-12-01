from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from gazecut.application_directories import (
    ensure_private_application_directory,
    protect_private_application_file,
)
from gazecut.media.devices import (
    CameraInput,
    DeviceModeCatalog,
    PhysicalInputSelection,
    select_preferred_video_mode,
    select_resource_efficient_video_mode,
)

OPTIMIZATION_SCHEMA_VERSION = 1
MAXIMUM_OPTIMIZATION_RECORDS = 32
_GIB = 1024**3
_HARDWARE_ENCODERS = frozenset({"h264_nvenc", "h264_qsv", "h264_amf"})


class CaptureOptimizationError(ValueError):
    """Raised when local optimization data violates its bounded schema."""


class CapturePreset(StrEnum):
    RELIABLE = "reliable"
    BALANCED = "balanced"
    QUALITY = "quality"

    @property
    def label(self) -> str:
        return {
            CapturePreset.RELIABLE: "Reliable",
            CapturePreset.BALANCED: "Balanced",
            CapturePreset.QUALITY: "Higher quality",
        }[self]


class CaptureLoadLevel(StrEnum):
    HEADROOM = "headroom"
    BALANCED = "balanced"
    CONSTRAINED = "constrained"


@dataclass(frozen=True)
class MachineCapacity:
    logical_processors: int
    total_memory_bytes: int
    encoder: str

    def __post_init__(self) -> None:
        if self.logical_processors <= 0 or self.total_memory_bytes < 0:
            raise ValueError("Machine capacity values are invalid.")
        if not self.encoder:
            raise ValueError("Machine capacity requires the tested encoder name.")


@dataclass(frozen=True)
class CaptureResourceSample:
    captured_at_monotonic: float
    logical_processors: int
    system_total_cpu_seconds: float
    system_idle_cpu_seconds: float
    gazecut_cpu_seconds: float
    ffmpeg_cpu_seconds: float
    gazecut_working_set_bytes: int
    ffmpeg_working_set_bytes: int


@dataclass(frozen=True)
class CaptureLoadAssessment:
    level: CaptureLoadLevel
    system_cpu_percent: float
    gazecut_and_ffmpeg_cpu_percent: float
    gazecut_working_set_mb: float
    ffmpeg_working_set_mb: float


@dataclass(frozen=True)
class CaptureOptimizationRecord:
    machine_key: str
    setup_key: str
    preset: CapturePreset
    verified_at_utc: str


@dataclass(frozen=True)
class CaptureOptimizationLoadResult:
    records: tuple[CaptureOptimizationRecord, ...]
    quarantined_path: Path | None = None


def detect_machine_capacity(encoder: str) -> MachineCapacity:
    """Read bounded local machine facts without retaining hardware identities."""
    return MachineCapacity(
        logical_processors=os.cpu_count() or 1,
        total_memory_bytes=_total_physical_memory_bytes(),
        encoder=encoder,
    )


def recommended_capture_preset(
    capacity: MachineCapacity,
    *,
    camera_count: int,
) -> CapturePreset:
    if not 1 <= camera_count <= 4:
        raise ValueError("Capture optimization supports one through four cameras.")
    hardware_encoder = capacity.encoder in _HARDWARE_ENCODERS
    if (
        hardware_encoder
        and capacity.logical_processors >= 16
        and capacity.total_memory_bytes >= 24 * _GIB
    ):
        return CapturePreset.QUALITY
    if (
        hardware_encoder
        and capacity.logical_processors >= 6
        and capacity.total_memory_bytes >= 8 * _GIB
    ):
        return CapturePreset.BALANCED
    return CapturePreset.RELIABLE


def select_video_mode_for_preset(
    modes,
    *,
    preset: CapturePreset,
    camera_count: int,
):
    if preset is CapturePreset.RELIABLE:
        return select_resource_efficient_video_mode(modes)
    if preset is CapturePreset.QUALITY or camera_count <= 2:
        return select_preferred_video_mode(modes)
    return select_resource_efficient_video_mode(modes)


def selection_for_preset(
    video_catalogs: tuple[DeviceModeCatalog, ...],
    selection: PhysicalInputSelection,
    preset: CapturePreset,
) -> PhysicalInputSelection:
    from gazecut.phone_camera import PHONE_CAMERA_BACKEND_NAME

    catalogs_by_id = {catalog.device.stable_id: catalog for catalog in video_catalogs}
    cameras: list[CameraInput] = []
    for camera in selection.cameras:
        catalog = catalogs_by_id.get(camera.device.stable_id)
        if catalog is None:
            if camera.device.backend_name == PHONE_CAMERA_BACKEND_NAME:
                # The phone camera is an extra slot beyond the probed catalogs
                # and streams one fixed profile; presets never adjust it.
                cameras.append(camera)
                continue
            raise CaptureOptimizationError("The selected camera is not in the current inventory.")
        mode = select_video_mode_for_preset(
            catalog.video_modes,
            preset=preset,
            camera_count=len(selection.cameras),
        )
        cameras.append(CameraInput(camera.device, mode))
    return PhysicalInputSelection(
        tuple(cameras),
        selection.microphone,
        selection.director_camera_index,
    )


def next_lower_preset(preset: CapturePreset) -> CapturePreset | None:
    if preset is CapturePreset.QUALITY:
        return CapturePreset.BALANCED
    if preset is CapturePreset.BALANCED:
        return CapturePreset.RELIABLE
    return None


def machine_fingerprint(capacity: MachineCapacity, ffmpeg_version: str) -> str:
    return _digest(
        {
            "platform": platform.system(),
            "machine": platform.machine(),
            "logical_processors": capacity.logical_processors,
            "total_memory_bytes": capacity.total_memory_bytes,
            "encoder": capacity.encoder,
            "ffmpeg_version": ffmpeg_version,
        }
    )


def setup_fingerprint(selection: PhysicalInputSelection) -> str:
    return _digest(
        {
            "cameras": [camera.device.stable_id for camera in selection.cameras],
            "microphone": selection.microphone.device.stable_id,
        }
    )


def sample_capture_resources(ffmpeg_process_id: int) -> CaptureResourceSample | None:
    """Sample reviewed platform counters, or return no evidence when unavailable."""
    if ffmpeg_process_id <= 0:
        return None
    try:
        if os.name == "nt":
            from gazecut.windows_capture_resources import sample_capture_resources as sample_windows

            return sample_windows(ffmpeg_process_id)
        if sys.platform.startswith("linux"):
            from gazecut.linux_capture_resources import sample_capture_resources as sample_linux

            return sample_linux(ffmpeg_process_id)
        # macOS remains deliberately conservative until its native sampler is reviewed.
        return None
    except OSError:
        return None


def assess_capture_load(
    start: CaptureResourceSample,
    end: CaptureResourceSample,
) -> CaptureLoadAssessment:
    if start.logical_processors != end.logical_processors:
        raise ValueError("Capture resource samples use different processor counts.")
    elapsed = end.captured_at_monotonic - start.captured_at_monotonic
    total_cpu = end.system_total_cpu_seconds - start.system_total_cpu_seconds
    idle_cpu = end.system_idle_cpu_seconds - start.system_idle_cpu_seconds
    process_cpu = (
        end.gazecut_cpu_seconds
        - start.gazecut_cpu_seconds
        + end.ffmpeg_cpu_seconds
        - start.ffmpeg_cpu_seconds
    )
    if elapsed <= 0 or total_cpu <= 0 or idle_cpu < 0 or process_cpu < 0:
        raise ValueError("Capture resource samples are not monotonic.")
    system_cpu_percent = _bounded_percent((total_cpu - idle_cpu) / total_cpu * 100)
    combined_cpu_percent = _bounded_percent(process_cpu / elapsed / end.logical_processors * 100)
    if system_cpu_percent >= 85 or combined_cpu_percent >= 70:
        level = CaptureLoadLevel.CONSTRAINED
    elif system_cpu_percent <= 65 and combined_cpu_percent <= 35:
        level = CaptureLoadLevel.HEADROOM
    else:
        level = CaptureLoadLevel.BALANCED
    return CaptureLoadAssessment(
        level=level,
        system_cpu_percent=round(system_cpu_percent, 1),
        gazecut_and_ffmpeg_cpu_percent=round(combined_cpu_percent, 1),
        gazecut_working_set_mb=round(end.gazecut_working_set_bytes / 1024**2, 1),
        ffmpeg_working_set_mb=round(end.ffmpeg_working_set_bytes / 1024**2, 1),
    )


class CaptureOptimizationStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_optimization_path()

    def load(self) -> CaptureOptimizationLoadResult:
        if not self.path.exists():
            return CaptureOptimizationLoadResult(())
        try:
            ensure_private_application_directory(self.path.parent)
            protect_private_application_file(self.path)
        except OSError as exc:
            raise CaptureOptimizationError(
                "Could not protect the local capture optimization store."
            ) from exc
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            records = _records_from_payload(payload)
        except (OSError, json.JSONDecodeError, CaptureOptimizationError, TypeError) as exc:
            quarantined = _quarantine_corrupt_file(self.path)
            if quarantined is None:
                raise CaptureOptimizationError(
                    f"Could not read or preserve corrupt capture optimization data: {exc}"
                ) from exc
            return CaptureOptimizationLoadResult((), quarantined)
        return CaptureOptimizationLoadResult(records)

    def matching(self, machine_key: str, setup_key: str) -> CaptureOptimizationRecord | None:
        _validate_digest(machine_key, "machine")
        _validate_digest(setup_key, "setup")
        return next(
            (
                record
                for record in self.load().records
                if record.machine_key == machine_key and record.setup_key == setup_key
            ),
            None,
        )

    def remember(
        self,
        machine_key: str,
        setup_key: str,
        preset: CapturePreset,
    ) -> CaptureOptimizationRecord:
        _validate_digest(machine_key, "machine")
        _validate_digest(setup_key, "setup")
        loaded = self.load()
        record = CaptureOptimizationRecord(
            machine_key=machine_key,
            setup_key=setup_key,
            preset=preset,
            verified_at_utc=datetime.now(UTC).isoformat(),
        )
        records = [
            candidate
            for candidate in loaded.records
            if not (candidate.machine_key == machine_key and candidate.setup_key == setup_key)
        ]
        records.insert(0, record)
        _atomic_write_json(
            self.path,
            {
                "schema_version": OPTIMIZATION_SCHEMA_VERSION,
                "records": [
                    {
                        "machine_key": candidate.machine_key,
                        "setup_key": candidate.setup_key,
                        "preset": candidate.preset.value,
                        "verified_at_utc": candidate.verified_at_utc,
                    }
                    for candidate in records[:MAXIMUM_OPTIMIZATION_RECORDS]
                ],
            },
        )
        return record


def default_optimization_path() -> Path:
    from gazecut.application_directories import resolve_application_directories

    return resolve_application_directories().capture_optimization


def _records_from_payload(payload: Any) -> tuple[CaptureOptimizationRecord, ...]:
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise CaptureOptimizationError("Unsupported capture optimization schema.")
    raw_records = payload.get("records")
    if not isinstance(raw_records, list) or len(raw_records) > MAXIMUM_OPTIMIZATION_RECORDS:
        raise CaptureOptimizationError("Capture optimization records are invalid.")
    records: list[CaptureOptimizationRecord] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_records:
        if not isinstance(raw, dict):
            raise CaptureOptimizationError("A capture optimization record is invalid.")
        if set(raw) != {"machine_key", "setup_key", "preset", "verified_at_utc"}:
            raise CaptureOptimizationError("Capture optimization fields are invalid.")
        machine_key = raw.get("machine_key")
        setup_key = raw.get("setup_key")
        preset_value = raw.get("preset")
        verified_at = raw.get("verified_at_utc")
        if not all(isinstance(value, str) for value in raw.values()):
            raise CaptureOptimizationError("Capture optimization fields must be text.")
        assert isinstance(machine_key, str)
        assert isinstance(setup_key, str)
        assert isinstance(preset_value, str)
        assert isinstance(verified_at, str)
        _validate_digest(machine_key, "machine")
        _validate_digest(setup_key, "setup")
        try:
            preset = CapturePreset(preset_value)
            verified_timestamp = datetime.fromisoformat(verified_at)
        except ValueError as exc:
            raise CaptureOptimizationError("Capture optimization values are invalid.") from exc
        if verified_timestamp.tzinfo is None:
            raise CaptureOptimizationError("Capture optimization timestamp needs a timezone.")
        identity = (machine_key, setup_key)
        if identity in seen:
            raise CaptureOptimizationError("Capture optimization records must be unique.")
        seen.add(identity)
        records.append(CaptureOptimizationRecord(machine_key, setup_key, preset, verified_at))
    return tuple(records)


def _digest(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_digest(value: str, label: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise CaptureOptimizationError(f"The {label} compatibility key is invalid.")


def _bounded_percent(value: float) -> float:
    return min(max(value, 0.0), 100.0)


def _quarantine_corrupt_file(path: Path) -> Path | None:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    quarantined = path.with_name(f"{path.name}.corrupt.{timestamp}")
    try:
        protect_private_application_file(path)
        os.replace(path, quarantined)
    except OSError:
        return None
    return quarantined


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    ensure_private_application_directory(path.parent)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        protect_private_application_file(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _total_physical_memory_bytes() -> int:
    if os.name != "nt":
        return 0
    from gazecut.windows_capture_resources import total_physical_memory_bytes

    return total_physical_memory_bytes()
