"""The operator YAML example keeps working once workspace connectors share the registry."""

from __future__ import annotations

from unittest.mock import AsyncMock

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
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    SignIn,
)

pytestmark = pytest.mark.asyncio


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
    )


async def test_example_registry_flows_are_unchanged(client, app, monkeypatch):
    registry = app.state.mcp_registry
    assert list(registry.services) == ["tracker"]

    catalog = await client.get("/v1/mcp-registry/services")
    assert catalog.status_code == 200, catalog.text
    [entry] = catalog.json()["data"]
    assert entry["id"] == "tracker"
    assert entry["connect_provider"] == "mcp-tracker"
    assert entry["tools"] == ["whoami", "read_ticket"]
    start = await client.get("/v1/connections/mcp-tracker/connect", follow_redirects=False)
    assert start.status_code == 302
    assert start.headers["location"].startswith("http://localhost:18782/authorize?")

    execute = AsyncMock(
        side_effect=[
            [Tool(name="read_ticket", inputSchema={"type": "object"})],
            CallToolResult(content=[TextContent(type="text", text="Ticket TEST-1: ready")]),
        ]
    )
    monkeypatch.setattr(registry, "execute", execute)
    session_id = (await create_test_session(client, name="registry-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "tracker", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    listed = await client.post(
        "/v1/mcp/tracker",
        headers={"X-Zof-Neutral-Session-Id": session_id},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert [t["name"] for t in listed.json()["result"]["tools"]] == ["read_ticket"]
    called = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=TEST_RUNNER_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": in_runner_turn(
                {"name": "tracker__read_ticket", "arguments": {"ticket_id": "TEST-1"}}
            ),
        },
    )
    assert called.json()["result"]["content"][0]["text"] == "Ticket TEST-1: ready", called.text


async def test_workspace_connector_is_listed_beside_the_example(client, app, db_uri):
    ConnectorStore(db_uri).create(
        Connector(
            id="notes",
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title="Notes",
            url="https://notes.example.com/mcp",
            sign_in=SignIn.API_KEY,
            source=ConnectorSource.CUSTOM,
            template_id=None,
            template_version=None,
            shared_account=False,
            egress_host="notes.example.com",
            created_by="user@example.com",
            created_at=100,
            tools_refreshed_at=100,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        ),
        [ConnectorTool("notes", "search", None, "a" * 64, 100, True, False)],
        [],
        actor="user@example.com",
    )
    catalog = await client.get("/v1/mcp-registry/services")
    assert [e["id"] for e in catalog.json()["data"]] == ["notes", "tracker"]
    notes = catalog.json()["data"][0]
    assert notes["auth"] == "api_key" and notes["connected"] is False
    saved = await client.put(
        "/v1/mcp-registry/services/notes/connection", json={"token": "example-key"}
    )
    assert saved.status_code == 200, saved.text
    catalog = await client.get("/v1/mcp-registry/services")
    assert catalog.json()["data"][0]["connected"] is True
    assert "example-key" not in catalog.text
