"""Whether a room's own folder is closed to every write except Land."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from typing import Any

from zof_neutral.db.workspace_cache import WorkspaceScopedCache
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_rooms import AGENT_LABEL_PREFIX, MEMBER_ROOM_LABEL

ROOM_LABEL_PREFIX = "neutral."
ROOM_FILES_CLOSED = "This room's files change only through Land. Edit in your own copy."
ROOM_TERMINAL_CLOSED = "Type in the room; the agent works in its copy."
ROOM_AUTOMATION_CLOSED = "Automations can't continue a room; target the room's agent instead."
ROOM_SIDE_CHAT_CLOSED = "Side chats aren't available in a room. Tag an agent in the room instead."
ROOM_CLOSED_ERROR_CODE = "room_closed_to_direct_writes"
ROOM_JOINING = "An agent is joining this room. Send it again in a moment."

# Rooms whose first member is joining. Process-local, like the in-flight dispatch counts.
_joining: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


@contextlib.contextmanager
def room_joining(room: str) -> Iterator[None]:
    """Hold *room*'s own runner closed to new input until its first member is saved."""
    _joining[room] = _joining.get(room, 0) + 1
    try:
        yield
    finally:
        remaining = _joining.get(room, 1) - 1
        if remaining > 0:
            _joining[room] = remaining
        else:
            _joining.pop(room, None)


def room_is_joining(room: str) -> bool:
    """Whether *room*'s first member is joining, so its runner takes nothing new."""
    return _joining.get(room, 0) > 0


def collaboration_on(app_state: object) -> bool:
    """Whether the server's ``room_collaboration`` feature is on."""
    flags = getattr(app_state, "feature_flags", None)
    return isinstance(flags, FeatureFlags) and flags.enabled(Feature.ROOM_COLLABORATION)


def room_closed_to_direct_writes(app_state: object, labels: Mapping[str, str]) -> bool:
    """Whether only Land may write this room's folder: collaboration is on and it has agents.

    Any member label counts, even an unreadable one, so a damaged label never reopens the folder.
    """
    if not collaboration_on(app_state):
        return False
    if labels.get(MEMBER_ROOM_LABEL):
        return False
    return any(key.startswith(AGENT_LABEL_PREFIX) for key in labels)


def has_bound_runner_authority(headers: Mapping[str, str], conv: Any) -> bool:
    """Whether the caller is the runner bound to *conv*, proven by its tunnel token."""
    token = (headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if not token:
        return False
    runner_id = getattr(conv, "runner_id", None)
    return isinstance(runner_id, str) and token_bound_runner_id(token) == runner_id


def room_continuation_closed(command: str) -> str:
    """The refusal for a command that would continue the room in a new session, e.g. ``/clear``."""
    return f"{command} isn't available in a room."


def room_label_keys(labels: Mapping[str, str]) -> set[str]:
    """The server-owned room labels, which a copy of the room must not carry."""
    return {key for key in labels if key.startswith(ROOM_LABEL_PREFIX)}
