from __future__ import annotations

import json
from dataclasses import replace

import pytest

from gazecut import credentials, settings

KEY = "dummy-provider-credential"  # pragma: allowlist secret
NEW_KEY = "dummy-replacement-credential"  # pragma: allowlist secret


class MemoryBackend:
    def __init__(self):
        self.values = {}
        self.fail = None
        self.after_write = lambda: None

    def get_password(self, service, username):
        if self.fail == "read":
            raise RuntimeError(KEY)
        if self.fail == "verify":
            return "wrong"
        return self.values.get((service, username))

    def set_password(self, service, username, password):
        if self.fail == "write":
            raise RuntimeError(KEY)
        self.values[service, username] = password
        self.after_write()

    def delete_password(self, service, username):
        if self.fail == "delete":
            raise RuntimeError(KEY)
        del self.values[service, username]


@pytest.fixture
def backend(monkeypatch):
    backend = MemoryBackend()
    monkeypatch.setattr(credentials, "_native_backend", lambda: backend)
    return backend


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "llm_preset": "openai",
                "llm_api_key": KEY,
                "dismissed_recovery_session_roots": [str(tmp_path / "recovery")],
            }
        ),
        encoding="utf-8",
    )
    return path


def save(path, key=KEY, **kwargs):
    return settings.save_llm_settings("openai", key, None, "selected", path, **kwargs)


def test_migrate_verify_update_remove_and_preserve_other_settings(legacy, backend, tmp_path):
    assert settings.load_settings(legacy).settings.llm_key_migration_required
    first = save(legacy)
    assert not first.llm_key_migration_required
    assert KEY not in legacy.read_text()
    assert first.llm_api_key is None
    assert settings.resolve_llm_settings(first).llm_api_key == KEY
    assert first.dismissed_recovery_session_roots == (tmp_path / "recovery",)
    second = save(legacy, NEW_KEY)
    assert first.llm_credential_ref != second.llm_credential_ref
    assert list(backend.values.values()) == [NEW_KEY]
    settings.remember_output_root(tmp_path / "video", legacy)
    reloaded = settings.load_settings(legacy).settings
    assert settings.resolve_llm_settings(reloaded).llm_api_key == NEW_KEY
    settings.remove_llm_key(legacy)
    settings.remove_llm_key(legacy)
    assert backend.values == {}
    assert settings.load_settings(legacy).settings.llm_credential_ref is None


@pytest.mark.parametrize("failure", ["write", "read", "verify", "interrupt"])
def test_failed_migration_is_recoverable_and_reuses_pending_entry(legacy, backend, failure):
    backend.fail = failure
    if failure == "interrupt":

        def interrupt():
            raise KeyboardInterrupt

        backend.after_write = interrupt
    with pytest.raises((credentials.CredentialStoreError, KeyboardInterrupt)):
        save(legacy)
    failed = settings.load_settings(legacy).settings
    assert failed.llm_api_key == KEY
    assert failed.llm_key_migration_required
    assert failed.llm_credential_ref is None
    pending = failed.llm_pending_credential_ref
    backend.fail = None
    backend.after_write = lambda: None
    finished = save(legacy)
    assert finished.llm_credential_ref == pending
    assert len(backend.values) == 1
    assert KEY not in legacy.read_text()


def test_commit_failure_keeps_both_credentials_and_retry_finishes(legacy, backend, monkeypatch):
    first = save(legacy)
    original = settings._atomic_write_json

    def fail_commit(path, payload):
        if payload.get("llm_credential_ref") != first.llm_credential_ref:
            raise OSError("dummy private path")
        original(path, payload)

    monkeypatch.setattr(settings, "_atomic_write_json", fail_commit)
    with pytest.raises(OSError):
        save(legacy, NEW_KEY)
    loaded = settings.load_settings(legacy).settings
    assert settings.resolve_llm_settings(loaded).llm_api_key == KEY
    assert sorted(backend.values.values()) == sorted([KEY, NEW_KEY])
    monkeypatch.setattr(settings, "_atomic_write_json", original)
    save(legacy, NEW_KEY)
    assert list(backend.values.values()) == [NEW_KEY]


def test_failed_deletion_is_not_reported_as_removed_and_retry_survives_restart(legacy, backend):
    save(legacy)
    backend.fail = "delete"
    with pytest.raises(credentials.CredentialStoreError, match="could not be removed"):
        settings.remove_llm_key(legacy)
    loaded = settings.load_settings(legacy).settings
    assert loaded.llm_credential_ref is None
    assert loaded.llm_retired_credential_refs
    assert backend.values
    backend.fail = None
    settings.remove_llm_key(legacy)
    assert not backend.values
    assert not settings.load_settings(legacy).settings.llm_retired_credential_refs


def test_missing_locked_and_legacy_keys_never_use_environment_fallback(
    legacy, backend, monkeypatch
):
    from gazecut.describe import DescribeError, detect_provider

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-env")
    with pytest.raises(DescribeError, match="saved key"):
        detect_provider(saved_settings=settings.load_settings(legacy).settings)
    with pytest.raises(credentials.CredentialStoreError, match="older key"):
        settings.resolve_llm_settings(settings.load_settings(legacy).settings)
    current = save(legacy)
    with pytest.raises(DescribeError, match="saved key"):
        detect_provider(saved_settings=current)
    backend.fail = "read"
    with pytest.raises(credentials.CredentialStoreError, match="Could not read"):
        settings.resolve_llm_settings(current)
    backend.fail = None
    backend.values.clear()
    with pytest.raises(credentials.CredentialStoreError, match="missing"):
        settings.resolve_llm_settings(current)
    # Local choices never access the store, even when stale metadata exists.
    backend.fail = "read"
    assert settings.resolve_llm_settings(replace(current, llm_preset="ollama")).llm_api_key is None


def test_session_key_is_never_serialized_and_legacy_is_only_preserved(legacy, backend, tmp_path):
    settings.remember_output_root(tmp_path / "video", legacy)
    assert settings.load_settings(legacy).settings.llm_api_key == KEY
    settings._write_settings(tmp_path / "new.json", settings.ApplicationSettings(llm_api_key=KEY))
    assert KEY not in (tmp_path / "new.json").read_text()
    with pytest.raises(settings.SettingsDataError):
        settings._write_settings(
            legacy,
            replace(
                settings.load_settings(legacy).settings,
                llm_api_key=NEW_KEY,
            ),
        )
    result = save(legacy, NEW_KEY, remember_key=False)
    assert result.llm_api_key is None
    assert KEY not in legacy.read_text() and NEW_KEY not in legacy.read_text()
    assert not backend.values


def test_recording_preferences_saved_during_native_prompt_survive_commit(legacy, backend, tmp_path):
    backend.after_write = lambda: settings.remember_output_root(tmp_path / "latest", legacy)
    result = save(legacy)
    assert result.recent_output_roots == (tmp_path / "latest",)
    assert settings.load_settings(legacy).settings.recent_output_roots == result.recent_output_roots


def test_errors_and_representations_exclude_secrets(legacy, backend, caplog, capsys):
    from gazecut.describe import ProviderConfig

    backend.fail = "write"
    with pytest.raises(credentials.CredentialStoreError) as caught:
        save(legacy)
    assert KEY not in str(caught.value)
    assert KEY not in repr(settings.load_settings(legacy).settings)
    assert KEY not in repr(ProviderConfig("openai", KEY, "https://example.invalid", "model"))
    assert KEY not in caplog.text
    assert KEY not in str(capsys.readouterr())


def test_journal_write_failure_never_touches_native_store(legacy, backend, monkeypatch):
    original = legacy.read_bytes()

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(settings, "_atomic_write_json", denied)
    with pytest.raises(PermissionError):
        save(legacy)
    assert not backend.values
    assert legacy.read_bytes() == original


def test_retirement_failure_keeps_new_key_active_and_old_key_tracked(legacy, backend):
    first = save(legacy)
    backend.fail = "delete"
    with pytest.raises(credentials.CredentialStoreError):
        save(legacy, NEW_KEY)
    committed = settings.load_settings(legacy).settings
    assert settings.resolve_llm_settings(committed).llm_api_key == NEW_KEY
    assert committed.llm_retired_credential_refs == (first.llm_credential_ref,)
    backend.fail = None
    save(legacy, NEW_KEY)
    assert list(backend.values.values()) == [NEW_KEY]


def test_settings_do_not_reinterpret_schema_4_recovery_roots_as_corrupt(legacy):
    loaded = settings.load_settings(legacy)
    assert loaded.quarantined_path is None
    assert loaded.settings.dismissed_recovery_session_roots


@pytest.mark.parametrize("bad", ["", "../outside", "f" * 33, "g" * 32, None])
def test_invalid_reference_does_not_query_store(backend, bad):
    path_value = bad if bad is not None else 123
    with pytest.raises(settings.SettingsDataError):
        settings._settings_from_payload({"schema_version": 5, "llm_credential_ref": path_value})
    assert not backend.values


def test_backend_selection_ignores_user_plugins_and_properties(monkeypatch):
    import keyring
    from keyring.backends.SecretService import Keyring

    def unexpected():
        pytest.fail("backend discovery must not run")

    monkeypatch.setattr(keyring, "get_keyring", unexpected)
    monkeypatch.setattr(credentials.sys, "platform", "linux")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyrings.alt.file.PlaintextKeyring")
    monkeypatch.setenv("KEYRING_PROPERTY_SCHEME", "other")
    monkeypatch.setenv("KEYRING_PROPERTY_PREFERRED_COLLECTION", "/other")
    selected = credentials._native_backend()
    assert isinstance(selected, Keyring)
    assert selected.scheme == "default"
    assert not hasattr(selected, "preferred_collection")


def test_unsupported_or_missing_backend_is_safe(monkeypatch):
    monkeypatch.setattr(credentials.sys, "platform", "unsupported")
    with pytest.raises(credentials.CredentialStoreError, match="unavailable"):
        credentials.NativeCredentialStore()


def test_actual_process_stop_keeps_migration_recoverable(legacy, backend, tmp_path):
    import os
    import subprocess
    import sys

    # Only synthetic data enters this process. The real OS store is never opened.
    script = """
import os, sys
from pathlib import Path
from gazecut import credentials, settings
class InterruptedStore:
    def write_verified(self, reference, key):
        os._exit(73)
credentials.NativeCredentialStore = InterruptedStore
settings.save_llm_settings(
    "openai", "dummy-provider-credential", None, "model", path=Path(sys.argv[1])
)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(legacy)],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 73
    pending = settings.load_settings(legacy).settings.llm_pending_credential_ref
    assert settings.load_settings(legacy).settings.llm_api_key == KEY
    assert save(legacy).llm_credential_ref == pending


def test_windows_backend_uses_local_persistence_and_independent_targets(monkeypatch):
    from types import SimpleNamespace

    from keyring.backends import Windows

    entries = {}

    class Missing(Exception):
        winerror = 1168
        funcname = "CredRead"

    def read(*, Type, TargetName):
        if TargetName not in entries:
            raise Missing()
        return entries[TargetName]

    def write(value, flags):
        assert value["Persist"] == 2
        entries[value["TargetName"]] = {
            **value,
            "CredentialBlob": value["CredentialBlob"].encode("utf-16"),
        }

    def delete(*, Type, TargetName):
        del entries[TargetName]

    monkeypatch.setattr(
        Windows,
        "win32cred",
        SimpleNamespace(
            CRED_PERSIST_ENTERPRISE=3,
            CRED_PERSIST_LOCAL_MACHINE=2,
            CRED_TYPE_GENERIC=1,
            CredRead=read,
            CredWrite=write,
            CredDelete=delete,
        ),
        raising=False,
    )
    monkeypatch.setattr(Windows, "pywintypes", SimpleNamespace(error=Missing), raising=False)
    monkeypatch.setattr(credentials.sys, "platform", "win32")
    monkeypatch.setenv("KEYRING_PROPERTY_PERSIST", "enterprise")
    store = credentials.NativeCredentialStore()
    store.write_verified("a" * 32, KEY)
    store.write_verified("b" * 32, NEW_KEY)
    assert len(entries) == 2
    store.remove("a" * 32)
    assert store.read("b" * 32) == NEW_KEY
    store.remove("b" * 32)
    assert not entries


def test_mac_backend_uses_default_keychain_and_ignores_environment_paths(monkeypatch):
    from types import SimpleNamespace

    from keyring.backends import macOS

    entries = {}

    class NotFound(Exception):
        pass

    def read(keychain, service, username):
        assert keychain is None
        if service not in entries:
            raise NotFound
        return entries[service]

    def write(keychain, service, username, password):
        assert keychain is None
        entries[service] = password

    def delete(keychain, service, username):
        assert keychain is None
        del entries[service]

    monkeypatch.setattr(
        macOS,
        "api",
        SimpleNamespace(
            find_generic_password=read,
            set_generic_password=write,
            delete_generic_password=delete,
            NotFound=NotFound,
            KeychainDenied=PermissionError,
            Error=OSError,
        ),
        raising=False,
    )
    monkeypatch.setattr(credentials.sys, "platform", "darwin")
    monkeypatch.setenv("KEYCHAIN_PATH", "/not-the-default")
    monkeypatch.setenv("KEYRING_PROPERTY_KEYCHAIN", "/also-not-the-default")
    store = credentials.NativeCredentialStore()
    store.write_verified("a" * 32, KEY)
    store.remove("a" * 32)
    assert not entries
