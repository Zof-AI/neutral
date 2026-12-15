"""Keep the Control Plane bearer variables to the two modules that own them.

The Neutral server moves ``ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL`` and
``ZOF_CONTROL_PLANE_TOKEN`` out of ``os.environ`` at startup
(``zof_instance_credential.take_env_credentials``), so no child process it starts can inherit
them. Code elsewhere that reads them from the environment gets nothing in the server, and code
that sets them puts them back where every child inherits them. Only
``packages/neutral/src/zof_neutral/util/env_credentials.py`` (the names and the scrub rule) and
``packages/neutral/src/zof_neutral/server/zof_instance_credential.py`` (the one reader) may name them.
"""  # noqa: E501

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

RULE_NAME = "control-plane-env"
HINT = (
    "The Control Plane bearers leave os.environ at server startup, so no child process can\n"
    "inherit them. Get the bearer from zof_instance_credential.control_plane_bearer(); never\n"
    "read or set these variables anywhere else."
)

ENV_NAMES = frozenset({"ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "ZOF_CONTROL_PLANE_TOKEN"})
CONSTANT_NAMES = frozenset(
    {"CONTROL_PLANE_TOKEN_ENV", "INSTANCE_CREDENTIAL_ENV", "SERVER_ONLY_CREDENTIAL_ENV_VARS"}
)
OWNERS = frozenset(
    {
        "packages/neutral/src/zof_neutral/util/env_credentials.py",
        "packages/neutral/src/zof_neutral/server/zof_instance_credential.py",
    }
)
SCANNED_ROOTS = ("packages/neutral/src/zof_neutral/", "deploy/")


def control_plane_env_uses(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, name)`` for each use of a bearer variable's name or its constant."""
    hits: set[tuple[int, str]] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and node.value in ENV_NAMES:
            hits.add((node.lineno, node.value))
        elif isinstance(node, ast.Name) and node.id in CONSTANT_NAMES:
            hits.add((node.lineno, node.id))
        elif isinstance(node, ast.Attribute) and node.attr in CONSTANT_NAMES:
            hits.add((node.lineno, node.attr))
        elif isinstance(node, ast.ImportFrom):
            hits.update((node.lineno, a.name) for a in node.names if a.name in CONSTANT_NAMES)
    return sorted(hits)


def check() -> list[str]:
    """Report bearer variable names used outside their owning modules."""
    output = subprocess.check_output(["git", "ls-files", "-z", *SCANNED_ROOTS])
    violations = []
    for name in sorted(filter(None, output.decode().split("\0"))):
        if not name.endswith(".py") or name in OWNERS:
            continue
        for lineno, used in control_plane_env_uses(Path(name).read_text(encoding="utf-8")):
            violations.append(f"{name}:{lineno}: `{used}` is read only by zof_instance_credential")
    return violations


if __name__ == "__main__":
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
