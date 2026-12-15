"""A connected app uses one person's account, so it runs only on messages that person sent.

The server keeps its own list of who wrote each input it sent on. The runner may only say
which of those inputs a turn is answering, so it can narrow the answer but never name a person.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast
from uuid import uuid4

from fastapi import Request

from zof_neutral.entities import Conversation
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER, TURN_INPUTS_HEADER
from zof_neutral.server.auth import RESERVED_USER_LOCAL, local_single_user_enabled
from zof_neutral.server.mcp_identity import runner_authorized
from zof_neutral.server.mcp_registry import McpRegistry, McpService
from zof_neutral.server.permissions import project_shares_input, session_owner_id
from zof_neutral.server.registry_gateway import registry_user
from zof_neutral.session_level_cap import OTHERS_WROTE_LABEL, TURN_INPUTS_LABEL
from zof_neutral.stores import ConversationStore
from zof_neutral.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from zof_neutral.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

# Sent by nobody the server can name: a timer, a sub-agent's result, a program's token.
_UNKNOWN = ""
_MAX_INPUTS = 40
_MAX_LINEAGE = 32
_HISTORY_PAGES = 20

_UNREADABLE = "Neutral couldn't check who sent this message, so the app didn't run. Try again."


@dataclass(frozen=True)
class TurnInput:
    """Who is behind an input the server is about to send on."""

    permissions: PermissionStore | None
    #: Whose access let it in; ``None`` for the server's own notices.
    writer: str | None
    #: Whether *writer* sent it themselves, rather than a program holding their token.
    person: bool = False
    #: For a message to a sub-agent: the inputs the parent's turn was answering.
    parent_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Entry:
    input_id: str
    #: Sent while a turn was running, so it may belong to that turn or the next.
    joined: bool
    sender: str


def _read(value: str | None) -> list[_Entry]:
    return [_Entry(str(i), bool(j), str(s)) for i, j, s in json.loads(value)] if value else []


def _append(conversations: ConversationStore, session_id: str, entry: _Entry) -> None:
    for _ in range(8):
        current = conversations.get_labels(session_id, (TURN_INPUTS_LABEL,)).get(TURN_INPUTS_LABEL)
        entries = [*_read(current), entry]
        if len(entries) > _MAX_INPUTS:
            # What came before the first one kept is gone, so nothing may rest on it alone.
            first = entries[-_MAX_INPUTS]
            entries = [_Entry(first.input_id, True, first.sender), *entries[1 - _MAX_INPUTS :]]
        value = json.dumps([[e.input_id, int(e.joined), e.sender] for e in entries])
        if conversations.replace_label_if(
            session_id, TURN_INPUTS_LABEL, expected=current, value=value
        ):
            return
    raise RuntimeError("The list of a session's inputs kept losing a concurrent update")


def _only_sender(entries: list[_Entry], inputs: Iterable[str]) -> str | None:
    """The one person behind a turn that answers *inputs*, or ``None`` when it isn't certain.

    Everything sent since the first of them counts, whatever the runner left out.
    """
    at = {entry.input_id: index for index, entry in enumerate(entries)}
    named = [at.get(input_id) for input_id in inputs]
    if not named or None in named:
        return None
    start = min(cast("list[int]", named))
    while start > 0 and (entries[start].joined or entries[start - 1].joined):
        start -= 1
    if entries[start].joined:
        return None
    senders = {entry.sender for entry in entries[start:]}
    return (senders.pop() or None) if len(senders) == 1 else None


def _lineage(conversations: ConversationStore, conversation: Conversation) -> list[Conversation]:
    """The session and those that started it, nearest first."""
    found: list[Conversation] = []
    seen: set[str] = set()
    current: Conversation | None = conversation
    while current is not None and current.id not in seen:
        if len(found) >= _MAX_LINEAGE:
            raise RuntimeError("A session's lineage is too long to check")
        seen.add(current.id)
        found.append(current)
        source = (
            current.parent_conversation_id
            or current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
            or current.labels.get(CREATED_BY_SESSION_LABEL_KEY)
        )
        current = conversations.get_conversation(source) if source else None
    return found


def _others_wrote_here(
    conversations: ConversationStore,
    permissions: PermissionStore,
    conversation: Conversation,
    owner: str,
) -> bool:
    from zof_neutral.server.neutral_rooms import MEMBER_ROOM_LABEL
    from zof_neutral.server.session_orchestration import _shared_with_editors

    noted = conversations.get_labels(conversation.id, (OTHERS_WROTE_LABEL,)).get(
        OTHERS_WROTE_LABEL
    )
    if noted is not None:
        return noted != "0"
    if MEMBER_ROOM_LABEL in conversation.labels:
        return True  # From before this was noted: its messages all carry its owner's name.
    if not _shared_with_editors(
        conversation.root_conversation_id, owner, permissions
    ) and not project_shares_input(owner, conversation):
        return False
    others = _others_in_history(conversations, conversation.id, owner)
    if not conversations.replace_label_if(
        conversation.id, OTHERS_WROTE_LABEL, expected=None, value="1" if others else "0"
    ):
        return True  # Someone wrote while this was reading.
    return others


def _others_in_history(conversations: ConversationStore, session_id: str, owner: str) -> bool:
    after: str | None = None
    for _ in range(_HISTORY_PAGES):
        page = conversations.list_items(
            session_id, after=after, order="desc", type="message", limit=1000
        )
        if any(item.created_by not in (None, owner) for item in page.data):
            return True
        if not page.has_more or not page.data:
            return False
        after = page.data[-1].id
    return True


def _others_wrote(
    conversations: ConversationStore,
    permissions: PermissionStore,
    conversation: Conversation,
    owner: str,
) -> bool:
    """Whether anyone but *owner* ever wrote in the session or in one that started it."""
    return any(
        session_owner_id(conversations, permissions, session) != owner
        or _others_wrote_here(conversations, permissions, session, owner)
        for session in _lineage(conversations, conversation)
    )


def note_others(
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    conversation: Conversation,
    writer: str | None,
) -> bool:
    """Record words that reach a running turn, and say whether *writer* isn't the owner.

    A sub-agent's result reaches its parent, so the sessions above it are marked too.
    """
    if (
        permissions is None
        or writer is None
        or writer == session_owner_id(conversations, permissions, conversation)
    ):
        return False
    current: Conversation | None = conversation
    while current is not None:
        conversations.set_labels(current.id, {OTHERS_WROTE_LABEL: "1"})
        _append(conversations, current.id, _Entry(uuid4().hex, True, writer))
        parent = current.parent_conversation_id
        current = conversations.get_conversation(parent) if parent else None
    return True


def record_turn_input(
    conversations: ConversationStore, conversation: Conversation, turn_input: TurnInput | None
) -> str | None:
    """Record an input before it is sent on; its id for the runner, or ``None`` when only the
    owner has ever written here. Raises rather than send on an input it couldn't record."""
    from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

    if turn_input is None or turn_input.permissions is None:
        return None
    permissions, writer = turn_input.permissions, turn_input.writer
    owner = session_owner_id(conversations, permissions, conversation)
    if writer is not None and writer != owner:
        conversations.set_labels(conversation.id, {OTHERS_WROTE_LABEL: "1"})
        parent = conversation.parent_conversation_id
        if parent and (above := conversations.get_conversation(parent)) is not None:
            note_others(conversations, permissions, above, writer)
    elif owner is None or not _others_wrote(conversations, permissions, conversation, owner):
        return None
    sender = writer if turn_input.person else None
    if sender is None and turn_input.parent_inputs and conversation.parent_conversation_id:
        labels = conversations.get_labels(
            conversation.parent_conversation_id, (TURN_INPUTS_LABEL,)
        )
        sender = _only_sender(_read(labels.get(TURN_INPUTS_LABEL)), turn_input.parent_inputs)
    running = _session_status_from_cache(conversation.id, conversation.live_status) == "running"
    entry = _Entry(uuid4().hex, running, sender or _UNKNOWN)
    _append(conversations, conversation.id, entry)
    return entry.input_id


def _header_inputs(request: Request) -> tuple[str, ...]:
    value = request.headers.get(TURN_INPUTS_HEADER) or ""
    return tuple(part for part in value.split(",") if part)[: _MAX_INPUTS + 1]


async def parent_turn_inputs(
    request: object, conversations: ConversationStore, conversation: Conversation
) -> tuple[str, ...]:
    """The parent turn's inputs on a message its runner sends to a sub-agent."""
    if (
        not isinstance(request, Request)
        or conversation.parent_conversation_id is None
        or not (inputs := _header_inputs(request))
    ):
        return ()
    parent = await asyncio.to_thread(
        conversations.get_conversation, conversation.parent_conversation_id
    )
    return inputs if parent is not None and runner_authorized(request, parent) else ()


def _answers_only(
    conversations: ConversationStore,
    permissions: PermissionStore,
    conversation: Conversation,
    user: str,
    inputs: tuple[str, ...],
) -> bool:
    """Whether nobody but *user* is behind the turn answering *inputs*."""
    if session_owner_id(conversations, permissions, conversation) == user and not _others_wrote(
        conversations, permissions, conversation, user
    ):
        return True
    labels = conversations.get_labels(conversation.id, (TURN_INPUTS_LABEL,))
    return _only_sender(_read(labels.get(TURN_INPUTS_LABEL)), inputs) == user


def _refusal(
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    conversation: Conversation,
    service: McpService,
    user: str,
    inputs: tuple[str, ...],
) -> str | None:
    if permissions is None or (user == RESERVED_USER_LOCAL and local_single_user_enabled()):
        return None  # One person uses this server.
    if _answers_only(conversations, permissions, conversation, user, inputs):
        return None
    name = permissions.display_names([user]).get(user) or user
    return (
        f"{service.title} is connected to {name}'s account, so it runs only on messages {name} "
        f"sends. {name} can send this request as a message of their own."
    )


async def connector_sender_refusal(
    request: Request | None,
    conversations: ConversationStore,
    conversation: Conversation,
    service_id: str | None,
    credential_user: str | None,
    named_inputs: object,
) -> str | None:
    """Why this turn may not use the app's account, or ``None`` when its owner asked for it.

    *named_inputs* are believed only from the session's own runner. A check that fails refuses.
    """
    registry: McpRegistry | None = (
        getattr(request.app.state, "mcp_registry", None) if request is not None else None
    )
    if request is None or registry is None or service_id is None:
        return _UNREADABLE
    try:
        user = registry_user({"run_as": credential_user} if credential_user else None)
        service = await registry.aservice(service_id, user)
        if service.auth == "none" or service.shared_account:
            return None  # No one person's account.
        inputs: tuple[str, ...] = ()
        if (
            isinstance(named_inputs, list)
            and all(isinstance(item, str) for item in named_inputs)
            and runner_authorized(request, conversation)
        ):
            inputs = tuple(named_inputs)
        return await asyncio.to_thread(
            _refusal,
            conversations,
            getattr(request.app.state, "permission_store", None),
            conversation,
            service,
            user,
            inputs,
        )
    except Exception as exc:  # noqa: BLE001 — an app never runs on an unread check
        _logger.warning("App sender check failed: %s", type(exc).__name__)
        return _UNREADABLE


async def require_own_turn(
    request: Request,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    owner: str,
) -> None:
    """Refuse an automation an agent sets up on another person's message: it runs as *owner*."""
    source_id = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if permissions is None or not source_id:
        return

    def allowed() -> bool:
        source = conversations.get_conversation(source_id)
        return source is not None and _answers_only(
            conversations,
            permissions,
            source,
            owner,
            _header_inputs(request) if runner_authorized(request, source) else (),
        )

    if not await asyncio.to_thread(allowed):
        raise ZofNeutralError(
            "An automation runs as the person whose agent this is, so only a message they "
            "send can set one up.",
            code=ErrorCode.FORBIDDEN,
        )
