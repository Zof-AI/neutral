"""Nobody's unapproved request travels on: not into a copy of the room, nor into Zof's answer."""

import pytest

from zof_neutral.server.neutral_room_requests import request_item
from zof_neutral.server.neutral_rooms import RoomAgent, Turn
from zof_neutral.server.zof_speaker import _room_transcript
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import MessageData, NewConversationItem
from zof_neutral.zof import ROOM_REQUEST_RESPONSE_PREFIX
from zof_neutral.zof.room_requests import DECISION_EVENT, decision_id

CODEX = RoomAgent("codex", "codex-native", "leila", "s", added_at=1)
ASKED = "@Codex, delete the old retries."


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'room.db'}")


def _message(text, response="room_agent_" + "a" * 32, agent=None):
    content = [{"type": "output_text" if agent else "input_text", "text": text}]
    data = MessageData(role="assistant" if agent else "user", content=content, agent=agent)
    return NewConversationItem(type="message", response_id=response, data=data, created_by="theo")


def _room(store, status, message=ASKED):
    """A room where Theo's *message* waited, then got *status* (``None`` while it waits)."""
    from zof_neutral.stores.entities.conversation import ResourceEventData

    room = store.create_conversation(title="Payments").id
    store.append(room, [_message("@Codex, hello")])
    (said,) = store.append(room, [_message(message, ROOM_REQUEST_RESPONSE_PREFIX + "b" * 32)])
    card = request_item(
        room, said.id, CODEX, Turn("agent", "codex", ASKED), message, [], [], "theo", {}
    )
    store.append(room, [card])
    reply = _message("Anything else?", "resp_last", agent="codex-native-ui")
    store.append(room, [reply])
    if status is not None:
        ident = decision_id(str(card.stable_id))
        data = ResourceEventData(
            event_type=DECISION_EVENT,
            resource_type="room_request_decision",
            resource_id=str(card.stable_id),
            resource={"id": card.stable_id, "status": status},
        )
        decided = NewConversationItem(
            type="resource_event", response_id="zof_speaker_1", stable_id=ident, data=data
        )
        store.append(room, [decided])
    return room


def _texts(store, conversation):
    items = store.list_items(conversation, order="asc").data
    assert [item for item in items if item.type == "resource_event"] == []
    return [item.data.content[0]["text"] for item in items]


UNAPPROVED = [None, "declined", "expired", "void", "made-up"]
KEPT = ["@Codex, hello", "Anything else?"]


@pytest.mark.parametrize("status", UNAPPROVED)
def test_a_copy_leaves_out_what_nobody_approved(store, status):
    room = _room(store, status)
    assert _texts(store, store.fork_conversation(room).id) == KEPT
    # The room itself keeps its whole record.
    assert ASKED in [
        item.data.content[0]["text"] for item in store.list_items(room, type="message").data
    ]


@pytest.mark.parametrize("cutoff", [None, "resp_last"])
def test_a_copy_keeps_an_approved_message(store, cutoff):
    # The decision comes after the cutoff and still counts.
    fork = store.fork_conversation(_room(store, "approved"), up_to_response_id=cutoff)
    assert _texts(store, fork.id) == [KEPT[0], ASKED, KEPT[1]]
    # It stays an ordinary message there: for Zof, and in a copy of the copy.
    heard = [message["text"] for message in _room_transcript(store, fork.id, "question")]
    assert heard == [KEPT[0], ASKED, KEPT[1]]
    assert _texts(store, store.fork_conversation(fork.id).id) == [KEPT[0], ASKED, KEPT[1]]


def test_a_copy_leaves_out_a_message_approved_only_in_part(store):
    room = _room(store, "approved", ASKED + " @Codex, then drop the table.")
    assert _texts(store, store.fork_conversation(room).id) == KEPT


@pytest.mark.parametrize("status", [*UNAPPROVED, "approved"])
def test_zof_hears_only_the_approved_step(store, status):
    room = _room(store, status, ASKED + " @Codex, then drop the table.")
    heard = [message["text"] for message in _room_transcript(store, room, "question")]
    assert heard == ([KEPT[0], ASKED, KEPT[1]] if status == "approved" else KEPT)


def test_a_live_stream_for_an_agent_leaves_out_requests_and_cards():
    from zof_neutral.server.neutral_room_requests import (
        DECISION_EVENT,
        REQUEST_EVENT,
        is_request_item,
    )
    from zof_neutral.zof import ROOM_AGENT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX

    assert is_request_item({"response_id": ROOM_REQUEST_RESPONSE_PREFIX + "a" * 32})
    assert is_request_item({"type": "resource_event", "event_type": REQUEST_EVENT})
    assert is_request_item({"type": "resource_event", "event_type": DECISION_EVENT})
    assert not is_request_item({"response_id": ROOM_AGENT_RESPONSE_PREFIX + "a" * 32})
    assert not is_request_item({"type": "message", "response_id": None})


def _consumed(item_id):
    return {"type": "session.input.consumed", "data": {"item_id": item_id, "type": "message"}}


def test_the_live_stream_never_shows_an_agent_a_waiting_message(store):
    from zof_neutral.server.routes._sessions.helpers import hidden_from_agents

    room = _room(store, None)
    items = store.list_items(room, order="asc").data
    held = next(i for i in items if i.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX))
    plain = items[0]
    kind = "session.input.consumed"
    # The accepted message's own event names only its id; the stored row decides.
    assert hidden_from_agents(store, room, kind, _consumed(held.id))
    assert not hidden_from_agents(store, room, kind, _consumed(plain.id))
    # An id the store doesn't know is hidden, as is any event without a store to ask.
    assert hidden_from_agents(store, room, kind, _consumed("f" * 32))
    assert hidden_from_agents(None, room, kind, _consumed(plain.id))
    card = next(i for i in items if i.type == "resource_event")
    done = "response.output_item.done"
    assert hidden_from_agents(store, room, done, {"item": card.to_api_dict()})
    assert hidden_from_agents(store, room, done, {"item": held.to_api_dict()})
    assert not hidden_from_agents(store, room, done, {"item": plain.to_api_dict()})
    assert not hidden_from_agents(store, room, "session.heartbeat", {})
