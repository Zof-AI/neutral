"""Tells the server what a terminal send adds to; only the runner knows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from zof_neutral.terminal_line import UNKNOWN_LINE, is_terminal_send

if TYPE_CHECKING:
    from zof_neutral.terminals import TerminalRegistry


def terminal_line_for(
    registry: TerminalRegistry | None, conversation_id: str, tool: object, arguments: object
) -> dict[str, object] | None:
    """Return the line a terminal send adds to, or ``None`` for any other tool."""
    if not is_terminal_send(tool):
        return None
    given = arguments if isinstance(arguments, Mapping) else {}
    terminal, session = given.get("terminal"), given.get("session")
    if (
        registry is None
        or not isinstance(terminal, str)
        or not isinstance(session, str)
        or (instance := registry.get(conversation_id, terminal, session)) is None
    ):
        return UNKNOWN_LINE.to_wire()
    return instance.line.to_wire()
