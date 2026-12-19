"""Messages to someone else's agent in a room: each waits for the OK of the person who added it.

Two append-only room events hold a request: the request as it was sent, and at most one
decision. Their ids are derived, so a message makes one request and a request runs once.
"""

from __future__ import annotations

import asyncio
import hmac
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.shown_requests import (
    DIGEST_KEY,
    REQUEST_CHANGED,
    REQUEST_NOT_NAMED,
    request_digest,
)
from zof_neutral.stores.entities.conversation import (
    ConversationItem,
    NewConversationItem,
    ResourceEventData,
)
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX
from zof_neutral.zof.room_requests import (
    DECISION_EVENT,
    REQUEST_EVENT,
    approved_request,
    decision_id,
    request_id,
)

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomAgent, RoomService, Turn
    from zof_neutral.stores import ConversationStore
    from zof_neutral.stores.entities.conversation import Conversation

REQUEST_RESOURCE = "room_request"
DECISION_RESOURCE = "room_request_decision"
EXPIRES_AFTER = timedelta(hours=24)
EXPIRED = "This request expired after 24 hours. Ask for a new one."
APPROVE_IN_BROWSER = "Only a person signed in to Neutral in a browser can decide a request."
NEEDS_SIGN_IN = (
    "Change requests need Neutral's own sign-in. Ask the person who added this agent to send it."
)
# Sign-in modes that can prove a person answered in a browser.
BROWSER_SIGN_IN = frozenset({"accounts", "oidc"})
HIDDEN_TEXT = (
    "This message has hidden characters, so the person approving it couldn't see all of it. "
    "The first is U+{code:04X}, at position {at}. Remove it and send the message again."
)
UNDECIDABLE = "This request can't be decided. Ask for a new one."
ROOMS_WERE_OFF = (
    "Rooms were turned off on this server, so this request expired. "
    "Once they are on, ask for a new one."
)
NOT_FOUND = "This request isn't in this room."

Decision = Literal["approve", "decline"]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def needs_ok(agent: RoomAgent, actor: str) -> bool:
    """Whether *actor*'s message to *agent* waits: it runs and spends as its adder."""
    return agent.added_by != actor


# Characters a reader can't see but a model can: controls, direction changes, tags, fillers,
# and the selectors and joiners emoji need only when they pile up.
_HIDDEN = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f"
    "\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ud800-\uf8ff\ufe00-\ufe0d\ufeff"
    "\uffa0\ufff0-\uffff\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U0010ffff]"
    "|[\u200c\u200d]{2}|[\ufe0e\ufe0f]{2}|[\u200c\u200d\ufe0e\ufe0f]{3}"
)


def has_hidden_text(text: str) -> bool:
    """Whether *text* holds characters the person approving it couldn't see."""
    return _HIDDEN.search(text) is not None


def approved_step(store: ConversationStore, room: str, source: str) -> dict[str, Any] | None:
    """The request that was approved for the waiting message *source*, if one was; blocking."""

    def resource_of(ident: str, event_type: str) -> dict[str, Any] | None:
        item = store.get_item(room, ident)
        data = item.data if item is not None else None
        if not isinstance(data, ResourceEventData) or data.event_type != event_type:
            return None
        return data.resource

    return approved_request(room, source, resource_of)


def approved_text(store: ConversationStore, room: str, source: str, agent_key: str) -> str | None:
    """What was approved of the waiting message *source* as *agent_key*'s turn; blocking.

    Never the whole message: its other steps were not part of the approval.
    """
    asked = approved_step(store, room, source)
    return None if asked is None or asked.get("agent") != agent_key else str(asked["text"])


def request_item(
    room: str,
    source: str,
    agent: RoomAgent,
    turn: Turn,
    message: str,
    files: list[dict[str, Any]],
    file_names: list[str],
    actor: str,
    names: dict[str, str],
) -> NewConversationItem:
    """The room event asking *agent*'s adder to run *turn*, saved with the message itself.

    :param message: The whole message, whose other steps may not hide anything either.
    """
    adder = agent.added_by
    if adder is None:
        raise ZofNeutralError(
            f"{agent.name} has no owner who can OK this message.", code=ErrorCode.CONFLICT
        )
    for shown in (message, turn.text, *file_names):
        if (hidden := _HIDDEN.search(shown)) is not None:
            raise ZofNeutralError(
                HIDDEN_TEXT.format(code=ord(hidden[0][0]), at=hidden.start() + 1),
                code=ErrorCode.INVALID_INPUT,
            )
    if not turn.text.strip() and not file_names:
        raise ZofNeutralError(
            "This message's files aren't in the room anymore. Attach them again.",
            code=ErrorCode.CONFLICT,
        )
    ident = request_id(room, source)
    now = _now()
    resource: dict[str, Any] = {
        "id": ident,
        "source": source,
        "agent": agent.key,
        "agent_name": agent.name,
        "agent_added_at": agent.added_at,
        "adder": adder,
        "adder_name": names.get(adder, adder),
        "from": actor,
        "from_name": names.get(actor, actor),
        "text": turn.text,
        "files": files,
        "file_names": file_names,
        "created_at": _iso(now),
        "expires_at": _iso(now + EXPIRES_AFTER),
    }
    return NewConversationItem(
        response_id=DIRECT_RESPONSE_PREFIX + ident,
        type="resource_event",
        stable_id=ident,
        data=ResourceEventData(
            event_type=REQUEST_EVENT,
            resource_type=REQUEST_RESOURCE,
            resource_id=ident,
            resource={**resource, DIGEST_KEY: _digest(room, resource)},
        ),
    )


# Requests expire in a day, so the room's latest events hold every one still waiting.
WAITING_SCAN = 500
# What a list of waiting requests shows: never the text, which only a browser may read.
WAITING_FIELDS = ("id", "agent", "agent_name", "from_name", "created_at", "expires_at")


def waiting_for(
    store: ConversationStore, room: str, viewer: str, expired_before: datetime | None
) -> list[dict[str, Any]]:
    """Requests in *room* waiting for *viewer*'s OK, oldest first, without their text; blocking."""
    page = store.list_items(room, limit=WAITING_SCAN, order="desc", type="resource_event")
    decided: set[str] = set()
    waiting: list[dict[str, Any]] = []
    now = _now()
    for item in page.data:
        data = item.data
        if not isinstance(data, ResourceEventData) or not isinstance(data.resource, dict):
            continue
        if data.event_type == DECISION_EVENT:
            decided.add(str(data.resource.get("id")))
            continue
        asked = data.resource
        if data.event_type != REQUEST_EVENT or asked.get("adder") != viewer:
            continue
        # A decision is newer than its request, so this newest-first page already saw it.
        if asked.get("id") in decided:
            continue
        try:
            created = datetime.fromisoformat(asked["created_at"])
            expires = datetime.fromisoformat(asked["expires_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if now >= expires or (expired_before is not None and created < expired_before):
            continue
        shown = {key: asked.get(key) for key in WAITING_FIELDS}
        if all(isinstance(value, str) for value in shown.values()):
            waiting.append(shown)
    return waiting[::-1]


def _digest(room: str, asked: dict[str, Any]) -> str:
    """Names everything the card shows and the server acts on, so an answer fits only this."""
    request = {key: value for key, value in asked.items() if key != DIGEST_KEY}
    return request_digest({"session_id": room, "source": REQUEST_EVENT, "request": request})


class RoomRequests:
    """Approve or decline a request, once, as the person who added the agent."""

    def __init__(self, rooms: RoomService) -> None:
        self.rooms = rooms

    async def decide(
        self,
        request: Any,
        conv: Conversation,
        ident: str,
        decision: Decision,
        actor: str,
        shown: str | None,
    ) -> dict[str, Any]:
        """Record *actor*'s decision; an approval runs the stored text as their agent's turn.

        :param shown: The digest on the card they answered; it must name the stored request.
        """
        asked = await self._event(conv.id, ident, REQUEST_EVENT)
        if asked is None:
            raise ZofNeutralError(NOT_FOUND, code=ErrorCode.NOT_FOUND)
        if actor != asked["adder"]:
            raise ZofNeutralError(
                f"Only {asked['adder_name']}, who added {asked['agent_name']}, can decide this.",
                code=ErrorCode.FORBIDDEN,
            )
        if not shown:
            raise ZofNeutralError(REQUEST_NOT_NAMED, code=ErrorCode.CONFLICT)
        # Worked out again from what would run, never read back from the record.
        if not hmac.compare_digest(
            shown.encode("utf-8", "surrogatepass"), _digest(conv.id, asked).encode()
        ):
            raise ZofNeutralError(REQUEST_CHANGED, code=ErrorCode.CONFLICT)
        wanted = "approved" if decision == "approve" else "declined"
        decided = await self._event(conv.id, decision_id(ident), DECISION_EVENT)
        if decided is not None:
            return _same(decided, wanted)
        if await self._rooms_went_off(asked):
            await self._record(conv.id, asked, "expired", None, ROOMS_WERE_OFF)
            raise ZofNeutralError(ROOMS_WERE_OFF, code=ErrorCode.CONFLICT)
        if _now() >= datetime.fromisoformat(asked["expires_at"]):
            await self._record(conv.id, asked, "expired", None, EXPIRED)
            raise ZofNeutralError(EXPIRED, code=ErrorCode.CONFLICT)
        if decision == "decline":
            stored, _ = await self._record(conv.id, asked, wanted, actor, None)
            return _same(stored, wanted)
        agent, why = await self._runnable(conv.id, asked)
        if agent is None:
            await self._record(conv.id, asked, "void", None, why)
            raise ZofNeutralError(why, code=ErrorCode.CONFLICT)
        from zof_neutral.server.neutral_rooms import Turn

        turn = Turn("agent", agent.key, asked["text"])
        # Started first: if its computer is offline the request stays open to approve again.
        default, members = await self.rooms.start_agents(request, conv, [turn])
        stored, fresh = await self._record(conv.id, asked, wanted, actor, None)
        if fresh:
            self.rooms.run_turns(
                request.app,
                conv.id,
                [turn],
                asked["from"],
                asked["source"],
                default,
                members,
                asked["files"],
            )
        return _same(stored, wanted)

    async def _rooms_went_off(self, asked: dict[str, Any]) -> bool:
        """Whether rooms are off, or were since this was asked: either way it has expired."""
        from zof_neutral.server.neutral_room_switch import rooms_off_since

        if not self.rooms.collaboration:
            return True
        then = datetime.fromisoformat(asked["created_at"])
        return await asyncio.to_thread(rooms_off_since, self.rooms.store, then)

    async def _runnable(self, room: str, asked: dict[str, Any]) -> tuple[RoomAgent | None, str]:
        """The agent as it is now, or why this approval can no longer run anything."""
        rooms = self.rooms
        name = asked["agent_name"]
        conv = await asyncio.to_thread(rooms.store.get_conversation, room)
        found = await asyncio.to_thread(rooms.room_agents, conv) if conv is not None else []
        agent = next((a for a in found if a.key == asked["agent"]), None)
        if (
            agent is None
            # A later agent may have taken a removed agent's name.
            or agent.added_at != asked["agent_added_at"]
        ):
            return None, f"{name} was removed from this room, so this request can't run."
        if agent.added_by != asked["adder"]:
            return None, f"{name} runs on someone else's account now, so this request can't run."
        if agent.idle:
            return None, f"{name} handed its work on, so this request can't run."
        if not await asyncio.to_thread(rooms._still_allowed, asked["from"], room):
            return (
                None,
                f"{asked['from_name']} can't edit this room anymore, so this request can't run.",
            )
        return agent, ""

    async def _event(self, room: str, ident: str, kind: str) -> dict[str, Any] | None:
        item = await asyncio.to_thread(self.rooms.store.get_item, room, ident)
        data = item.data if item is not None else None
        if not isinstance(data, ResourceEventData) or data.event_type != kind:
            return None
        return data.resource

    async def _record(
        self, room: str, asked: dict[str, Any], status: str, by: str | None, reason: str | None
    ) -> tuple[dict[str, Any], bool]:
        """Append the one decision; returns the one that counts and whether it is this one."""
        from zof_neutral.server.neutral_rooms import _publish_item

        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + asked["id"],
            type="resource_event",
            stable_id=decision_id(asked["id"]),
            data=ResourceEventData(
                event_type=DECISION_EVENT,
                resource_type=DECISION_RESOURCE,
                resource_id=asked["id"],
                resource={
                    "id": asked["id"],
                    "status": status,
                    "by": by,
                    "by_name": asked["adder_name"] if by is not None else None,
                    "reason": reason,
                    "decided_at": _iso(_now()),
                },
            ),
        )
        stored: ConversationItem
        (stored,) = await asyncio.to_thread(self.rooms.store.append, room, [item])
        if (
            not isinstance(stored.data, ResourceEventData)
            or stored.data.event_type != DECISION_EVENT
            or stored.data.resource is None
        ):
            # Something else holds this id, so there is no decision to act on.
            raise ZofNeutralError(UNDECIDABLE, code=ErrorCode.CONFLICT)
        _publish_item(room, stored)
        return stored.data.resource, not stored.deduplicated


def _same(decided: dict[str, Any], wanted: str) -> dict[str, Any]:
    """The decision on record, or a refusal when it isn't the one asked for."""
    status = decided["status"]
    if status != wanted:
        said = decided.get("reason") or f"This request was already {status}."
        raise ZofNeutralError(said, code=ErrorCode.CONFLICT)
    return {"id": decided["id"], "status": status}


def without_unapproved_requests(
    store: ConversationStore, room: str, items: list[ConversationItem]
) -> list[ConversationItem]:
    """*items* as an agent may read them: no message nobody approved, and no request cards.

    A message stays only when all of it was approved, as in a copy of the room; blocking.
    """
    held = [item for item in items if item.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX)]
    cards = [
        item
        for item in items
        if isinstance(item.data, ResourceEventData)
        and item.data.event_type in (REQUEST_EVENT, DECISION_EVENT)
    ]
    if not held and not cards:
        return items
    left_out = {item.id for item in cards}
    for item in held:
        asked = approved_step(store, room, item.id)
        if asked is None or _typed_text(item).strip() != str(asked["text"]).strip():
            left_out.add(item.id)
    return [item for item in items if item.id not in left_out]


def is_request_item(item: dict[str, Any]) -> bool:
    """Whether an item, as the API shows it, is a room request or one of its cards."""
    response = item.get("response_id")
    return (isinstance(response, str) and response.startswith(ROOM_REQUEST_RESPONSE_PREFIX)) or (
        item.get("event_type") in (REQUEST_EVENT, DECISION_EVENT)
    )


def _typed_text(item: ConversationItem) -> str:
    content = item.to_api_dict().get("content") or []
    return "\n".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "input_text"
    )
