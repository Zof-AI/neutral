"""What the record says about a room message that waited for an OK; shared by stores and server."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_OID, uuid5

REQUEST_EVENT = "neutral.room.request"
DECISION_EVENT = "neutral.room.request_decided"


def request_id(room: str, source: str) -> str:
    """The request event's id for the waiting message *source*."""
    return uuid5(NAMESPACE_OID, f"neutral-room-request:{room}:{source}").hex


def decision_id(request: str) -> str:
    return uuid5(NAMESPACE_OID, f"neutral-room-request-decision:{request}").hex


def approved_request(
    room: str, source: str, resource_of: Callable[[str, str], dict[str, Any] | None]
) -> dict[str, Any] | None:
    """The request for message *source* if it was approved; ``None`` for any other state.

    :param resource_of: The resource of the room event with this id and event type, if stored.
    """
    ident = request_id(room, source)
    asked = resource_of(ident, REQUEST_EVENT)
    decided = resource_of(decision_id(ident), DECISION_EVENT)
    if asked is None or decided is None or decided.get("status") != "approved":
        return None
    return asked if isinstance(asked.get("text"), str) else None


def is_room_request(item: object) -> bool:
    """Whether an item, as the API shows it, is a room request or one of its cards.

    A runner replaying history leaves these out whatever the server sent: an agent never
    reads a request it can't tell was approved.
    """
    from zof_neutral.zof import ROOM_REQUEST_RESPONSE_PREFIX

    if not isinstance(item, dict):
        return False
    response = item.get("response_id")
    return (isinstance(response, str) and response.startswith(ROOM_REQUEST_RESPONSE_PREFIX)) or (
        item.get("event_type") in (REQUEST_EVENT, DECISION_EVENT)
    )
