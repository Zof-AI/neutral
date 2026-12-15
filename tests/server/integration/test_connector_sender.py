"""A connected app runs on its owner's account, so only for messages its owner sent."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolResult, TextContent, Tool

from tests.server.helpers import create_test_agent, in_runner_turn
from tests.server.integration.test_session_agent_owner import _share_editor
from tests.server.integration.test_session_agent_owner import auth_app as auth_app
from tests.server.integration.test_sessions_attribution import _bind_runner
from zof_neutral.native.turn_identity import TURN_SENDER_PARAM
from zof_neutral.runtime import get_conversation_store
from zof_neutral.server.auth import LEVEL_READ
from zof_neutral.server.connector_sender import OTHERS_WROTE_LABEL, note_writer
from zof_neutral.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService

pytestmark = pytest.mark.asyncio

ALICE, BOB = "alice@example.test", "bob@example.test"
ROUTES = pytest.mark.parametrize("route", ["session", "service"])


@pytest.fixture(autouse=True)
def multi_user(monkeypatch):
    monkeypatch.delenv("ZOF_NEUTRAL_LOCAL_SINGLE_USER", raising=False)


class Chat:
    """Alice's chat, with her Linear-like app on and her computer's runner bound."""

    def __init__(self, client, backend, session_id: str, runner: dict[str, str]) -> None:
        self.client, self.backend, self.id, self.runner = client, backend, session_id, runner

    async def call(
        self, route: str = "session", sender: str | None = None, *, runner: bool = True
    ) -> str | None:
        """Call the app as the runner does; the refusal, or ``None`` when it ran."""
        self.backend.call_tool.reset_mock()
        params: dict[str, Any] = in_runner_turn(
            {"name": "tasks__list" if route == "session" else "list", "arguments": {}}
        )
        if sender is not None:
            params[TURN_SENDER_PARAM] = sender
        response = await self.client.post(
            f"/v1/sessions/{self.id}/mcp" if route == "session" else "/v1/mcp/tasks",
            headers={
                "X-Forwarded-Email": ALICE,
                "X-Zof-Neutral-Session-Id": self.id,
                **(self.runner if runner else {}),
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        if "error" in body:
            self.backend.call_tool.assert_not_awaited()
            return body["error"]["message"]
        assert body["result"]["content"][0]["text"] == "ran", body
        assert self.backend.call_tool.await_args.args[1] == ALICE
        return None


@pytest.fixture
def make_chat(auth_app, auth_client, db_uri):
    async def make(**service: Any) -> Chat:
        auth_app.state.mcp_registry = McpRegistry(
            McpRegistryConfig(
                services=[
                    McpService(
                        **{
                            "id": "tasks",
                            "title": "Tasks",
                            "url": "https://tasks.example.test/mcp",
                            "auth": "bearer",
                            "tools": ["list"],
                            **service,
                        }
                    )
                ]
            ),
            Mock(),
        )
        backend = AsyncMock()
        backend.list_tools.return_value = [Tool(name="list", inputSchema={"type": "object"})]
        backend.call_tool.return_value = CallToolResult(
            content=[TextContent(type="text", text="ran")]
        )
        auth_app.state.mcp_gateway_backend = backend
        agent = await create_test_agent(auth_client, name="app-owner", user=ALICE)
        session_id = agent["_session_id"]
        attached = await auth_client.post(
            f"/v1/sessions/{session_id}/agent/mcp-servers",
            headers={"X-Forwarded-Email": ALICE},
            json={"name": "tasks", "transport": "registry"},
        )
        assert attached.status_code == 200, attached.text
        return Chat(auth_client, backend, session_id, _bind_runner(db_uri, session_id))

    return make


@ROUTES
async def test_a_private_chat_runs_the_app_on_every_turn(make_chat, route):
    chat = await make_chat()
    # Her message, the agent's own follow-up, and a runner too old to name a sender.
    assert await chat.call(route, ALICE) is None
    assert await chat.call(route) is None


@ROUTES
async def test_a_guests_message_never_uses_the_owners_account(make_chat, route):
    chat = await make_chat()
    await _share_editor(chat.client, chat.id, ALICE, BOB)
    refused = await chat.call(route, BOB)
    assert refused == (
        f"Tasks uses {ALICE}'s account, so it runs only on messages {ALICE} sent. "
        f"Ask {ALICE} to send this request."
    )
    assert await chat.call(route, ALICE) is None


@ROUTES
async def test_a_turn_nobody_is_named_for_is_refused_once_others_can_write(make_chat, route):
    """A queued message that joined, the agent's own follow-up, a restart, an old runner."""
    chat = await make_chat()
    await _share_editor(chat.client, chat.id, ALICE, BOB)
    refused = await chat.call(route)
    assert refused is not None and "can't tell" in refused


async def test_only_the_sessions_runner_may_name_the_sender(make_chat):
    chat = await make_chat()
    await _share_editor(chat.client, chat.id, ALICE, BOB)
    # The agent's shell holds Alice's token, but not her runner's.
    refused = await chat.call("session", ALICE, runner=False)
    assert refused is not None and "can't tell" in refused


async def test_a_reader_changes_nothing(make_chat):
    chat = await make_chat()
    await _share_editor(chat.client, chat.id, ALICE, BOB, LEVEL_READ)
    assert await chat.call() is None


async def test_what_a_guest_wrote_still_counts_after_they_leave(make_chat, auth_app):
    chat = await make_chat()
    store, permissions = get_conversation_store(), auth_app.state.permission_store
    await _share_editor(chat.client, chat.id, ALICE, BOB)
    note_writer(store, permissions, store.get_conversation(chat.id), ALICE)
    assert OTHERS_WROTE_LABEL not in store.get_conversation(chat.id).labels
    note_writer(store, permissions, store.get_conversation(chat.id), BOB)
    assert permissions.revoke(BOB, chat.id)
    assert await chat.call() is not None
    assert await chat.call(sender=ALICE) is None


@pytest.mark.parametrize("sender", [None, ALICE, BOB])
async def test_apps_stay_off_in_rooms_and_after_a_hand_off(make_chat, sender):
    """A room agent's turns all run as the person who added it, whoever wrote."""
    from zof_neutral.server.neutral_rooms import MEMBER_ROOM_LABEL

    chat = await make_chat()
    get_conversation_store().set_labels(chat.id, {MEMBER_ROOM_LABEL: "a" * 32})
    refused = await chat.call(sender=sender)
    assert refused is not None and "rooms" in refused


async def test_an_app_without_a_personal_account_is_unchanged(make_chat):
    chat = await make_chat(auth="none")
    await _share_editor(chat.client, chat.id, ALICE, BOB)
    assert await chat.call() is None
    assert await chat.call(sender=BOB) is None


async def test_a_check_that_fails_refuses(make_chat, monkeypatch):
    from zof_neutral.server import connector_sender

    chat = await make_chat()
    monkeypatch.setattr(connector_sender, "_refusal", Mock(side_effect=RuntimeError("down")))
    refused = await chat.call(sender=ALICE)
    assert refused is not None and "couldn't check" in refused


async def test_clients_cannot_set_the_mark(make_chat):
    chat = await make_chat()
    response = await chat.client.patch(
        f"/v1/sessions/{chat.id}",
        headers={"X-Forwarded-Email": ALICE},
        json={"labels": {OTHERS_WROTE_LABEL: "0"}},
    )
    assert response.status_code == 400, response.text
