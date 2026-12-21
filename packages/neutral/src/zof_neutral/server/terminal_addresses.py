"""Leave a terminal's address out of answers about a session closed to direct typing."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from zof_neutral.server.neutral_room_mode import follows_room_mode
from zof_neutral.server.neutral_rooms import MEMBER_ROOM_LABEL, ROOM_SUB_AGENT_LABEL
from zof_neutral.server.room_direct_writes import (
    ROOM_AGENT_TERMINAL_CLOSED,
    ROOM_TERMINAL_CLOSED,
    collaboration_on,
    has_bound_runner_authority,
    room_typing_refusal,
    settled_sub_agent,
)

if TYPE_CHECKING:
    from zof_neutral.stores import ConversationStore
    from zof_neutral.stores.entities import Conversation, ConversationItem

_logger = logging.getLogger(__name__)

_ADDRESS_KEYS = frozenset({"tmux_socket", "tmux_target", "direct_attach_url"})
# The private directory every terminal's tmux socket lives in, wherever a result quotes it.
_SOCKET_DIR = "zof-neutral-terminal-"
# Covers an item saved while its chat was being copied, and servers whose clocks differ a little.
_COPY_SLACK_S = 5
_PATH_ENDS = frozenset(" \t\r\n\"'`\\")


def _names_address(text: str) -> bool:
    return _SOCKET_DIR in text or any(key in text for key in _ADDRESS_KEYS)


def has_terminal_address(value: object) -> bool:
    """Whether *value*, at any depth or inside quoted JSON, says where a terminal is."""
    if isinstance(value, str):
        return _names_address(value)
    if isinstance(value, Mapping):
        return not _ADDRESS_KEYS.isdisjoint(value) or any(
            map(has_terminal_address, value.values())
        )
    if isinstance(value, (list, tuple)):
        return any(map(has_terminal_address, value))
    return False


def without_terminal_address(value: Any, why: Mapping[str, str] | None = None) -> Any:
    """A copy of *value* with every terminal address taken out; *why* is added where one was."""
    if isinstance(value, str):
        return _text_without_address(value) if _names_address(value) else value
    if isinstance(value, Mapping):
        kept = {
            key: without_terminal_address(item, why)
            for key, item in value.items()
            if key not in _ADDRESS_KEYS
        }
        return {**kept, **(why or {})} if len(kept) < len(value) else kept
    if isinstance(value, (list, tuple)):
        return [without_terminal_address(item, why) for item in value]
    return value


def _text_without_address(text: str) -> str:
    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            return json.dumps(without_terminal_address(parsed), ensure_ascii=False)
    except ValueError:
        pass
    except RecursionError:
        # Nested too deep to clean, so none of it is shown.
        return ""
    return _without_socket_paths(text)


def _without_socket_paths(text: str) -> str:
    """Cut each socket path out in one pass, so a huge unbroken text costs no more than a read."""
    kept: list[str] = []
    done = 0
    while (found := text.find(_SOCKET_DIR, done)) != -1:
        start, end = found, found + len(_SOCKET_DIR)
        while start > done and text[start - 1] not in _PATH_ENDS:
            start -= 1
        while end < len(text) and text[end] not in _PATH_ENDS:
            end += 1
        kept.append(text[done:start])
        done = end
    kept.append(text[done:])
    return "".join(kept)


def _closed_note(
    app_state: object, store: ConversationStore, session_id: str, headers: Mapping[str, str]
) -> tuple[Conversation | None, dict[str, str]]:
    """*session_id* if the caller may see its terminals' addresses, else why and where to type."""
    conv = store.get_conversation(session_id)
    if conv is None:
        return None, {"typing_closed": ROOM_TERMINAL_CLOSED}
    conv = settled_sub_agent(app_state, store, conv)
    reason = room_typing_refusal(app_state, conv)
    if reason is None and follows_room_mode(store, conv):
        # Keys typed there would skip the room's approvals, so launchers open it to view.
        reason = ROOM_AGENT_TERMINAL_CLOSED
    if reason is None or has_bound_runner_authority(headers, conv):
        return conv, {}
    labels = conv.labels
    room = labels.get(MEMBER_ROOM_LABEL) or labels.get(ROOM_SUB_AGENT_LABEL) or conv.id
    return None, {"typing_closed": reason, "room_session_id": room}


async def _read_open_session(
    app_state: object,
    store: ConversationStore | None,
    session_id: str,
    headers: Mapping[str, str],
) -> tuple[Conversation | None, dict[str, str]]:
    """As :func:`_closed_note`, read now; a session that can't be read counts as closed."""
    if store is not None:
        try:
            return await asyncio.to_thread(_closed_note, app_state, store, session_id, headers)
        except Exception:
            _logger.warning("Could not read room state for a terminal address", exc_info=True)
    return None, {"typing_closed": ROOM_TERMINAL_CLOSED}


async def hide_closed_terminal_address(
    app_state: object,
    store: ConversationStore | None,
    session_id: str,
    payload: Any,
    *,
    headers: Mapping[str, str],
    explain: bool = False,
) -> Any:
    """*payload*, without any terminal address if typing into *session_id* is closed.

    With *explain*, each terminal says why and which room to type in instead.
    """
    if not collaboration_on(app_state) or not has_terminal_address(payload):
        return payload
    conv, why = await _read_open_session(app_state, store, session_id, headers)
    if conv is not None:
        return payload
    return without_terminal_address(payload, why if explain else None)


async def hide_closed_item_addresses(
    app_state: object,
    store: ConversationStore,
    session_id: str,
    items: list[ConversationItem],
    *,
    headers: Mapping[str, str],
) -> list[ConversationItem]:
    """Saved *items* without the terminal addresses the caller may not see.

    An item no newer than its session was copied from another chat, whose terminals aren't
    this session's, so its addresses are always left out. So are a compaction's, since it may
    quote copied items.
    """
    if not collaboration_on(app_state):
        return items
    data = [item.data.model_dump(by_alias=True) for item in items]
    named = [has_terminal_address(each) for each in data]
    if not any(named):
        return items
    conv, _ = await _read_open_session(app_state, store, session_id, headers)
    return [
        item.model_copy(
            update={"data": type(item.data).model_validate(without_terminal_address(each))}
        )
        if names
        and (
            conv is None
            or item.type == "compaction"
            or item.created_at <= conv.created_at + _COPY_SLACK_S
        )
        else item
        for item, each, names in zip(items, data, named, strict=True)
    ]


def search_excerpt(app_state: object, excerpt: str | None) -> str | None:
    """*excerpt* without terminal addresses, which no search result needs."""
    if excerpt is None or not collaboration_on(app_state):
        return excerpt
    return without_terminal_address(excerpt)
