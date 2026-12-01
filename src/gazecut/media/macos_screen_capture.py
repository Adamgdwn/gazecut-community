from __future__ import annotations

import ctypes
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gazecut.media.ffmpeg import CommandRunner, run_command
from gazecut.media.screen_capture import (
    ScreenCaptureCapability,
    ScreenCaptureError,
    ScreenCapturePermission,
    ScreenCaptureSource,
    _device_listing_contains,
)

_PERMISSION_MESSAGE = (
    "Allow GazeCut in System Settings > Privacy & Security > Screen Recording, "
    "then reopen GazeCut and choose Picture in picture again."
)
_CHANGED_MESSAGE = "The displays changed. Choose your display again before recording."


@dataclass(frozen=True)
class MacDisplay:
    # CoreGraphics order is also FFmpeg's 'Capture screen N' order. Never sort it.
    identifier: int
    x: int
    y: int
    width: int
    height: int
    primary: bool


class MacScreenCaptureBackend:
    """Own transient display selection and macOS screen permission checks.

    Only the operator's Picture in picture action calls capability(), which may
    ask macOS for permission. Enumeration, preview and recording never prompt
    or silently choose another display. This adapter starts no helper process.
    """

    name = "macos-avfoundation-screen"

    def __init__(
        self,
        *,
        display_enumerator: Callable[[], tuple[MacDisplay, ...]] | None = None,
        permission_checker: Callable[[], bool] | None = None,
        permission_requester: Callable[[], bool] | None = None,
    ) -> None:
        self._enumerate = display_enumerator or _enumerate_displays
        self._permission = permission_checker or _screen_permission
        self._request = permission_requester or _request_screen_permission
        self._displays: tuple[MacDisplay, ...] = ()
        self._sources: tuple[ScreenCaptureSource, ...] = ()

    def capability(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 5.0,
    ) -> ScreenCaptureCapability:
        if timeout_seconds <= 0:
            raise ValueError("Screen-capture capability timeout must be positive.")
        try:
            result = runner((str(ffmpeg), "-hide_banner", "-devices"), timeout_seconds)
            if result.returncode != 0 or not _device_listing_contains(
                result.combined_output, "avfoundation"
            ):
                return ScreenCaptureCapability(
                    False,
                    ScreenCapturePermission.UNKNOWN,
                    "This GazeCut recording tool does not include Mac screen capture.",
                )
            if not self._permission():
                self._request()
            if not self._permission():
                self.close()
                return ScreenCaptureCapability(
                    False, ScreenCapturePermission.DENIED, _PERMISSION_MESSAGE
                )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.close()
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not check Mac screen access. Check System Settings and try again.",
            )
        return ScreenCaptureCapability(
            True,
            ScreenCapturePermission.GRANTED,
            "Mac screen access is ready. Choose the display you want to include in your video.",
        )

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        self.close()
        try:
            if not self._permission():
                raise ScreenCaptureError(_PERMISSION_MESSAGE)
            displays = self._enumerate()
        except (OSError, RuntimeError) as exc:
            raise ScreenCaptureError(
                "Mac displays could not be listed. Check screen access and try again."
            ) from exc
        if not displays or len({item.identifier for item in displays}) != len(displays):
            raise ScreenCaptureError("macOS reported no unambiguous display to record.")
        sources = tuple(
            ScreenCaptureSource(
                ordinal=index + 1,
                x=display.x,
                y=display.y,
                width=display.width,
                height=display.height,
                primary=display.primary,
                platform_reference=f"Capture screen {index}",
            )
            for index, display in enumerate(displays)
        )
        self._displays, self._sources = displays, sources
        return sources

    def _validate_selection(self, source: ScreenCaptureSource) -> None:
        try:
            if not self._permission():
                raise ScreenCaptureError(_PERMISSION_MESSAGE)
            # Identity matters: an old choice from a previous enumeration is stale,
            # even when its ordinal and geometry happen to match a new display.
            if not any(source is selected for selected in self._sources):
                raise ScreenCaptureError(_CHANGED_MESSAGE)
            if self._enumerate() != self._displays:
                raise ScreenCaptureError(_CHANGED_MESSAGE)
        except ScreenCaptureError:
            self.close()
            raise
        except (OSError, RuntimeError) as exc:
            self.close()
            raise ScreenCaptureError(
                "Mac screen access could not be verified. Choose it again."
            ) from exc

    def input_arguments(self, source: ScreenCaptureSource, *, fps: int) -> tuple[str, ...]:
        if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("Screen capture requires a frame rate between 1 and 60 fps.")
        self._validate_selection(source)
        return (
            "-thread_queue_size",
            "8",
            "-f",
            "avfoundation",
            "-framerate",
            str(fps),
            "-capture_cursor",
            "1",
            "-i",
            f"{source.platform_reference}:none",
        )

    def preview_image(self, source: ScreenCaptureSource):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication

        self._validate_selection(source)
        screens = [
            screen
            for screen in QGuiApplication.screens()
            if screen.geometry().x() == source.x and screen.geometry().y() == source.y
        ]
        if len(screens) != 1:
            raise ScreenCaptureError(_CHANGED_MESSAGE)
        preview = screens[0].grabWindow(0)
        if preview.isNull():
            raise ScreenCaptureError(_PERMISSION_MESSAGE)
        return preview.scaled(
            1280,
            720,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ).toImage()

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        # Native diagnostics may include display names, IDs and pointer addresses.
        # Keep only the safe failure category, never arbitrary FFmpeg screen text.
        return self.failure_message(value, source)

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        del source
        if re.search(r"permission|not permitted|not authorized|denied", diagnostic, re.I):
            return _PERMISSION_MESSAGE
        return "Screen capture stopped. Check screen access and choose your display again."

    def end_recording_input(self) -> None:
        # The recording session owns FFmpeg. Retain this selection for another take.
        return

    def close(self) -> None:
        self._displays = ()
        self._sources = ()


def _core_graphics():
    if sys.platform != "darwin":
        raise ScreenCaptureError("Mac screen capture requires macOS.")
    return ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")


def _screen_permission() -> bool:
    check = _core_graphics().CGPreflightScreenCaptureAccess
    check.argtypes = []
    check.restype = ctypes.c_bool
    return bool(check())


def _request_screen_permission() -> bool:
    request = _core_graphics().CGRequestScreenCaptureAccess
    request.argtypes = []
    request.restype = ctypes.c_bool
    return bool(request())


def _enumerate_displays() -> tuple[MacDisplay, ...]:
    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class Size(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class Rect(ctypes.Structure):
        _fields_ = [("origin", Point), ("size", Size)]

    graphics = _core_graphics()
    display_id = ctypes.c_uint32
    listing = graphics.CGGetActiveDisplayList
    listing.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(display_id),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    listing.restype = ctypes.c_int32
    bounds = graphics.CGDisplayBounds
    bounds.argtypes, bounds.restype = [display_id], Rect
    width = graphics.CGDisplayPixelsWide
    width.argtypes, width.restype = [display_id], ctypes.c_size_t
    height = graphics.CGDisplayPixelsHigh
    height.argtypes, height.restype = [display_id], ctypes.c_size_t
    primary = graphics.CGDisplayIsMain
    primary.argtypes, primary.restype = [display_id], ctypes.c_uint32
    count = ctypes.c_uint32()
    if listing(0, None, ctypes.byref(count)) != 0 or not 0 < count.value <= 128:
        raise ScreenCaptureError("macOS could not list the active displays.")
    capacity = count.value
    identifiers = (display_id * capacity)()
    if listing(capacity, identifiers, ctypes.byref(count)) != 0 or count.value != capacity:
        raise ScreenCaptureError(_CHANGED_MESSAGE)
    result = []
    for identifier in identifiers:
        rect = bounds(identifier)
        result.append(
            MacDisplay(
                identifier,
                round(rect.origin.x),
                round(rect.origin.y),
                width(identifier),
                height(identifier),
                bool(primary(identifier)),
            )
        )
    return tuple(result)
