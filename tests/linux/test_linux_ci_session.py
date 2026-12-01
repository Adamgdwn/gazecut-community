from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux CI session contract")

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def test_ci_session_exposes_scoped_screensaver_inhibition() -> None:
    code = """
from gazecut.linux_awake import LinuxAwakeRequest

request = LinuxAwakeRequest()
request.acquire()
assert request.active
request.release()
assert not request.active
"""
    completed = subprocess.run(
        [
            str(REPOSITORY_ROOT / "scripts" / "run-linux-ci-session.sh"),
            sys.executable,
            "-c",
            code,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert completed.returncode == 0, completed.stderr
