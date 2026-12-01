from __future__ import annotations

import ctypes
import logging
import threading
from collections.abc import Callable

logger = logging.getLogger("gazecut.windows_power")

ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_CONTINUOUS = 0x80000000
ACTIVE_PREVIEW_EXECUTION_STATE = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED

ExecutionStateSetter = Callable[[int], int]


class WindowsAwakeRequest:
    """Keep Windows awake only while an active preview operation owns the request."""

    def __init__(self, setter: ExecutionStateSetter | None = None) -> None:
        self._setter = setter or _set_thread_execution_state
        self._active = False
        self._owner_thread_id: int | None = None

    @property
    def active(self) -> bool:
        return self._active

    def acquire(self) -> None:
        if self._active:
            return
        if not self._setter(ACTIVE_PREVIEW_EXECUTION_STATE):
            raise OSError(
                ctypes.get_last_error(),
                "Windows rejected the active-preview power request.",
            )
        self._active = True
        self._owner_thread_id = threading.get_ident()

    def release(self) -> None:
        if not self._active:
            return
        if threading.get_ident() != self._owner_thread_id:
            # SetThreadExecutionState is per-thread, so another thread cannot
            # clear the owner's request; raising here would only crash the
            # caller mid-cleanup. Windows drops the request when the owning
            # thread exits.
            logger.warning(
                "The Windows power request was released from a non-owner thread; "
                "the keep-awake state clears when the owning thread exits."
            )
            self._active = False
            self._owner_thread_id = None
            return
        if not self._setter(ES_CONTINUOUS):
            raise OSError(
                ctypes.get_last_error(),
                "Windows could not clear the active-preview power request.",
            )
        self._active = False
        self._owner_thread_id = None


def _set_thread_execution_state(flags: int) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.SetThreadExecutionState
    function.argtypes = [ctypes.c_ulong]
    function.restype = ctypes.c_ulong
    return int(function(flags))
