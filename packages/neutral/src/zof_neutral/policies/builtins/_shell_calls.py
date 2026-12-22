"""Finds the command in each harness's shell tool call, and says when it is checked."""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TypeGuard

from zof_neutral.policies.builtins._shell import SHELL_TOOLS
from zof_neutral.policies.builtins._shell_nesting import stricter, strictest_verdict
from zof_neutral.policies.schema import PolicyResponse

TERMINAL_SEND_TOOL = "sys_terminal_send"

# Where each harness puts the command: most use ``command``, Copilot ``fullCommandText``,
# Antigravity ``CommandLine`` and Codex unified exec ``cmd``.
COMMAND_ARGUMENTS = ("command", "fullCommandText", "CommandLine", "commandLine", "cmd")

_SUBMIT_KEYS = frozenset({"enter", "kpenter", "c-m", "c-j"})
# Keys that can't put text on the line. Any other key may, by completing it, recalling an
# earlier command or typing a letter.
_CLEARING_KEYS = frozenset({"c-c", "c-d", "c-l", "c-u", "c-z"})
_UNTYPED_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]|(?:^|\n)\^|!(?![\s=(]|$)")


@dataclass(frozen=True)
class ShellCall:
    """A shell tool call's command, and whether that is all of what may run."""

    command: str
    complete: bool = True


def shell_call(
    data: Mapping[str, object], tools: Collection[str] = SHELL_TOOLS
) -> ShellCall | None:
    """
    Read the command out of a tool call.

    :param data: The tool call, ``{"name": ..., "arguments": ..., "kind": ...}``. ``kind`` is
        what an ACP agent declares the call to be; its name is free text.
    :param tools: The shell tools the caller acts on, by name or declared kind.
    :returns: The command, or ``None`` when this isn't a shell call or carries no command.
    """
    name, kind = data.get("name"), data.get("kind")
    declared = isinstance(kind, str) and kind in tools
    if not declared and not (isinstance(name, str) and name in tools):
        return None
    found = data.get("arguments")
    arguments = found if isinstance(found, dict) else {}
    if name == TERMINAL_SEND_TOOL:
        return _typed_text(arguments)
    command = _command_text(arguments, with_args=declared)
    if command is not None and command.strip():
        return ShellCall(command)
    # The agent says it runs a command but not which one.
    return ShellCall(command or "", complete=False) if declared else None


def may_run_a_command(data: Mapping[str, object]) -> bool:
    """Whether a call :func:`shell_call` can't read may still run a command."""
    name, arguments = data.get("name"), data.get("arguments")
    return (isinstance(name, str) and name in SHELL_TOOLS) or (
        isinstance(arguments, dict) and any(key in arguments for key in COMMAND_ARGUMENTS)
    )


def judge_shell_call(
    call: ShellCall,
    judge: Callable[[str], PolicyResponse | None],
    unreadable: PolicyResponse,
) -> PolicyResponse | None:
    """Return the strictest verdict on *call*, *unreadable* standing in for an allow."""
    verdict = strictest_verdict(call.command, judge, unreadable) if call.command.strip() else None
    return verdict if call.complete else stricter(verdict, unreadable)


def _command_text(arguments: Mapping[str, object], *, with_args: bool) -> str | None:
    for key in COMMAND_ARGUMENTS:
        value = arguments.get(key)
        if isinstance(value, str):
            rest = arguments.get("args") if with_args else None
            return f"{value} {shlex.join(rest)}" if _is_argv(rest) else value
        if _is_argv(value):
            return shlex.join(value)
    return None


def _is_argv(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)


def _typed_text(arguments: Mapping[str, object]) -> ShellCall:
    """Read text typed into a terminal as the command it submits.

    Text left on the line, and keys that may change it, can't be judged from one call.
    """
    text = arguments.get("text")
    keys = arguments.get("keys", "Enter")
    if not isinstance(keys, str) or not isinstance(text, str | None):
        # The tool refuses these, so nothing is typed.
        return ShellCall("")
    typed = (text or "").replace("\r", "\n")
    pressed = [key.lower() for key in keys.split()]
    left_on_line = bool(typed.rpartition("\n")[2]) and not _SUBMIT_KEYS.intersection(pressed)
    continued = typed.rstrip("\n").endswith("\\")
    known_keys = _SUBMIT_KEYS.union(_CLEARING_KEYS).issuperset(pressed)
    return ShellCall(
        typed,
        complete=known_keys
        and not left_on_line
        and not continued
        and _UNTYPED_RE.search(typed) is None,
    )


class CommandCheck(Enum):
    """When policies see a harness's own shell commands."""

    BEFORE = "before every command"
    WHEN_ASKED = "only when the agent asks permission"
    AFTER = "after the command ran"
    NEVER = "never"
    NO_SHELL = "has no shell"


@dataclass(frozen=True)
class ShellCoverage:
    """How one harness's own shell reaches the shell policies."""

    check: CommandCheck
    # The names, or declared kind, its commands arrive under.
    tools: frozenset[str] = frozenset()
    # Why not every command is checked first; required unless ``check`` is ``BEFORE``.
    reason: str = ""


def _before(*tools: str) -> ShellCoverage:
    return ShellCoverage(CommandCheck.BEFORE, frozenset(tools))


def _when_asked(reason: str, *tools: str) -> ShellCoverage:
    return ShellCoverage(CommandCheck.WHEN_ASKED, frozenset(tools), reason)


def _never(reason: str) -> ShellCoverage:
    return ShellCoverage(CommandCheck.NEVER, reason=reason)


_ACP = _when_asked("An ACP agent decides which calls it asks about.", "execute")
_OWN_PROMPT = "Its own approval prompt is shown in the app, but policies don't see it."

# Every shipped harness. Neutral's own tools, such as ``sys_os_shell``, are checked before
# they run on all of them; this is about the shell the agent brings.
SHELL_COVERAGE: Mapping[str, ShellCoverage] = {
    "acp": _ACP,
    "antigravity": _before("sys_os_shell"),  # its SDK denies its own ``run_command``
    "antigravity-native": ShellCoverage(
        CommandCheck.AFTER,
        frozenset({"run_command"}),
        "Its commands are read from its transcript, after they ran.",
    ),
    "claude-native": _before("Bash"),
    "claude-sdk": _before("Bash"),
    "codex": _never("Codex runs its own shell and only reports the command."),
    "codex-native": _before("Bash"),
    "copilot": _when_asked("Copilot decides which calls it asks about.", "shell"),
    "cursor": _before("Shell"),
    "cursor-acp": _ACP,
    "cursor-native": _never(_OWN_PROMPT),
    "devin-native": _before("exec"),
    "devin-stdio": _ACP,
    "goose": _when_asked(
        "Goose asks only in its approve modes, which are not its default.",
        "developer__shell",
        "shell",
    ),
    "goose-native": _never(_OWN_PROMPT),
    "grok": _ACP,
    "hermes": _before("terminal"),
    "hermes-native": _before("terminal"),
    "jcode": _ACP,
    "kimi": _never("Kimi's print mode approves its own commands."),
    "kimi-native": _before("Bash"),
    "kiro-acp": _ACP,
    "kiro-native": _never(_OWN_PROMPT),
    "open-responses": _before("sys_os_shell"),
    "openai-agents": _before("sys_os_shell"),
    "opencode-acp": _ACP,
    "opencode-native": _before("shell"),
    "pi": _before("bash"),
    "pi-native": _before("bash"),
    "qwen": _when_asked("Qwen Code decides which calls it asks about.", "run_shell_command"),
    "qwen-native": _never(_OWN_PROMPT),
    "zof": ShellCoverage(CommandCheck.NO_SHELL, reason="It only answers questions."),
}
