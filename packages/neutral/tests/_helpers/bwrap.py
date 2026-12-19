"""Whether bubblewrap can start a sandbox on this host, for tests that need a real one."""

from __future__ import annotations

import shutil
import subprocess
import sys
from functools import cache


@cache
def bwrap_unavailable_reason() -> str | None:
    """Return ``None`` when bwrap can create its namespaces here, else why it cannot.

    A container can ship ``bwrap`` yet refuse unprivileged user namespaces, so
    being on PATH is not enough to run a sandboxed test.
    """
    if not sys.platform.startswith("linux"):
        return "needs Linux"
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return "bubblewrap is not installed"
    try:
        probe = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "true"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"bubblewrap probe failed: {exc}"
    if probe.returncode == 0:
        return None
    detail = (probe.stderr or probe.stdout).strip().splitlines()
    return f"bubblewrap cannot start here: {detail[0] if detail else probe.returncode}"


def bwrap_usable() -> bool:
    """Whether a real bubblewrap sandbox can start on this host."""
    return bwrap_unavailable_reason() is None
