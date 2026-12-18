"""The server's one switch for rooms: whether a computer follows it, and what off means."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_OID, uuid5

from zof_neutral.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.host.frames import CAP_ROOMS_BY_SERVER
from zof_neutral.server.neutral_room_folder import NOT_CONNECTED, UNREACHABLE, WAKING, RetryLater
from zof_neutral.stores.entities import Conversation

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomService
    from zof_neutral.stores import ConversationStore

_logger = logging.getLogger(__name__)

# On the room: "off" once it was told that rooms are turned off, so it's said once.
ROOMS_OFF_LABEL = "neutral.room.switched_off"


# Kept as a label under an id no chat has, in the default workspace: the switch is the server's.
# "off" while a server runs with rooms off, then "on <time>" from the first start with rooms on.
_SWITCH_ID = uuid5(NAMESPACE_OID, "neutral-rooms-switch").hex
_SWITCH_LABEL = "neutral.rooms.switch"
_OFF = "off"
_ON = "on "
_RETRY_S = 10.0


def note_switch(store: ConversationStore, *, on: bool) -> None:
    """Record how this server starts; blocking. What waited while rooms were off stays expired.

    Only the first start after an off time writes the time, so a later restart expires nothing.
    """
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        found = store.get_labels(_SWITCH_ID, (_SWITCH_LABEL,)).get(_SWITCH_LABEL)
        if not on:
            if found != _OFF:
                store.set_labels(_SWITCH_ID, {_SWITCH_LABEL: _OFF})
        elif found is not None and _on_since(found) is None:
            # Conditional, so of several servers starting together one closes the off time.
            now = _ON + datetime.now(UTC).isoformat()
            store.replace_label_if(_SWITCH_ID, _SWITCH_LABEL, expected=found, value=now)


async def keep_noting_switch(store: ConversationStore, *, on: bool) -> None:
    """Record the switch, again after a pause until it works: an off time must not be missed."""
    while True:
        try:
            await asyncio.to_thread(note_switch, store, on=on)
            return
        except Exception:
            _logger.exception("Could not record whether rooms are on; trying again")
            await asyncio.sleep(_RETRY_S)


def _on_since(value: str) -> datetime | None:
    """When rooms came back on; ``None`` while they are off or the record is unreadable."""
    try:
        since = datetime.fromisoformat(value.removeprefix(_ON))
    except ValueError:
        return None
    return since if value.startswith(_ON) and since.tzinfo is not None else None


def rooms_off_since(store: ConversationStore, then: datetime) -> bool:
    """Whether rooms are off on any server, or were after *then*; blocking.

    While some servers run with rooms off and some on, and while the record can't be read as a
    time, the answer is yes.
    """
    from zof_neutral.server.sharing_settings import rooms_back_on_since

    # An admin's switch while the server runs is recorded beside the setting.
    if rooms_back_on_since(then):
        return True
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        value = store.get_labels(_SWITCH_ID, (_SWITCH_LABEL,)).get(_SWITCH_LABEL)
    if value is None:
        return False
    since = _on_since(value)
    return since is None or since >= then


def requests_expired_before(store: ConversationStore) -> datetime | None:
    """Requests asked before this time expired when rooms were turned off; blocking.

    The same records the answer to a request reads, so a card never offers what would expire.
    """
    from zof_neutral.server.sharing_settings import rooms_back_on_at

    times = [rooms_back_on_at()]
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        value = store.get_labels(_SWITCH_ID, (_SWITCH_LABEL,)).get(_SWITCH_LABEL)
    if value is not None:
        times.append(_on_since(value) or datetime.now(UTC))
    known = [time for time in times if time is not None]
    return max(known) if known else None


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
