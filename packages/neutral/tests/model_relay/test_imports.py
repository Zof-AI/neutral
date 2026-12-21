from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import zof_neutral

pytestmark = pytest.mark.posix_only

# starlette, uvicorn, httpx and pyyaml plus the packages they import (some optionally).
_ALLOWED_PACKAGES = frozenset(
    {
        "starlette",
        "uvicorn",
        "httpx",
        "yaml",
        "_yaml",
        "anyio",
        "sniffio",
        "h11",
        "httpcore",
        "certifi",
        "idna",
        "typing_extensions",
        "click",
        "rich",
        "pygments",
        "markdown_it",
        "mdurl",
        "zstandard",
        "brotli",
        "brotlicffi",
        "h2",
        "hpack",
        "hyperframe",
        "socksio",
        "python_multipart",
        "multipart",
        "watchfiles",
        "websockets",
        "wsproto",
        "httptools",
        "uvloop",
        "dotenv",
        "colorama",
    }
)
# Interpreter and site-packages plumbing that is loaded before any import we make.
_ALLOWED_RUNTIME = frozenset({"__main__", "__mp_main__", "_distutils_hack", "cython_runtime"})
_ALLOWED_OWN = ("zof_neutral.model_relay", "zof_neutral.inner.credential_lifecycle")

_PROBE = """
import json, sys
sys.path.insert(0, sys.argv[1])
import zof_neutral.model_relay.__main__
print(json.dumps(sorted(sys.modules)))
"""


def _is_allowed(name: str) -> bool:
    top = name.split(".", 1)[0]
    if top == "zof_neutral":
        # The package __init__ installs the stdlib-only moved-module aliases.
        return name in {"zof_neutral", "zof_neutral._moved_modules", "zof_neutral.inner"} or any(
            name == own or name.startswith(own + ".") for own in _ALLOWED_OWN
        )
    return (
        top in sys.stdlib_module_names
        or top in _ALLOWED_PACKAGES
        or top in _ALLOWED_RUNTIME
        or top.startswith(("__editable__", "_cython_"))
    )


def test_relay_entry_imports_only_the_light_allowlist() -> None:
    root = Path(zof_neutral.__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE, str(root)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    modules = json.loads(result.stdout)
    assert "zof_neutral.model_relay.server" in modules
    assert [name for name in modules if not _is_allowed(name)] == []
