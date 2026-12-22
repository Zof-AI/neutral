"""Read-only allowlist and a fixed spend cap for a room's ask turns.

An ask runs unattended in a throwaway copy of the agent's work, so nothing may
write, run commands or reach out: only listed read tools on paths inside that
copy pass, and every unknown, malformed or unpriced input is denied.
"""

from __future__ import annotations

import math
import posixpath
import re
import unicodedata
from collections.abc import Callable, Mapping
from typing import Any

from zof_neutral.policies.schema import PolicyEvent, PolicyResponse

DEFAULT_ASK_CAP_USD = 0.25

# Tool -> (path-bearing argument keys, required argument keys, every allowed key).
# Unknown argument keys are denied so a new path-like argument can't slip past.
_ToolSpec = tuple[frozenset[str], frozenset[str], frozenset[str]]
_CLAUDE_READ_TOOLS: dict[str, _ToolSpec] = {
    "Read": (
        frozenset({"file_path"}),
        frozenset({"file_path"}),
        frozenset({"file_path", "offset", "limit", "pages"}),
    ),
    "Grep": (
        frozenset({"path", "glob"}),
        frozenset({"pattern"}),
        frozenset(
            {
                "pattern",
                "path",
                "glob",
                "type",
                "output_mode",
                "-A",
                "-B",
                "-C",
                "context",
                "-n",
                "-i",
                "head_limit",
                "offset",
                "multiline",
            }
        ),
    ),
    "Glob": (
        frozenset({"path", "pattern"}),
        frozenset({"pattern"}),
        frozenset({"pattern", "path"}),
    ),
    "LS": (
        frozenset({"path"}),
        frozenset({"path"}),
        frozenset({"path", "ignore"}),
    ),
}

# Codex reads through ``shell``, which can also write, so it gets no tools.
_ALLOWED_TOOLS: dict[str, dict[str, _ToolSpec]] = {
    "claude-native": _CLAUDE_READ_TOOLS,
    "codex-native": {},
}

_GATED_PHASES = frozenset({"request", "tool_call"})
# Brace expansion is bounded so a crafted pattern can't blow up evaluation.
_MAX_EXPANSIONS = 64
_MAX_BRACE_DEPTH = 8
_MAX_PATH_CHARS = 4096
# A segment of only dots and glob wildcards/classes with two dots could match "..".
_DOTDOT_LIKE = re.compile(r"^[.\[\]?*]*$")
_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

_TOOL_DENIED = "Questions can only read files in this agent's copy, so this step was skipped."
_GREP_DASH = (
    "Questions can't pass options to search, so this step was skipped. "
    "Start the pattern with [-] instead of -."
)
_NO_USAGE = "Couldn't read what this question has spent, so it stopped."
_UNPRICED = "This model's cost isn't known, so the question stopped."


def _deny(reason: str) -> PolicyResponse:
    return {"result": "DENY", "reason": reason}


def _normalize_workspace(workspace: object) -> str:
    """Return the workspace as a clean absolute path, or raise ``ValueError``."""
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError("workspace must be a non-empty absolute path")
    if not workspace.startswith("/") or "\\" in workspace or "\x00" in workspace:
        raise ValueError(f"workspace must be an absolute POSIX path, got {workspace!r}")
    if ".." in workspace.split("/"):
        raise ValueError(f"workspace must not contain '..', got {workspace!r}")
    normalized = posixpath.normpath(workspace)
    # normpath keeps a leading "//"; a root workspace would allow every path.
    if normalized in ("/", "//"):
        raise ValueError("workspace must not be the filesystem root")
    return normalized


def _matching_brace(value: str, start: int) -> int:
    """Index of the ``}`` closing the ``{`` at *start*, or -1 when unbalanced."""
    depth = 0
    for index in range(start, len(value)):
        if value[index] == "{":
            depth += 1
        elif value[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _brace_depth(value: str) -> int:
    """Deepest ``{`` nesting in *value*; capping it keeps expansion linear."""
    depth = deepest = 0
    for char in value:
        if char == "{":
            depth += 1
            deepest = max(deepest, depth)
        elif char == "}":
            depth -= 1
    return deepest


def _starts_with_dash(value: str) -> bool:
    """Whether *value* starts with ``-`` once spaces and invisible format characters go."""
    for char in value:
        if char.isspace() or unicodedata.category(char) == "Cf":
            continue
        return char == "-"
    return False


def _unsafe_value(value: object) -> bool:
    """Whether an argument could be read as an option, or isn't a plain value we can check."""
    if isinstance(value, str):
        return _starts_with_dash(value)
    if isinstance(value, list):
        return any(_unsafe_value(item) for item in value)
    return not isinstance(value, bool | int | float)


def _split_alternatives(body: str) -> list[str]:
    """Split a brace body on its top-level commas."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in body:
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        depth += {"{": 1, "}": -1}.get(char, 0)
        current.append(char)
    parts.append("".join(current))
    return parts


def _expand_braces(value: str) -> list[str] | None:
    """Every brace expansion of *value*, or ``None`` if unbalanced or past the cap."""
    done: list[str] = []
    pending = [value]
    while pending:
        current = pending.pop()
        start = current.find("{")
        if start < 0:
            if "}" in current:
                return None
            done.append(current)
        else:
            end = _matching_brace(current, start)
            if end < 0 or "}" in current[:start]:
                return None
            head, tail = current[:start], current[end + 1 :]
            pending.extend(
                head + alt + tail for alt in _split_alternatives(current[start + 1 : end])
            )
        if len(done) + len(pending) > _MAX_EXPANSIONS:
            return None
    return done


def _expansion_inside(path: str, workspace: str) -> bool:
    if not path.strip() or path.startswith(("~", "-")):
        return False
    for segment in path.split("/"):
        if segment.count(".") >= 2 and _DOTDOT_LIKE.match(segment):
            return False
    if not path.startswith("/"):
        return True
    normalized = posixpath.normpath(path)
    return normalized == workspace or normalized.startswith(workspace + "/")


def _inside(value: object, workspace: str) -> bool:
    """Whether every brace expansion of a path argument stays inside the workspace, as text."""
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_PATH_CHARS:
        return False
    if "\\" in value or "\x00" in value:
        return False
    if _brace_depth(value) > _MAX_BRACE_DEPTH:
        return False
    expansions = _expand_braces(value)
    if not expansions:
        return False
    return all(_expansion_inside(path, workspace) for path in expansions)


def _tool_allowed(tool: str, arguments: object, allowed: Mapping[str, _ToolSpec], ws: str) -> bool:
    spec = allowed.get(tool)
    if spec is None or not isinstance(arguments, dict):
        return False
    path_keys, required, known = spec
    keys = set(arguments)
    if not required <= keys or not keys <= known:
        return False
    # Checked on every value so a new key can't pass e.g. ripgrep's --pre, which runs a program.
    if any(_unsafe_value(value) for value in arguments.values()):
        return False
    return all(_inside(arguments[key], ws) for key in path_keys if key in arguments)


def _usage_denial(event: PolicyEvent, cap: float, *, tool_call: bool) -> PolicyResponse | None:
    """Deny when spend is missing, malformed, unpriced or at the cap."""
    context = event.get("context")
    usage = context.get("usage") if isinstance(context, dict) else None
    if not isinstance(usage, dict):
        return _deny(_NO_USAGE)
    used_tokens = any(usage.get(key) for key in _TOKEN_KEYS)
    # A tool call means a model call already ran, so a missing cost is unpriced.
    if "total_cost_usd" not in usage:
        return _deny(_UNPRICED) if used_tokens or tool_call else None
    cost = usage["total_cost_usd"]
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return _deny(_NO_USAGE)
    if not math.isfinite(cost) or cost < 0:
        return _deny(_NO_USAGE)
    # Tokens spent at $0 means the model has no price, so the cap can't hold.
    if cost == 0 and used_tokens:
        return _deny(_UNPRICED)
    if cost >= cap:
        return _deny(f"This question reached its ${cap:.2f} limit, so it stopped.")
    return None


def room_ask_read_only(
    *,
    workspace: str,
    harness: str,
    ask_cap_usd: float = DEFAULT_ASK_CAP_USD,
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build the policy attached to an ask fork before its first input.

    :param workspace: Absolute path of the fork's read-only copy, e.g. ``"/tmp/asks/a1"``.
    :param harness: ``"claude-native"`` or ``"codex-native"``; others have no reviewed hook.
    :param ask_cap_usd: Spend at which the ask stops, e.g. ``0.25``.
    :returns: A policy callable: DENY or ``None`` (allow) on request and tool-call
        phases, ``None`` on every other phase.
    :raises ValueError: On a bad workspace, harness or cap.
    """
    ws = _normalize_workspace(workspace)
    if harness not in _ALLOWED_TOOLS:
        raise ValueError(f"harness must be one of {sorted(_ALLOWED_TOOLS)}, got {harness!r}")
    if (
        isinstance(ask_cap_usd, bool)
        or not isinstance(ask_cap_usd, int | float)
        or not math.isfinite(ask_cap_usd)
        or ask_cap_usd <= 0
    ):
        raise ValueError(f"ask_cap_usd must be a positive number, got {ask_cap_usd!r}")
    cap = float(ask_cap_usd)
    allowed = _ALLOWED_TOOLS[harness]

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        if event.get("type") not in _GATED_PHASES:
            return None
        denial = _usage_denial(event, cap, tool_call=event.get("type") == "tool_call")
        if denial is not None or event.get("type") == "request":
            return denial
        context = event.get("context")
        stamped = context.get("harness") if isinstance(context, dict) else None
        if stamped is not None and stamped != harness:
            return _deny(_TOOL_DENIED)
        data = event.get("data")
        if not isinstance(data, dict):
            return _deny(_TOOL_DENIED)
        tool = data.get("name")
        target = event.get("target")
        if not isinstance(tool, str) or (target is not None and target != tool):
            return _deny(_TOOL_DENIED)
        arguments = data.get("arguments")
        if not _tool_allowed(tool, arguments, allowed, ws):
            pattern = arguments.get("pattern") if isinstance(arguments, dict) else None
            if tool == "Grep" and isinstance(pattern, str) and _starts_with_dash(pattern):
                return _deny(_GREP_DASH)
            return _deny(_TOOL_DENIED)
        return None

    return _evaluate


def validate_room_ask_params(params: dict[str, object]) -> str | None:
    """Run the factory's own checks so a bad spec fails when it's saved."""
    workspace, harness = params.get("workspace"), params.get("harness")
    cap = params.get("ask_cap_usd", DEFAULT_ASK_CAP_USD)
    if not isinstance(workspace, str) or not isinstance(harness, str):
        return "workspace and harness must be strings"
    if isinstance(cap, bool) or not isinstance(cap, int | float):
        return "ask_cap_usd must be a number"
    try:
        room_ask_read_only(workspace=workspace, harness=harness, ask_cap_usd=cap)
    except ValueError as exc:
        return str(exc)
    return None


# ── Registry ───────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": "zof_neutral.policies.builtins.room_ask.room_ask_read_only",
        "judges_commands": True,
        "kind": "factory",
        "name": "Room Ask Read-Only",
        "description": (
            "Lets a room question read files in its own copy and nothing else, "
            "and stops it at a fixed spend cap. Attached by the server to ask forks."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Absolute path of the fork's read-only copy.",
                },
                "harness": {
                    "type": "string",
                    "enum": sorted(_ALLOWED_TOOLS),
                    "description": "The fork's harness.",
                },
                "ask_cap_usd": {
                    "type": "number",
                    "description": "Spend in USD at which the question stops.",
                    "default": DEFAULT_ASK_CAP_USD,
                },
            },
            "required": ["workspace", "harness"],
        },
        "internal_only": True,
        "params_validator": validate_room_ask_params,
    },
]
