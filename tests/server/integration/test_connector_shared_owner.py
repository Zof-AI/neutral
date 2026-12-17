"""In a chat others can write in, a connected app runs only on the owner's OK."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, TextContent, Tool

from tests.server.helpers import (
    TEST_RUNNER_HEADERS,
    TEST_RUNNER_TOKEN,
    create_test_session,
    in_runner_turn,
)
from tests.server.test_credential_store import _FakeCipher
from zof_neutral.server import mcp_registry
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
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

OWNER = "owner@example.com"
GUEST = "guest@example.com"


@pytest.fixture
def app(runtime_init, db_uri, tmp_path, monkeypatch, request):
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server.app import create_app
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    example = request.config.rootpath / "examples" / "mcp-registry" / "registry.yaml"
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_REGISTRY", str(example))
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
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


@pytest.fixture
def upstream(app, monkeypatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def execute(service_id, user_id, app_state, *, tool=None, arguments=None):
        if tool is None:
            return [
                Tool(name=name, inputSchema={"type": "object"})
                for name in ["search", "write_note"]
            ]
        calls.append((service_id, tool))
        return CallToolResult(content=[TextContent(type="text", text=f"{tool} ran")])

    monkeypatch.setattr(app.state.mcp_registry, "execute", execute)
    return calls


def _add_notes(store: ConnectorStore) -> None:
    now = int(time.time())
    store.create(
        Connector(
            id="notes",
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title="Notes",
            url="https://notes.example.com/mcp",
            sign_in=SignIn.NONE,
            source=ConnectorSource.CUSTOM,
            template_id=None,
            template_version=None,
            shared_account=False,
            egress_host="notes.example.com",
            created_by=OWNER,
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        ),
        [
            ConnectorTool("notes", "search", ToolRisk.READ, "a" * 64, now, False, False),
            ConnectorTool("notes", "write_note", ToolRisk.WRITE, "b" * 64, now, False, False),
        ],
        [
            RuleRow("notes", tool, "workspace", None, "allow", OWNER, now)
            for tool in ("search", "write_note")
        ],
        actor=OWNER,
    )


async def _session_with(client, db_uri: str, *, shared: bool) -> str:
    session_id = (await create_test_session(client, name="connector-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    perms = SqlAlchemyPermissionStore(db_uri)
    # The creating test user also holds a grant; the owner below is the only person here.
    for grant, _cursor in [perms.list_for_session(session_id)]:
        for row in grant:
            perms.revoke(row.user_id, session_id)
    perms.grant(OWNER, session_id, LEVEL_OWNER)
    if shared:
        perms.grant(GUEST, session_id, LEVEL_EDIT)
    return session_id


async def _call(client, session_id: str, name: str, **extra: Any) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=TEST_RUNNER_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": in_runner_turn({"name": name, "arguments": {"q": "x"}, **extra}),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _answer(client, session_id: str, elicitation_id: str, who: str) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        headers={"X-Forwarded-Email": who},
        json={"action": "accept"},
    )


async def test_unshared_chat_runs_an_allowed_app_without_asking(client, db_uri, upstream):
    _add_notes(ConnectorStore(db_uri))
    session_id = await _session_with(client, db_uri, shared=False)
    called = await _call(client, session_id, "notes__search")
    assert called["result"]["content"][0]["text"] == "search ran", called
    assert upstream == [("notes", "search")]


async def test_shared_chat_asks_and_only_the_owner_can_answer(client, db_uri, upstream):
    _add_notes(ConnectorStore(db_uri))
    session_id = await _session_with(client, db_uri, shared=True)
    asked = await _call(client, session_id, "notes__search")
    assert "requestState" in asked.get("result", {}), asked
    assert upstream == []
    elicitation_id = json.loads(asked["result"]["requestState"])["elicitation_id"]

    refused = await _answer(client, session_id, elicitation_id, GUEST)
    assert refused.status_code == 403, refused.text
    assert upstream == []

    accepted = await _answer(client, session_id, elicitation_id, OWNER)
    assert accepted.status_code == 202, accepted.text
    ran = await _call(
        client,
        session_id,
        "notes__search",
        requestState=asked["result"]["requestState"],
        inputResponses={elicitation_id: {"action": "accept"}},
    )
    assert ran["result"]["content"][0]["text"] == "search ran", ran
    assert upstream == [("notes", "search")]


ADMIN = "admin@example.com"


async def test_an_admin_is_not_the_owner_who_answers(client, db_uri, upstream):
    _add_notes(ConnectorStore(db_uri))
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN, is_admin=True)
    session_id = await _session_with(client, db_uri, shared=True)
    asked = await _call(client, session_id, "notes__search")
    elicitation_id = json.loads(asked["result"]["requestState"])["elicitation_id"]
    refused = await _answer(client, session_id, elicitation_id, ADMIN)
    assert refused.status_code == 403, refused.text
    assert upstream == []


async def test_a_message_from_an_admin_makes_the_chat_shared(client, db_uri, upstream):
    _add_notes(ConnectorStore(db_uri))
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN, is_admin=True)
    session_id = await _session_with(client, db_uri, shared=False)
    await client.post(
        f"/v1/sessions/{session_id}/events",
        headers={"X-Forwarded-Email": ADMIN},
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "run it"}]},
        },
    )
    asked = await _call(client, session_id, "notes__search")
    assert "requestState" in asked.get("result", {}), asked
    assert upstream == []


@pytest.mark.parametrize(
    "edit",
    [
        {"labels": {"zof_neutral.codex_native.approval_mode": "approve-for-me"}},
        {"labels": {"ZOF_NEUTRAL.CLAUDE_NATIVE.PERMISSION_MODE": "bypassPermissions"}},
        {"collaboration_mode": "default"},
    ],
)
async def test_only_the_owner_changes_a_mode(client, db_uri, edit):
    _add_notes(ConnectorStore(db_uri))
    session_id = await _session_with(client, db_uri, shared=True)
    answer = await client.patch(
        f"/v1/sessions/{session_id}", headers={"X-Forwarded-Email": GUEST}, json=edit
    )
    assert answer.status_code == 403, answer.text


async def test_only_the_owner_reports_leaving_plan_mode(client, db_uri):
    _add_notes(ConnectorStore(db_uri))
    session_id = await _session_with(client, db_uri, shared=True)
    answer = await client.post(
        f"/v1/sessions/{session_id}/events",
        headers={"X-Forwarded-Email": GUEST},
        json={"type": "external_codex_collaboration_mode_change", "data": {"mode": "default"}},
    )
    assert answer.status_code == 403, answer.text


@pytest.mark.parametrize("key", ["zof_neutral.written_by_others", "ZOF_NEUTRAL.Written_By_Others"])
async def test_the_shared_mark_is_the_servers_alone(client, db_uri, key):
    _add_notes(ConnectorStore(db_uri))
    session_id = await _session_with(client, db_uri, shared=False)
    answer = await client.patch(
        f"/v1/sessions/{session_id}",
        headers={"X-Forwarded-Email": OWNER},
        json={"labels": {key: ""}},
    )
    assert answer.status_code == 400, answer.text


async def test_a_message_from_another_session_makes_the_chat_shared(client, db_uri, upstream):
    _add_notes(ConnectorStore(db_uri))
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN, is_admin=True)
    session_id = await _session_with(client, db_uri, shared=False)
    await client.post(
        f"/v1/sessions/{session_id}/events",
        headers={"X-Forwarded-Email": ADMIN},
        json={
            "type": "session_message",
            "data": {"message": "run it"},
        },
    )
    asked = await _call(client, session_id, "notes__search")
    assert "requestState" in asked.get("result", {}), asked
    assert upstream == []
