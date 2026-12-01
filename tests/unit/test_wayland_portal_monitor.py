from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Wayland portal monitoring is Linux-only"
)


def test_portal_monitor_receives_real_dbus_close_and_owner_loss_without_desktop():
    dbus_runner = shutil.which("dbus-run-session")
    if dbus_runner is None:
        pytest.skip("An isolated D-Bus test session is unavailable")
    result = subprocess.run(
        [
            dbus_runner,
            "--",
            sys.executable,
            "-c",
            """
from PySide6.QtCore import ClassInfo, QCoreApplication, QEventLoop, QObject, QTimer, Signal
from PySide6.QtDBus import QDBusConnection, QDBusMessage
from gazecut.media.wayland_portal_monitor import _PortalSessionMonitor

app = QCoreApplication([])
portal = QDBusConnection.connectToBus(QDBusConnection.SessionBus, 'test-portal')
assert portal.registerService('org.freedesktop.portal.Desktop')
failures = []

def pump():
    loop = QEventLoop()
    QTimer.singleShot(50, loop.quit)
    loop.exec()

def send_closed(path):
    msg = QDBusMessage.createSignal(path, 'org.freedesktop.portal.Session', 'Closed')
    msg.setArguments([{}])
    assert portal.send(msg)
    pump()

monitor = _PortalSessionMonitor(lambda: failures.append('closed'))
pump()
send_closed('/org/freedesktop/portal/desktop/session/foreign/token')
assert failures == [], failures

@ClassInfo(**{'D-Bus Interface': 'org.freedesktop.portal.Request'})
class Request(QObject):
    Response = Signal('uint', 'QVariantMap')

request = Request()
assert portal.registerObject('/test/request', request, QDBusConnection.ExportAllSignals)
request.Response.emit(0, {'session_handle': monitor._session_prefix + 'token'})
pump()
assert monitor._session_path == monitor._session_prefix + 'token', monitor._session_path
send_closed(monitor._session_prefix + 'previous_session')
assert failures == [], failures
send_closed(monitor._session_prefix + 'token')
assert failures == ['closed'], failures
monitor.close()

monitor = _PortalSessionMonitor(lambda: failures.append('owner lost'))
pump()
assert portal.unregisterService('org.freedesktop.portal.Desktop')
pump()
assert failures == ['closed', 'owner lost'], failures
monitor.close()

assert portal.registerService('org.freedesktop.portal.Desktop')
monitor = _PortalSessionMonitor(lambda: failures.append('unexpected'))
pump()
monitor.close()
send_closed(monitor._session_prefix + 'token')
assert portal.unregisterService('org.freedesktop.portal.Desktop')
pump()
assert failures == ['closed', 'owner lost'], failures
QDBusConnection.disconnectFromBus('test-portal')
""",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
