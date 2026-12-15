"""The server's one switch for rooms: whether a computer follows it, and what off means."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_OID, uuid5

from zof_neutral.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from zof_neutral.entities import Conversation
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.host.frames import CAP_ROOMS_BY_SERVER
from zof_neutral.server.neutral_room_folder import NOT_CONNECTED, UNREACHABLE, WAKING, RetryLater

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomService
    from zof_neutral.stores import ConversationStore

_logger = logging.getLogger(__name__)

# On the room: "off" once it was told that rooms are turned off, so it's said once.
ROOMS_OFF_LABEL = "neutral.room.switched_off"


# Kept as a label under an id no chat has, in the default workspace: the switch is the server's.
_SWITCH_ID = uuid5(NAMESPACE_OID, "neutral-rooms-switch").hex
_OFF_AT_LABEL = "neutral.rooms.off_at"


def note_rooms_off(store: ConversationStore) -> None:
    """Remember that this server runs with rooms off; blocking.

    What waited for an answer before then has expired, and stays expired once rooms are back.
    """
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        store.set_labels(_SWITCH_ID, {_OFF_AT_LABEL: datetime.now(UTC).isoformat()})


def rooms_off_since(store: ConversationStore, then: datetime) -> bool:
    """Whether rooms were off at any time after *then*; an unreadable record counts as yes."""
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        value = store.get_labels(_SWITCH_ID, (_OFF_AT_LABEL,)).get(_OFF_AT_LABEL)
    if value is None:
        return False
    try:
        return datetime.fromisoformat(value) >= then
    except (TypeError, ValueError):
        return True


def update_sentence(name: str | None) -> str:
    return f"Update Neutral on {name or "the room's computer"} to use rooms."


def _computer(app: Any, conv: Conversation, viewer: str | None) -> str | None:
    """The room's computer by name, told only to its owner, as elsewhere in a room."""
    hosts = getattr(getattr(app, "state", None), "host_store", None)
    host = hosts.get_host(conv.host_id) if hosts is not None and conv.host_id else None
    return host.name if host is not None and host.user_id == viewer else None


def _host_follows(app: Any, conv: Conversation) -> bool | None:
    """Whether the room's connected computer follows the switch; ``None`` if not here."""
    registry = getattr(getattr(app, "state", None), "host_registry", None)
    connection = registry.get(conv.host_id) if registry is not None and conv.host_id else None
    return None if connection is None else CAP_ROOMS_BY_SERVER in connection.hello.capabilities


async def refuse_older_computer(app: Any, conv: Conversation, viewer: str | None) -> None:
    """Refuse where the room's connected computer is known to be too old; reads memory first."""
    if _host_follows(app, conv) is False:
        name = await asyncio.to_thread(_computer, app, conv, viewer)
        raise ZofNeutralError(update_sentence(name), code=ErrorCode.CONFLICT)


async def confirm_computer(rooms: RoomService, app: Any, conv: Conversation, adder: str) -> None:
    """Refuse an agent unless the room's computer confirms it can run rooms; hold the member lock.

    Asks the room's own runner too, since one started before an update still runs the old code.
    """
    await refuse_older_computer(app, conv, adder)
    try:
        answer = await rooms._runner_call(conv.id, "rooms_ready", {})
    except Exception as exc:
        _logger.exception("rooms check failed room=%s", conv.id)
        raise RetryLater(UNREACHABLE) from exc
    if answer is None:
        if _host_follows(app, conv):
            # Any runner it starts from here on runs the same code.
            return
        if await rooms._start_wake(app, conv.id):
            raise RetryLater(WAKING)
        raise ZofNeutralError(NOT_CONNECTED, code=ErrorCode.CONFLICT)
    if answer.get("ready") is True:
        return
    if answer.get("missing_step"):
        name = await asyncio.to_thread(_computer, app, conv, adder)
        raise ZofNeutralError(update_sentence(name), code=ErrorCode.CONFLICT)
    raise RetryLater(UNREACHABLE)


def as_ordinary_chat(conv: Conversation) -> Conversation:
    """*conv* as it reads while rooms are off: its own agent only. Nothing stored changes."""
    from zof_neutral.server.neutral_rooms import AGENT_LABEL_PREFIX

    labels = {k: v for k, v in conv.labels.items() if not k.startswith(AGENT_LABEL_PREFIX)}
    return replace(conv, labels=labels)


async def say_switch(rooms: RoomService, conv: Conversation) -> None:
    """Tell a room with agents once that rooms are off; forget it once they're back on."""
    from zof_neutral.server.neutral_rooms import default_agent, has_room_agents

    if not has_room_agents(conv.labels):
        return
    told = conv.labels.get(ROOMS_OFF_LABEL) == "off"
    if rooms.collaboration:
        if told:
            await rooms._say_once(conv.id, ROOMS_OFF_LABEL, "on", None)
        return
    if told:
        return
    own = default_agent(conv, None)
    await rooms._say_once(
        conv.id,
        ROOMS_OFF_LABEL,
        "off",
        f"Rooms are turned off on this server, so messages here go to "
        f"{own.name if own else "this chat's agent"} only. Nothing was deleted: each agent's work "
        "that hasn't landed is still in its own copy, on its own branch, and whoever added the "
        "agent can continue it from their chats.",
    )
