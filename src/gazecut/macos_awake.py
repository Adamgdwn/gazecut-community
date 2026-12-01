from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable

_ASSERTION_TYPE = "PreventUserIdleDisplaySleep"
_ASSERTION_REASON = "GazeCut camera preview or recording"
_ASSERTION_LEVEL_ON = 255
_CFSTRING_ENCODING_UTF8 = 0x08000100

ReleaseAssertion = Callable[[], None]
AssertionFactory = Callable[[str], ReleaseAssertion]


class MacAwakeRequest:
    """Hold one macOS power assertion for an active media operation."""

    def __init__(self, assertion_factory: AssertionFactory | None = None) -> None:
        self._assertion_factory = assertion_factory or _create_power_assertion
        self._release_assertion: ReleaseAssertion | None = None
        self._owner_thread_id: int | None = None

    @property
    def active(self) -> bool:
        return self._release_assertion is not None

    def acquire(self) -> None:
        if self.active:
            return
        release = self._assertion_factory(_ASSERTION_REASON)
        self._release_assertion = release
        self._owner_thread_id = threading.get_ident()

    def release(self) -> None:
        release = self._release_assertion
        if release is None:
            return
        if threading.get_ident() != self._owner_thread_id:
            raise RuntimeError("The macOS awake request must be cleared by its owning thread.")
        release()
        self._release_assertion = None
        self._owner_thread_id = None


def _create_power_assertion(reason: str) -> ReleaseAssertion:
    core_foundation = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    io_kit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")

    core_foundation.CFStringCreateWithCString.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_uint32,
    ]
    core_foundation.CFStringCreateWithCString.restype = ctypes.c_void_p
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    core_foundation.CFRelease.restype = None
    io_kit.IOPMAssertionCreateWithName.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    io_kit.IOPMAssertionCreateWithName.restype = ctypes.c_int32
    io_kit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
    io_kit.IOPMAssertionRelease.restype = ctypes.c_int32

    assertion_type = _cf_string(core_foundation, _ASSERTION_TYPE)
    try:
        assertion_reason = _cf_string(core_foundation, reason)
    except Exception:
        core_foundation.CFRelease(assertion_type)
        raise
    assertion_id = ctypes.c_uint32()
    try:
        result = io_kit.IOPMAssertionCreateWithName(
            assertion_type,
            _ASSERTION_LEVEL_ON,
            assertion_reason,
            ctypes.byref(assertion_id),
        )
    finally:
        core_foundation.CFRelease(assertion_reason)
        core_foundation.CFRelease(assertion_type)
    if result != 0:
        raise OSError(f"macOS rejected the GazeCut awake request (IOReturn {result}).")

    def release() -> None:
        release_result = io_kit.IOPMAssertionRelease(assertion_id.value)
        if release_result != 0:
            raise OSError(
                f"macOS could not clear the GazeCut awake request (IOReturn {release_result})."
            )

    return release


def _cf_string(core_foundation, value: str) -> int:
    reference = core_foundation.CFStringCreateWithCString(
        None,
        value.encode("utf-8"),
        _CFSTRING_ENCODING_UTF8,
    )
    if not reference:
        raise OSError("macOS could not allocate a power-assertion label.")
    return reference
