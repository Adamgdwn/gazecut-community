"""Only the selected OS store may persist provider keys. No backend discovery."""

from __future__ import annotations

import re
import sys
from typing import Protocol

SERVICE = "io.github.adamgdwn.gazecut.description"
REFERENCE_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class CredentialStoreError(RuntimeError):
    """A safe, actionable error without native diagnostics or secret values."""


class CredentialBackend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


class _FixedStoreProperties:
    def set_properties_from_env(self) -> None:
        """Ignore keyring property overrides as well as backend selection."""


def _native_backend() -> CredentialBackend:
    # Construct the concrete backend directly. Global keyring config, plugins,
    # chained stores and plaintext backends cannot select another destination.
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        class WindowsStore(_FixedStoreProperties, WinVaultKeyring):
            pass

        backend = WindowsStore()
        backend.persist = "local machine"
        return backend
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        class MacStore(_FixedStoreProperties, Keyring):
            pass

        backend = MacStore()
        backend.keychain = None  # Ignore KEYCHAIN_PATH; use the user's default store.
        return backend
    if sys.platform == "linux":
        from keyring.backends.SecretService import Keyring

        class LinuxStore(_FixedStoreProperties, Keyring):
            pass

        backend = LinuxStore()
        backend.appid = "GazeCut"
        return backend
    raise CredentialStoreError("This operating system has no supported credential store.")


class NativeCredentialStore:
    """Call on a worker: the OS may prompt to unlock or allow access."""

    def __init__(self) -> None:
        try:
            self._backend = _native_backend()
        except Exception:
            raise CredentialStoreError(
                "The computer's credential store is unavailable. "
                "Unlock it and retry, or enter a key for this session."
            ) from None

    @staticmethod
    def _validate(reference: str) -> None:
        if not isinstance(reference, str) or not REFERENCE_PATTERN.fullmatch(reference):
            raise CredentialStoreError("The saved key reference is invalid.")

    def read(self, reference: str) -> str | None:
        self._validate(reference)
        try:
            value = self._backend.get_password(f"{SERVICE}.{reference}", reference)
            if value is not None and (not isinstance(value, str) or not 0 < len(value) <= 512):
                raise ValueError
            return value
        except Exception:
            raise CredentialStoreError(
                "Could not read the saved key. Unlock the computer's credential store "
                "and retry, or enter a key for this session."
            ) from None

    def write_verified(self, reference: str, key: str) -> None:
        self._validate(reference)
        if not isinstance(key, str) or not 0 < len(key) <= 512:
            raise CredentialStoreError("Enter a valid API key (at most 512 characters).")
        try:
            # One service per reference avoids Windows keyring's multi-user
            # collision/move algorithm touching a previously active entry.
            self._backend.set_password(f"{SERVICE}.{reference}", reference, key)
            if self.read(reference) != key:
                raise ValueError
        except Exception:
            raise CredentialStoreError(
                "The key could not be saved and verified. Previous settings remain recoverable. "
                "Unlock the computer's credential store and retry, or use this session only."
            ) from None

    def remove(self, reference: str) -> None:
        self._validate(reference)
        try:
            if self.read(reference) is not None:
                self._backend.delete_password(f"{SERVICE}.{reference}", reference)
            if self.read(reference) is not None:
                raise ValueError
        except Exception:
            raise CredentialStoreError(
                "An unused key could not be removed from the computer's credential store. "
                "Unlock it and retry Remove saved key."
            ) from None
