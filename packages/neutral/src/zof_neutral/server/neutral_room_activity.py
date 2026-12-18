"""Describe what a room agent is doing from its tool calls, without a model call."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from pathlib import PureWindowsPath

from zof_neutral.policies.builtins.safety import NATIVE_WRITE_TOOLS

# Native and built-in tool names across harnesses; the sets don't overlap, so the
# harness isn't needed to pick a category.
_EDIT_TOOLS = NATIVE_WRITE_TOOLS | {
    "apply_patch",
    "edit",
    "write",
    "sys_os_edit",
    "sys_os_write",
    "write_file",
}
_READ_TOOLS = frozenset({"Read", "read", "sys_os_read", "read_file"})
_SEARCH_TOOLS = frozenset({"Grep", "Glob", "grep", "glob", "search_files"})
_SHELL_TOOLS = frozenset({"Bash", "bash", "Shell", "shell", "sys_os_shell", "terminal"})
_PATH_KEYS = ("file_path", "notebook_path", "path")
_WINDOWS_DRIVE = re.compile(r"[A-Za-z]:")
_GENERIC = "working"
# Keeps the line well under the 256-character label limit.
_MAX_PATH = 200
_MAX_GLOBS = 3

_RUN_PREFIXES = {
    ("uv", "run"),
    ("poetry", "run"),
    ("pnpm", "exec"),
    ("python", "-m"),
    ("python3", "-m"),
}
_TEST_RUNNERS = frozenset({"pytest", "vitest", "jest", "tox", "nox", "mocha", "rspec"})
_TEST_SUBCOMMAND_TOOLS = frozenset(
    {"npm", "pnpm", "yarn", "bun", "go", "cargo", "make", "just", "dotnet", "mvn", "gradle"}
)


def activity_line(
    tool_name: object, arguments: object, harness: object, *, workspace_root: str | None = None
) -> str:
    """One short line such as "editing web/a.ts"; only the category and first path show."""
    del harness  # Tool names are distinct across harnesses.
    try:
        return _activity_line(tool_name, arguments, workspace_root)
    except (AttributeError, LookupError, RuntimeError, TypeError, ValueError):
        # Odd tool arguments must never break the room feed.
        return _GENERIC


def _activity_line(tool_name: object, arguments: object, workspace_root: str | None) -> str:
    if not isinstance(tool_name, str):
        return _GENERIC
    args: Mapping[object, object] = arguments if isinstance(arguments, Mapping) else {}
    if tool_name in _EDIT_TOOLS:
        path = _first_path(tool_name, args, workspace_root)
        return f"editing {path}" if path else "editing a file"
    if tool_name in _READ_TOOLS:
        path = _first_path(tool_name, args, workspace_root)
        return f"reading {path}" if path else "reading a file"
    if tool_name in _SEARCH_TOOLS:
        return "searching the code"
    if tool_name in _SHELL_TOOLS:
        # The command is inspected for its kind only; its text never leaves here.
        return "running tests" if _is_test_command(args.get("command")) else "running a command"
    return _GENERIC


def without_path(line: str | None) -> str | None:
    """*line* with its file left out, for someone who may not see the room's files."""
    if line is None:
        return None
    verb = line.partition(" ")[0]
    return f"{verb} a file" if verb in {"editing", "reading"} else line


def fold_paths(paths: Iterable[object], *, workspace_root: str | None = None) -> list[str]:
    """At most three globs covering the paths, folding shared folders first."""
    if paths is None or isinstance(paths, str):
        return []
    clean: list[str] = []
    try:
        for path in paths:
            shown = _shown_path(path, workspace_root)
            if shown and shown not in clean:
                clean.append(shown)
    except TypeError:
        return []
    folded = _fold_by(clean, _parent, "*")
    if len(folded) > _MAX_GLOBS:
        folded = _fold_by(clean, _top, "**")
    if len(folded) > _MAX_GLOBS:
        # The last glob covers the rest, so no path is silently dropped.
        folded = [*folded[: _MAX_GLOBS - 1], "**"]
    return folded


def _fold_by(paths: list[str], key: Callable[[str], str], wildcard: str) -> list[str]:
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(key(path), []).append(path)
    folded: list[str] = []
    for folder, members in groups.items():
        if len(members) == 1:
            folded.append(members[0])
        else:
            folded.append(f"{folder}/{wildcard}" if folder else wildcard)
    return folded


def _parent(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _top(path: str) -> str:
    return path.split("/", 1)[0] if "/" in path else ""


def _first_path(
    tool_name: str, args: Mapping[object, object], workspace_root: str | None
) -> str | None:
    if tool_name == "apply_patch":
        changes = args.get("changes")
        first = changes[0] if isinstance(changes, list) and changes else None
        candidate = first.get("path") if isinstance(first, Mapping) else None
    else:
        candidate = next((args[key] for key in _PATH_KEYS if key in args), None)
    return _shown_path(candidate, workspace_root)


def _shown_path(path: object, workspace_root: str | None) -> str | None:
    """The path relative to the workspace; a path outside it never shows."""
    if not isinstance(path, str) or not _usable_path(path) or path.startswith("~"):
        return None
    if "\\" in path or _WINDOWS_DRIVE.match(path):
        return _shown_windows_path(path, workspace_root)
    if path.startswith("/"):
        root = (workspace_root or "").rstrip("/")
        if not root.startswith("/") or not path.startswith(root + "/"):
            return None
        path = path[len(root) + 1 :]
    return _joined(path.removeprefix("./").split("/"))


def _shown_windows_path(path: str, workspace_root: str | None) -> str | None:
    # Windows harnesses send drive and share paths; compare them as Windows paths.
    native = PureWindowsPath(path)
    if native.anchor:
        root = PureWindowsPath(workspace_root or "")
        if not root.anchor:
            return None
        try:
            native = native.relative_to(root)
        except ValueError:
            return None
    return _joined(list(native.parts))


def _joined(parts: list[str]) -> str | None:
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _usable_path(path: str) -> bool:
    return 0 < len(path) <= _MAX_PATH and path.isprintable()


def _is_test_command(command: object) -> bool:
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        # ["bash", "-lc", "pytest -q"] carries the real command last.
        text = (
            command[-1] if len(command) >= 3 and command[1] in ("-c", "-lc") else " ".join(command)
        )
    elif isinstance(command, str):
        text = command
    else:
        return False
    words = [word for word in text.split() if not _is_env_assignment(word)]
    while len(words) >= 2 and (words[0], words[1]) in _RUN_PREFIXES:
        words = words[2:]
    if words and words[0] == "npx":
        words = words[1:]
    if not words:
        return False
    if words[0].rsplit("/", 1)[-1] in _TEST_RUNNERS:
        return True
    rest = words[1:]
    if rest and rest[0] == "run":
        rest = rest[1:]
    return words[0] in _TEST_SUBCOMMAND_TOOLS and bool(rest) and rest[0] == "test"


def _is_env_assignment(word: str) -> bool:
    name, sep, _ = word.partition("=")
    return bool(sep) and name.isidentifier()
