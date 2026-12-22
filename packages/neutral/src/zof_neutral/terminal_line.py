"""What a terminal's command line holds between the agent's sends, and what a send submits."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

TERMINAL_SEND_TOOL = "sys_terminal_send"
# The runner's word on what a send adds to; on a tool call and on an ``/mcp`` request.
TERMINAL_LINE_KEY = "terminal_line"
TERMINAL_LINE_PARAM = "_zof_neutral_terminal_line"
TYPED_TEXT = "text typed in the terminal"
# What a server that returns that line names it among its ``/api/version`` capabilities, and how
# it asks a runner for the line of a call the runner didn't send.
TERMINAL_LINE_CAPABILITY = "terminal_line"
TERMINAL_LINE_METHOD = "terminal/line"

UNKNOWN_LINE_REASON = (
    "What is on the terminal's line isn't known, for example after an editor, the Up key or an "
    "open quote. Press Ctrl-C to clear the line."
)
OLDER_HOST = (
    "This computer runs an older Neutral, so the command can't be shown. "
    "Update it to check commands before they run."
)
OLDER_HOST_PART = (
    "This computer runs an older Neutral, so anything typed before this text can't be shown. "
    "Update it to check commands before they run."
)

_MAX_PARTS = 32
_MAX_PERSON_TEXT = 10_000
_SUBMIT_KEYS = frozenset({"enter", "kpenter", "c-m", "c-j"})
_ESCAPE_KEYS = frozenset({"escape", "c-["})
# Keys that submit nothing but may move in, recall or complete the line.
_EDITING_KEYS = frozenset(
    {"up", "down", "left", "right", "home", "end", "insert", "ic", "delete", "dc", "bspace"}
    | {"tab", "btab", "pageup", "pgup", "ppage", "pagedown", "pgdn", "npage"}
    | {f"f{number}" for number in range(1, 13)}
    | {f"c-{letter}" for letter in "abefghiknpqrstwy"}
)
# These end a program, or hand it a half-typed line.
_ENDING_KEYS = frozenset({"c-d", "c-z"})
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Completion and history, which change the text as it is submitted.
_REWRITTEN_RE = re.compile(r"\t|(?:^|\n)\^|!(?![\s=(]|$)")


@dataclass(frozen=True)
class TerminalLine:
    """
    What was typed since the last submitted line.

    :param parts: The text of each send, or ``None`` when it isn't known. They stay apart
        because a program may have read the first ones, as a pager reads ``q``.
    :param escaped: Whether Escape was pressed last with text on the line: a shell may then
        run the line on a plain letter.
    :param mark: Tells unknown lines apart; ``0`` is one no terminal reported.
    """

    parts: tuple[str, ...] | None = None
    escaped: bool = False
    mark: int = 0

    def to_wire(self) -> dict[str, object]:
        """Return the line as the runner sends it to the server."""
        parts = None if self.parts is None else list(self.parts)
        return {"parts": parts, "escaped": self.escaped, "mark": self.mark}

    @classmethod
    def from_wire(cls, value: object) -> TerminalLine:
        """Read a line back; anything malformed is an unknown line."""
        if not isinstance(value, dict):
            return UNKNOWN_LINE
        parts, escaped = value.get("parts"), value.get("escaped") is True
        if not isinstance(parts, list) or not all(isinstance(part, str) for part in parts):
            mark = value.get("mark")
            return cls(None, escaped, mark if type(mark) is int and mark > 0 else 0)
        return cls(tuple(parts), escaped)


EMPTY_LINE = TerminalLine(())
UNKNOWN_LINE = TerminalLine(None)
# What the server puts on a call from a host that doesn't know of lines.
OLDER_HOST_LINE: Mapping[str, object] = {"parts": None, "older_host": True}
# Stands for any line, for a server that never says which one it judged.
ANY_LINE = TerminalLine(None, mark=-1)


@dataclass(frozen=True)
class TerminalSend:
    """
    What one send does.

    :param submitted: Every text it may submit; empty when it submits nothing.
    :param complete: Whether that is all it may submit.
    :param line: What it leaves on the line.
    """

    submitted: tuple[str, ...]
    complete: bool
    line: TerminalLine


def read_send(line: TerminalLine, text: object, keys: object) -> TerminalSend:
    """
    Work out what typing *text* and then pressing *keys* submits.

    :param line: What is on the line already.
    :param text: The tool's ``text`` argument.
    :param keys: The tool's ``keys`` argument, e.g. ``"C-c Enter"``.
    """
    if not isinstance(keys, str) or not isinstance(text, str | None):
        # The tool refuses these, so nothing is typed.
        return TerminalSend((), True, line)
    typing = _Typing(line)
    if text:
        typing.type(text.replace("\r", "\n"))
    for key in keys.split():
        typing.press(key)
    return TerminalSend(
        tuple(dict.fromkeys(typing.submitted)),
        typing.complete,
        TerminalLine(typing.parts, typing.escaped),
    )


def typed_by_person(line: TerminalLine, data: bytes) -> TerminalLine:
    """Return what *line* holds after a person's keystrokes, e.g. ``b"ls\\r"``."""
    typing = _Typing(line)
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return UNKNOWN_LINE
    for piece in re.split(r"([\x00-\x1f\x7f])", text):
        if piece == "\r":
            typing.press("Enter")
        elif piece == "\x03":
            typing.press("C-c")
        elif piece == "\t":
            typing.press("Tab")
        elif piece == "\x7f" and typing.parts is not None:
            typing.parts = ("".join(typing.parts)[:-1],)
        elif piece:
            typing.type(piece)
        # One part, since keys come one at a time and only whether it is empty is used.
        if typing.parts:
            whole = "".join(typing.parts)
            typing.parts = (whole,) if whole else ()
            if len(whole) > _MAX_PERSON_TEXT:
                typing.parts = None
    return TerminalLine(typing.parts, typing.escaped)


class _Typing:
    def __init__(self, line: TerminalLine) -> None:
        self.parts = line.parts
        self.escaped = line.escaped
        self.submitted: list[str] = []
        self.complete = True

    def type(self, text: str) -> None:
        if self.escaped or _CONTROL_RE.search(text):
            # A control character, or a letter after Escape, may itself run the line.
            self._submit(text)
            self.complete = False
            self.parts, self.escaped = None, False
            return
        head, newline, tail = text.rpartition("\n")
        if newline:
            self._submit(head)
        self._add(tail)

    def press(self, key: str) -> None:
        name = key.lower()
        if name in _SUBMIT_KEYS:
            self._submit("")
        elif name == "c-c":
            self.parts, self.escaped = (), False
        elif name == "c-u":
            # It clears up to the cursor, which is at the end unless the line is unknown.
            self.parts = None if self.parts is None else ()
        elif name == "c-l":
            return
        elif name in _ESCAPE_KEYS:
            self.parts, self.escaped = None, self.parts != ()
        elif name in _EDITING_KEYS:
            self.parts, self.escaped = None, False
        elif name in _ENDING_KEYS and self.parts == ():
            return
        elif name == "space" or (len(key) == 1 and key.isprintable() and key != ";"):
            self.type(" " if name == "space" else key)
        else:
            # tmux types an unknown key name as text, and a program may bind any chord.
            self._submit("")
            self.complete = False
            self.parts = None

    def _add(self, text: str) -> None:
        if text and self.parts is not None:
            parts = (*self.parts, text)
            self.parts = parts if len(parts) <= _MAX_PARTS else None

    def _submit(self, text: str) -> None:
        from zof_neutral.policies.builtins._shell_nesting import nested_commands

        parts = (*(self.parts or ()), text)
        found = ["".join(parts[start:]) for start in range(len(parts))]
        whole = found[0].rstrip("\n")
        # An open quote or here-document takes the next line as part of this one.
        continued = whole.endswith("\\") or not nested_commands(whole).complete
        if self.parts is None or continued or any(map(_REWRITTEN_RE.search, found)):
            self.complete = False
        self.submitted += [command for command in found if command.strip()]
        # Enter doesn't show that an unknown line had no open quote; only C-c surely clears it.
        self.parts = None if continued or self.parts is None else ()
        self.escaped = False


def is_terminal_send(tool: object) -> bool:
    """Whether *tool* is the terminal send tool, under any prefix a harness gives our tools."""
    return isinstance(tool, str) and tool.rpartition("__")[2] == TERMINAL_SEND_TOOL


def is_older_host(line: object) -> bool:
    """Whether *line* is a call's :data:`OLDER_HOST_LINE`."""
    return isinstance(line, Mapping) and line.get("older_host") is True


def shown_for_approval(tool: object, arguments: Any, line: object) -> Any:  # type: ignore[explicit-any]
    """
    Return a call's arguments for the person who is asked about it.

    A host that reports no line leaves them nothing else to judge by, so they see the text.
    """
    if not is_terminal_send(tool) or not is_older_host(line):
        return without_typed_text(tool, arguments)
    if isinstance(arguments, Mapping) and arguments.get("text"):
        return arguments
    return {**without_typed_text(tool, arguments or {}), "text": OLDER_HOST}


def without_typed_text(tool: object, arguments: Any) -> Any:  # type: ignore[explicit-any]
    """Return a call's arguments for a person to see; typed text may be a password."""
    if not is_terminal_send(tool) or not isinstance(arguments, Mapping):
        return arguments
    shown = {key: arguments[key] for key in ("terminal", "session") if key in arguments}
    return {**shown, "text": f"({TYPED_TEXT})"}
