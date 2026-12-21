"""Whether Codex's own command sandbox can start on this host."""

from __future__ import annotations

import functools
import logging
import subprocess
import sys

from zof_neutral.host.frames import CAP_CODEX_SANDBOX_UNAVAILABLE, HOST_CAPABILITIES

_logger = logging.getLogger(__name__)

# The probe's exit code when the kernel refuses the namespaces; any other failure is not a flag.
NAMESPACE_REFUSED_EXIT_CODE = 3

# Codex's Linux sandbox (bubblewrap) needs these namespaces; seccomp or gVisor refusing
# them is what makes every sandboxed Codex command fail with "No permissions to create
# new namespace".
_PROBE = (
    "import os, sys\n"
    "try:\n"
    "    os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS | os.CLONE_NEWPID)\n"
    "except OSError:\n"
    f"    sys.exit({NAMESPACE_REFUSED_EXIT_CODE})\n"
)
_PROBE_TIMEOUT_S = 10.0


@functools.cache
def codex_sandbox_unavailable() -> bool:
    """Whether this Linux host refuses the user namespaces Codex's sandbox needs.

    Only a definite refusal counts: a probe that can't run leaves sub-agents in the
    stricter read-only cap.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _PROBE],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _logger.warning("Could not probe for user namespaces", exc_info=True)
        return False
    return result.returncode == NAMESPACE_REFUSED_EXIT_CODE


def host_capabilities() -> list[str]:
    """The capability tokens this host advertises in its hello."""
    if codex_sandbox_unavailable():
        return [*HOST_CAPABILITIES, CAP_CODEX_SANDBOX_UNAVAILABLE]
    return list(HOST_CAPABILITIES)
