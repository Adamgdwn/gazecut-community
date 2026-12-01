from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType

logger = logging.getLogger("gazecut.exceptions")


@dataclass
class InstalledExceptionHooks:
    previous_system_hook: Callable[..., object]
    previous_thread_hook: Callable[..., object]
    system_hook: Callable[..., object]
    thread_hook: Callable[..., object]

    def restore(self) -> None:
        if sys.excepthook is self.system_hook:
            sys.excepthook = self.previous_system_hook
        if threading.excepthook is self.thread_hook:
            threading.excepthook = self.previous_thread_hook


def install_exception_hooks(
    reporter: Callable[[str], None],
) -> InstalledExceptionHooks:
    """Log uncaught exceptions locally and route one safe message to the Qt shell."""
    previous_system_hook = sys.excepthook
    previous_thread_hook = threading.excepthook

    def system_hook(
        exception_type: type[BaseException],
        exception: BaseException,
        traceback: TracebackType | None,
    ) -> None:
        _report_exception(reporter, exception_type, exception, traceback, "application")

    def thread_hook(arguments: threading.ExceptHookArgs) -> None:
        thread_name = arguments.thread.name if arguments.thread is not None else "unknown"
        _report_exception(
            reporter,
            arguments.exc_type,
            arguments.exc_value,
            arguments.exc_traceback,
            f"worker {thread_name}",
        )

    sys.excepthook = system_hook
    threading.excepthook = thread_hook
    return InstalledExceptionHooks(
        previous_system_hook,
        previous_thread_hook,
        system_hook,
        thread_hook,
    )


def _report_exception(
    reporter: Callable[[str], None],
    exception_type: type[BaseException],
    exception: BaseException,
    traceback: TracebackType | None,
    boundary: str,
) -> None:
    logger.critical(
        "Unhandled %s exception",
        boundary,
        exc_info=(exception_type, exception, traceback),
    )
    try:
        reporter(
            "GazeCut encountered an unexpected error and needs to close. "
            "Any active source recording will be preserved for recovery. "
            f"Details: {exception_type.__name__}: {exception}"
        )
    except Exception:
        logger.exception("Could not report an unhandled exception to the desktop")
