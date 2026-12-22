"""Tells the server what a terminal send adds to; only the runner knows."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

import httpx

from zof_neutral.terminal_line import (
    ANY_LINE,
    TERMINAL_LINE_CAPABILITY,
    UNKNOWN_LINE,
    is_terminal_send,
)

if TYPE_CHECKING:
    from zof_neutral.terminals import TerminalRegistry

_logger = logging.getLogger(__name__)
_logged_old_server = False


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


async def judged_line_for(
    server_client: httpx.AsyncClient, tool: object, returned: object
) -> object:
    """
    Return the line the server judged a terminal send with.

    :param returned: What the server sent with the call; ``None`` when it sent nothing.
    :returns: *returned*, or ``ANY_LINE`` when the server says it is too old to return a line,
        so that a new host still works with it. A server that doesn't answer isn't old.
    """
    global _logged_old_server
    if returned is not None or not is_terminal_send(tool):
        return returned
    try:
        response = await server_client.get("/api/version", timeout=10.0)
        response.raise_for_status()
        about = response.json()
    except (httpx.HTTPError, ConnectionError, ValueError) as exc:
        _logger.warning("Could not ask the server what it supports: %s", type(exc).__name__)
        return None
    if not isinstance(about, dict) or not isinstance(about.get("version"), str):
        return None
    if TERMINAL_LINE_CAPABILITY in (about.get("capabilities") or ()):
        return None
    if not _logged_old_server:
        _logged_old_server = True
        _logger.warning(
            "Server %s doesn't check terminal sends together with the terminal's line; "
            "upgrade it so that policies see whole commands.",
            about["version"],
        )
    return ANY_LINE
