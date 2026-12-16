"""A real MCP server on this machine, over plain HTTP, used as a connector under an allowlist."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tests.server.helpers import (
    TEST_RUNNER_HEADERS,
    TEST_RUNNER_TOKEN,
    create_test_session,
    in_runner_turn,
)
from tests.server.test_credential_store import _FakeCipher
from zof_neutral.server import mcp_registry
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRisk,
)

pytestmark = pytest.mark.asyncio

ADMIN = "user@example.com"


@pytest.fixture
def notes_server() -> Iterator[tuple[str, list[str]]]:
    notes: list[str] = ["first"]
    server = FastMCP("notes", host="127.0.0.1")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def read_notes() -> str:
        return ",".join(notes)

    @server.tool()
    def add_note(text: str) -> str:
        notes.append(text)
        return "added"

    @server.tool(annotations=ToolAnnotations(destructiveHint=True))
    def clear_notes() -> str:
        notes.clear()
        return "cleared"

    config = uvicorn.Config(
        server.streamable_http_app(), host="127.0.0.1", port=0, log_level="warning", ws="none"
    )
    http = uvicorn.Server(config)
    thread = threading.Thread(target=http.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not http.started:
        assert time.monotonic() < deadline, "local MCP server did not start"
        time.sleep(0.05)
    port = http.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp", notes
    finally:
        http.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def app(runtime_init, db_uri, tmp_path, monkeypatch):
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server.app import create_app
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    boundary = tmp_path / "egress.yaml"
    boundary.write_text("mode: allowlist\nallow: ['127.0.0.1/32']\n")
    monkeypatch.setenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", str(boundary))
    monkeypatch.delenv("ZOF_NEUTRAL_MCP_REGISTRY", raising=False)
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET", "s" * 32)
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", _FakeCipher)
    return create_app(
        agent_store=get_agent_store(),
        conversation_store=get_conversation_store(),
        agent_cache=get_agent_cache(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        file_store=SqlAlchemyFileStore(db_uri),
        mcp_registry=mcp_registry.build_mcp_registry_from_env(db_uri),
        runner_tunnel_tokens=frozenset({TEST_RUNNER_TOKEN}),
    )


def _add_notes(db_uri: str, url: str) -> None:
    now = int(time.time())
    tools = {"read_notes": ToolRisk.READ, "add_note": ToolRisk.WRITE}
    tools["clear_notes"] = ToolRisk.DESTRUCTIVE
    rules = {"read_notes": "allow", "add_note": "ask", "clear_notes": "block"}
    ConnectorStore(db_uri).create(
        Connector(
            id="notes",
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title="Notes",
            url=url,
            sign_in=SignIn.NONE,
            source=ConnectorSource.CUSTOM,
            template_id=None,
            template_version=None,
            shared_account=False,
            egress_host="127.0.0.1",
            created_by=ADMIN,
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        ),
        [ConnectorTool("notes", t, r, "a" * 64, now, False, False) for t, r in tools.items()],
        [RuleRow("notes", t, "workspace", None, r, ADMIN, now) for t, r in rules.items()],
        actor=ADMIN,
    )


async def _rpc(client, session_id: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=TEST_RUNNER_HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _call(client, session_id: str, name: str, **extra: Any) -> dict[str, Any]:
    params = in_runner_turn({"name": name, "arguments": extra.pop("arguments", {}), **extra})
    return await _rpc(client, session_id, "tools/call", params)


def _text(reply: dict[str, Any]) -> str:
    return reply["result"]["content"][0]["text"]


async def test_allow_ask_block_against_a_real_local_server(client, db_uri, notes_server):
    url, notes = notes_server
    _add_notes(db_uri, url)
    session_id = (await create_test_session(client, name="connector-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text

    listed = await client.post(
        "/v1/mcp/notes",
        headers={"X-Zof-Neutral-Session-Id": session_id},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert [t["name"] for t in listed.json()["result"]["tools"]] == ["read_notes", "add_note"]

    assert _text(await _call(client, session_id, "notes__read_notes")) == "first"

    asked = await _call(client, session_id, "notes__add_note", arguments={"text": "second"})
    state = asked["result"]["requestState"]
    assert notes == ["first"]
    elicitation_id = json.loads(state)["elicitation_id"]
    answered = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert answered.status_code == 202, answered.text
    ran = await _call(
        client,
        session_id,
        "notes__add_note",
        arguments={"text": "second"},
        requestState=state,
        inputResponses={elicitation_id: {"action": "accept"}},
    )
    assert _text(ran) == "added", ran
    await asyncio.sleep(0)
    assert notes == ["first", "second"]

    blocked = await _call(client, session_id, "notes__clear_notes")
    assert "result" not in blocked or blocked["result"].get("isError"), blocked
    assert notes == ["first", "second"]


async def test_turning_an_app_on_in_a_room_reaches_the_owners_own_agents(client, app, db_uri):
    """A room's agents run in their own sessions; the owner's ones follow the room's choice."""
    from zof_neutral.mcp_selection import MCP_SELECTION_PREFIX
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.neutral_rooms import RoomAgent, encode_member, member_label
    from zof_neutral.server.permissions import session_owner_id

    _add_notes(db_uri, "http://127.0.0.1:9/mcp")
    room = (await create_test_session(client, name="connector-agent"))["id"]
    mine = (await create_test_session(client, name="connector-agent"))["id"]
    theirs = (await create_test_session(client, name="connector-agent"))["id"]
    store = get_conversation_store()
    owner = session_owner_id(
        store, getattr(app.state, "permission_store", None), store.get_conversation(room)
    )
    owner = owner or ADMIN
    store.set_labels(
        room,
        {
            member_label("claude"): encode_member(
                RoomAgent("claude", "claude-native", owner, mine, added_at=1)
            ),
            member_label("codex"): encode_member(
                RoomAgent("codex", "codex-native", "someone@example.com", theirs, added_at=2)
            ),
        },
    )
    key = MCP_SELECTION_PREFIX + "notes"

    on = await client.post(
        f"/v1/sessions/{room}/agent/mcp-servers", json={"name": "notes", "transport": "registry"}
    )
    assert on.status_code == 200, on.text
    assert store.get_conversation(mine).labels.get(key) == "1"
    assert key not in store.get_conversation(theirs).labels

    off = await client.delete(f"/v1/sessions/{room}/agent/mcp-servers/notes")
    assert off.status_code == 204, off.text
    assert store.get_conversation(mine).labels.get(key) == "0"
    assert key not in store.get_conversation(theirs).labels


async def test_a_connected_app_prompt_names_the_one_person_who_can_accept_it(
    client, app, db_uri, notes_server, monkeypatch
):
    from zof_neutral.runtime import get_conversation_store, session_stream
    from zof_neutral.server.permissions import session_owner_id

    url, _notes = notes_server
    _add_notes(db_uri, url)
    session_id = (await create_test_session(client, name="connector-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    published: list[dict[str, Any]] = []
    real = session_stream.publish
    monkeypatch.setattr(
        session_stream, "publish", lambda sid, event: (published.append(event), real(sid, event))
    )
    await _call(client, session_id, "notes__add_note", arguments={"text": "second"})
    asks = [e for e in published if e.get("type") == "response.elicitation_request"]
    assert asks, published
    store = get_conversation_store()
    owner = session_owner_id(
        store, getattr(app.state, "permission_store", None), store.get_conversation(session_id)
    )
    assert asks[-1]["params"].get("answered_by") == owner
