"""Owner-only permission assertions for the platforms that can express them.

Windows has no POSIX mode bits. ``Path.chmod`` there toggles only the read-only flag,
so ``stat.S_IMODE`` always reports ``0o777`` and an owner-only assertion can never hold
however correct the production code is. Skipping the whole test would also drop the
platform-independent coverage those tests carry, so these helpers assert the real
contract on POSIX and stand down elsewhere.

The ``_on_posix`` suffix is deliberate: every call site should read as a POSIX-scoped
claim, never as a check that ran everywhere.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

POSIX_MODE_BITS_ENFORCED = not sys.platform.startswith("win")


def assert_owner_only_directory_on_posix(path: Path) -> None:
    """Assert 0o700 on POSIX; no-op where the filesystem cannot represent it."""
    if not POSIX_MODE_BITS_ENFORCED:
        return
    assert stat.S_IMODE(path.stat().st_mode) == 0o700, path


def assert_owner_only_file_on_posix(path: Path) -> None:
    """Assert 0o600 on POSIX; no-op where the filesystem cannot represent it."""
    if not POSIX_MODE_BITS_ENFORCED:
        return
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
