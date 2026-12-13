"""Workspace connectors reach OpenCode, Pi and Qwen through the zof-neutral relay, no model."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.types import CallToolResult, TextContent, Tool

from tests.harness_bench.mcp_tools import TARGET_ZOF_NEUTRAL_MCP_TOOL
from tests.server.conftest import (  # noqa: F401 — server fixtures this module reuses
    _app_client,
    _first_party_origin_on_asgi,
    _reset_elicitation_state,
    mock_llm,
    runtime_init,
)
from tests.server.helpers import create_test_session
from tests.server.test_credential_store import _FakeCipher
from zof_neutral.harnesses.claude_native.bridge import (
    _MCP_SERVER_NAME,
    _TOOL_RELAY_FILE,
    _normalize_relay_tool_specs,
    _write_json_file,
)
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

ADMIN = "admin@example.com"
UPSTREAM = ["read", "drop"]


@pytest.fixture
def app(runtime_init, db_uri, tmp_path, monkeypatch, request):  # noqa: F811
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
    )


@pytest.fixture
async def client(app, mock_llm, tmp_path):  # noqa: F811
    async with _app_client(app, mock_llm, tmp_path) as c:
        yield c


@pytest.fixture
def upstream(app, monkeypatch) -> list[tuple[str, str]]:
    """The remote MCP server: lists ``read`` and ``drop`` and records every call."""
    calls: list[tuple[str, str]] = []

    async def execute(service_id, user_id, app_state, *, tool=None, arguments=None, **_: Any):
        if tool is None:
            return [
                Tool(name=name, description=f"{name} notes", inputSchema={"type": "object"})
                for name in UPSTREAM
            ]
        calls.append((service_id, tool))
        return CallToolResult(content=[TextContent(type="text", text=f"{tool} ran")])

    monkeypatch.setattr(app.state.mcp_registry, "execute", execute)
    return calls


def _add_example(db_uri: str) -> None:
    now = int(time.time())
    ConnectorStore(db_uri).create(
        Connector(
            id="example",
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title="Example",
            url="https://mcp.example.com/mcp",
            sign_in=SignIn.NONE,
            source=ConnectorSource.CUSTOM,
            template_id=None,
            template_version=None,
            shared_account=False,
            egress_host="mcp.example.com",
            created_by=ADMIN,
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=now,
            last_error_kind=None,
            disabled=False,
        ),
        [
            ConnectorTool("example", "read", ToolRisk.READ, "a" * 64, now, False, False),
            ConnectorTool("example", "drop", ToolRisk.DESTRUCTIVE, "b" * 64, now, False, False),
        ],
        [
            RuleRow("example", "read", "workspace", None, "allow", ADMIN, now),
            RuleRow("example", "drop", "workspace", None, "block", ADMIN, now),
        ],
        actor=ADMIN,
    )


async def _room_tools(client: httpx.AsyncClient, monkeypatch) -> tuple[str, list[dict[str, Any]]]:
    """A room with the registry-selected connector, and the tool list its turns advertise."""
    from zof_neutral.server.routes import sessions as sessions_mod

    session_id = (await create_test_session(client, name="relay-room"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "example", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text

    def runner_response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"schemas": []}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_response), base_url="http://runner.test"
    ) as runner:
        monkeypatch.setattr(sessions_mod, "_get_runner_client", AsyncMock(return_value=runner))
        listed = await client.post(
            f"/v1/sessions/{session_id}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert listed.status_code == 200, listed.text
    tools = listed.json()["result"]["tools"]
    # The relay advertises flat schemas, as the runner's turn hands them over.
    specs = [
        {
            "name": t["name"],
            "description": t.get("description", ""),
            "parameters": t["inputSchema"],
        }
        for t in tools
    ]
    return session_id, specs


async def _relay_tools_list(command: list[str], env: dict[str, str]) -> list[str]:
    """Start the harness's relay entry exactly as written and ask it for its tools over stdio."""
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, **env},
    )
    assert process.stdin is not None and process.stdout is not None
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "relay-check", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    try:
        for message in messages:
            process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()
        async with asyncio.timeout(60):
            while True:
                line = await process.stdout.readline()
                assert line, "relay exited before answering tools/list"
                reply = json.loads(line)
                if reply.get("id") == 2:
                    return [tool["name"] for tool in reply["result"]["tools"]]
    finally:
        process.stdin.close()
        if process.returncode is None:
            process.kill()
        await process.wait()


@pytest.fixture
def bridge_dirs() -> Iterator[Callable[[str], Path]]:
    """Each harness's own bridge dir, as its launch prepares it; removed afterwards."""
    from zof_neutral.harnesses.opencode_native import bridge as opencode
    from zof_neutral.harnesses.pi_native import bridge as pi
    from zof_neutral.harnesses.qwen_native import bridge as qwen

    made: list[Path] = []

    def prepare(harness: str) -> Path:
        bridge_id = f"relay-check-{uuid.uuid4().hex}"
        # Recorded before creating, so a half-made dir is still removed.
        if harness == "opencode":
            made.append(opencode.bridge_dir_for_bridge_id(bridge_id))
            return opencode.prepare_bridge_dir(bridge_id)
        if harness == "pi":
            made.append(pi.bridge_dir_for_session_id(bridge_id))
            return pi.prepare_bridge_dir(bridge_id)
        path = qwen.bridge_dir_for_session_id(bridge_id)
        made.append(path)
        qwen.prepare_bridge_files(path)
        return path

    yield prepare
    for path in made:
        shutil.rmtree(path, ignore_errors=True)


def _advertise(bridge_dir: Path, specs: list[dict[str, Any]]) -> None:
    """What the runner's relay writes for the turn; no relay HTTP server is needed to list."""
    _write_json_file(
        bridge_dir / _TOOL_RELAY_FILE,
        {"url": "http://127.0.0.1:9", "token": "t", "tools": _normalize_relay_tool_specs(specs)},
    )


def _qwen_launch(bridge_dir: Path) -> tuple[list[str], dict[str, str]]:
    from zof_neutral.harnesses.qwen_native.bridge import write_mcp_config

    config = json.loads(write_mcp_config(bridge_dir).read_text())
    entry = config["mcpServers"][_MCP_SERVER_NAME]
    return [entry["command"], *entry["args"]], entry["env"]


def _opencode_launch(bridge_dir: Path) -> tuple[list[str], dict[str, str]]:
    from zof_neutral.harnesses.opencode_native.bridge import write_relay_bridge_config
    from zof_neutral.harnesses.opencode_native.provider import (
        build_opencode_zof_neutral_mcp_server,
    )

    write_relay_bridge_config(bridge_dir)
    entry = build_opencode_zof_neutral_mcp_server(bridge_dir)[_MCP_SERVER_NAME]
    assert entry["type"] == "local"
    return list(entry["command"]), dict(entry["environment"])


async def _pi_reaches(client, session_id: str, specs, bridge_dir: Path, upstream) -> None:
    from zof_neutral.harnesses.pi_native.bridge import write_extension_files

    extension, config = write_extension_files(
        bridge_dir,
        session_id=session_id,
        server_url="http://test",
        conversation_url=f"http://test/c/{session_id}",
        tools=specs,
    )
    advertised = [tool["name"] for tool in json.loads(config.read_text())["tools"]]
    assert "example__read" in advertised and "example__drop" not in advertised
    # Pi registers each tool to round-trip through the server's session MCP proxy.
    assert "/mcp" in extension.read_text()
    called = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "example__read", "arguments": {}},
        },
    )
    assert called.json()["result"]["content"][0]["text"] == "read ran", called.text
    denied = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "example__drop", "arguments": {}},
        },
    )
    assert denied.json()["error"]["message"] == "Workspace rule: block", denied.text
    assert upstream == [("example", "read")]


@pytest.mark.parametrize("harness", ["opencode", "pi", "qwen"])
async def test_connector_reaches_opencode_pi_qwen_through_relay(
    client, db_uri, upstream, monkeypatch, bridge_dirs, harness
):
    _add_example(db_uri)
    session_id, specs = await _room_tools(client, monkeypatch)
    names = [s["name"] for s in specs]
    assert "example__read" in names
    # Blocked tools never reach any harness, so policy is the same for all of them.
    assert "example__drop" not in names
    bridge_dir = bridge_dirs(harness)
    if harness == "pi":
        await _pi_reaches(client, session_id, specs, bridge_dir, upstream)
        return

    command, env = (_opencode_launch if harness == "opencode" else _qwen_launch)(bridge_dir)
    assert "serve-mcp" in command and str(bridge_dir) in command
    _advertise(bridge_dir, [*specs, {"name": TARGET_ZOF_NEUTRAL_MCP_TOOL}])

    relayed = await _relay_tools_list(command, env)

    assert "example__read" in relayed
    assert TARGET_ZOF_NEUTRAL_MCP_TOOL in relayed
    assert "example__drop" not in relayed
    assert upstream == []
