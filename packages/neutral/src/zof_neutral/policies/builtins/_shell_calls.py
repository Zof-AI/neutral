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
from zof_neutral.terminal_line import (
    TERMINAL_LINE_KEY,
    TERMINAL_SEND_TOOL,
    TYPED_TEXT,
    TerminalLine,
    read_send,
)

# What a call may name its command, lowercased and without ``_`` or ``-``. Most use
# ``command``, Copilot ``fullCommandText``, Antigravity ``CommandLine`` and Codex ``cmd``.
_COMMAND_ARGUMENTS = frozenset(
    {"command", "commands", "fullcommand", "fullcommandtext", "commandline", "commandtext"}
    | {"cmd", "cmds", "cmdline", "argv", "script", "shellcommand"}
)
_ARGS_ARGUMENTS = frozenset({"args", "arguments", "commandargs"})
_MAX_ARGUMENT_DEPTH = 6

# The kinds an ACP agent may declare for something other than a command.
_KINDS_WITHOUT_A_COMMAND = frozenset(
    {"read", "edit", "delete", "move", "search", "think", "fetch", "switch_mode"}
)
_COMMAND_KIND = "execute"


@dataclass(frozen=True)
class ShellCall:
    """
    What a tool call may run.

    :param commands: Each command it may run; empty when it runs none.
    :param complete: Whether those are all it may run.
    :param typed: Whether they were typed into a terminal, where they may be a password.
    """

    commands: tuple[str, ...]
    complete: bool = True
    typed: bool = False


def shell_call(
    data: Mapping[str, object], tools: Collection[str] = SHELL_TOOLS
) -> ShellCall | None:
    """
    Read what a tool call would run.

    :param data: The tool call, ``{"name": ..., "arguments": ..., "kind": ...}``. ``kind`` is
        what an ACP agent declares the call to be; its name is free text.
    :param tools: The shell tools the caller acts on, by name or declared kind.
    :returns: The commands, or ``None`` when this isn't a shell call.
    """
    name, arguments = data.get("name"), data.get("arguments")
    if name == TERMINAL_SEND_TOOL and TERMINAL_SEND_TOOL in tools:
        given = arguments if isinstance(arguments, dict) else {}
        line = TerminalLine.from_wire(data.get(TERMINAL_LINE_KEY))
        send = read_send(line, given.get("text"), given.get("keys", "Enter"))
        return ShellCall(send.submitted, send.complete, typed=True)
    named = isinstance(name, str) and name in tools
    kind = data.get("kind")
    if not named and ("kind" not in data or _COMMAND_KIND not in tools):
        return None
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    found = _find_commands(arguments)
    if named or kind == _COMMAND_KIND:
        # A shell call that doesn't give its command still runs one.
        return ShellCall(found.commands, found.complete and bool(found.commands))
    if not found.present:
        return None
    # What an agent calls a read may still be a command such as ``cat``, so it is judged too.
    return ShellCall(found.commands, found.complete and kind in _KINDS_WITHOUT_A_COMMAND)


def may_run_a_command(data: Mapping[str, object]) -> bool:
    """Whether a call :func:`shell_call` takes for another tool may still run a command."""
    return _find_commands(data.get("arguments")).present


def judge_shell_call(
    call: ShellCall,
    judge: Callable[[str], PolicyResponse | None],
    unreadable: PolicyResponse,
) -> PolicyResponse | None:
    """Return the strictest verdict on *call*, *unreadable* standing in for an allow."""
    verdict: PolicyResponse | None = None
    for command in call.commands:
        verdict = stricter(verdict, strictest_verdict(command, judge, unreadable))
    if not call.complete:
        verdict = stricter(verdict, unreadable)
    return without_typed_reason(call, verdict)


def without_typed_reason(call: ShellCall, verdict: PolicyResponse | None) -> PolicyResponse | None:
    """Replace a reason that may quote text typed in a terminal."""
    if verdict is None or not call.typed or not verdict.get("reason"):
        return verdict
    asks = verdict["result"] == "ASK"
    ending = "needs approval." if asks else "is not allowed by this policy."
    return {**verdict, "reason": f"{TYPED_TEXT.capitalize()} {ending}"}


@dataclass(frozen=True)
class _Found:
    commands: tuple[str, ...]
    # Whether any argument may hold a command, read or not.
    present: bool
    complete: bool


def _find_commands(arguments: object) -> _Found:
    """Read every argument that may hold a command, at any level."""
    commands: list[str] = []
    present, complete = False, True

    def visit(value: object, depth: int) -> None:
        nonlocal present, complete
        if not isinstance(value, dict | list) or not value:
            return
        if depth > _MAX_ARGUMENT_DEPTH:
            present, complete = True, False
            return
        if isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
            return
        rest = [item for key, item in value.items() if _plain(key) in _ARGS_ARGUMENTS]
        for key, item in value.items():
            if _plain(key) in _COMMAND_ARGUMENTS:
                present = True
                several = _plain(key) in {"commands", "cmds"}
                read = [] if item is None else _joined(item, rest, several=several)
                complete = complete and read is not None
                commands.extend(read or ())
            visit(item, depth + 1)

    visit(arguments, 0)
    return _Found(tuple(dict.fromkeys(commands)), present, complete)


def _plain(key: object) -> str:
    return re.sub(r"[_-]", "", key).lower() if isinstance(key, str) else ""


def _joined(value: object, rest: list[object], *, several: bool) -> list[str] | None:
    """Return the commands in *value*, each with its *rest*, or ``None`` when unreadable."""
    if isinstance(value, str):
        found = [value] if value.strip() else []
    elif _is_argv(value):
        # A list may be one command's words or several commands.
        found = [*value, shlex.join(value)] if several else [shlex.join(value)]
    else:
        return None
    for args in rest:
        if isinstance(args, str):
            found = [f"{command} {args}" for command in found]
        elif _is_argv(args):
            found = [f"{command} {shlex.join(args)}" for command in found]
        elif args is not None and args != []:
            return None
    return found


def _is_argv(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)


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
