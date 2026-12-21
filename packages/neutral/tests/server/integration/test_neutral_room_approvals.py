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

# Leila added the agent; Theo may write in the room and Rhea may only read it.
LEILA, THEO, RHEA = "leila@example.test", "theo@example.test", "rhea@example.test"
COMMAND = "rm -rf build"


@pytest.fixture(autouse=True)
def _rooms_on(monkeypatch):
    monkeypatch.setenv("ZOF_NEUTRAL_FEATURES", "room_collaboration")
    monkeypatch.setattr("zof_neutral.server.neutral_room_switch.confirm_computer", AsyncMock())
    pending_elicitations.reset_for_tests()
    yield
    pending_elicitations.reset_for_tests()


async def _agent_session(client, cookies):
    """Leila's own session, as the agent she adds to a room runs in."""
    bundle = build_agent_bundle(
        "member", executor={"type": "zof-neutral", "config": {"harness": "codex-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        headers=cookies[LEILA],
        data={"metadata": "{}"},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    created.raise_for_status()
    client.cookies.clear()
    return created.json()["session_id"]


async def _room(client, db_uri, *, listed=True, main_lane=False):
    """A room with an agent session of Leila's that claims it."""
    from zof_neutral.server.auth import LEVEL_READ
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    room, cookies, _ = await _shared_advisory_room(
        client, db_uri, "claude-native", [LEILA, THEO, RHEA]
    )
    SqlAlchemyPermissionStore(db_uri).grant(RHEA, room, LEVEL_READ)
    session = await _agent_session(client, cookies)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "codex"})
    if main_lane and listed:
        store.set_labels(room, {MAIN_LABEL: session})
    elif listed:
        agent = RoomAgent("codex", "codex-native", LEILA, session, added_at=1)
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
            "params": {"mode": "form", "message": "Claude wants to call Bash", "command": COMMAND},
        },
        source="permission_request",
        agent_id=None,
    )
    session_stream.publish(session, event)
    sessions_module._publish_elicitation_request_to_ancestors(store, session, event)


async def _room_prompts(client, room, cookies, who=LEILA):
    shown = await client.get(f"/v1/sessions/{room}", headers=cookies[who])
    assert shown.status_code == 200, shown.text
    if who not in (LEILA, "admin"):
        assert COMMAND not in shown.text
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
        # The card names the room agent that asked, not "a sub-agent".
        assert prompts[0]["params"]["room_agent"]["name"] == (
            "Claude Code" if main_lane else "Codex"
        )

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
        assert prompts[0]["params"]["room_agent"] == {"key": "codex", "name": "Codex"}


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
            # Theo may write in the room, but the agent runs as Leila: he can't approve.
            refused = await client.post(
                answer_url,
                headers=cookies[THEO],
                json={"action": "accept", "request_digest": prompt["params"]["request_digest"]},
            )
            assert refused.status_code in (403, 404), refused.text
            assert pending_elicitations.count_for(session) == 1
            assert len(await _room_prompts(client, room, cookies)) == 1

            # The person who added the agent answers the room's card; it leaves both places.
            answered = await client.post(
                answer_url,
                headers=cookies[LEILA],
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


async def test_people_who_cannot_open_the_agents_session_get_no_request(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, store = await _room(client, db_uri)
        _ask(store, session)
        assert await _room_prompts(client, room, cookies, RHEA) == []
        assert await _room_prompts(client, room, cookies, THEO) == []
        assert len(await _room_prompts(client, room, cookies, "admin")) == 1


async def test_the_live_room_stream_sends_the_request_only_to_those_who_can_open_it(
    accounts_app, db_uri
):
    import asyncio

    from zof_neutral.server.routes.sessions import _stream_live_events

    class Connected:
        async def is_disconnected(self):
            return False

    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, _, store = await _room(client, db_uri)
        state = accounts_app.app.state

        async def watch(viewer):
            stream = _stream_live_events(
                Connected(),  # type: ignore[arg-type]
                room,
                conversation_store=store,
                viewer_id=viewer,
                permission_store=state.permission_store,
            )
            try:
                await asyncio.wait_for(stream.__anext__(), timeout=5)
                yield_point.set()
                await asyncio.wait_for(asked.wait(), timeout=5)
                seen = []
                while not seen or "room.members_changed" not in seen[-1]:
                    seen.append(await asyncio.wait_for(stream.__anext__(), timeout=5))
                return "".join(seen)
            finally:
                await stream.aclose()

        for viewer, shown in ((LEILA, True), (THEO, False), (RHEA, False)):
            pending_elicitations.reset_for_tests()
            yield_point, asked = asyncio.Event(), asyncio.Event()
            watching = asyncio.create_task(watch(viewer))
            await asyncio.wait_for(yield_point.wait(), timeout=5)
            _ask(store, session)
            session_stream.publish(room, {"type": "room.members_changed", "conversation_id": room})
            asked.set()
            text = await watching
            assert (COMMAND in text) is shown, viewer
            assert ("elicit_room_1" in text) is shown, viewer


async def test_who_answered_reaches_only_those_who_may_see_the_request(accounts_app, db_uri):
    import asyncio

    from zof_neutral.server.routes.sessions import _stream_live_events

    approver = "approver.person@example.test"

    class Connected:
        async def is_disconnected(self):
            return False

    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, _, store = await _room(client, db_uri)
        state = accounts_app.app.state

        async def watch(viewer):
            stream = _stream_live_events(
                Connected(),  # type: ignore[arg-type]
                room,
                conversation_store=store,
                viewer_id=viewer,
                permission_store=state.permission_store,
            )
            try:
                await asyncio.wait_for(stream.__anext__(), timeout=5)
                ready.set()
                seen = []
                while not seen or "room.members_changed" not in seen[-1]:
                    seen.append(await asyncio.wait_for(stream.__anext__(), timeout=5))
                return "".join(seen)
            finally:
                await stream.aclose()

        for viewer, shown in ((LEILA, True), (THEO, False), (RHEA, False)):
            pending_elicitations.reset_for_tests()
            _ask(store, session)
            ready = asyncio.Event()
            watching = asyncio.create_task(watch(viewer))
            await asyncio.wait_for(ready.wait(), timeout=5)
            await sessions_module._resolve_elicitation(
                session,
                {"elicitation_id": "elicit_room_1", "action": "accept"},
                None,
                store,
                answered_by=approver,
            )
            session_stream.publish(room, {"type": "room.members_changed", "conversation_id": room})
            text = await watching
            assert "response.elicitation_resolved" in text, viewer
            assert (approver in text) is shown, viewer
            assert "card_session_id" not in text
