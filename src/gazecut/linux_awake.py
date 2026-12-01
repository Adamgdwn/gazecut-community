from __future__ import annotations

import threading
import uuid
from collections.abc import Callable

from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage

_SCREENSAVER_SERVICE = "org.freedesktop.ScreenSaver"
_SCREENSAVER_PATH = "/org/freedesktop/ScreenSaver"
_SCREENSAVER_INTERFACE = "org.freedesktop.ScreenSaver"
_APPLICATION_NAME = "GazeCut"
_INHIBIT_REASON = "Active camera preview or recording"

ReleaseInhibition = Callable[[], None]
InhibitFactory = Callable[[str, str], ReleaseInhibition]


class LinuxAwakeRequest:
    """Hold a COSMIC ScreenSaver inhibition only for one active media operation."""

    def __init__(self, inhibitor: InhibitFactory | None = None) -> None:
        self._inhibitor = inhibitor or _inhibit_screensaver
        self._release_inhibition: ReleaseInhibition | None = None
        self._owner_thread_id: int | None = None

    @property
    def active(self) -> bool:
        return self._release_inhibition is not None

    def acquire(self) -> None:
        if self.active:
            return
        release = self._inhibitor(_APPLICATION_NAME, _INHIBIT_REASON)
        self._release_inhibition = release
        self._owner_thread_id = threading.get_ident()

    def release(self) -> None:
        release = self._release_inhibition
        if release is None:
            return
        if threading.get_ident() != self._owner_thread_id:
            raise RuntimeError("The Linux awake request must be cleared by its owning thread.")
        release()
        self._release_inhibition = None
        self._owner_thread_id = None


def _inhibit_screensaver(application_name: str, reason: str) -> ReleaseInhibition:
    connection_name = f"gazecut-inhibit-{uuid.uuid4().hex}"
    connection = QDBusConnection.connectToBus(
        QDBusConnection.BusType.SessionBus,
        connection_name,
    )
    if not connection.isConnected():
        error = connection.lastError().message() or "session bus unavailable"
        QDBusConnection.disconnectFromBus(connection_name)
        raise OSError(f"Could not connect to the Linux session bus: {error}")

    interface = QDBusInterface(
        _SCREENSAVER_SERVICE,
        _SCREENSAVER_PATH,
        _SCREENSAVER_INTERFACE,
        connection,
    )
    interface.setTimeout(3_000)
    if not interface.isValid():
        error = interface.lastError().message() or "ScreenSaver service unavailable"
        interface = None
        connection = None
        QDBusConnection.disconnectFromBus(connection_name)
        raise OSError(f"Could not use Linux screen inhibition: {error}")

    reply = interface.call("Inhibit", application_name, reason)
    if reply.type() is not QDBusMessage.MessageType.ReplyMessage:
        error = reply.errorMessage() or "ScreenSaver inhibition was rejected"
        interface = None
        connection = None
        QDBusConnection.disconnectFromBus(connection_name)
        raise OSError(f"Could not inhibit Linux screen sleep: {error}")
    arguments = reply.arguments()
    if len(arguments) != 1 or not isinstance(arguments[0], int):
        interface = None
        connection = None
        QDBusConnection.disconnectFromBus(connection_name)
        raise OSError("Linux screen inhibition returned an invalid cookie.")

    def release() -> None:
        nonlocal interface, connection
        interface = None
        connection = None
        QDBusConnection.disconnectFromBus(connection_name)

    return release
