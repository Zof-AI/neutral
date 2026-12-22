"""Finds the command in each harness's shell tool call, and says when it is checked."""

from __future__ import annotations

import json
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
    OLDER_HOST,
    OLDER_HOST_PART,
    TERMINAL_LINE_KEY,
    TERMINAL_SEND_TOOL,
    TYPED_TEXT,
    UNKNOWN_LINE_REASON,
    TerminalLine,
    is_older_host,
    read_send,
)

# What a call may name its command, lowercased and without ``_`` or ``-``. Most use
# ``command``, Copilot ``fullCommandText``, Antigravity ``CommandLine`` and Codex ``cmd``.
_COMMAND_ARGUMENTS = frozenset(
    {"command", "commands", "fullcommand", "fullcommandtext", "commandline", "commandtext"}
    | {"exactcommand", "cmd", "cmds", "cmdline", "script", "shellcommand"}
    | {"program", "executable", "rawinput"}
)
# The rest of that command; ``argv`` may also be all of it.
_ARGS_ARGUMENTS = frozenset({"args", "arguments", "commandargs", "argv"})
# Arguments an agent may send as JSON text, which then holds the real ones.
_JSON_ARGUMENTS = _ARGS_ARGUMENTS | {"input", "toolinput", "params", "parameters"}
# What each agent sends beside its command that runs nothing, by the name of its shell tool.
# Any other text may be part of the command, such as its flags or standard input.
_USUAL_HARMLESS = frozenset({"description", "cwd", "workdir", "directory", "timeout"})
_HARMLESS: Mapping[object, frozenset[str]] = {
    # Claude Code, Codex and Kimi Code. The permissions are what a command may reach.
    "Bash": frozenset(
        {"description", "timeout", "cwd", "workdir", "justification"}
        | {"sandbox_permissions", "additional_permissions", "prefix_rule"}
    ),
    "Shell": frozenset(  # Cursor
        {"description", "timeout", "cwd", "working_directory", "required_permissions"}
    ),
    "bash": frozenset({"timeout"}),  # Pi
    "developer__shell": frozenset({"timeout_secs"}),  # Goose
    "exec": frozenset({"exec_dir", "shell_id", "timeout"}),  # Devin
    "run_command": frozenset({"Cwd", "toolAction", "toolSummary"}),  # Antigravity
    "run_shell_command": frozenset({"description", "directory", "timeout"}),  # Qwen Code
    # Copilot, then OpenCode.
    "shell": frozenset(
        {"kind", "toolCallId", "intention", "possiblePaths", "possibleUrls", "warning"}
        | {"description", "workdir", "timeout"}
    ),
    "sys_os_shell": frozenset({"timeout"}),
    "terminal": frozenset({"workdir", "timeout", "watch_patterns"}),  # Hermes
}
_MAX_ARGUMENT_DEPTH = 6

# The kinds an ACP agent may declare for something other than a command.
_KINDS_WITHOUT_A_COMMAND = frozenset(
    {"read", "edit", "delete", "move", "search", "think", "fetch", "switch_mode"}
)
_COMMAND_KIND = "execute"

# A name an agent gives its shell tool, e.g. ``run_shell_command`` or ``Execute-Bash``.
_SHELL_TOOL_NAME_RE = re.compile(
    r"(?i)(?:\w+__)?(?:run|exec|execute)?[\W_]*"
    r"(?:bash|sh|zsh|fish|shell|terminal|cmd|powershell|pwsh|exec|execute)"
    r"(?:[\W_]*(?:command|cmd|tool|exec|execute|run))?"
)
# A title that announces a command, e.g. ``Running: ls`` or one in backticks.
_COMMAND_TITLE_RE = re.compile(
    r"(?i)\s*(?:`|\$ |run(?:ning)?\s*[:`]|exec(?:ut(?:e|ing))?\b"
    r"|run(?:ning)?\s+(?:an?\s+|the\s+)?(?:\w+\s+)?(?:command|shell|bash|terminal|script)\b)"
)
# Text meant as JSON: no shell command starts with an object's first key or a list of objects.
_JSON_TEXT_RE = re.compile(r"""\s*(?:\{\s*("[^"]*"|'[^']*')\s*:|\[\s*(?:\{\s*["']|"[^"]*"\s*,))""")


@dataclass(frozen=True)
class ShellCall:
    """
    What a tool call may run.

    :param commands: Each command it may run; empty when it runs none.
    :param complete: Whether those are all it may run.
    :param typed: Whether they were typed into a terminal, where they may be a password.
    :param unread_reason: Why a terminal's command isn't fully known, and what to do.
    """

    commands: tuple[str, ...]
    complete: bool = True
    typed: bool = False
    unread_reason: str = ""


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
        wire = data.get(TERMINAL_LINE_KEY)
        line = TerminalLine.from_wire(wire)
        send = read_send(line, given.get("text"), given.get("keys", "Enter"))
        unread = ""
        if is_older_host(wire):
            unread = OLDER_HOST_PART if given.get("text") else OLDER_HOST
        elif line.parts is None:
            unread = UNKNOWN_LINE_REASON
        return ShellCall(send.submitted, send.complete, True, "" if send.complete else unread)
    named = isinstance(name, str) and name in tools
    kind = data.get("kind")
    if not named and ("kind" not in data or _COMMAND_KIND not in tools):
        return None
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    found = _find_commands(arguments, _HARMLESS.get(name if named else None, _USUAL_HARMLESS))
    if named or kind == _COMMAND_KIND:
        # A shell call that doesn't give its command, or not in a known way, still runs one.
        complete = found.complete and not found.unrecognised
        return ShellCall(found.commands, complete and bool(found.commands))
    if not found.present:
        looks_like_one = kind not in _KINDS_WITHOUT_A_COMMAND and _looks_like_a_shell(
            name, arguments
        )
        return ShellCall((), complete=False) if looks_like_one else None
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
    reason = f"{TYPED_TEXT.capitalize()} {ending}"
    return {**verdict, "reason": f"{reason} {call.unread_reason}".strip()}


def _looks_like_a_shell(title: object, arguments: object) -> bool:
    """Whether a call names a shell or announces a command, going by its title or arguments."""
    names = [title]
    if isinstance(arguments, dict):
        names += [arguments.get("name"), arguments.get("tool")]
    return any(
        _names_a_shell(name) or (isinstance(name, str) and _COMMAND_TITLE_RE.match(name))
        for name in names
    )


@dataclass(frozen=True)
class _Found:
    commands: tuple[str, ...]
    # Whether any argument may hold a command, read or not.
    present: bool
    complete: bool
    # Whether other text came with it that may be part of a command.
    unrecognised: bool


def _find_commands(arguments: object, harmless: Collection[str] = ()) -> _Found:
    """
    Read every argument that may hold a command, at any level.

    :param harmless: The arguments of this call itself that run nothing.
    """
    reader = _Reader(harmless)
    present = reader.read(arguments, 0)
    return _Found(
        tuple(dict.fromkeys(reader.commands)), present, reader.complete, reader.unrecognised
    )


class _Reader:
    def __init__(self, harmless: Collection[str]) -> None:
        self.harmless = harmless
        self.commands: list[str] = []
        self.complete = True
        self.unrecognised = False

    def read(self, value: object, depth: int) -> bool:
        """Read *value* and what is in it; return whether any of it may hold a command."""
        if value is None or value in ("", [], {}):
            return False
        if depth > _MAX_ARGUMENT_DEPTH:
            self.complete = False
            return True
        if isinstance(value, dict):
            return self._read_object(value, depth)
        if isinstance(value, list) and all(isinstance(item, dict | list) for item in value):
            inside = [self.read(item, depth + 1) for item in value]
            return any(inside)
        if depth == 0:
            # The arguments are the command itself.
            self._add(value, [], depth, several=True)
            return True
        return False

    def _read_object(self, value: Mapping[object, object], depth: int) -> bool:
        # ``None`` marks the call's own harmless fields; one of the same name deeper isn't.
        named = [
            (None if depth == 0 and key in self.harmless else _plain(key), item)
            for key, item in value.items()
        ]
        parsed = [
            (key, _from_json(item) or item if key in _JSON_ARGUMENTS else item)
            for key, item in named
        ]
        present = self._read_named(named, depth)
        if parsed != named:
            # Whether the agent takes the text as it is or parses it isn't known, so read both.
            present = self._read_named(parsed, depth) or present
        return present

    def _read_named(self, named: list[tuple[str | None, object]], depth: int) -> bool:
        if any(key == "fullcommandtext" for key, _ in named):
            # Copilot also lists the names of the programs in its command.
            named = [(key, item) for key, item in named if not _only_names_programs(item)]
        rest = [item for key, item in named if key in _ARGS_ARGUMENTS]
        heads = [(key, item) for key, item in named if key in _COMMAND_ARGUMENTS]
        if not heads:
            # The program itself may be what is named, e.g. ``{"name": "ls", "args": ["-l"]}``.
            heads = [
                (key, item) for key, item in named if key == "name" and any(map(_is_argv, rest))
            ]
            # What such an agent makes of a name isn't sure.
            self.complete = self.complete and not heads
            shell = any(key == "name" and _names_a_shell(item) for key, item in named)
            if shell and (texts := [args for args in rest if isinstance(args, str) and args]):
                # What a shell does with one text isn't sure, but it is likely the command.
                heads = [("args", text) for text in texts]
                rest, self.complete = [], False
        present = bool(heads)
        for key, item in heads:
            self._add(item, rest, depth, several=key in {"commands", "cmds"})
        for key, item in named:
            unrecognised = self.unrecognised
            inside = isinstance(item, dict | list) and self.read(item, depth + 1)
            if key is None and not inside:
                # Nothing in it runs, so what its own keys are called doesn't matter.
                self.unrecognised = unrecognised
            present = present or inside
            if key == "argv" and item not in (None, "", []):
                self._add(item, [], depth, several=False)
                present = True
                continue
            known = key is None or inside or any(key == head for head, _ in heads)
            known = known or (key in _ARGS_ARGUMENTS and bool(heads))
            if depth == 0 and key == "shell" and isinstance(item, str):
                known = known or len(item.split()) <= 1
            if isinstance(item, str | dict | list) and item and not known:
                self.unrecognised = True
        return present

    def _add(self, value: object, rest: list[object], depth: int, *, several: bool) -> None:
        if isinstance(value, str) and (inside := _from_json(value)) is not None:
            # Agents may send their arguments as JSON text, with the command inside.
            if _is_argv(inside):
                self._add(inside, rest, depth, several=False)
            else:
                found = len(self.commands)
                present = self.read(inside, depth + 1) and len(self.commands) > found
                self.complete = self.complete and present and not rest
            # A shell runs the text as it is, so it is judged as well as what is in it.
        elif isinstance(value, str) and _JSON_TEXT_RE.match(value):
            self.complete = False
        read = [] if value is None else _joined(value, rest, several=several)
        self.complete = self.complete and read is not None
        self.commands += read or ()


def _names_a_shell(value: object) -> bool:
    return isinstance(value, str) and _SHELL_TOOL_NAME_RE.fullmatch(value.strip()) is not None


def _from_json(text: object) -> dict[str, object] | list[object] | None:
    """Return the object or list that *text* spells, or ``None`` when it isn't exactly one."""

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in pairs}) < len(pairs):
            # Which of two equal keys counts depends on who reads it.
            raise ValueError
        return dict(pairs)

    if not isinstance(text, str) or not text.lstrip().startswith(("{", "[")):
        return None
    try:
        value = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list) else None


def _only_names_programs(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(item, dict) and set(item) <= {"identifier", "readOnly"} for item in value
        )
    )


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
    # What to call the agent where its harness label is missing or shared with a checked one.
    name: str = ""


def _before(*tools: str, name: str = "") -> ShellCoverage:
    return ShellCoverage(CommandCheck.BEFORE, frozenset(tools), name=name)


def _when_asked(reason: str, *tools: str, name: str = "") -> ShellCoverage:
    return ShellCoverage(CommandCheck.WHEN_ASKED, frozenset(tools), reason, name)


def _never(reason: str, *, name: str) -> ShellCoverage:
    return ShellCoverage(CommandCheck.NEVER, reason=reason, name=name)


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
        name="Antigravity",
    ),
    "claude-native": _before("Bash"),
    "claude-sdk": _before("Bash"),
    "codex": _never("Codex runs its own shell and only reports the command.", name="Codex SDK"),
    "codex-native": _before("Bash", name="Codex"),
    "copilot": _when_asked("Copilot decides which calls it asks about.", "shell"),
    "cursor": _before("Shell"),
    "cursor-acp": _ACP,
    "cursor-native": _never(_OWN_PROMPT, name="Cursor CLI"),
    "devin-native": _before("exec"),
    "devin-stdio": _ACP,
    "goose": _when_asked(
        "Goose asks only in its approve modes, which are not its default.",
        "developer__shell",
        "shell",
        name="Goose",
    ),
    "goose-native": _never(_OWN_PROMPT, name="Goose CLI"),
    "grok": _ACP,
    "hermes": _before("terminal"),
    "hermes-native": _before("terminal"),
    "jcode": _ACP,
    "kimi": _never("Kimi's print mode approves its own commands.", name="Kimi SDK"),
    "kimi-native": _before("Bash"),
    "kiro-acp": _ACP,
    "kiro-native": _never(_OWN_PROMPT, name="Kiro CLI"),
    "open-responses": _before("sys_os_shell"),
    "openai-agents": _before("sys_os_shell"),
    "opencode-acp": _ACP,
    "opencode-native": _before("shell"),
    "pi": _before("bash"),
    "pi-native": _before("bash"),
    "qwen": _when_asked(
        "Qwen Code decides which calls it asks about.", "run_shell_command", name="Qwen Code"
    ),
    "qwen-native": _never(_OWN_PROMPT, name="Qwen Code CLI"),
    "zof": ShellCoverage(CommandCheck.NO_SHELL, reason="It only answers questions."),
}
