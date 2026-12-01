from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, TypeAlias, runtime_checkable

from gazecut.media.ffmpeg import CommandRunner, run_command


class ScreenCaptureError(RuntimeError):
    """Raised when an explicitly selected screen cannot be captured safely."""


class ScreenCapturePermission(StrEnum):
    NOT_REQUIRED = "not-required"
    GRANTED = "granted"
    DENIED = "denied"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ScreenCaptureCapability:
    available: bool
    permission: ScreenCapturePermission
    message: str

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("Screen-capture capability requires a visible status message.")


@dataclass(frozen=True)
class ScreenCaptureSource:
    """One ephemeral full-display selection.

    The platform reference addresses the recorder input. The optional preview
    reference matches the native UI display. Both are transient, excluded from
    representations, and must never enter a session manifest or diagnostic.
    """

    ordinal: int
    x: int
    y: int
    width: int
    height: int
    primary: bool
    platform_reference: str = field(repr=False, compare=False)
    preview_reference: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int) or self.ordinal < 1:
            raise ValueError("A screen-capture source requires a positive display ordinal.")
        for name, value in (("x", self.x), ("y", self.y)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Screen-capture {name} must be an integer.")
        for name, value in (("width", self.width), ("height", self.height)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"Screen-capture {name} must be a positive integer.")
        if not isinstance(self.primary, bool):
            raise ValueError("Screen-capture primary state must be true or false.")
        if not self.platform_reference:
            raise ValueError("A screen-capture source requires a transient platform reference.")
        if self.preview_reference is not None and not self.preview_reference:
            raise ValueError("A screen-capture preview reference cannot be empty.")

    @property
    def label(self) -> str:
        return f"Display {self.ordinal}"


@runtime_checkable
class ScreenCaptureBackend(Protocol):
    name: str

    def capability(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 5.0,
    ) -> ScreenCaptureCapability: ...

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]: ...

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]: ...

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str: ...

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str: ...

    def end_recording_input(self) -> None: ...

    def close(self) -> None: ...


RawMonitor: TypeAlias = tuple[bool, int, int, int, int, str, str]
MonitorEnumerator: TypeAlias = Callable[[], tuple[RawMonitor, ...]]


class WindowsScreenCaptureBackend:
    """Capability-gated full-display capture through the bundled FFmpeg gdigrab."""

    name = "windows-gdigrab"

    def __init__(self, *, monitor_enumerator: MonitorEnumerator | None = None) -> None:
        self._monitor_enumerator = monitor_enumerator or _enumerate_windows_monitors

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
        except (OSError, RuntimeError):
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not check Windows screen-capture support.",
            )
        if result.returncode != 0:
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not check Windows screen-capture support.",
            )
        if not _device_listing_contains(result.combined_output, "gdigrab"):
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "This GazeCut recording tool does not include Windows screen capture.",
            )
        return ScreenCaptureCapability(
            True,
            ScreenCapturePermission.NOT_REQUIRED,
            "Windows screen capture is ready. GazeCut will record only after you start the take.",
        )

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        try:
            monitors = self._monitor_enumerator()
        except (OSError, RuntimeError) as exc:
            raise ScreenCaptureError("Windows could not list the available displays.") from exc
        ordered = sorted(
            monitors,
            key=lambda item: (not item[0], item[2], item[1], item[6].casefold()),
        )
        sources = tuple(
            ScreenCaptureSource(
                ordinal=index,
                x=left,
                y=top,
                width=right - left,
                height=bottom - top,
                primary=primary,
                platform_reference=capture_reference,
                preview_reference=preview_reference,
            )
            for index, (
                primary,
                left,
                top,
                right,
                bottom,
                capture_reference,
                preview_reference,
            ) in enumerate(ordered, start=1)
        )
        if not sources:
            raise ScreenCaptureError("Windows reported no available display to record.")
        return sources

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]:
        if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("Screen capture requires a frame rate between 1 and 60 fps.")
        return (
            "-thread_queue_size",
            "8",
            "-f",
            "gdigrab",
            "-framerate",
            str(fps),
            "-draw_mouse",
            "1",
            "-offset_x",
            str(source.x),
            "-offset_y",
            str(source.y),
            "-video_size",
            f"{source.width}x{source.height}",
            "-i",
            "desktop",
        )

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        if source.platform_reference:
            value = value.replace(source.platform_reference, source.label)
        return value

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        safe = self.redact_diagnostic(diagnostic, source).casefold()
        if "access is denied" in safe or "permission denied" in safe:
            return (
                "Windows blocked screen recording. Check your organization or privacy policy, "
                "then try Presentation mode again. Physical camera recording is still available."
            )
        if "outside the desktop" in safe or "invalid argument" in safe or "capture area" in safe:
            return (
                "The selected display changed or is no longer available. Stop safely, reconnect "
                "or wake that display, then choose it again."
            )
        return (
            "Windows screen capture stopped unexpectedly. GazeCut will inspect any captured "
            "source before offering recovery; Camera-only recording remains available."
        )

    def end_recording_input(self) -> None:
        """gdigrab has no helper outside the recording FFmpeg process."""

    def close(self) -> None:
        """gdigrab is owned by the main FFmpeg process and has no separate helper."""


def _parse_xrandr_output(text: str, display: str) -> tuple[RawMonitor, ...]:
    """Parse `xrandr --query` stdout into RawMonitor tuples.

    The capture reference is the x11grab `-i` string for that monitor (for
    example `:1+0,0`); the final value is the transient xrandr monitor name used
    only to match Qt's screen list. Only connected monitors with an active
    geometry are included.
    """
    display_num = display.lstrip(":").split(".")[0] if display else "0"
    pattern = re.compile(
        r"^(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(\d+)\+(\d+)",
        re.MULTILINE,
    )
    monitors: list[RawMonitor] = []
    for match in pattern.finditer(text):
        name, is_primary, width, height, x, y = match.groups()
        w, h, left, top = int(width), int(height), int(x), int(y)
        x11_ref = f":{display_num}+{left},{top}"
        monitors.append((bool(is_primary), left, top, left + w, top + h, x11_ref, name))
    return tuple(monitors)


def _enumerate_linux_monitors() -> tuple[RawMonitor, ...]:
    display = os.environ.get("DISPLAY", ":0")
    try:
        result = subprocess.run(
            ["xrandr", "--query"],
            capture_output=True,
            text=True,
            timeout=5.0,
            env={**os.environ, "DISPLAY": display},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScreenCaptureError(
            "GazeCut could not enumerate displays (xrandr unavailable or timed out)."
        ) from exc
    if result.returncode != 0:
        raise ScreenCaptureError("xrandr failed to list displays.")
    monitors = _parse_xrandr_output(result.stdout, display)
    if not monitors:
        raise ScreenCaptureError("No connected displays were found.")
    return monitors


class LinuxScreenCaptureBackend:
    """X11 screen capture via x11grab. On Wayland sessions with XWayland, only
    X11 and XWayland applications appear in the recording."""

    name = "linux-x11grab"

    def __init__(self, *, monitor_enumerator: MonitorEnumerator | None = None) -> None:
        self._monitor_enumerator = monitor_enumerator or _enumerate_linux_monitors

    def capability(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 5.0,
    ) -> ScreenCaptureCapability:
        if timeout_seconds <= 0:
            raise ValueError("Screen-capture capability timeout must be positive.")
        display = os.environ.get("DISPLAY", "")
        wayland = os.environ.get("WAYLAND_DISPLAY", "")
        if wayland and not display:
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "Presentation mode requires XWayland. This Wayland session does not have "
                "an X11 display available.",
            )
        try:
            result = runner((str(ffmpeg), "-hide_banner", "-devices"), timeout_seconds)
        except (OSError, RuntimeError):
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not check Linux screen-capture support.",
            )
        if result.returncode != 0:
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "GazeCut could not check Linux screen-capture support.",
            )
        if not _device_listing_contains(result.combined_output, "x11grab"):
            return ScreenCaptureCapability(
                False,
                ScreenCapturePermission.UNKNOWN,
                "This GazeCut recording tool does not include Linux screen capture.",
            )
        if wayland:
            message = (
                "Screen capture is ready via XWayland. Only X11 and XWayland applications "
                "will appear in your recording; native Wayland windows are excluded. "
                "GazeCut will record only after you start the take."
            )
        else:
            message = (
                "Linux screen capture is ready. GazeCut will record only after you start the take."
            )
        return ScreenCaptureCapability(True, ScreenCapturePermission.NOT_REQUIRED, message)

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        try:
            monitors = self._monitor_enumerator()
        except (OSError, RuntimeError) as exc:
            raise ScreenCaptureError("Linux could not list the available displays.") from exc
        ordered = sorted(
            monitors,
            key=lambda item: (not item[0], item[2], item[1], item[6].casefold()),
        )
        sources = tuple(
            ScreenCaptureSource(
                ordinal=index,
                x=left,
                y=top,
                width=right - left,
                height=bottom - top,
                primary=primary,
                platform_reference=capture_reference,
                preview_reference=preview_reference,
            )
            for index, (
                primary,
                left,
                top,
                right,
                bottom,
                capture_reference,
                preview_reference,
            ) in enumerate(ordered, start=1)
        )
        if not sources:
            raise ScreenCaptureError("Linux reported no available display to record.")
        return sources

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]:
        if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("Screen capture requires a frame rate between 1 and 60 fps.")
        return (
            "-thread_queue_size",
            "8",
            "-f",
            "x11grab",
            "-framerate",
            str(fps),
            "-draw_mouse",
            "1",
            "-video_size",
            f"{source.width}x{source.height}",
            "-i",
            source.platform_reference,
        )

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        if source.platform_reference:
            value = value.replace(source.platform_reference, source.label)
        return value

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        safe = self.redact_diagnostic(diagnostic, source).casefold()
        if "permission denied" in safe or "access denied" in safe:
            return (
                "Linux blocked screen recording. Check that GazeCut has access to the X11 "
                "display, then try Presentation mode again. Physical camera recording is still "
                "available."
            )
        if "invalid argument" in safe or "no such device" in safe:
            return (
                "The selected display is no longer available. Stop safely, reconnect or wake "
                "that display, then choose it again."
            )
        return (
            "Linux screen capture stopped unexpectedly. GazeCut will inspect any captured "
            "source before offering recovery; Camera-only recording remains available."
        )

    def end_recording_input(self) -> None:
        """x11grab has no helper outside the recording FFmpeg process."""

    def close(self) -> None:
        return


class UnavailableScreenCaptureBackend:
    """Fallback for platforms without a supported screen-capture backend."""

    name = "unavailable"

    def capability(
        self,
        ffmpeg: Path,
        *,
        runner: CommandRunner = run_command,
        timeout_seconds: float = 5.0,
    ) -> ScreenCaptureCapability:
        del ffmpeg, runner
        if timeout_seconds <= 0:
            raise ValueError("Screen-capture capability timeout must be positive.")
        return ScreenCaptureCapability(
            False,
            ScreenCapturePermission.UNKNOWN,
            "Presentation mode is not available on this platform.",
        )

    def enumerate_sources(self) -> tuple[ScreenCaptureSource, ...]:
        raise ScreenCaptureError("Presentation mode is not available on this platform.")

    def input_arguments(
        self,
        source: ScreenCaptureSource,
        *,
        fps: int,
    ) -> tuple[str, ...]:
        del source, fps
        raise ScreenCaptureError("Presentation mode is not available on this platform.")

    def redact_diagnostic(self, value: str, source: ScreenCaptureSource) -> str:
        del source
        return value

    def failure_message(self, diagnostic: str, source: ScreenCaptureSource) -> str:
        del diagnostic, source
        return "Presentation mode is not available on this platform."

    def end_recording_input(self) -> None:
        return

    def close(self) -> None:
        return


def screen_capture_backend_for_platform(platform_name: str | None = None) -> ScreenCaptureBackend:
    selected = (platform_name or sys.platform).casefold()
    if selected in {"win32", "windows", "nt"}:
        return WindowsScreenCaptureBackend()
    if selected == "darwin":
        from gazecut.media.macos_screen_capture import MacScreenCaptureBackend

        return MacScreenCaptureBackend()
    if selected == "linux":
        if os.environ.get("WAYLAND_DISPLAY"):
            from gazecut.media.wayland_screen_capture import LinuxWaylandScreenCaptureBackend

            return LinuxWaylandScreenCaptureBackend()
        return LinuxScreenCaptureBackend()
    return UnavailableScreenCaptureBackend()


def _device_listing_contains(output: str, name: str) -> bool:
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].startswith("D") and fields[1] == name:
            return True
    return False


def _enumerate_windows_monitors() -> tuple[RawMonitor, ...]:
    if sys.platform != "win32":
        raise ScreenCaptureError("Windows display enumeration is unavailable on this platform.")

    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = (
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        )

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )
    monitors: list[RawMonitor] = []

    @callback_type
    def collect(
        monitor: int,
        _device_context: int,
        _rect: ctypes.POINTER(wintypes.RECT),
        _data: int,
    ) -> bool:
        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return False
        rect = info.rcMonitor
        monitors.append(
            (
                bool(info.dwFlags & 1),
                int(rect.left),
                int(rect.top),
                int(rect.right),
                int(rect.bottom),
                str(info.szDevice),
                str(info.szDevice),
            )
        )
        return True

    if not user32.EnumDisplayMonitors(None, None, collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return tuple(monitors)
