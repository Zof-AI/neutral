"""Host code must import on Windows, which has none of the POSIX-only modules."""

from __future__ import annotations

import subprocess
import sys

# Refuses the modules to zof_neutral's own imports only: the stdlib needs them on POSIX.
_PROBE = """
import builtins

real_import = builtins.__import__
missing = {"fcntl", "grp", "pty", "pwd", "resource", "termios", "tty"}


def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
    importer = (globals or {}).get("__name__", "")
    if level == 0 and name in missing and importer.split(".")[0] == "zof_neutral":
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)
    return real_import(name, globals, locals, fromlist, level)


builtins.__import__ = fake_import
from zof_neutral import _platform

_platform.IS_POSIX, _platform.IS_WINDOWS = False, True
import zof_neutral.host.connect
from zof_neutral.inner.session_user import configured_session_user, expand_user_path

assert configured_session_user() is None
assert expand_user_path("/srv/app") == "/srv/app"
print("imported")
"""


def test_host_imports_without_posix_only_modules() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.stdout.strip() == "imported", result.stderr[-2000:]
