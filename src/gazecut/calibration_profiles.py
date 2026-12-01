from __future__ import annotations

import json
import os
import re
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gazecut.application_directories import (
    ensure_private_application_directory,
    protect_private_application_file,
)
from gazecut.calibration_workflow import CalibrationPhase, CalibrationStatus
from gazecut.director import CameraCalibration
from gazecut.physical_setup import (
    CALIBRATION_COMPATIBILITY_VERSION,
    MAX_CAMERA_SYNC_CORRECTION_FRAMES,
    PhysicalCalibrationQuality,
)

PROFILE_STORE_SCHEMA_VERSION = 2
LEGACY_PROFILE_STORE_SCHEMA_VERSION = 1
MAXIMUM_CALIBRATION_PROFILES = 50
MAXIMUM_PROFILE_NAME_LENGTH = 80
MAXIMUM_PROFILE_STORE_BYTES = 256 * 1024
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class CalibrationProfileError(ValueError):
    """A saved calibration profile or profile operation is invalid."""


class DuplicateCalibrationProfileNameError(CalibrationProfileError):
    """A profile name is already in use."""


class CalibrationProfileNotFoundError(CalibrationProfileError):
    """A requested profile no longer exists."""


@dataclass(frozen=True)
class CalibrationProfileReference:
    profile_id: str
    name: str
    revision: int

    def __post_init__(self) -> None:
        _validate_profile_id(self.profile_id)
        object.__setattr__(self, "name", normalize_profile_name(self.name))
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision <= 0
        ):
            raise CalibrationProfileError("Calibration profile revision must be positive.")

    def manifest_payload(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class AcceptedCalibration:
    calibrations: tuple[CameraCalibration, ...]
    quality: tuple[PhysicalCalibrationQuality, ...]
    sync_correction_frames: tuple[tuple[str, int], ...] = ()
    profile_reference: CalibrationProfileReference | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.calibrations) <= 4:
            raise CalibrationProfileError(
                "Accepted calibration requires between one and four cameras."
            )
        calibration_ids = tuple(item.camera_id for item in self.calibrations)
        expected_ids = tuple(f"camera_{index}" for index in range(1, len(calibration_ids) + 1))
        if calibration_ids != expected_ids:
            raise CalibrationProfileError(
                "Accepted calibration cameras must be contiguous and ordered."
            )
        if tuple(item.camera_id for item in self.quality) != calibration_ids:
            raise CalibrationProfileError(
                "Calibration quality must match the ordered calibrated cameras."
            )
        if not self.sync_correction_frames:
            object.__setattr__(
                self,
                "sync_correction_frames",
                tuple((camera_id, 0) for camera_id in calibration_ids),
            )
        _validate_sync_corrections(self.sync_correction_frames, calibration_ids)


@dataclass(frozen=True)
class CalibrationProfile:
    profile_id: str
    name: str
    created_at_utc: str
    updated_at_utc: str
    revision: int
    compatibility_version: int
    camera_compatibility_key: str
    calibrations: tuple[CameraCalibration, ...]
    quality: tuple[PhysicalCalibrationQuality, ...]
    sync_correction_frames: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        _validate_profile_id(self.profile_id)
        object.__setattr__(self, "name", normalize_profile_name(self.name))
        created = _parse_timestamp(self.created_at_utc)
        updated = _parse_timestamp(self.updated_at_utc)
        if updated < created:
            raise CalibrationProfileError(
                "Calibration profile update time cannot precede its creation time."
            )
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision <= 0
        ):
            raise CalibrationProfileError("Calibration profile revision must be positive.")
        if (
            isinstance(self.compatibility_version, bool)
            or not isinstance(self.compatibility_version, int)
            or self.compatibility_version <= 0
        ):
            raise CalibrationProfileError("Calibration compatibility version must be positive.")
        if not _SHA256_PATTERN.fullmatch(self.camera_compatibility_key):
            raise CalibrationProfileError(
                "Calibration profile camera compatibility key must be a SHA-256 digest."
            )
        AcceptedCalibration(
            self.calibrations,
            self.quality,
            self.sync_correction_frames,
        )

    @property
    def reference(self) -> CalibrationProfileReference:
        return CalibrationProfileReference(self.profile_id, self.name, self.revision)

    def accepted_calibration(self) -> AcceptedCalibration:
        return AcceptedCalibration(
            calibrations=self.calibrations,
            quality=self.quality,
            sync_correction_frames=self.sync_correction_frames,
            profile_reference=self.reference,
        )


@dataclass(frozen=True)
class CalibrationProfileLoadResult:
    profiles: tuple[CalibrationProfile, ...]
    quarantined_path: Path | None = None


class CalibrationProfileStore:
    """Own the versioned local profile registry and its failure isolation."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_calibration_profile_store_path()

    def load(self) -> CalibrationProfileLoadResult:
        if not self.path.exists():
            return CalibrationProfileLoadResult(())
        try:
            ensure_private_application_directory(self.path.parent)
            protect_private_application_file(self.path)
        except OSError as exc:
            raise CalibrationProfileError(
                "Could not protect the local calibration profile store."
            ) from exc
        try:
            if self.path.stat().st_size > MAXIMUM_PROFILE_STORE_BYTES:
                raise CalibrationProfileError(
                    "Calibration profile store exceeds its safe size limit."
                )
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            profiles = _profiles_from_payload(payload)
        except (OSError, RecursionError, ValueError, TypeError) as exc:
            quarantined = _quarantine_corrupt_store(self.path)
            if quarantined is None:
                raise CalibrationProfileError(
                    f"Could not read or preserve corrupt calibration profiles: {exc}"
                ) from exc
            return CalibrationProfileLoadResult((), quarantined)
        return CalibrationProfileLoadResult(profiles)

    def matching(self, camera_compatibility_key: str) -> CalibrationProfileLoadResult:
        return self.matching_any((camera_compatibility_key,))

    def matching_any(
        self,
        camera_compatibility_keys: Iterable[str],
    ) -> CalibrationProfileLoadResult:
        compatibility_keys = frozenset(camera_compatibility_keys)
        if not compatibility_keys:
            raise CalibrationProfileError("At least one camera compatibility key is required.")
        return self.matching_compatibilities(
            (CALIBRATION_COMPATIBILITY_VERSION, compatibility_key)
            for compatibility_key in compatibility_keys
        )

    def matching_compatibilities(
        self,
        compatibilities: Iterable[tuple[int, str]],
    ) -> CalibrationProfileLoadResult:
        accepted = frozenset(compatibilities)
        if not accepted:
            raise CalibrationProfileError("At least one camera compatibility is required.")
        for version, compatibility_key in accepted:
            if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
                raise CalibrationProfileError(
                    "Calibration profile compatibility version must be positive."
                )
            if not _SHA256_PATTERN.fullmatch(compatibility_key):
                raise CalibrationProfileError(
                    "Calibration profile camera compatibility key must be a SHA-256 digest."
                )
        loaded = self.load()
        profiles = tuple(
            sorted(
                (
                    profile
                    for profile in loaded.profiles
                    if (
                        profile.compatibility_version,
                        profile.camera_compatibility_key,
                    )
                    in accepted
                ),
                key=lambda profile: profile.name.casefold(),
            )
        )
        return CalibrationProfileLoadResult(profiles, loaded.quarantined_path)

    def validate_new_name(self, name: str) -> str:
        """Return the normalized name when a new profile can use it."""
        normalized_name = normalize_profile_name(name)
        _require_new_profile_slot(self.load().profiles, normalized_name)
        return normalized_name

    def create(
        self,
        name: str,
        camera_compatibility_key: str,
        accepted: AcceptedCalibration,
    ) -> CalibrationProfile:
        normalized_name = normalize_profile_name(name)
        if not _SHA256_PATTERN.fullmatch(camera_compatibility_key):
            raise CalibrationProfileError(
                "Calibration profile camera compatibility key must be a SHA-256 digest."
            )
        loaded = self.load()
        _require_new_profile_slot(loaded.profiles, normalized_name)
        timestamp = _utc_timestamp()
        profile = CalibrationProfile(
            profile_id=str(uuid.uuid4()),
            name=normalized_name,
            created_at_utc=timestamp,
            updated_at_utc=timestamp,
            revision=1,
            compatibility_version=CALIBRATION_COMPATIBILITY_VERSION,
            camera_compatibility_key=camera_compatibility_key,
            calibrations=accepted.calibrations,
            quality=accepted.quality,
            sync_correction_frames=accepted.sync_correction_frames,
        )
        self._write((*loaded.profiles, profile))
        return profile

    def rename(self, profile_id: str, name: str) -> CalibrationProfile:
        _validate_profile_id(profile_id)
        normalized_name = normalize_profile_name(name)
        loaded = self.load()
        current = _find_profile(loaded.profiles, profile_id)
        _require_unique_name(loaded.profiles, normalized_name, excluding_id=profile_id)
        if current.name == normalized_name:
            return current
        renamed = replace(
            current,
            name=normalized_name,
            revision=current.revision + 1,
            updated_at_utc=_utc_timestamp(),
        )
        self._write(
            tuple(
                renamed if profile.profile_id == profile_id else profile
                for profile in loaded.profiles
            )
        )
        return renamed

    def delete(self, profile_id: str) -> CalibrationProfile:
        _validate_profile_id(profile_id)
        loaded = self.load()
        current = _find_profile(loaded.profiles, profile_id)
        self._write(
            tuple(profile for profile in loaded.profiles if profile.profile_id != profile_id)
        )
        return current

    def update_sync_corrections(
        self,
        profile_id: str,
        corrections: tuple[tuple[str, int], ...],
    ) -> CalibrationProfile:
        _validate_profile_id(profile_id)
        loaded = self.load()
        current = _find_profile(loaded.profiles, profile_id)
        camera_ids = tuple(calibration.camera_id for calibration in current.calibrations)
        _validate_sync_corrections(corrections, camera_ids)
        if current.sync_correction_frames == corrections:
            return current
        updated = replace(
            current,
            sync_correction_frames=corrections,
            revision=current.revision + 1,
            updated_at_utc=_utc_timestamp(),
        )
        self._write(
            tuple(
                updated if profile.profile_id == profile_id else profile
                for profile in loaded.profiles
            )
        )
        return updated

    def migrate_compatibility(
        self,
        profile_id: str,
        camera_compatibility_key: str,
    ) -> CalibrationProfile:
        """Accept only an idempotent current-strategy binding; older vectors need recapture."""
        _validate_profile_id(profile_id)
        if not _SHA256_PATTERN.fullmatch(camera_compatibility_key):
            raise CalibrationProfileError(
                "Calibration profile camera compatibility key must be a SHA-256 digest."
            )
        loaded = self.load()
        current = _find_profile(loaded.profiles, profile_id)
        if current.compatibility_version != CALIBRATION_COMPATIBILITY_VERSION:
            raise CalibrationProfileError(
                "An earlier single-camera calibration cannot be relabeled for multi-view "
                "directing; complete one new calibration."
            )
        if current.camera_compatibility_key != camera_compatibility_key:
            raise CalibrationProfileError(
                "A calibration profile cannot be rebound to different camera hardware."
            )
        return current

    def _write(self, profiles: tuple[CalibrationProfile, ...]) -> None:
        payload = {
            "schema_version": PROFILE_STORE_SCHEMA_VERSION,
            "profiles": [_profile_payload(profile) for profile in profiles],
        }
        _atomic_write_json(self.path, payload)


def accepted_calibration_from_status(status: CalibrationStatus) -> AcceptedCalibration:
    if status.phase is not CalibrationPhase.COMPLETE or not status.director_ready:
        raise CalibrationProfileError("Physical recording requires a completed live calibration.")
    quality: list[PhysicalCalibrationQuality] = []
    for target in status.targets:
        if (
            not target.complete
            or target.valid_sample_count <= 0
            or target.retained_sample_count <= 0
            or target.dispersion_degrees is None
        ):
            raise CalibrationProfileError(
                "Physical recording requires complete calibration quality evidence."
            )
        quality.append(
            PhysicalCalibrationQuality(
                camera_id=target.camera_id,
                valid_sample_count=target.valid_sample_count,
                retained_sample_count=target.retained_sample_count,
                dispersion_degrees=target.dispersion_degrees,
            )
        )
    return AcceptedCalibration(status.calibrations, tuple(quality))


def default_calibration_profile_store_path() -> Path:
    from gazecut.application_directories import resolve_application_directories

    return resolve_application_directories().calibration_profiles


def normalize_profile_name(name: str) -> str:
    if not isinstance(name, str):
        raise CalibrationProfileError("Calibration profile name must be text.")
    normalized = unicodedata.normalize("NFKC", name.strip())
    if not normalized:
        raise CalibrationProfileError("Calibration profile name is required.")
    if len(normalized) > MAXIMUM_PROFILE_NAME_LENGTH:
        raise CalibrationProfileError(
            f"Calibration profile name cannot exceed {MAXIMUM_PROFILE_NAME_LENGTH} characters."
        )
    if any(unicodedata.category(character).startswith("C") for character in normalized):
        raise CalibrationProfileError("Calibration profile name cannot contain control characters.")
    return normalized


def _profiles_from_payload(payload: Any) -> tuple[CalibrationProfile, ...]:
    if not isinstance(payload, dict):
        raise CalibrationProfileError("Calibration profile store must contain an object.")
    schema_version = payload.get("schema_version")
    if schema_version not in {
        LEGACY_PROFILE_STORE_SCHEMA_VERSION,
        PROFILE_STORE_SCHEMA_VERSION,
    }:
        raise CalibrationProfileError("Unsupported calibration profile store schema version.")
    raw_profiles = payload.get("profiles")
    if not isinstance(raw_profiles, list):
        raise CalibrationProfileError("Calibration profiles must be a list.")
    if len(raw_profiles) > MAXIMUM_CALIBRATION_PROFILES:
        raise CalibrationProfileError("Calibration profile store contains too many profiles.")
    profiles = tuple(
        _profile_from_payload(item, schema_version=schema_version) for item in raw_profiles
    )
    ids = tuple(profile.profile_id for profile in profiles)
    if len(set(ids)) != len(ids):
        raise CalibrationProfileError("Calibration profile ids must be unique.")
    seen_names: set[str] = set()
    for profile in profiles:
        name_key = profile.name.casefold()
        if name_key in seen_names:
            raise CalibrationProfileError("Calibration profile names must be unique.")
        seen_names.add(name_key)
    return profiles


def _profile_from_payload(payload: Any, *, schema_version: int) -> CalibrationProfile:
    if not isinstance(payload, dict):
        raise CalibrationProfileError("Each calibration profile must be an object.")
    raw_calibrations = payload.get("calibrations")
    raw_quality = payload.get("quality")
    if not isinstance(raw_calibrations, list) or not isinstance(raw_quality, list):
        raise CalibrationProfileError("Calibration profile calibrations and quality must be lists.")
    calibrations = tuple(_calibration_from_payload(item) for item in raw_calibrations)
    quality = tuple(_quality_from_payload(item) for item in raw_quality)
    if schema_version == LEGACY_PROFILE_STORE_SCHEMA_VERSION:
        sync_correction_frames = tuple((calibration.camera_id, 0) for calibration in calibrations)
    else:
        sync_correction_frames = _sync_corrections_from_payload(
            payload.get("sync_correction_frames")
        )
    return CalibrationProfile(
        profile_id=_require_string(payload, "profile_id"),
        name=_require_string(payload, "name"),
        created_at_utc=_require_string(payload, "created_at_utc"),
        updated_at_utc=_require_string(payload, "updated_at_utc"),
        revision=_require_integer(payload, "revision"),
        compatibility_version=_require_integer(payload, "compatibility_version"),
        camera_compatibility_key=_require_string(payload, "camera_compatibility_key"),
        calibrations=calibrations,
        quality=quality,
        sync_correction_frames=sync_correction_frames,
    )


def _calibration_from_payload(payload: Any) -> CameraCalibration:
    if not isinstance(payload, dict):
        raise CalibrationProfileError("Each saved camera calibration must be an object.")
    raw_vector = payload.get("direction_vector")
    if (
        not isinstance(raw_vector, list)
        or len(raw_vector) != 3
        or not all(_is_number(component) for component in raw_vector)
    ):
        raise CalibrationProfileError("Saved direction vectors require three numeric components.")
    return CameraCalibration(
        camera_id=_require_string(payload, "camera_id"),
        direction_vector=tuple(float(component) for component in raw_vector),
        acceptance_radius_degrees=_require_number(payload, "acceptance_radius_degrees"),
    )


def _quality_from_payload(payload: Any) -> PhysicalCalibrationQuality:
    if not isinstance(payload, dict):
        raise CalibrationProfileError("Each saved calibration quality item must be an object.")
    return PhysicalCalibrationQuality(
        camera_id=_require_string(payload, "camera_id"),
        valid_sample_count=_require_integer(payload, "valid_sample_count"),
        retained_sample_count=_require_integer(payload, "retained_sample_count"),
        dispersion_degrees=_require_number(payload, "dispersion_degrees"),
    )


def _profile_payload(profile: CalibrationProfile) -> dict[str, object]:
    return {
        "profile_id": profile.profile_id,
        "name": profile.name,
        "created_at_utc": profile.created_at_utc,
        "updated_at_utc": profile.updated_at_utc,
        "revision": profile.revision,
        "compatibility_version": profile.compatibility_version,
        "camera_compatibility_key": profile.camera_compatibility_key,
        "calibrations": [
            {
                "camera_id": calibration.camera_id,
                "direction_vector": list(calibration.direction_vector),
                "acceptance_radius_degrees": calibration.acceptance_radius_degrees,
            }
            for calibration in profile.calibrations
        ],
        "quality": [item.manifest_payload() for item in profile.quality],
        "sync_correction_frames": [
            {"camera_id": camera_id, "frames": frames}
            for camera_id, frames in profile.sync_correction_frames
        ],
    }


def _sync_corrections_from_payload(payload: Any) -> tuple[tuple[str, int], ...]:
    if not isinstance(payload, list):
        raise CalibrationProfileError("Saved camera timing corrections must be a list.")
    corrections: list[tuple[str, int]] = []
    for item in payload:
        if not isinstance(item, dict):
            raise CalibrationProfileError("Each saved camera timing correction must be an object.")
        corrections.append(
            (
                _require_string(item, "camera_id"),
                _require_integer(item, "frames"),
            )
        )
    return tuple(corrections)


def _validate_sync_corrections(
    corrections: tuple[tuple[str, int], ...],
    camera_ids: tuple[str, ...],
) -> None:
    if tuple(camera_id for camera_id, _frames in corrections) != camera_ids:
        raise CalibrationProfileError(
            "Camera timing corrections must match the ordered calibrated cameras."
        )
    if any(
        isinstance(frames, bool)
        or not isinstance(frames, int)
        or not -MAX_CAMERA_SYNC_CORRECTION_FRAMES <= frames <= MAX_CAMERA_SYNC_CORRECTION_FRAMES
        for _camera_id, frames in corrections
    ):
        raise CalibrationProfileError("Camera timing corrections must be within one second.")


def _require_unique_name(
    profiles: tuple[CalibrationProfile, ...],
    name: str,
    *,
    excluding_id: str | None = None,
) -> None:
    name_key = name.casefold()
    if any(
        profile.profile_id != excluding_id and profile.name.casefold() == name_key
        for profile in profiles
    ):
        raise DuplicateCalibrationProfileNameError(
            f'A calibration profile named "{name}" already exists.'
        )


def _require_new_profile_slot(
    profiles: tuple[CalibrationProfile, ...],
    name: str,
) -> None:
    _require_unique_name(profiles, name)
    if len(profiles) >= MAXIMUM_CALIBRATION_PROFILES:
        raise CalibrationProfileError(
            f"At most {MAXIMUM_CALIBRATION_PROFILES} calibration profiles can be saved."
        )


def _find_profile(
    profiles: tuple[CalibrationProfile, ...],
    profile_id: str,
) -> CalibrationProfile:
    for profile in profiles:
        if profile.profile_id == profile_id:
            return profile
    raise CalibrationProfileNotFoundError("The selected calibration profile no longer exists.")


def _validate_profile_id(profile_id: str) -> None:
    if not isinstance(profile_id, str):
        raise CalibrationProfileError("Calibration profile id must be text.")
    try:
        parsed = uuid.UUID(profile_id)
    except (ValueError, AttributeError) as exc:
        raise CalibrationProfileError("Calibration profile id must be a UUID.") from exc
    if str(parsed) != profile_id:
        raise CalibrationProfileError("Calibration profile id must use canonical UUID text.")


def _parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise CalibrationProfileError("Calibration profile timestamps must be text.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CalibrationProfileError("Calibration profile timestamp is invalid.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise CalibrationProfileError("Calibration profile timestamps must use UTC.")
    return parsed


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _require_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise CalibrationProfileError(f"Calibration profile {key} must be text.")
    return value


def _require_integer(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CalibrationProfileError(f"Calibration profile {key} must be an integer.")
    return value


def _is_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _require_number(payload: dict[str, Any], key: str) -> float:
    value = payload.get(key)
    if not _is_number(value):
        raise CalibrationProfileError(f"Calibration profile {key} must be numeric.")
    return float(value)


def _quarantine_corrupt_store(path: Path) -> Path | None:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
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
            json.dumps(payload, allow_nan=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        protect_private_application_file(temporary)
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        raise CalibrationProfileError("Calibration profiles could not be saved.") from exc
    finally:
        temporary.unlink(missing_ok=True)
