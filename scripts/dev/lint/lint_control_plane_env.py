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
import re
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


# A name built at run time can't be matched exactly. Flag it when its fixed text could still
# spell a bearer variable and names the part only these variables share.
DISTINCTIVE_PARTS = ("CONTROL_PLANE", "INSTANCE_CREDENTIAL")

# A piece of a built string: fixed text, or ``None`` for a part known only at run time.
_Piece = str | None


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound once to text the lint can work out, such as a name prefix."""
    values: dict[str, str] = {}
    bound_twice: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        if target.id in values:
            bound_twice.add(target.id)
        pieces = _pieces(value, values)
        if pieces is not None and None not in pieces:
            values[target.id] = "".join(piece for piece in pieces if piece is not None)
    for name in bound_twice:
        values.pop(name, None)
    return values


def _pieces(node: ast.expr, strings: dict[str, str]) -> list[_Piece] | None:
    """The pieces of a string expression, or ``None`` when ``node`` builds no string."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else None
    if isinstance(node, ast.Name) and node.id in strings:
        return [strings[node.id]]
    if isinstance(node, ast.JoinedStr):
        pieces: list[_Piece] = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                pieces.append(part.value)
            elif (
                isinstance(part, ast.FormattedValue)
                and part.conversion == -1
                and not part.format_spec
            ):
                inner = _pieces(part.value, strings)
                pieces.extend(inner if inner is not None else [None])
            else:
                pieces.append(None)
        return pieces
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _pieces(node.left, strings), _pieces(node.right, strings)
        if left is None and right is None:
            return None
        return (left if left is not None else [None]) + (right if right is not None else [None])
    return None


def _built_bearer_name(pieces: list[_Piece]) -> str | None:
    """The bearer variable a built string names or could name, as it appears in the source."""
    fixed = "".join(piece for piece in pieces if piece is not None)
    if None not in pieces:
        return fixed if fixed in ENV_NAMES else None
    if not any(part in fixed for part in DISTINCTIVE_PARTS):
        return None
    pattern = "".join(".*" if piece is None else re.escape(piece) for piece in pieces)
    if any(re.fullmatch(pattern, name) for name in ENV_NAMES):
        return "".join("{...}" if piece is None else piece for piece in pieces)
    return None


def control_plane_env_uses(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, name)`` for each use of a bearer variable's name or its constant.

    A name built with an f-string or ``+`` counts when it spells a bearer variable, or when its
    fixed parts could spell one around a part known only at run time.
    """
    tree = ast.parse(source)
    strings = _module_strings(tree)
    hits: set[tuple[int, str]] = set()
    nested_builds: set[int] = set()  # parts of a build already read as a whole
    for node in ast.walk(tree):
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            pieces = _pieces(node, strings)
            if pieces is not None and id(node) not in nested_builds:
                nested_builds.update(id(child) for child in ast.walk(node) if child is not node)
                built = _built_bearer_name(pieces)
                if built is not None:
                    hits.add((node.lineno, built))
        elif isinstance(node, ast.Constant) and node.value in ENV_NAMES:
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
