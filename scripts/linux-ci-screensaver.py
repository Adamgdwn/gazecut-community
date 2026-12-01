#!/usr/bin/env python3
"""Provide the minimal ScreenSaver inhibition contract on headless CI."""

from __future__ import annotations

import sys
from pathlib import Path

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib


class _ScreenSaver(dbus.service.Object):
    def __init__(self, bus: dbus.Bus) -> None:
        self._next_cookie = 1
        super().__init__(bus, "/org/freedesktop/ScreenSaver")

    @dbus.service.method(
        "org.freedesktop.ScreenSaver",
        in_signature="ss",
        out_signature="u",
    )
    def Inhibit(self, _application_name: str, _reason: str) -> int:
        cookie = self._next_cookie
        self._next_cookie += 1
        return dbus.UInt32(cookie)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: linux-ci-screensaver.py READY_FILE", file=sys.stderr)
        return 2

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    bus_name = dbus.service.BusName("org.freedesktop.ScreenSaver", bus=bus)
    service = _ScreenSaver(bus)

    ready_path = Path(sys.argv[1])
    ready_path.write_text("ready\n", encoding="utf-8")
    loop = GLib.MainLoop()
    try:
        loop.run()
    finally:
        service.remove_from_connection()
        del bus_name
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
