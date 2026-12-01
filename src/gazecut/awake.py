from __future__ import annotations

import sys
from typing import Protocol


class AwakeRequest(Protocol):
    """One scoped request that keeps the workstation active during capture."""

    @property
    def active(self) -> bool: ...

    def acquire(self) -> None: ...

    def release(self) -> None: ...


def create_awake_request(platform_name: str | None = None) -> AwakeRequest:
    platform_name = sys.platform if platform_name is None else platform_name
    if platform_name.startswith("win"):
        from gazecut.windows_power import WindowsAwakeRequest

        return WindowsAwakeRequest()
    if platform_name.startswith("linux"):
        from gazecut.linux_awake import LinuxAwakeRequest

        return LinuxAwakeRequest()
    if platform_name == "darwin":
        from gazecut.macos_awake import MacAwakeRequest

        return MacAwakeRequest()
    raise RuntimeError(f"GazeCut cannot keep the workstation awake on {platform_name}.")
