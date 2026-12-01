from __future__ import annotations

import threading

import pytest

from gazecut.awake import create_awake_request
from gazecut.linux_awake import LinuxAwakeRequest
from gazecut.macos_awake import MacAwakeRequest
from gazecut.windows_power import WindowsAwakeRequest


def test_linux_awake_request_is_scoped_and_idempotent() -> None:
    events: list[tuple[str, str] | str] = []

    def inhibit(application_name: str, reason: str):
        events.append((application_name, reason))
        return lambda: events.append("released")

    request = LinuxAwakeRequest(inhibit)

    request.acquire()
    request.acquire()
    assert request.active
    request.release()
    request.release()

    assert events == [("GazeCut", "Active camera preview or recording"), "released"]
    assert not request.active


def test_linux_awake_request_must_be_released_by_its_owner_thread() -> None:
    request = LinuxAwakeRequest(lambda _application, _reason: lambda: None)
    request.acquire()
    errors: list[Exception] = []

    def release_from_worker() -> None:
        try:
            request.release()
        except RuntimeError as exc:
            errors.append(exc)

    worker = threading.Thread(target=release_from_worker)
    worker.start()
    worker.join()

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert request.active
    request.release()


def test_awake_request_factory_selects_platform_implementations() -> None:
    assert isinstance(create_awake_request("linux"), LinuxAwakeRequest)
    assert isinstance(create_awake_request("win32"), WindowsAwakeRequest)
    assert isinstance(create_awake_request("darwin"), MacAwakeRequest)


def test_macos_awake_request_is_scoped_and_idempotent() -> None:
    events: list[str] = []

    def acquire(reason: str):
        events.append(reason)
        return lambda: events.append("released")

    request = MacAwakeRequest(acquire)

    request.acquire()
    request.acquire()
    assert request.active
    request.release()
    request.release()

    assert events == ["GazeCut camera preview or recording", "released"]
    assert not request.active


def test_macos_awake_request_must_be_released_by_its_owner_thread() -> None:
    request = MacAwakeRequest(lambda _reason: lambda: None)
    request.acquire()
    errors: list[Exception] = []

    def release_from_worker() -> None:
        try:
            request.release()
        except RuntimeError as exc:
            errors.append(exc)

    worker = threading.Thread(target=release_from_worker)
    worker.start()
    worker.join()

    assert len(errors) == 1
    assert request.active
    request.release()


def test_awake_request_factory_rejects_unsupported_platform() -> None:
    with pytest.raises(RuntimeError, match="cannot keep"):
        create_awake_request("plan9")
