from __future__ import annotations

import json
import os
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

from gazecut.application_directories import (
    ensure_private_application_directory,
    protect_private_application_file,
    write_private_application_text,
)

LEGACY_SETTINGS_SCHEMA_VERSION = 1
SETTINGS_SCHEMA_VERSION = 5
MAXIMUM_RECENT_OUTPUT_ROOTS = 5
MAXIMUM_DISMISSED_RECOVERY_SESSIONS = 100
_CAMERA_LINK_PROFILE_IDENTITY_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_VALID_LLM_PRESETS = frozenset(
    {
        "none",
        "auto",
        "claude_subscription",
        "chatgpt_subscription",
        "ollama",
        "openai",
        "anthropic",
        "openrouter",
        "custom",
    }
)
_MAX_LLM_API_KEY_LEN = 512
_MAX_LLM_BASE_URL_LEN = 2048
_MAX_LLM_MODEL_LEN = 256
_SETTINGS_LOCK = RLock()
_CREDENTIAL_CHANGE_LOCK = RLock()


@contextmanager
def _locked(lock):
    # Native credential calls never hold the settings lock: recording-related
    # preference writes must remain responsive while an OS prompt is open.
    with lock:
        yield


class SettingsDataError(ValueError):
    """Raised when persisted application settings violate the local schema."""


@dataclass(frozen=True)
class ApplicationSettings:
    recent_output_roots: tuple[Path, ...] = ()
    camera_link_profile_identity: str | None = None
    dismissed_recovery_session_roots: tuple[Path, ...] = ()
    llm_preset: str | None = None
    llm_api_key: str | None = field(default=None, repr=False)
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_credential_ref: str | None = None
    llm_pending_credential_ref: str | None = None
    llm_retired_credential_refs: tuple[str, ...] = ()
    llm_key_migration_required: bool = False


@dataclass(frozen=True)
class SettingsLoadResult:
    settings: ApplicationSettings
    quarantined_path: Path | None = None


def default_settings_path() -> Path:
    from gazecut.application_directories import resolve_application_directories

    return resolve_application_directories().settings


@_locked(_SETTINGS_LOCK)
def load_settings(path: Path | None = None) -> SettingsLoadResult:
    settings_path = path or default_settings_path()
    if not settings_path.exists():
        return SettingsLoadResult(ApplicationSettings())
    try:
        ensure_private_application_directory(settings_path.parent)
        protect_private_application_file(settings_path)
    except OSError as exc:
        raise SettingsDataError("Could not protect the local settings file.") from exc
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
        settings = _settings_from_payload(payload)
    except (OSError, json.JSONDecodeError, SettingsDataError, TypeError):
        quarantined = _quarantine_corrupt_settings(settings_path)
        if quarantined is None:
            raise SettingsDataError("Could not read or preserve corrupt settings.") from None
        return SettingsLoadResult(ApplicationSettings(), quarantined)
    return SettingsLoadResult(settings)


@_locked(_SETTINGS_LOCK)
def remember_output_root(output_root: Path, path: Path | None = None) -> ApplicationSettings:
    settings_path = path or default_settings_path()
    loaded = load_settings(settings_path)
    normalized = output_root.expanduser().resolve(strict=False)
    roots = [normalized]
    roots.extend(root for root in loaded.settings.recent_output_roots if root != normalized)
    settings = replace(
        loaded.settings,
        recent_output_roots=tuple(roots[:MAXIMUM_RECENT_OUTPUT_ROOTS]),
    )
    _write_settings(settings_path, settings)
    return settings


@_locked(_SETTINGS_LOCK)
def get_or_create_camera_link_profile_identity(path: Path | None = None) -> str:
    """Return one private random installation identity for profile compatibility.

    The value is app-owned and contains no phone, endpoint, hardware, or account
    identity. It is persisted only in the private local settings file so a fresh
    Camera Link transport session can still match an explicitly saved calibration.
    """
    settings_path = path or default_settings_path()
    loaded = load_settings(settings_path)
    existing = loaded.settings.camera_link_profile_identity
    if existing is not None:
        return existing
    identity = secrets.token_hex(32)
    settings = replace(loaded.settings, camera_link_profile_identity=identity)
    _write_settings(settings_path, settings)
    return identity


@_locked(_SETTINGS_LOCK)
def dismiss_recovery_session(
    session_root: Path,
    path: Path | None = None,
) -> ApplicationSettings:
    """Remember that one interrupted session should no longer be announced."""
    settings_path = path or default_settings_path()
    loaded = load_settings(settings_path)
    normalized = session_root.expanduser().resolve(strict=False)
    dismissed = [normalized]
    dismissed.extend(
        root for root in loaded.settings.dismissed_recovery_session_roots if root != normalized
    )
    settings = replace(
        loaded.settings,
        dismissed_recovery_session_roots=tuple(dismissed[:MAXIMUM_DISMISSED_RECOVERY_SESSIONS]),
    )
    _write_settings(settings_path, settings)
    return settings


def resolve_llm_settings(settings: ApplicationSettings) -> ApplicationSettings:
    """Resolve only the selected saved key on a worker; never migrate implicitly."""
    from gazecut.credentials import CredentialStoreError, NativeCredentialStore

    if settings.llm_preset in (
        None,
        "auto",
        "none",
        "ollama",
        "claude_subscription",
        "chatgpt_subscription",
    ):
        return replace(settings, llm_api_key=None)
    if settings.llm_key_migration_required:
        raise CredentialStoreError(
            "An older key remains in local settings. Open AI Description Settings and "
            "Save with Remember key to move it, or use a key for this session."
        )
    if settings.llm_credential_ref:
        key = NativeCredentialStore().read(settings.llm_credential_ref)
        if key is None:
            raise CredentialStoreError(
                "The saved key is missing on this computer. Enter it again in "
                "AI Description Settings, or use transcript only."
            )
        return replace(settings, llm_api_key=key)
    return settings


@_locked(_CREDENTIAL_CHANGE_LOCK)
def save_llm_settings(
    preset: str | None,
    api_key: str | None,
    base_url: str | None,
    model: str | None,
    path: Path | None = None,
    *,
    remember_key: bool = True,
) -> ApplicationSettings:
    """Stage, verify, commit, then retire keys. Call only on deliberate Save.

    A failed native write preserves the active key (or the legacy plaintext).
    Pending references make interrupted writes retryable without orphaning entries.
    This function returns persisted metadata, never the resolved key.
    """
    from gazecut.credentials import CredentialStoreError, NativeCredentialStore

    _settings_from_payload(
        {
            "schema_version": SETTINGS_SCHEMA_VERSION,
            "llm_preset": preset,
            "llm_api_key": api_key,
            "llm_base_url": base_url,
            "llm_model": model,
        }
    )
    settings_path = path or default_settings_path()
    current = load_settings(settings_path).settings
    # Finish earlier cleanup before allocating another reference, keeping the
    # journal bounded. A failure is visible and does not change the active key.
    if current.llm_retired_credential_refs:
        current = _remove_retired_credentials(settings_path, current)
    reference = None
    if (
        remember_key
        and api_key
        and preset
        not in (None, "auto", "none", "ollama", "claude_subscription", "chatgpt_subscription")
    ):
        reference = current.llm_pending_credential_ref or secrets.token_hex(16)
        current = replace(current, llm_pending_credential_ref=reference)
        current = _write_llm_settings(settings_path, current)
        NativeCredentialStore().write_verified(reference, api_key)
    retired = tuple(
        ref
        for ref in (current.llm_credential_ref, current.llm_pending_credential_ref)
        if ref and ref != reference
    )
    updated = replace(
        current,
        llm_preset=preset or None,
        llm_api_key=None,
        llm_key_migration_required=False,
        llm_base_url=base_url or None,
        llm_model=model or None,
        llm_credential_ref=reference,
        llm_pending_credential_ref=None,
        llm_retired_credential_refs=retired,
    )
    updated = _write_llm_settings(settings_path, updated)
    # Failure here leaves a durable tombstone. The old entry is no longer used,
    # but Remove saved key can retry deletion even after a restart.
    try:
        return _remove_retired_credentials(settings_path, updated)
    except CredentialStoreError:
        raise CredentialStoreError(
            "New settings were saved, but an unused key remains in the credential store. "
            "Unlock it and retry Save to finish cleanup, or use Remove saved key "
            "to discard saved description keys."
        ) from None


@_locked(_CREDENTIAL_CHANGE_LOCK)
def remove_llm_key(path: Path | None = None) -> ApplicationSettings:
    """Explicitly discard saved keys, including a legacy plaintext credential."""
    settings_path = path or default_settings_path()
    current = load_settings(settings_path).settings
    retired = tuple(
        dict.fromkeys(
            (
                *current.llm_retired_credential_refs,
                current.llm_credential_ref,
                current.llm_pending_credential_ref,
            )
        )
    )
    updated = replace(
        current,
        llm_api_key=None,
        llm_key_migration_required=False,
        llm_credential_ref=None,
        llm_pending_credential_ref=None,
        llm_retired_credential_refs=tuple(ref for ref in retired if ref),
    )
    updated = _write_llm_settings(settings_path, updated)
    return _remove_retired_credentials(settings_path, updated)


def _remove_retired_credentials(path: Path, settings: ApplicationSettings) -> ApplicationSettings:
    from gazecut.credentials import NativeCredentialStore

    if not settings.llm_retired_credential_refs:
        return settings
    store = NativeCredentialStore()
    for reference in settings.llm_retired_credential_refs:
        store.remove(reference)
    updated = replace(settings, llm_retired_credential_refs=())
    return _write_llm_settings(path, updated)


@_locked(_SETTINGS_LOCK)
def _write_llm_settings(path: Path, settings: ApplicationSettings) -> ApplicationSettings:
    # A camera/recovery preference may change while the native store is busy.
    # Merge those fields at commit, retaining the live credential journal.
    latest = load_settings(path).settings
    merged = replace(
        settings,
        recent_output_roots=latest.recent_output_roots,
        camera_link_profile_identity=latest.camera_link_profile_identity,
        dismissed_recovery_session_roots=latest.dismissed_recovery_session_roots,
    )
    _write_settings(path, merged)
    return merged


def recovery_output_roots(
    default_output_root: Path,
    settings: ApplicationSettings,
) -> tuple[Path, ...]:
    ordered = [default_output_root.expanduser().resolve(strict=False)]
    ordered.extend(settings.recent_output_roots)
    unique: list[Path] = []
    for root in ordered:
        normalized = root.expanduser().resolve(strict=False)
        if normalized not in unique:
            unique.append(normalized)
    return tuple(unique)


def _settings_from_payload(payload: Any) -> ApplicationSettings:
    if not isinstance(payload, dict):
        raise SettingsDataError("Settings must contain a JSON object.")
    schema_version = payload.get("schema_version")
    if schema_version not in {LEGACY_SETTINGS_SCHEMA_VERSION, 2, 3, 4, SETTINGS_SCHEMA_VERSION}:
        raise SettingsDataError("Unsupported settings schema version.")
    raw_roots = payload.get("recent_output_roots", [])
    if not isinstance(raw_roots, list) or not all(isinstance(root, str) for root in raw_roots):
        raise SettingsDataError("Recent output roots must be a list of path strings.")
    if len(raw_roots) > MAXIMUM_RECENT_OUTPUT_ROOTS:
        raise SettingsDataError("Settings contain too many recent output roots.")
    roots: list[Path] = []
    for raw_root in raw_roots:
        if not raw_root.strip():
            raise SettingsDataError("Recent output roots cannot be empty.")
        root = Path(raw_root).expanduser()
        if not root.is_absolute():
            raise SettingsDataError("Recent output roots must be absolute.")
        normalized = root.resolve(strict=False)
        if normalized not in roots:
            roots.append(normalized)
    raw_identity = payload.get("camera_link_profile_identity")
    if schema_version == LEGACY_SETTINGS_SCHEMA_VERSION:
        if raw_identity is not None:
            raise SettingsDataError(
                "Legacy settings cannot contain a Camera Link profile identity."
            )
        identity = None
    else:
        if raw_identity is not None and (
            not isinstance(raw_identity, str)
            or _CAMERA_LINK_PROFILE_IDENTITY_PATTERN.fullmatch(raw_identity) is None
        ):
            raise SettingsDataError("Camera Link profile identity is invalid.")
        identity = raw_identity
    raw_dismissed_roots = payload.get("dismissed_recovery_session_roots", [])
    if schema_version < 4 and raw_dismissed_roots:
        raise SettingsDataError("Older settings cannot contain dismissed recovery session roots.")
    if not isinstance(raw_dismissed_roots, list) or not all(
        isinstance(root, str) for root in raw_dismissed_roots
    ):
        raise SettingsDataError("Dismissed recovery session roots must be a list of path strings.")
    if len(raw_dismissed_roots) > MAXIMUM_DISMISSED_RECOVERY_SESSIONS:
        raise SettingsDataError("Settings contain too many dismissed recovery sessions.")
    dismissed_roots: list[Path] = []
    for raw_root in raw_dismissed_roots:
        if not raw_root.strip():
            raise SettingsDataError("Dismissed recovery session roots cannot be empty.")
        root = Path(raw_root).expanduser()
        if not root.is_absolute():
            raise SettingsDataError("Dismissed recovery session roots must be absolute.")
        normalized = root.resolve(strict=False)
        if normalized not in dismissed_roots:
            dismissed_roots.append(normalized)
    raw_preset = payload.get("llm_preset")
    if raw_preset is not None and (
        not isinstance(raw_preset, str) or raw_preset not in _VALID_LLM_PRESETS
    ):
        raise SettingsDataError("LLM preset is invalid.")
    raw_api_key = payload.get("llm_api_key")
    if raw_api_key is not None and (
        not isinstance(raw_api_key, str) or len(raw_api_key) > _MAX_LLM_API_KEY_LEN
    ):
        raise SettingsDataError("LLM API key is invalid.")
    raw_base_url = payload.get("llm_base_url")
    if raw_base_url is not None and (
        not isinstance(raw_base_url, str) or len(raw_base_url) > _MAX_LLM_BASE_URL_LEN
    ):
        raise SettingsDataError("LLM base URL is invalid.")
    raw_model = payload.get("llm_model")
    if raw_model is not None and (
        not isinstance(raw_model, str) or len(raw_model) > _MAX_LLM_MODEL_LEN
    ):
        raise SettingsDataError("LLM model name is invalid.")
    from gazecut.credentials import REFERENCE_PATTERN

    reference = payload.get("llm_credential_ref")
    pending = payload.get("llm_pending_credential_ref")
    retired = payload.get("llm_retired_credential_refs", [])
    if not isinstance(retired, list) or len(retired) > 3 or any(v is None for v in retired):
        raise SettingsDataError("Saved key cleanup references are invalid.")
    refs = [value for value in (reference, pending, *retired) if value is not None]
    if any(not isinstance(value, str) or not REFERENCE_PATTERN.fullmatch(value) for value in refs):
        raise SettingsDataError("Saved key reference is invalid.")
    if len(set(refs)) != len(refs) or (reference and raw_api_key):
        raise SettingsDataError("Saved key references conflict.")
    if schema_version < 5 and refs:
        raise SettingsDataError("Older settings cannot contain saved key references.")
    return ApplicationSettings(
        recent_output_roots=tuple(roots),
        camera_link_profile_identity=identity,
        dismissed_recovery_session_roots=tuple(dismissed_roots),
        llm_preset=raw_preset,
        llm_api_key=raw_api_key,
        llm_base_url=raw_base_url,
        llm_model=raw_model,
        llm_credential_ref=reference,
        llm_pending_credential_ref=pending,
        llm_retired_credential_refs=tuple(retired),
        llm_key_migration_required=bool(raw_api_key),
    )


def _write_settings(path: Path, settings: ApplicationSettings) -> None:
    payload: dict[str, object] = {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "recent_output_roots": [str(root) for root in settings.recent_output_roots],
    }
    if settings.camera_link_profile_identity is not None:
        payload["camera_link_profile_identity"] = settings.camera_link_profile_identity
    if settings.dismissed_recovery_session_roots:
        payload["dismissed_recovery_session_roots"] = [
            str(root) for root in settings.dismissed_recovery_session_roots
        ]
    if settings.llm_preset is not None:
        payload["llm_preset"] = settings.llm_preset
    if settings.llm_key_migration_required and settings.llm_api_key:
        # Only preserve the existing legacy value during unrelated saves or an
        # incomplete migration. Never serialize a newly entered/session key.
        original = json.loads(path.read_text(encoding="utf-8"))
        if original.get("llm_api_key") != settings.llm_api_key:
            raise SettingsDataError("Cannot write a new API key to local settings.")
        payload["llm_api_key"] = settings.llm_api_key
    if settings.llm_credential_ref:
        payload["llm_credential_ref"] = settings.llm_credential_ref
    if settings.llm_pending_credential_ref:
        payload["llm_pending_credential_ref"] = settings.llm_pending_credential_ref
    if settings.llm_retired_credential_refs:
        payload["llm_retired_credential_refs"] = list(settings.llm_retired_credential_refs)
    if settings.llm_base_url is not None:
        payload["llm_base_url"] = settings.llm_base_url
    if settings.llm_model is not None:
        payload["llm_model"] = settings.llm_model
    _settings_from_payload(payload)
    _atomic_write_json(path, payload)


def _quarantine_corrupt_settings(path: Path) -> Path | None:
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
    write_private_application_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
