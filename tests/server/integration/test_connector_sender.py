"""A connected app runs on its owner's account, so only for messages its owner sent.

The server app, the runner app and the MCP server are real; a stub stands in for the agent's
terminal, and the test calls the tool relay as the agent in it would.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.test_comment_relay import _StubResourceRegistry
from tests.server.helpers import create_test_agent, in_runner_turn
from tests.server.integration.test_connector_local_http_server import (
    notes_server as notes_server,
)
from tests.server.integration.test_session_agent_owner import _share_editor
from tests.server.integration.test_session_agent_owner import auth_app as auth_app
from tests.server.integration.test_sessions_attribution import _bind_runner
from zof_neutral.harnesses.claude_native import bridge
from zof_neutral.native.turn_identity import TURN_INPUTS_PARAM
from zof_neutral.runner import create_runner_app
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.runtime import get_conversation_store
from zof_neutral.server.auth import LEVEL_READ
from zof_neutral.server.connector_sender import (
    OTHERS_WROTE_LABEL,
    TURN_INPUTS_LABEL,
    TurnInput,
    note_others,
    record_turn_input,
)
from zof_neutral.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from zof_neutral.server.routes import sessions
from zof_neutral.server.routes.sessions import routes_events

pytestmark = pytest.mark.asyncio

ALICE, BOB = "alice@example.test", "bob@example.test"
REFUSED = (
    f"Notes is connected to {ALICE}'s account, so it runs only on messages {ALICE} sends. "
    f"{ALICE} can send this request as a message of their own."
)
HARNESSES = ["claude-native", "codex-native", "opencode-native"]


@pytest.fixture(autouse=True)
def multi_user(monkeypatch):
    monkeypatch.delenv("ZOF_NEUTRAL_LOCAL_SINGLE_USER", raising=False)
    # Header sign-in has no browser session, so a header stands in for one.
    monkeypatch.setattr(
        routes_events,
        "person_wrote",
        lambda request, _actor, event, _auth: (
            event.type == "message" and request.headers.get("x-test-browser") == "1"
        ),
    )


class _Terminal(_StubResourceRegistry):
    """The agent's terminal: a message starts a numbered turn, or joins the running one."""

    turn, active, background = 0, False, False

    def note_session_turn_started(self, session_id: str) -> None:
        self.turn += not self.active
        self.active = True

    def session_turn_is_active(self, session_id: str) -> bool:
        return self.active

    def session_turn_generation(self, session_id: str) -> int:
        return self.turn if self.active else 0

    def session_has_background_agents(self, session_id: str) -> bool:
        return self.background


class Chat:
    """Alice's chat, on her computer, with her Notes account connected."""

    def __init__(self, client, db_uri, session_id, monkeypatch, tmp_path, harness) -> None:
        self.client, self.id, self.harness = client, session_id, harness
        self.credentials = {"X-Forwarded-Email": ALICE, **_bind_runner(db_uri, session_id)}
        self.terminal = _Terminal(tmp_path)
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        self.executors: list[Any] = []
        self.runner: httpx.AsyncClient | None = None
        self.app: Any = None

    async def start_runner(self) -> None:
        """Start Alice's runner, as a restart also does."""
        real_start = bridge.start_tool_relay

        def capture(**kwargs: Any) -> Any:
            self.executors.append(kwargs["tool_executor"])
            return real_start(**kwargs)

        self.monkeypatch.setattr(bridge, "start_tool_relay", capture)
        self.monkeypatch.setattr(bridge, "post_tools_changed", lambda *_a, **_k: None)
        self.server = httpx.AsyncClient(
            transport=self.client._transport, base_url="http://server", headers=self.credentials
        )
        bridge.prepare_bridge_dir(self.id, workspace=self.tmp_path)
        self.app = create_runner_app(
            resource_registry=self.terminal,
            server_client=self.server,
            process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),
        )
        self.runner = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://runner"
        )
        self.monkeypatch.setattr(
            sessions, "_get_runner_client", AsyncMock(return_value=self.runner)
        )
        self.monkeypatch.setattr(sessions, "_ensure_runner_relay_ready", AsyncMock())
        launched = await self.runner.post(
            f"/v1/sessions/{self.id}/resources/terminals",
            json={"terminal": "claude", "session_key": "main", "bridge_inject_dir": True},
        )
        assert launched.status_code == 200, launched.text

    async def close(self) -> None:
        if self.runner is not None:
            await self.runner.aclose()
            await self.server.aclose()
        shutil.rmtree(bridge.bridge_dir_for_bridge_id(self.id), ignore_errors=True)

    async def send(self, who: str, *, browser: bool = True, end: bool = False, **headers) -> None:
        """*who* sends a message; *end* ends the agent's turn afterwards."""
        response = await self.client.post(
            f"/v1/sessions/{self.id}/events",
            headers={"X-Forwarded-Email": who, "x-test-browser": str(int(browser)), **headers},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "stable_id": uuid.uuid4().hex,
                    "content": [{"type": "input_text", "text": "read my notes"}],
                },
            },
        )
        assert response.is_success, response.text
        async with asyncio.timeout(10):
            while self.app.state.active_turns:
                await asyncio.sleep(0.01)
        if end:
            await self.finish_turn()

    async def finish_turn(self) -> None:
        self.terminal.active = False

    async def use_app(self) -> str | None:
        """The agent calls the app; what it was refused with, or ``None`` when it ran."""
        answer = await self.executors[-1]("notes__read_notes", {})
        text = json.dumps(answer)
        if "is connected to" in text or "couldn't check" in text:
            return answer["error"] if isinstance(answer.get("error"), str) else text
        assert "first" in text, text
        return None


@pytest.fixture
async def make_chat(auth_app, auth_client, db_uri, notes_server, monkeypatch, tmp_path):
    chats: list[Chat] = []

    async def make(harness: str = "claude-native", *, start: bool = True, **service: Any) -> Chat:
        entry = {
            "id": "notes",
            "title": "Notes",
            "url": notes_server[0],
            "auth": "bearer",
            "tools": ["read_notes"],
            **service,
        }
        registry = McpRegistry(McpRegistryConfig(services=[McpService(**entry)]), Mock())
        registry.access_token = AsyncMock(return_value="alices-token")
        auth_app.state.mcp_registry = registry
        agent = await create_test_agent(
            auth_client,
            name="app-owner",
            user=ALICE,
            executor={"type": "zof-neutral", "config": {"harness": harness}},
            include_llm=False,
            sub_agents=[{"name": "worker"}],
        )
        chat = Chat(auth_client, db_uri, agent["_session_id"], monkeypatch, tmp_path, harness)
        chats.append(chat)
        attached = await auth_client.post(
            f"/v1/sessions/{chat.id}/agent/mcp-servers",
            headers={"X-Forwarded-Email": ALICE},
            json={"name": "notes", "transport": "registry"},
        )
        assert attached.status_code == 200, attached.text
        if start:
            await chat.start_runner()
        return chat

    yield make
    for chat in chats:
        await chat.close()


@pytest.fixture
async def shared(make_chat):
    """Alice's chat, open to Bob for editing."""

    async def make(harness: str = "claude-native", **service: Any) -> Chat:
        chat = await make_chat(harness, **service)
        await _share_editor(chat.client, chat.id, ALICE, BOB)
        return chat

    return make


@pytest.mark.parametrize("harness", HARNESSES)
async def test_the_app_runs_only_on_its_owners_messages(shared, harness):
    chat = await shared(harness)
    await chat.send(ALICE, end=False)
    assert await chat.use_app() is None
    await chat.finish_turn()
    await chat.send(BOB)
    assert await chat.use_app() == REFUSED
    await chat.finish_turn()
    await chat.send(ALICE)
    assert await chat.use_app() is None


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("first, second", [(ALICE, BOB), (BOB, ALICE)])
async def test_two_peoples_messages_in_one_turn_refuse(shared, harness, first, second):
    chat = await shared(harness)
    await chat.send(first)
    await chat.send(second)  # a steer, or a message queued behind the running turn
    assert await chat.use_app() == REFUSED
    await chat.finish_turn()
    await chat.send(ALICE)  # the queued one may still run inside this turn
    assert await chat.use_app() == REFUSED
    await chat.finish_turn()
    await chat.send(ALICE)
    assert await chat.use_app() is None


@pytest.mark.parametrize("harness", HARNESSES)
async def test_a_one_person_chat_notices_nothing(make_chat, harness):
    chat = await make_chat(harness)
    for browser in (True, False):
        await chat.send(ALICE, browser=browser, end=True)
        # The agent's own follow-up turn, and a steer from a program.
        chat.terminal.note_session_turn_started(chat.id)
        assert await chat.use_app() is None
        await chat.send(ALICE, browser=browser, end=True)
    chat.app = None
    await chat.start_runner()  # a restarted runner remembers nothing
    assert await chat.use_app() is None
    assert TURN_INPUTS_LABEL not in get_conversation_store().get_conversation(chat.id).labels


async def test_a_guest_who_never_wrote_changes_nothing(shared):
    chat = await shared()
    await chat.send(ALICE, end=True)
    chat.terminal.note_session_turn_started(chat.id)
    assert await chat.use_app() is None


async def test_turns_no_message_started_refuse_after_a_guest_wrote(shared):
    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE, end=True)
    chat.terminal.note_session_turn_started(chat.id)  # the agent woke itself
    assert await chat.use_app() == REFUSED
    await chat.finish_turn()
    await chat.send(ALICE)
    assert await chat.use_app() is None
    await chat.start_runner()  # a restarted runner remembers nothing
    assert await chat.use_app() == REFUSED
    await chat.finish_turn()
    await chat.send(ALICE)
    assert await chat.use_app() is None


async def test_work_a_guest_left_in_the_background_refuses(shared):
    chat = await shared()
    await chat.send(BOB, end=True)
    chat.terminal.background = True
    await chat.send(ALICE)
    assert await chat.use_app() == REFUSED


async def test_the_owners_token_is_not_the_owner(shared):
    """A program or the agent itself can hold Alice's token, so only her browser counts."""
    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE, browser=False)
    assert await chat.use_app() == REFUSED


async def test_what_a_guest_wrote_still_counts_after_they_leave(shared, auth_app):
    chat = await shared()
    await chat.send(BOB)
    assert auth_app.state.permission_store.revoke(BOB, chat.id)
    assert await chat.use_app() == REFUSED


async def _call(
    chat: Chat, inputs: list[str] | None, *, route: str = "session", runner: bool = True, **extra
) -> str | None:
    """Call the app directly, naming *inputs* as a runner would; the refusal, if any."""
    params = in_runner_turn(
        {"name": "notes__read_notes" if route == "session" else "read_notes", "arguments": {}}
    )
    if inputs is not None:
        params[TURN_INPUTS_PARAM] = inputs
    params.update(extra)
    response = await chat.client.post(
        f"/v1/sessions/{chat.id}/mcp" if route == "session" else "/v1/mcp/notes",
        headers={
            **(chat.credentials if runner else {"X-Forwarded-Email": ALICE}),
            "X-Zof-Neutral-Session-Id": chat.id,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return body["error"]["message"] if "error" in body else None


def _inputs(chat: Chat) -> list[tuple[str, int, str]]:
    labels = get_conversation_store().get_conversation(chat.id).labels
    return json.loads(labels[TURN_INPUTS_LABEL])


@pytest.mark.parametrize("route", ["session", "service"])
async def test_the_servers_record_decides_whatever_the_runner_names(shared, route):
    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE, end=True)
    ((bobs, _, _), (alices, _, _)) = _inputs(chat)
    assert await _call(chat, [alices], route=route) is None
    assert await _call(chat, [alices], route=route, runner=False) == REFUSED
    for named in (None, [], [bobs], [alices, bobs], ["made-up"], [alices, "made-up"]):
        assert await _call(chat, named, route=route) == REFUSED
    for named in (ALICE, {alices: 1}, [1], [None]):
        assert await _call(chat, named, route=route) == REFUSED
    # A runner that leaves Bob's later message out changes nothing.
    await chat.send(BOB, end=True)
    assert await _call(chat, [alices], route=route) == REFUSED


async def test_a_message_the_server_saw_join_a_turn_is_never_alone(shared, monkeypatch):
    from zof_neutral.server.routes._sessions import helpers

    chat = await shared()
    await chat.send(BOB)
    monkeypatch.setattr(helpers, "_session_status_from_cache", lambda *_: "running")
    await chat.send(ALICE)
    assert await _call(chat, [_inputs(chat)[-1][0]]) == REFUSED


async def test_an_app_without_one_persons_account_is_unchanged(shared):
    chat = await shared(auth="none")
    await chat.send(BOB)
    assert await chat.use_app() is None


async def test_an_account_shared_with_everyone_is_unchanged(shared, auth_app):
    chat = await shared()
    registry = auth_app.state.mcp_registry
    service = registry.config.services[0].model_copy(update={"shared_account": True})
    registry.aservice = AsyncMock(return_value=service)
    await chat.send(BOB)
    assert await _call(chat, None) != REFUSED


async def test_a_check_that_fails_refuses(shared, monkeypatch):
    from zof_neutral.server import connector_sender

    chat = await shared()
    await chat.send(ALICE)
    monkeypatch.setattr(connector_sender, "_refusal", Mock(side_effect=RuntimeError("down")))
    assert "couldn't check" in (await chat.use_app() or "")


async def test_an_approved_call_is_checked_again(shared, auth_app):
    """A guest's message that joined while the approval card was open still refuses."""
    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE)
    alices = _inputs(chat)[-1][0]
    assert await _call(chat, [alices]) is None
    await chat.send(BOB)
    state = json.dumps({"elicitation_id": "e1", "session_id": chat.id})
    assert await _call(chat, [alices], requestState=state) is not None


@pytest.mark.parametrize("label", [OTHERS_WROTE_LABEL, TURN_INPUTS_LABEL])
async def test_clients_cannot_write_the_record(make_chat, label):
    chat = await make_chat(start=False)
    response = await chat.client.patch(
        f"/v1/sessions/{chat.id}",
        headers={"X-Forwarded-Email": ALICE},
        json={"labels": {label: "0"}},
    )
    assert response.status_code == 400, response.text


# ── Sub-agents, copies, rooms, queues and automations ──


def _child(chat: Chat, title: str = "worker"):
    return get_conversation_store().create_conversation(
        kind="sub_agent",
        title=title,
        parent_conversation_id=chat.id,
        agent_id=get_conversation_store().get_conversation(chat.id).agent_id,
    )


def _record(auth_app, session_id: str, writer: str | None, **source: Any) -> str | None:
    store = get_conversation_store()
    return record_turn_input(
        store,
        store.get_conversation(session_id),
        TurnInput(auth_app.state.permission_store, writer, **source),
    )


def _allowed(auth_app, session_id: str, *inputs: str | None) -> bool:
    from zof_neutral.server.connector_sender import _answers_only

    store = get_conversation_store()
    return _answers_only(
        store,
        auth_app.state.permission_store,
        store.get_conversation(session_id),
        ALICE,
        tuple(i for i in inputs if i),
    )


async def test_a_sub_agent_acts_for_whoever_its_parents_turn_answers(make_chat, auth_app):
    chat = await make_chat(start=False)
    child = _child(chat)
    assert _record(auth_app, child.id, ALICE) is None
    assert _allowed(auth_app, child.id)

    bobs = _record(auth_app, chat.id, BOB, person=True)
    for_bob = _record(auth_app, child.id, ALICE, parent_inputs=(bobs,))
    assert not _allowed(auth_app, child.id, for_bob)
    alices = _record(auth_app, chat.id, ALICE, person=True)
    for_alice = _record(auth_app, child.id, ALICE, parent_inputs=(alices,))
    assert _allowed(auth_app, child.id, for_alice)
    unsure = _record(auth_app, child.id, ALICE)
    assert not _allowed(auth_app, child.id, unsure)


async def test_a_guest_writing_to_a_sub_agent_reaches_its_parent(make_chat, auth_app):
    chat = await make_chat(start=False)
    child = _child(chat)
    assert _allowed(auth_app, chat.id)
    _record(auth_app, child.id, BOB, person=True)
    assert not _allowed(auth_app, chat.id)
    _record(auth_app, chat.id, ALICE, person=True)
    alices = _record(auth_app, chat.id, ALICE, person=True)
    assert _allowed(auth_app, chat.id, alices)


async def test_the_runner_names_the_parents_inputs_to_a_sub_agent(shared, monkeypatch):
    from zof_neutral.runner import tool_dispatch
    from zof_neutral.runner.identity import TURN_INPUTS_HEADER

    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE)
    client = AsyncMock()
    client.post.return_value = httpx.Response(202)
    await tool_dispatch._post_child_message_event(
        client, "child", content=[], created_by=None, parent_id=chat.id
    )
    assert client.post.await_args.kwargs["headers"] == {TURN_INPUTS_HEADER: _inputs(chat)[-1][0]}


async def test_a_copied_chat_starts_its_own_record(shared, auth_app):
    chat = await shared()
    await chat.send(BOB)
    copied = await chat.client.post(
        f"/v1/sessions/{chat.id}/fork", headers={"X-Forwarded-Email": ALICE}, json={}
    )
    assert copied.is_success, copied.text
    copy = copied.json()["id"]
    labels = get_conversation_store().get_conversation(copy).labels
    assert labels[OTHERS_WROTE_LABEL] == "1" and TURN_INPUTS_LABEL not in labels
    assert not _allowed(auth_app, copy, _inputs(chat)[0][0])
    assert _allowed(auth_app, copy, _record(auth_app, copy, ALICE, person=True))


async def test_a_chat_from_before_the_record_is_read_once(shared, auth_app):
    from zof_neutral.entities import NewConversationItem
    from zof_neutral.entities.conversation import MessageData

    chat = await shared()
    get_conversation_store().append(
        chat.id,
        [
            NewConversationItem(
                type="message",
                response_id="old",
                created_by=BOB,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )
    assert not _allowed(auth_app, chat.id)
    assert _allowed(auth_app, chat.id, _record(auth_app, chat.id, ALICE, person=True))


async def test_words_that_join_by_another_way_count(make_chat, auth_app):
    """A goal, an answer to the agent's question, a tool's output or an administrator typing."""
    chat = await make_chat(start=False)
    store, permissions = get_conversation_store(), auth_app.state.permission_store
    assert not note_others(store, permissions, store.get_conversation(chat.id), ALICE)
    assert _allowed(auth_app, chat.id)
    _record(auth_app, chat.id, BOB, person=True)
    alices = _record(auth_app, chat.id, ALICE, person=True)
    assert _allowed(auth_app, chat.id, alices)
    assert note_others(store, permissions, store.get_conversation(chat.id), BOB)
    assert not _allowed(auth_app, chat.id, alices)


async def test_a_queued_message_keeps_who_sent_it(shared, auth_app, monkeypatch):
    """A room's agent runs as the person who added it; its input names who wrote it."""
    from starlette.datastructures import Headers

    from zof_neutral.server.schemas import SessionEventInput
    from zof_neutral.server.startup_inputs import session_inputs

    chat = await shared()
    inputs = session_inputs(auth_app)
    if inputs is None:
        pytest.skip("no input queue in this app")
    for writer, person, allowed in (
        (BOB, True, False),
        (ALICE, False, False),
        (ALICE, True, True),
    ):
        await inputs.enqueue(
            chat.id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "go"}]},
            ),
            user_id=ALICE,
            headers=Headers({}),
            first=False,
            writer=writer,
            person=person,
        )
        await inputs.deliver_pending(auth_app, chat.id)
        assert _inputs(chat)[-1][2] == (writer if person else "")
        assert (await chat.use_app() is None) is allowed
        await chat.finish_turn()


async def test_an_agent_sets_up_no_automation_on_a_guests_message(shared, auth_app):
    from types import SimpleNamespace

    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.runner.identity import TURN_INPUTS_HEADER
    from zof_neutral.server.connector_sender import require_own_turn

    chat = await shared()
    await chat.send(BOB, end=True)
    await chat.send(ALICE)

    async def set_up(named: str) -> None:
        request = SimpleNamespace(
            app=auth_app,
            headers={
                **chat.credentials,
                ORCHESTRATION_SOURCE_HEADER: chat.id,
                TURN_INPUTS_HEADER: named,
            },
        )
        await require_own_turn(
            request, get_conversation_store(), auth_app.state.permission_store, ALICE
        )

    await set_up(_inputs(chat)[-1][0])
    for named in (_inputs(chat)[0][0], ""):
        with pytest.raises(ZofNeutralError, match="runs as the person"):
            await set_up(named)


async def test_a_reader_changes_nothing(make_chat):
    chat = await make_chat()
    await _share_editor(chat.client, chat.id, ALICE, BOB, LEVEL_READ)
    await chat.send(ALICE)
    assert await chat.use_app() is None
