from __future__ import annotations

from pathlib import Path

import pytest

from gazecut.media.ffmpeg import CommandResult
from gazecut.media.screen_capture import (
    LinuxScreenCaptureBackend,
    ScreenCapturePermission,
    ScreenCaptureSource,
    WindowsScreenCaptureBackend,
    _parse_xrandr_output,
)


def test_windows_screen_capability_requires_exact_gdigrab_device() -> None:
    backend = WindowsScreenCaptureBackend(monitor_enumerator=lambda: ())

    available = backend.capability(
        Path("ffmpeg.exe"),
        runner=lambda _arguments, _timeout: CommandResult(
            0,
            "Devices:\n D  gdigrab         GDI API Windows frame grabber\n",
            "",
        ),
    )
    missing = backend.capability(
        Path("ffmpeg.exe"),
        runner=lambda _arguments, _timeout: CommandResult(
            0,
            "Devices:\n D  dshow           DirectShow capture\n",
            "",
        ),
    )

    assert available.available
    assert available.permission is ScreenCapturePermission.NOT_REQUIRED
    assert not missing.available
    assert "does not include Windows screen capture" in missing.message


def test_windows_screen_capability_failure_is_safe_and_actionable() -> None:
    backend = WindowsScreenCaptureBackend(monitor_enumerator=lambda: ())

    result = backend.capability(
        Path("ffmpeg.exe"),
        runner=lambda _arguments, _timeout: CommandResult(
            1,
            "",
            "private diagnostic that must not be rendered",
        ),
    )

    assert not result.available
    assert result.permission is ScreenCapturePermission.UNKNOWN
    assert result.message == "GazeCut could not check Windows screen-capture support."
    assert "private diagnostic" not in repr(result)


def test_windows_display_enumeration_uses_only_ordinals_and_keeps_reference_private() -> None:
    backend = WindowsScreenCaptureBackend(
        monitor_enumerator=lambda: (
            (False, -1920, 0, 0, 1080, r"\\.\DISPLAY-A", r"\\.\DISPLAY-A"),
            (True, 0, 0, 2560, 1440, r"\\.\DISPLAY-B", r"\\.\DISPLAY-B"),
        )
    )

    sources = backend.enumerate_sources()

    assert tuple(source.label for source in sources) == ("Display 1", "Display 2")
    assert sources[0].primary
    assert (sources[1].x, sources[1].y, sources[1].width, sources[1].height) == (
        -1920,
        0,
        1920,
        1080,
    )
    rendered = repr(sources)
    assert "DISPLAY-A" not in rendered
    assert "DISPLAY-B" not in rendered


def test_windows_capture_arguments_select_one_full_display_with_cursor() -> None:
    backend = WindowsScreenCaptureBackend(monitor_enumerator=lambda: ())
    source = ScreenCaptureSource(
        ordinal=2,
        x=-1920,
        y=0,
        width=1920,
        height=1080,
        primary=False,
        platform_reference=r"\\.\DISPLAY-A",
    )

    arguments = backend.input_arguments(source, fps=30)

    assert arguments == (
        "-thread_queue_size",
        "8",
        "-f",
        "gdigrab",
        "-framerate",
        "30",
        "-draw_mouse",
        "1",
        "-offset_x",
        "-1920",
        "-offset_y",
        "0",
        "-video_size",
        "1920x1080",
        "-i",
        "desktop",
    )
    assert "DISPLAY-A" not in repr(arguments)


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("Access is denied", "Windows blocked screen recording"),
        ("The selected capture area is outside the desktop", "selected display changed"),
        ("unrelated capture error", "Windows screen capture stopped unexpectedly"),
    ],
)
def test_windows_screen_failure_messages_are_plain_and_identity_safe(
    diagnostic: str,
    expected: str,
) -> None:
    backend = WindowsScreenCaptureBackend(monitor_enumerator=lambda: ())
    source = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, r"\\.\DISPLAY-PRIVATE")

    message = backend.failure_message(diagnostic, source)

    assert expected in message
    assert "DISPLAY-PRIVATE" not in message


@pytest.mark.parametrize(
    "values",
    [
        (0, 0, 0, 1920, 1080),
        (1, 0, 0, 0, 1080),
        (1, 0, 0, 1920, -1),
    ],
)
def test_screen_source_rejects_invalid_ordinal_or_geometry(values: tuple[int, ...]) -> None:
    with pytest.raises(ValueError):
        ScreenCaptureSource(*values, primary=True, platform_reference="display")


# --- Linux backend ---


_XRANDR_FIXTURE = """\
Screen 0: minimum 16 x 16, current 4800 x 2430, maximum 32767 x 32767
DP-1 connected 2400x1350+0+0 (normal left inverted right x axis y axis) 600mm x 330mm
   2400x1350     59.93*+
DVI-I-1 connected 2400x1350+2400+0 (normal left inverted right x axis y axis) 600mm x 340mm
   2400x1350     59.93*+
eDP-1 connected primary 1920x1080+2670+1350 (normal left inverted right x axis y axis) 340mm x 190mm
   1920x1080    143.88*+
HDMI-1 disconnected (normal left inverted right x axis y axis)
"""


def test_parse_xrandr_finds_connected_monitors_and_ignores_disconnected() -> None:
    monitors = _parse_xrandr_output(_XRANDR_FIXTURE, ":1")

    assert len(monitors) == 3
    capture_references = [capture_ref for *_, capture_ref, _name in monitors]
    monitor_names = [name for *_, name in monitors]
    assert ":1+0,0" in capture_references
    assert ":1+2400,0" in capture_references
    assert ":1+2670,1350" in capture_references
    assert monitor_names == ["DP-1", "DVI-I-1", "eDP-1"]
    # Disconnected HDMI-1 must not appear
    assert all("HDMI" not in name for name in monitor_names)


def test_parse_xrandr_primary_flag_is_correct() -> None:
    monitors = _parse_xrandr_output(_XRANDR_FIXTURE, ":1")

    primary_refs = [capture_ref for primary, *_, capture_ref, _name in monitors if primary]
    assert primary_refs == [":1+2670,1350"]


def test_parse_xrandr_computes_right_and_bottom_from_width_height() -> None:
    monitors = _parse_xrandr_output(_XRANDR_FIXTURE, ":1")
    by_ref = {
        capture_ref: (primary, left, top, right, bottom)
        for primary, left, top, right, bottom, capture_ref, _name in monitors
    }

    _, left, top, right, bottom = by_ref[":1+2400,0"]
    assert (left, top, right, bottom) == (2400, 0, 4800, 1350)


def test_linux_screen_capability_requires_x11grab_device() -> None:
    backend = LinuxScreenCaptureBackend(monitor_enumerator=lambda: ())

    available = backend.capability(
        Path("ffmpeg"),
        runner=lambda _args, _timeout: type(
            "R",
            (),
            {
                "returncode": 0,
                "combined_output": " D  x11grab  X11 screen capture, using XCB\n",
            },
        )(),
    )
    missing = backend.capability(
        Path("ffmpeg"),
        runner=lambda _args, _timeout: type(
            "R", (), {"returncode": 0, "combined_output": " D  kmsgrab  KMS screen capture\n"}
        )(),
    )

    assert available.available
    assert available.permission is ScreenCapturePermission.NOT_REQUIRED
    assert not missing.available
    assert "does not include Linux screen capture" in missing.message


def test_linux_screen_capability_failure_is_safe() -> None:
    backend = LinuxScreenCaptureBackend(monitor_enumerator=lambda: ())

    result = backend.capability(
        Path("ffmpeg"),
        runner=lambda _args, _timeout: type(
            "R", (), {"returncode": 1, "combined_output": "private diagnostic"}
        )(),
    )

    assert not result.available
    assert result.permission is ScreenCapturePermission.UNKNOWN
    assert "private diagnostic" not in result.message


def test_linux_display_enumeration_sorts_primary_first() -> None:
    backend = LinuxScreenCaptureBackend(
        monitor_enumerator=lambda: _parse_xrandr_output(_XRANDR_FIXTURE, ":1")
    )

    sources = backend.enumerate_sources()

    assert sources[0].primary
    assert tuple(s.label for s in sources) == ("Display 1", "Display 2", "Display 3")
    assert tuple(s.preview_reference for s in sources) == ("eDP-1", "DP-1", "DVI-I-1")
    assert "eDP-1" not in repr(sources)


def test_linux_capture_arguments_use_x11grab_and_display_spec() -> None:
    backend = LinuxScreenCaptureBackend(monitor_enumerator=lambda: ())
    source = ScreenCaptureSource(
        ordinal=1,
        x=2400,
        y=0,
        width=2400,
        height=1350,
        primary=False,
        platform_reference=":1+2400,0",
    )

    args = backend.input_arguments(source, fps=30)

    assert args == (
        "-thread_queue_size",
        "8",
        "-f",
        "x11grab",
        "-framerate",
        "30",
        "-draw_mouse",
        "1",
        "-video_size",
        "2400x1350",
        "-i",
        ":1+2400,0",
    )


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("Permission denied", "blocked screen recording"),
        ("No such device", "no longer available"),
        ("unexpected ffmpeg crash", "stopped unexpectedly"),
    ],
)
def test_linux_failure_messages_are_plain_and_reference_safe(
    diagnostic: str, expected: str
) -> None:
    backend = LinuxScreenCaptureBackend(monitor_enumerator=lambda: ())
    source = ScreenCaptureSource(1, 0, 0, 1920, 1080, True, ":1+0,0")

    message = backend.failure_message(diagnostic, source)

    assert expected in message
    assert ":1+0,0" not in message
