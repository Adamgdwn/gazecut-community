from __future__ import annotations

import os

import pytest

if os.name != "nt":
    pytest.skip("Windows power backend contract", allow_module_level=True)

from gazecut.windows_power import (
    ACTIVE_PREVIEW_EXECUTION_STATE,
    ES_CONTINUOUS,
    WindowsAwakeRequest,
)


def test_awake_request_is_scoped_and_idempotent() -> None:
    observed_flags: list[int] = []
    request = WindowsAwakeRequest(lambda flags: observed_flags.append(flags) or 1)

    request.acquire()
    request.acquire()

    assert request.active
    assert observed_flags == [ACTIVE_PREVIEW_EXECUTION_STATE]

    request.release()
    request.release()

    assert not request.active
    assert observed_flags == [ACTIVE_PREVIEW_EXECUTION_STATE, ES_CONTINUOUS]


def test_awake_request_surfaces_windows_failure() -> None:
    request = WindowsAwakeRequest(lambda _flags: 0)

    with pytest.raises(OSError, match="rejected"):
        request.acquire()
