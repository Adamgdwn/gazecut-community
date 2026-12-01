from __future__ import annotations

import logging
import sys
import threading
from types import SimpleNamespace

from gazecut.exception_hooks import install_exception_hooks


def test_exception_hooks_log_report_and_restore_system_exception(caplog) -> None:
    reported: list[str] = []
    original_system = sys.excepthook
    original_thread = threading.excepthook
    hooks = install_exception_hooks(reported.append)
    try:
        error = RuntimeError("forced failure")
        with caplog.at_level(logging.CRITICAL, logger="gazecut.exceptions"):
            sys.excepthook(RuntimeError, error, error.__traceback__)
    finally:
        hooks.restore()

    assert "RuntimeError: forced failure" in reported[0]
    assert "Unhandled application exception" in caplog.text
    assert sys.excepthook is original_system
    assert threading.excepthook is original_thread


def test_worker_exception_uses_thread_name_in_local_log(caplog) -> None:
    reported: list[str] = []
    hooks = install_exception_hooks(reported.append)
    try:
        error = ValueError("worker failure")
        arguments = SimpleNamespace(
            exc_type=ValueError,
            exc_value=error,
            exc_traceback=error.__traceback__,
            thread=SimpleNamespace(name="recovery-test"),
        )
        with caplog.at_level(logging.CRITICAL, logger="gazecut.exceptions"):
            threading.excepthook(arguments)
    finally:
        hooks.restore()

    assert "ValueError: worker failure" in reported[0]
    assert "Unhandled worker recovery-test exception" in caplog.text
