from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from gazecut.media.ffmpeg import CommandResult
from gazecut.media.macos_screen_capture import MacDisplay, MacScreenCaptureBackend
from gazecut.media.screen_capture import (
    ScreenCaptureError,
    ScreenCapturePermission,
    screen_capture_backend_for_platform,
)


def _displays():
    return (
        MacDisplay(42, -1920, 0, 1920, 1080, False),
        MacDisplay(21, 0, 0, 2560, 1440, True),
    )


def _available(_arguments, _timeout):
    return CommandResult(0, " D avfoundation AVFoundation input\n", "")


def _backend(**kwargs):
    return MacScreenCaptureBackend(
        display_enumerator=kwargs.get("display_enumerator", _displays),
        permission_checker=kwargs.get("permission_checker", lambda: True),
        permission_requester=kwargs.get("permission_requester", lambda: False),
    )


def test_darwin_selects_native_screen_adapter_without_loading_frameworks():
    assert isinstance(screen_capture_backend_for_platform("darwin"), MacScreenCaptureBackend)


def test_explicit_capability_requests_permission_but_never_claims_denial_is_ready():
    requests = []
    backend = _backend(
        permission_checker=lambda: False,
        permission_requester=lambda: requests.append(True),
    )
    capability = backend.capability(Path("ffmpeg"), runner=_available)
    assert requests == [True]
    assert not capability.available
    assert capability.permission is ScreenCapturePermission.DENIED
    assert "System Settings" in capability.message
    with pytest.raises(ScreenCaptureError):
        backend.enumerate_sources()
    assert requests == [True]


def test_capability_does_not_request_permission_without_avfoundation():
    def unexpected():
        pytest.fail("No permission operation should run without the media capability")

    backend = _backend(permission_checker=unexpected, permission_requester=unexpected)
    capability = backend.capability(
        Path("ffmpeg"), runner=lambda *_: CommandResult(0, " D lavfi synthetic", "")
    )
    assert not capability.available


def test_display_order_matches_avfoundation_and_never_depends_on_camera_count():
    backend = _backend()
    capability = backend.capability(Path("ffmpeg"), runner=_available)
    assert capability.permission is ScreenCapturePermission.GRANTED
    sources = backend.enumerate_sources()
    assert not sources[0].primary
    assert sources[1].primary
    assert sources[0].x == -1920
    assert "Capture screen" not in repr(sources)
    arguments = backend.input_arguments(sources[1], fps=30)
    assert arguments[-2:] == ("-i", "Capture screen 1:none")
    assert "-capture_cursor" in arguments
    assert "-video_device_index" not in arguments


@pytest.mark.parametrize("change", ["reorder", "replace", "resize", "disconnect"])
def test_topology_change_blocks_capture_instead_of_switching_display(change):
    displays = _displays()
    backend = _backend(display_enumerator=lambda: displays)
    source = backend.enumerate_sources()[0]
    if change == "reorder":
        displays = displays[::-1]
    elif change == "replace":
        displays = (replace(displays[0], identifier=99), displays[1])
    elif change == "resize":
        displays = (replace(displays[0], width=1280), displays[1])
    else:
        displays = displays[1:]
    with pytest.raises(ScreenCaptureError, match="displays changed"):
        backend.input_arguments(source, fps=30)


def test_revocation_and_stale_choices_fail_closed_without_permission_prompt():
    permission = True
    backend = _backend(permission_checker=lambda: permission)
    source = backend.enumerate_sources()[0]
    permission = False
    with pytest.raises(ScreenCaptureError, match="Screen Recording"):
        backend.input_arguments(source, fps=30)
    permission = True
    backend.enumerate_sources()
    with pytest.raises(ScreenCaptureError, match="displays changed"):
        backend.input_arguments(source, fps=30)


def test_another_take_reuses_selection_but_close_invalidates_it():
    backend = _backend()
    source = backend.enumerate_sources()[0]
    backend.end_recording_input()
    assert backend.input_arguments(source, fps=30)
    backend.close()
    with pytest.raises(ScreenCaptureError):
        backend.input_arguments(source, fps=30)


@pytest.mark.parametrize("fps", [True, 0, -1, 61, 30.5])
def test_invalid_frame_rate_is_rejected(fps):
    backend = _backend()
    source = backend.enumerate_sources()[0]
    with pytest.raises(ValueError):
        backend.input_arguments(source, fps=fps)


def test_private_native_diagnostics_are_not_returned():
    backend = _backend()
    source = backend.enumerate_sources()[0]
    for text in ("private monitor uid ABC disconnected", "private uid ABC permission denied"):
        safe = backend.redact_diagnostic(text, source)
        assert "private" not in safe
        assert "ABC" not in safe


def test_native_enumerator_failure_does_not_expose_private_exception():
    def broken():
        raise OSError("private monitor identity")

    backend = _backend(display_enumerator=broken)
    with pytest.raises(ScreenCaptureError, match="could not be listed") as result:
        backend.enumerate_sources()
    assert "private" not in str(result.value)
