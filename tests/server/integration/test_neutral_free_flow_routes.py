"""Free Flow in a signed-in room: who may start and stop it, and what people's messages do."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.server.helpers import install_recording_runner
from tests.server.integration.test_mcp_proxy import _shared_advisory_room
from tests.server.integration.test_neutral_room_routes import (
    AGENT_HEADER,
    _messages,
    _room_with_codex,
    _zof_lines,
    message,
)
from tests.server.integration.test_neutral_room_routes import (
    accounts_app as accounts_app,
)
from tests.server.integration.test_neutral_room_routes import (
    collaboration as collaboration,
)
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.server import neutral_free_flow as flow
from zof_neutral.server.auth import LEVEL_READ
from zof_neutral.server.neutral_free_flow import FREE_FLOW_HOLDS, PERSON_ONLY
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

LEILA = "leila@example.test"
GOAL = {"goal": "Add payment retries"}


@pytest.fixture
def running_flow():
    """Mark a room as running Free Flow for the test, as start_free_flow does."""
    rooms: list[str] = []

    def mark(base: str) -> None:
        room = base.rsplit("/", 1)[1]
        flow._stops[room] = asyncio.Event()
        rooms.append(room)

    yield mark
    for room in rooms:
        flow._stops.pop(room, None)


@pytest.fixture
def starts(monkeypatch):
    """Record each Go that reaches start_free_flow, instead of starting agents."""
    calls = []

    async def start(rooms, request, conv, actor, goal):
        calls.append((conv.id, actor, goal))
        return ["Claude Code", "Codex"]

    monkeypatch.setattr("zof_neutral.server.routes.sessions.routes_room.start_free_flow", start)
    return calls


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("add payment retries", id="untagged"),
        pytest.param("@Zof", id="lone-zof"),
        pytest.param("@Zof, is this safe?", id="zof-question"),
        pytest.param("@Claude Code", id="lone-room-agent"),
        pytest.param("@Claude Code, look at the receipts too.", id="room-agent"),
        pytest.param("@Codex, take the UI.", id="tagged-member"),
    ],
)
async def test_during_a_run_a_message_is_held_for_the_agents(
    collaboration, accounts_app, db_uri, monkeypatch, running_flow, text
):
    native_inputs = []

    async def on_native(request):
        native_inputs.append(request)
        return httpx.Response(202, json={"queued": True})

    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, runs = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        running_flow(base)
        async with install_recording_runner(monkeypatch, on_native).client:
            sent = await client.post(f"{base}/events", headers=cookies[LEILA], json=message(text))
            assert sent.status_code == 202, sent.text
        assert (await _zof_lines(client, base, cookies[LEILA], 1))[-1] == FREE_FLOW_HOLDS
        items = (await client.get(f"{base}/items", headers=cookies[LEILA])).json()["data"]
    # Stored for the agents' next turn, and routed to nobody: not the room's agent, its
    # own copy, a member or Zof, so no turn runs outside the run's cap.
    stored = [item for item in items if item.get("role") == "user"]
    assert [block["text"] for item in stored for block in item["content"]] == [text]
    assert runs == []
    assert _messages(native_inputs) == []


async def test_without_a_run_the_same_message_still_routes(
    collaboration, accounts_app, db_uri, monkeypatch
):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, runs = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        async with install_recording_runner(monkeypatch).client:
            sent = await client.post(
                f"{base}/events", headers=cookies[LEILA], json=message("add payment retries")
            )
            assert sent.status_code == 202, sent.text
    assert [turns for turns, _ in runs] == [[("agent", "claude")]]


async def test_go_and_stop_need_a_person_with_edit_access(
    collaboration, accounts_app, db_uri, monkeypatch, starts
):
    reader = "reader@example.test"
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        monkeypatch.setattr(
            "zof_neutral.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
        )
        room, cookies, runner = await _shared_advisory_room(
            client, db_uri, "claude-native", [LEILA, reader]
        )
        cookies["runner"] = runner
        accounts_app.app.state.permission_store.grant(reader, room, LEVEL_READ)
        base = f"/v1/sessions/{room}"
        url = f"{base}/free-flow"
        # An agent's request, with its person's sign-in or a runner's token, never starts
        # or stops a run: an agent can't start Free Flow from inside a run either.
        for headers in ({**cookies[LEILA], **AGENT_HEADER}, cookies["runner"]):
            refused = await client.post(url, headers=headers, json=GOAL)
            assert refused.status_code == 403, refused.text
            stop = await client.delete(url, headers=headers)
            assert stop.status_code == 403, stop.text
        assert PERSON_ONLY in refused.text
        # Reading the room isn't enough.
        assert (await client.post(url, headers=cookies[reader], json=GOAL)).status_code == 403
        assert (await client.delete(url, headers=cookies[reader])).status_code == 403
        assert starts == []

        started = await client.post(url, headers=cookies[LEILA], json=GOAL)
        assert started.status_code == 201, started.text
        assert started.json() == {"state": "running", "agents": ["Claude Code", "Codex"]}
        assert starts == [(room, LEILA, "Add payment retries")]

        flow._stops[room] = asyncio.Event()
        try:
            stopped = await client.delete(url, headers=cookies[LEILA])
            assert stopped.status_code == 204, stopped.text
            assert flow._stops[room].is_set()
        finally:
            flow._stops.pop(room, None)
        missing = await client.delete(url, headers=cookies[LEILA])
        assert missing.status_code == 404


async def test_go_refuses_a_second_run(collaboration, accounts_app, db_uri, monkeypatch):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, _ = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        room = base.rsplit("/", 1)[1]
        flow._stops[room] = asyncio.Event()
        try:
            again = await client.post(f"{base}/free-flow", headers=cookies[LEILA], json=GOAL)
        finally:
            flow._stops.pop(room, None)
    assert again.status_code == 409, again.text
    assert "already running" in again.text


async def test_free_flow_is_off_while_rooms_are_off(accounts_app, db_uri, monkeypatch, starts):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, _ = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        go = await client.post(f"{base}/free-flow", headers=cookies[LEILA], json=GOAL)
        stop = await client.delete(f"{base}/free-flow", headers=cookies[LEILA])
        members = (await client.get(f"{base}/members", headers=cookies[LEILA])).json()
    assert go.status_code == 409 and COLLABORATION_OFF in go.text
    assert stop.status_code == 409
    assert members["free_flow"] is None
    assert starts == []


async def test_members_show_the_run(collaboration, accounts_app, db_uri, monkeypatch):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, _ = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        room = base.rsplit("/", 1)[1]
        SqlAlchemyConversationStore(db_uri).set_labels(
            room, {flow.FREE_FLOW_LABEL: flow.free_flow_label("running", LEILA, 2, 1, "Codex")}
        )
        flow._stops[room] = asyncio.Event()
        try:
            running = (await client.get(f"{base}/members", headers=cookies[LEILA])).json()
        finally:
            flow._stops.pop(room, None)
        # A label left from before a restart reads as stopped.
        after = (await client.get(f"{base}/members", headers=cookies[LEILA])).json()
    assert running["free_flow"] == {"state": "running", "turn": 2, "max": 12, "agent": "Codex"}
    assert after["free_flow"]["state"] == "stopped"
    # Who started it is not shown to the room.
    assert "by" not in running["free_flow"]


@pytest.mark.parametrize("text", ["@Zof", "@Zof, is this safe?", "hi @Zof, what changed?"])
async def test_during_a_run_zof_does_not_answer_outside_the_run(
    collaboration, accounts_app, db_uri, monkeypatch, running_flow, text
):
    # With Zof connected, a question for Zof is answered straight away outside a run.
    answered = []

    async def answer_as_zof(*args, **kwargs):
        answered.append(args)
        return {"queued": False}

    monkeypatch.setattr("zof_neutral.server.zof_speaker.load_settings", lambda: object())
    monkeypatch.setattr("zof_neutral.server.zof_speaker.answer_as_zof", answer_as_zof)
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base, cookies, runs = await _room_with_codex(client, db_uri, monkeypatch, LEILA)
        running_flow(base)
        async with install_recording_runner(monkeypatch).client:
            sent = await client.post(f"{base}/events", headers=cookies[LEILA], json=message(text))
            assert sent.status_code == 202, sent.text
        assert (await _zof_lines(client, base, cookies[LEILA], 1))[-1] == FREE_FLOW_HOLDS
    assert answered == [] and runs == []
