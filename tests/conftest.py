"""Keep desktop tests away from an operator's real application data."""

from __future__ import annotations

import pytest

from gazecut import application_directories

_DESKTOP_TEST_MODULES = frozenset(
    {
        "test_desktop.py",
        "test_phone_connection.py",
        "test_publishing_handoff.py",
        "test_synthetic_recording.py",
        "test_subscriptions.py",
    }
)


@pytest.fixture(autouse=True)
def isolate_desktop_application_directories(request, monkeypatch) -> None:
    if request.path.name not in _DESKTOP_TEST_MODULES:
        return
    tmp_path = request.getfixturevalue("tmp_path")
    for variable in ("APPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(variable, str(tmp_path / "application-data" / variable))
    macos_directories = application_directories._macos_directories
    monkeypatch.setattr(
        application_directories,
        "_macos_directories",
        lambda _home, videos_root: macos_directories(tmp_path / "mac-home", videos_root),
    )
