"""A room agent's approval request shows in the room, and only its approvers can answer it."""

from unittest.mock import AsyncMock

import httpx
import pytest

from tests.server.helpers import build_agent_bundle, install_recording_runner
from tests.server.integration.test_mcp_proxy import _shared_advisory_room
from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app
from zof_neutral.runtime import pending_elicitations, session_stream
from zof_neutral.server.neutral_rooms import (
    MAIN_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    RoomAgent,
    encode_member,
    member_label,
)
from zof_neutral.server.routes import sessions as sessions_module
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

pytestmark = pytest.mark.asyncio

LEILA = "leila@example.test"


@pytest.fixture(autouse=True)
def _rooms_on(monkeypatch):
    monkeypatch.setenv("ZOF_NEUTRAL_FEATURES", "room_collaboration")
    monkeypatch.setattr("zof_neutral.server.neutral_room_switch.confirm_computer", AsyncMock())
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


async def _agent_session(client, cookies):
    """A session of the room's owner, as one of the room's agents runs in."""
    bundle = build_agent_bundle(
        "member", executor={"type": "zof-neutral", "config": {"harness": "codex-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        headers=cookies["admin"],
        data={"metadata": "{}"},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    created.raise_for_status()
    client.cookies.clear()
    return created.json()["session_id"]


async def _room(client, db_uri, *, listed=True, main_lane=False):
    """A room leila can edit, and an agent session of its owner's that claims the room."""
    room, cookies, _ = await _shared_advisory_room(client, db_uri, "claude-native", [LEILA])
    session = await _agent_session(client, cookies)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "codex"})
    if main_lane and listed:
        store.set_labels(room, {MAIN_LABEL: session})
    elif listed:
        agent = RoomAgent("codex", "codex-native", "admin", session, added_at=1)
        store.set_labels(room, {member_label("codex"): encode_member(agent)})
    return room, session, cookies, store


def _ask(store, session):
    """Park an approval request on the agent's session, as every publisher does."""
    from zof_neutral.server.shown_requests import seal_request

    event = seal_request(
        session,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_room_1",
            "params": {"mode": "form", "message": "Claude wants to call Bash"},
        },
        source="permission_request",
        agent_id=None,
    )
    session_stream.publish(session, event)
    sessions_module._publish_elicitation_request_to_ancestors(store, session, event)


async def _room_prompts(client, room, cookies):
    shown = await client.get(f"/v1/sessions/{room}", headers=cookies[LEILA])
    assert shown.status_code == 200, shown.text
    return shown.json()["pending_elicitations"]


@pytest.mark.parametrize("main_lane", [False, True], ids=["member", "main lane"])
async def test_an_agents_approval_request_shows_in_the_room(accounts_app, db_uri, main_lane):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, store = await _room(client, db_uri, main_lane=main_lane)
        _ask(store, session)

        prompts = await _room_prompts(client, room, cookies)
        assert [(p["elicitation_id"], p["params"]["target_session_id"]) for p in prompts] == [
            ("elicit_room_1", session)
        ]

        # Resolved on the agent's session, it leaves the room too.
        pending_elicitations.resolve(session, "elicit_room_1")
        sessions_module._publish_elicitation_resolved_to_ancestors(store, session, "elicit_room_1")
        assert await _room_prompts(client, room, cookies) == []


async def test_a_room_reload_shows_a_request_its_live_mirror_missed(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, _ = await _room(client, db_uri)
        pending_elicitations.record_publish(
            session,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "elicit_room_1",
                "params": {"mode": "form", "message": "Claude wants to call Bash"},
            },
        )
        prompts = await _room_prompts(client, room, cookies)
        assert [p["params"]["target_session_id"] for p in prompts] == [session]


async def test_a_session_the_room_does_not_list_shows_nothing_there(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, store = await _room(client, db_uri, listed=False)
        _ask(store, session)
        assert await _room_prompts(client, room, cookies) == []
        assert pending_elicitations.count_for(room) == 0


async def test_only_the_agents_approvers_can_answer_from_the_room(
    accounts_app, db_uri, monkeypatch
):
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
    )
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, store = await _room(client, db_uri)
        _ask(store, session)
        (prompt,) = await _room_prompts(client, room, cookies)
        answer_url = (
            f"/v1/sessions/{prompt['params']['target_session_id']}"
            f"/elicitations/{prompt['elicitation_id']}/resolve"
        )
        async with install_recording_runner(monkeypatch).client:
            # Leila may write in the room, but the agent runs as its owner: she can't approve.
            refused = await client.post(
                answer_url,
                headers=cookies[LEILA],
                json={"action": "accept", "request_digest": prompt["params"]["request_digest"]},
            )
            assert refused.status_code in (403, 404), refused.text
            assert pending_elicitations.count_for(session) == 1
            assert len(await _room_prompts(client, room, cookies)) == 1

            # The person who added the agent answers the room's card; it leaves both places.
            answered = await client.post(
                answer_url,
                headers=cookies["admin"],
                json={"action": "accept", "request_digest": prompt["params"]["request_digest"]},
            )
            assert answered.status_code == 202, answered.text
            assert pending_elicitations.count_for(session) == 0
            assert pending_elicitations.count_for(room) == 0
            assert await _room_prompts(client, room, cookies) == []


async def test_a_card_shown_before_the_agent_left_the_room_still_clears(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, _, store = await _room(client, db_uri)
        _ask(store, session)
        store.delete_label(room, member_label("codex"))
        pending_elicitations.resolve(session, "elicit_room_1")
        sessions_module._publish_elicitation_resolved_to_ancestors(store, session, "elicit_room_1")
        assert pending_elicitations.count_for(room) == 0
