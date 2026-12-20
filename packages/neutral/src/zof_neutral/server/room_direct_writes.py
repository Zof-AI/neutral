"""Whether a room's own folder is closed to every write except Land."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

import cachetools

from zof_neutral.db.workspace_cache import WorkspaceScopedCache
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.server.feature_flags import FeatureFlags
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_rooms import (
    AGENT_LABEL_PREFIX,
    HANDED_OFF_LABEL,
    MEMBER_ROOM_LABEL,
    ROOM_SUB_AGENT_LABEL,
    has_room_agents,
)
from zof_neutral.server.sharing_settings import rooms_enabled

if TYPE_CHECKING:
    from zof_neutral.stores import ConversationStore
    from zof_neutral.stores.entities import Conversation

_logger = logging.getLogger(__name__)

ROOM_LABEL_PREFIX = "neutral."
ROOM_FILES_CLOSED = "This room's files change only through Land. Edit in your own copy."
ROOM_TERMINAL_CLOSED = "Type in the room; the agent works in its copy."
ROOM_AGENT_TERMINAL_CLOSED = "This agent follows its room's mode. Write to it in the room."
ROOM_SETTINGS_CLOSED = "Change an agent's settings in its own session, not in the room."
ROOM_AUTOMATION_CLOSED = "Automations can't continue a room; target the room's agent instead."
ROOM_AUTOMATION_COPY_CLOSED = (
    "Automations can't start from a room with agents. Start one in a new session instead."
)
ROOM_SIDE_CHAT_CLOSED = "Side chats aren't available in a room. Tag an agent in the room instead."
ROOM_SUB_AGENT_STOPPED = (
    "This sub-agent stopped when other agents joined its room. Tag an agent in the room instead."
)
ROOM_CLOSED_ERROR_CODE = "room_closed_to_direct_writes"
ROOM_JOINING = "An agent is joining this room. Send it again in a moment."
# How long a person's message waits for a joining or switching agent before it is refused.
ROOM_JOINING_HOLD_S = 45.0
_JOINING_POLL_S = 0.2
# Longer than any agent's name, so a longer value is damaged.
_NAME_CHARS = 64

# Rooms whose first member is joining. Process-local, like the in-flight dispatch counts.
_joining: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Sessions this process handed off, so open terminals stop typing before the next label read.
# Bounded: older hand-offs are seen through their label.
_handed_off: WorkspaceScopedCache[str, str] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=4096)
)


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


def mark_handed_off(session: str, successor: str) -> None:
    """Close *session* in this process at once, before any reader sees its label."""
    _handed_off[session] = successor


def unmark_handed_off(session: str) -> None:
    """Reopen *session* in this process: its hand-off was undone."""
    _handed_off.pop(session, None)


def handed_off_here(session: str) -> str | None:
    """The successor's name when this process handed *session* off; no I/O, so every frame asks."""
    return _handed_off.get(session)


def room_is_joining(room: str) -> bool:
    """Whether *room*'s first member is joining, so its runner takes nothing new."""
    return _joining.get(room, 0) > 0


async def held_until_joined(room: str) -> bool:
    """Wait while *room*'s agent joins or is switched; ``False`` if it still is after the hold."""
    deadline = time.monotonic() + ROOM_JOINING_HOLD_S
    while room_is_joining(room):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_JOINING_POLL_S)
    return True


def collaboration_on(app_state: object) -> bool:
    """Whether rooms are on here: the server's flag, unless an admin turned them off."""
    flags = getattr(app_state, "feature_flags", None)
    return isinstance(flags, FeatureFlags) and rooms_enabled(flags)


def room_closed_to_direct_writes(app_state: object, labels: Mapping[str, str]) -> bool:
    """Whether only Land may write this room's folder: collaboration is on and it has agents.

    Also an agent's own session once it handed off, as its successor now works in that worktree.
    Any member or hand-off label counts, even an unreadable one, so a damaged label never reopens.
    """
    if not collaboration_on(app_state):
        return False
    if handed_off(labels):
        return True
    if labels.get(MEMBER_ROOM_LABEL):
        return False
    return any(key.startswith(AGENT_LABEL_PREFIX) for key in labels)


def handed_off(labels: Mapping[str, str]) -> bool:
    """Whether this agent session handed its work on; even its own runner may not write then.

    So did a sub-agent of a closed room's agent: the agents that joined do its work now.
    """
    return HANDED_OFF_LABEL in labels or ROOM_SUB_AGENT_LABEL in labels


def handed_off_sentence(labels: Mapping[str, str]) -> str:
    """What a write to a handed-off agent's session is told; an unreadable name stays generic."""
    if ROOM_SUB_AGENT_LABEL in labels and HANDED_OFF_LABEL not in labels:
        return ROOM_SUB_AGENT_STOPPED
    successor = labels.get(HANDED_OFF_LABEL) or ""
    if not successor.strip() or not successor.isprintable() or len(successor) > _NAME_CHARS:
        return "This agent handed its work to another agent. Tag that agent in the room instead."
    return f"This agent handed its work to {successor}. Tag {successor} in the room instead."


def room_closed_sentence(labels: Mapping[str, str], closed: str) -> str:
    """The refusal for a closed session: the hand-off one, else the room's *closed* sentence."""
    return handed_off_sentence(labels) if handed_off(labels) else closed


def room_may_start_turns(app_state: object, store: Any, session_id: str) -> bool | None:
    """Whether *session_id*'s agent may start a turn by itself, e.g. as its runner comes back.

    A closed room's agent may not, nor may its sub-agents, which work in the same folder. The
    session is read now. ``None``: not while it can't be read or an agent is joining.
    """
    if not collaboration_on(app_state):
        return True
    seen: set[str] = set()
    current: str | None = session_id
    try:
        while current is not None and current not in seen:
            seen.add(current)
            if room_is_joining(current):
                return None
            stored = store.get_conversation(current)
            if (
                stored is None
                or handed_off_here(current) is not None
                or room_closed_to_direct_writes(app_state, stored.labels)
            ):
                return False
            current = stored.parent_conversation_id
    except Exception:
        _logger.warning("Could not read room state before a turn", exc_info=True)
        return None
    return True


def room_typing_refusal(app_state: object, conv: Any) -> str | None:
    """Why a prompt typed into *conv*'s own agent is refused, or ``None`` while typing is open."""
    if not collaboration_on(app_state):
        return None
    if room_is_joining(conv.id):
        return ROOM_JOINING
    if (successor := handed_off_here(conv.id)) is not None:
        return handed_off_sentence({HANDED_OFF_LABEL: successor})
    if room_closed_to_direct_writes(app_state, conv.labels):
        return room_closed_sentence(conv.labels, ROOM_TERMINAL_CLOSED)
    return None


async def refuse_new_sub_agent(app_state: object, store: ConversationStore, parent: str) -> None:
    """Refuse a sub-agent for a session that takes no turns: it would work in the same folder."""
    if not collaboration_on(app_state):
        return
    allowed = await asyncio.to_thread(room_may_start_turns, app_state, store, parent)
    if allowed is None:
        raise RetryLater(ROOM_JOINING)
    if not allowed:
        raise ZofNeutralError(
            "This room's agents work in their own copies. Tag one in the room instead.",
            code=ErrorCode.CONFLICT,
        )


async def settle_sub_agent(
    app_state: object, store: ConversationStore, conv: Conversation
) -> Conversation:
    """*conv*, closed or opened as the room above it is now, for a sub-agent of a room's agent.

    A lost step can leave it wrong, and so can agents that joined or a sub-agent that started
    while rooms were off.
    """
    if getattr(conv, "parent_conversation_id", None) is None or not collaboration_on(app_state):
        return conv
    return await asyncio.to_thread(settled_sub_agent, app_state, store, conv)


def settled_sub_agent(
    app_state: object, store: ConversationStore, conv: Conversation
) -> Conversation:
    """As :func:`settle_sub_agent`, for a caller already off the event loop."""
    if getattr(conv, "parent_conversation_id", None) is None or not collaboration_on(app_state):
        return conv
    marked = conv.labels.get(ROOM_SUB_AGENT_LABEL)
    if marked is not None and (room_is_joining(marked) or store.get_conversation(marked) is None):
        return conv
    room = _room_with_agents_above(store, conv)
    if (room is None) == (marked is None):
        return conv
    if room is None:
        store.delete_label(conv.id, ROOM_SUB_AGENT_LABEL)
    else:
        store.set_labels(conv.id, {ROOM_SUB_AGENT_LABEL: room})
    return store.get_conversation(conv.id) or conv


def _room_with_agents_above(store: ConversationStore, conv: Conversation) -> str | None:
    """The room whose own agent started *conv*, at any depth, if other agents joined it."""
    seen = {conv.id}
    current = getattr(conv, "parent_conversation_id", None)
    while current is not None and current not in seen:
        seen.add(current)
        above = store.get_conversation(current)
        # An agent that joined works in its own copy, and so do its sub-agents.
        if above is None or above.labels.get(MEMBER_ROOM_LABEL):
            return None
        if has_room_agents(above.labels):
            return above.id
        current = getattr(above, "parent_conversation_id", None)
    return None


async def refuse_closed_settings(
    app_state: object, headers: Mapping[str, str], store: ConversationStore, session_id: str
) -> None:
    """Refuse a change to the agent of a closed session, which reaches it like a message.

    :raises ZofNeutralError: 409 once closed; a retryable 503 while the first agent joins.
    """
    if not collaboration_on(app_state):
        return
    conv = await asyncio.to_thread(store.get_conversation, session_id)
    # Its own runner only reports what the terminal already runs.
    if conv is None or has_bound_runner_authority(headers, conv):
        return
    if room_is_joining(conv.id):
        raise RetryLater(ROOM_JOINING)
    if room_closed_to_direct_writes(app_state, conv.labels):
        raise ZofNeutralError(
            room_closed_sentence(conv.labels, ROOM_SETTINGS_CLOSED), code=ErrorCode.CONFLICT
        )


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
