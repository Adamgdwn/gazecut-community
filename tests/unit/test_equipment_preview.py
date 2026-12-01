import threading

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog
from test_desktop import FakePreviewSession

from gazecut.media.preview import PreviewFrame, PreviewProcessError, PreviewSpec
from gazecut.ui.equipment_preview import EquipmentPreviewDialog


def _session(**kwargs):
    session = FakePreviewSession(**kwargs)
    session.spec = PreviewSpec(width=8, height=4, fps=10)
    start = session.start
    stop = session.stop
    owner = []

    def start_owned():
        owner.append(threading.get_ident())
        start()

    def stop_owned():
        assert owner == [threading.get_ident()]
        stop()

    session.start = start_owned
    session.stop = stop_owned
    return session


def _dialog(qtbot, factory, **kwargs):
    dialog = EquipmentPreviewDialog(factory, "Camera 2", "Desk microphone", **kwargs)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def _publish(session):
    # First tile red, other tiles blue: identifies the actual selected slot.
    spec = session.spec
    row = b"\x00\x00\xff" * spec.tile_width + b"\xff\x00\x00" * spec.tile_width
    data = row * spec.tile_height + b"\xff\x00\x00" * spec.width * spec.tile_height
    session.frames.publish(PreviewFrame(0, 0.0, data))


def test_identify_shows_selected_tile_and_current_sound_then_releases_on_escape(qtbot):
    session = _session()
    dialog = _dialog(qtbot, lambda: session)
    qtbot.waitUntil(lambda: session.is_running)
    _publish(session)
    qtbot.waitUntil(lambda: not dialog.preview_label.pixmap().isNull())
    assert dialog.preview_label.pixmap().toImage().pixelColor(0, 0).name() == "#ff0000"
    assert "Sound detected" in dialog.microphone_status.text()
    assert dialog.microphone_meter.property("micState") == "ready"

    session.microphone_level_dbfs = -100.0
    qtbot.waitUntil(lambda: "Too quiet" in dialog.microphone_status.text())
    assert dialog.microphone_meter.value() == 0
    assert dialog.microphone_meter.property("micState") != "ready"
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not dialog.isVisible())
    assert session.stop_calls == 1
    assert not session.is_running
    assert session.frames.depth == 0
    assert dialog.preview_label.pixmap().isNull()
    assert dialog._preview_thread is None


@pytest.mark.parametrize("level", [None, -100.0, -61.0, float("nan"), float("inf")])
def test_quiet_or_absent_sound_never_looks_ready_and_timeout_releases(qtbot, level):
    session = _session()
    session.microphone_level_dbfs = level
    dialog = _dialog(qtbot, lambda: session)
    qtbot.waitUntil(lambda: session.is_running)
    _publish(session)
    qtbot.waitUntil(lambda: "Preview is live" in dialog.status_label.text())
    assert dialog.microphone_meter.property("micState") != "ready"
    dialog._deadline.start(1)
    qtbot.waitUntil(dialog.retry_button.isEnabled)
    assert "No usable sound" in dialog.microphone_status.text()
    assert not session.is_running
    assert session.frames.depth == 0
    dialog.reject()


@pytest.mark.parametrize("failure", ["denied", "unplugged", "startup", "stalled", "prepare"])
def test_failure_has_safe_retry_and_fresh_session(qtbot, failure):
    failed = _session(
        start_error=PermissionError("private-endpoint") if failure == "denied" else None
    )
    fresh = _session()
    attempts = []

    def factory():
        attempts.append(True)
        if len(attempts) > 1:
            return fresh
        if failure == "prepare":
            raise ValueError("private-endpoint")
        return failed

    dialog = _dialog(qtbot, factory)
    qtbot.waitUntil(lambda: bool(attempts))
    if failure in {"unplugged", "startup", "stalled"}:
        qtbot.waitUntil(lambda: failed.is_running)
        if failure == "unplugged":
            failed.error_message = "private-endpoint disconnected"
        elif failure == "startup":
            dialog._controller._last_frame_at -= 9
        else:
            _publish(failed)
            qtbot.waitUntil(lambda: "Preview is live" in dialog.status_label.text())
            dialog._controller._last_frame_at -= 6
    qtbot.waitUntil(dialog.retry_button.isEnabled)
    assert "Check connections" in dialog.status_label.text()
    assert "private-endpoint" not in dialog.status_label.text()
    assert dialog.back_button.isEnabled()
    assert not failed.is_running
    qtbot.keyClick(dialog.retry_button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: fresh.is_running)
    dialog._start()  # A second activation cannot acquire the devices again.
    assert len(attempts) == 2
    assert not dialog.retry_button.isEnabled()
    dialog.close()
    qtbot.waitUntil(lambda: not dialog.isVisible())
    assert fresh.stop_calls == 1


def test_slow_release_keeps_dialog_responsive_and_prevents_new_owner(qtbot):
    session = _session()
    released = threading.Event()
    entered = threading.Event()
    original_stop = session.stop

    def stop():
        entered.set()
        assert released.wait(2)
        original_stop()

    session.stop = stop
    dialog = _dialog(qtbot, lambda: session)
    qtbot.waitUntil(lambda: session.is_running)
    try:
        dialog.close()
        qtbot.waitUntil(entered.is_set)
        assert dialog.isVisible()
        assert "Releasing" in dialog.status_label.text()
        dialog._start()
        assert session.start_calls == 1
        assert not dialog.retry_button.isEnabled()
    finally:
        released.set()
    qtbot.waitUntil(lambda: not dialog.isVisible())
    assert session.stop_calls == 1


def test_unconfirmed_release_blocks_further_capture_and_return(qtbot):
    session = _session()

    def stop():
        raise PreviewProcessError("private-endpoint cleanup")

    session.stop = stop
    dialog = _dialog(qtbot, lambda: session)
    qtbot.waitUntil(lambda: session.is_running)
    dialog.close()
    qtbot.waitUntil(lambda: dialog._release_failed)
    dialog._start()
    dialog.reject()
    assert dialog.isVisible()
    assert not dialog.retry_button.isEnabled()
    assert not dialog.back_button.isEnabled()
    assert session.start_calls == 1
    assert "private-endpoint" not in dialog.status_label.text()
    # Explicit test teardown, never an application recovery path.
    session.is_running = False
    QDialog.done(dialog, 0)


def test_close_before_scheduled_start_does_not_open_devices(qtbot):
    calls = []
    dialog = _dialog(qtbot, lambda: calls.append(True))
    dialog.reject()
    qtbot.wait(20)
    assert not calls


def test_cancel_during_slow_start_waits_for_same_worker_to_release(qtbot):
    session = _session()
    entered = threading.Event()
    proceed = threading.Event()
    start = session.start

    def slow_start():
        entered.set()
        assert proceed.wait(2)
        start()

    session.start = slow_start
    dialog = _dialog(qtbot, lambda: session)
    qtbot.waitUntil(entered.is_set)
    try:
        dialog.reject()
        assert dialog.isVisible()
        assert not dialog.retry_button.isEnabled()
    finally:
        proceed.set()
    qtbot.waitUntil(lambda: not dialog.isVisible())
    assert session.start_calls == session.stop_calls == 1
    assert not session.is_running


def test_worker_deadline_releases_without_gui_polling(qtbot, monkeypatch):
    monkeypatch.setattr("gazecut.ui.equipment_preview.IDENTIFY_DURATION_MS", 10)
    session = _session()
    stopped = threading.Event()
    stop = session.stop

    def observed_stop():
        stop()
        stopped.set()

    session.stop = observed_stop
    dialog = _dialog(qtbot, lambda: session, startup_timeout_ms=20)
    dialog._start()
    # No Qt events are processed while waiting. The owner still has a deadline.
    assert stopped.wait(1)
    assert not session.is_running
    qtbot.waitUntil(dialog.retry_button.isEnabled)
    dialog.reject()
