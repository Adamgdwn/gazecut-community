from __future__ import annotations

import os
from collections.abc import Callable

from PySide6.QtCore import SLOT, QObject, Slot
from PySide6.QtDBus import QDBusConnection, QDBusMessage, QDBusObjectPath, QDBusServiceWatcher

from gazecut.media.screen_capture import ScreenCaptureError

_PORTAL_SERVICE = "org.freedesktop.portal.Desktop"
_PORTAL_SESSION_INTERFACE = "org.freedesktop.portal.Session"
_COSMIC_PORTAL_SERVICE = "org.freedesktop.impl.portal.desktop.cosmic"


class _PortalSessionMonitor(QObject):
    """Watch explicit portal loss, including failures Qt does not report."""

    def __init__(self, on_failure: Callable[[], None]) -> None:
        super().__init__()
        self._on_failure: Callable[[], None] | None = on_failure
        self._connection = QDBusConnection.sessionBus()
        if not self._connection.isConnected():
            raise ScreenCaptureError("GazeCut could not monitor the system screen-sharing service.")
        sender = self._connection.baseService().removeprefix(":").replace(".", "_")
        self._session_prefix = f"/org/freedesktop/portal/desktop/session/{sender}/"
        self._session_path: str | None = None
        self._watcher = QDBusServiceWatcher(
            _PORTAL_SERVICE,
            self._connection,
            QDBusServiceWatcher.WatchModeFlag.WatchForOwnerChange,
            self,
        )
        if "cosmic" in os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":"):
            self._watcher.addWatchedService(_COSMIC_PORTAL_SERVICE)
        self._watcher.serviceOwnerChanged.connect(self._service_owner_changed)
        if not self._connection.connect(
            _PORTAL_SERVICE,
            "",
            "org.freedesktop.portal.Request",
            "Response",
            self,
            SLOT("_request_response(uint,QVariantMap)"),
        ):
            self.close()
            raise ScreenCaptureError("GazeCut could not monitor the system display selection.")
        if not self._connection.connect(
            _PORTAL_SERVICE,
            "",
            _PORTAL_SESSION_INTERFACE,
            "Closed",
            self,
            SLOT("_session_closed(QDBusMessage)"),
        ):
            self.close()
            raise ScreenCaptureError(
                "GazeCut could not monitor the approved screen-sharing session."
            )

    @Slot("uint", "QVariantMap")
    def _request_response(self, code: int, results: dict[str, object]) -> None:
        if code != 0 or self._session_path is not None:
            return
        handle = results.get("session_handle")
        path = handle.path() if isinstance(handle, QDBusObjectPath) else handle
        if isinstance(path, str) and path.startswith(self._session_prefix):
            self._session_path = path

    @Slot(QDBusMessage)
    def _session_closed(self, message: QDBusMessage) -> None:
        if self._session_path is not None and message.path() == self._session_path:
            self._fail()

    @Slot(str, str, str)
    def _service_owner_changed(self, _service: str, old_owner: str, new_owner: str) -> None:
        if old_owner and old_owner != new_owner:
            self._fail()

    def _fail(self) -> None:
        callback = self._on_failure
        if callback is not None:
            self._on_failure = None
            callback()

    def close(self) -> None:
        self._on_failure = None
        self._connection.disconnect(
            _PORTAL_SERVICE,
            "",
            "org.freedesktop.portal.Request",
            "Response",
            self,
            SLOT("_request_response(uint,QVariantMap)"),
        )
        self._connection.disconnect(
            _PORTAL_SERVICE,
            "",
            _PORTAL_SESSION_INTERFACE,
            "Closed",
            self,
            SLOT("_session_closed(QDBusMessage)"),
        )
        self._watcher.setWatchedServices([])
