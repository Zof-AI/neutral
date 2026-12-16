"""The mode a room agent's own session starts in: the room's, never looser, else the strictest."""

from __future__ import annotations

from typing import TYPE_CHECKING

from zof_neutral.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    OPENCODE_NATIVE_HARNESS,
    OPENCODE_NATIVE_MODE_LABEL_KEY,
    PERMISSION_LAUNCH_ARGS,
    PERMISSION_MODE_CONCEPTS,
    strictest_permission_mode,
)

if TYPE_CHECKING:
    from zof_neutral.entities import Conversation

_CLAUDE = "claude-native"
_CODEX = "codex-native"
# Concepts a room agent may share with the room; the rest become "manual" or the strictest.
_SHARED = ("read-only", "manual", "edit-automatic", "automatic")


def _labels() -> dict[str, str]:
    from zof_neutral.server.routes._sessions.common import (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )

    return {
        _CLAUDE: _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX: _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        OPENCODE_NATIVE_HARNESS: OPENCODE_NATIVE_MODE_LABEL_KEY,
    }


def room_mode(conv: Conversation) -> tuple[str, str] | None:
    """The room's own agent and the mode it runs in now, or ``None`` when that can't be told."""
    from zof_neutral.harnesses.claude_native.bridge import claude_launch_permission_mode
    from zof_neutral.server.routes._sessions.helpers import _native_coding_agent_for_session

    native = _native_coding_agent_for_session(conv)
    if native is None:
        return None
    harness = native.harness
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    # A switch made after launch is recorded in the label, so it wins over the launch flags.
    mode = conv.labels.get(_labels().get(harness, ""))
    if mode is None and harness == _CLAUDE:
        mode = claude_launch_permission_mode(list(conv.terminal_launch_args or []))
    if mode is None and conv.terminal_launch_args:
        mode = next(
            (name for name, args in modes.items() if args and args == conv.terminal_launch_args),
            None,
        )
    return (harness, mode) if mode in modes else None


def _concept(room: tuple[str, str] | None) -> str | None:
    if room is None:
        return None
    harness, mode = room
    concept = PERMISSION_MODE_CONCEPTS.get(harness, {}).get(mode)
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES or concept == "full-access":
        # It runs on the adder's computer and account, so skipping their questions is theirs.
        return "manual"
    return concept if concept in _SHARED else None


def member_mode(room: tuple[str, str] | None, harness: str, *, exact: bool = False) -> str | None:
    """*harness*'s mode for an agent joining a room in *room*'s mode; ``None`` keeps none.

    *exact* is for the room's own agent in its own copy: the same agent, account and mode.
    """
    if exact and room is not None and room[0] == harness:
        return room[1]
    concept = _concept(room)
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    if concept is not None:
        if room is not None and room[0] == harness and _concept((harness, room[1])) == concept:
            skips = room[1] in APPROVAL_SKIPPING_PERMISSION_MODES
            # A flag-free mode would leave the agent to its own config, as below.
            if not skips and (modes.get(room[1]) or harness == OPENCODE_NATIVE_HARNESS):
                return room[1]
        same = [
            mode
            for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(harness, {}).items()
            if mode_concept == concept and mode in modes
        ]
        # A flag-free mode leaves the agent to its own config, unless the server enforces it.
        pinned = [m for m in same if modes[m] or harness == OPENCODE_NATIVE_HARNESS]
        if pinned:
            return pinned[0]
    return strictest_permission_mode(harness)


def member_start(
    conv: Conversation, harness: str, *, exact: bool = False
) -> tuple[list[str] | None, dict[str, str]]:
    """Launch args and mode labels that start *harness* in room *conv*'s mode."""
    mode = member_mode(room_mode(conv), harness, exact=exact)
    if mode is None:
        return None, {}
    label = _labels().get(harness)
    return list(PERMISSION_LAUNCH_ARGS[harness][mode]), ({label: mode} if label else {})
