"""Workspace connector allow / ask / block applies to agent tool calls in rooms."""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from mcp.types import CallToolResult, TextContent, Tool

from tests.server.helpers import create_test_session
from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import SqlConnectorRule
from zof_neutral.db.utils import get_or_create_engine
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

UPSTREAM_TOOLS = {
    "notes": ["search", "write_note", "purge"],
    "tracker": ["whoami", "read_ticket", "admin_delete"],
}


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
    )


@pytest.fixture
def store(db_uri) -> ConnectorStore:
    return ConnectorStore(db_uri)


@pytest.fixture
def upstream(app, monkeypatch) -> list[tuple[str, str]]:
    """Stand in for the remote MCP server and record every tool it is asked to run."""
    calls: list[tuple[str, str]] = []

    async def execute(service_id, user_id, app_state, *, tool=None, arguments=None):
        if tool is None:
            return [
                Tool(name=name, inputSchema={"type": "object"})
                for name in UPSTREAM_TOOLS[service_id]
            ]
        calls.append((service_id, tool))
        return CallToolResult(content=[TextContent(type="text", text=f"{tool} ran")])

    monkeypatch.setattr(app.state.mcp_registry, "execute", execute)
    return calls


def _rule(tool: str, rule: str, *, at: int = 1) -> RuleRow:
    return RuleRow("notes", tool, "workspace", None, rule, "user@example.com", at)


def _add_notes(store: ConnectorStore, rules: dict[str, str]) -> None:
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
            created_by="user@example.com",
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        ),
        [
            ConnectorTool("notes", "search", ToolRisk.READ, "a" * 64, now, False, False),
            ConnectorTool("notes", "write_note", ToolRisk.WRITE, "b" * 64, now, False, False),
            ConnectorTool("notes", "purge", ToolRisk.DESTRUCTIVE, "c" * 64, now, False, False),
        ],
        [_rule(tool, rule) for tool, rule in rules.items()],
        actor="user@example.com",
    )


async def _session_with(client, service: str) -> str:
    session_id = (await create_test_session(client, name="connector-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": service, "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    return session_id


async def _call(client, session_id: str, name: str, **extra: Any) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"q": "x"}, **extra},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _accept(client, session_id: str, name: str, asked: dict[str, Any]) -> dict[str, Any]:
    state = asked["result"]["requestState"]
    elicitation_id = json.loads(state)["elicitation_id"]
    return await _call(
        client,
        session_id,
        name,
        requestState=state,
        inputResponses={elicitation_id: {"action": "accept"}},
    )


async def _runner_turn(session_id: str, response_id: str) -> None:
    """Close any open turn and open a new one through the real relay."""
    import asyncio

    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions.orchestration import _relay_runner_stream_once

    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.completed", "response": {"id": "previous"}},
        {"type": "response.in_progress", "response": {"id": response_id}},
    ]
    await _relay_runner_stream_once(
        session_id,
        _ScriptedRunnerClient(release, events),  # type: ignore[arg-type]
        get_conversation_store(),
    )


def _deny_session(monkeypatch, reason: str = "Operator blocked") -> None:
    from tests.server.routes.test_sessions_mcp_proxy_policy_retry import (
        _engine_factory_expecting_preload,
        _FixedPolicyEngine,
    )
    from zof_neutral.policies.types import PolicyResult
    from zof_neutral.server.routes import sessions as sessions_mod
    from zof_neutral.spec.types import PolicyAction

    engine = _FixedPolicyEngine(PolicyResult(action=PolicyAction.DENY, reason=reason))
    monkeypatch.setattr(
        sessions_mod, "_build_policy_engine_from_spec", _engine_factory_expecting_preload(engine)
    )


async def test_allow_rule_runs_tool(client, store, upstream):
    _add_notes(store, {"search": "allow", "write_note": "block", "purge": "block"})
    session_id = await _session_with(client, "notes")
    called = await _call(client, session_id, "notes__search")
    assert called["result"]["content"][0]["text"] == "search ran", called
    assert upstream == [("notes", "search")]


async def test_ask_rule_returns_input_required_then_runs_after_accept(client, store, upstream):
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    asked = await _call(client, session_id, "notes__write_note")
    assert "requestState" in asked.get("result", {}), asked
    assert upstream == []
    ran = await _accept(client, session_id, "notes__write_note", asked)
    assert ran["result"]["content"][0]["text"] == "write_note ran", ran
    assert upstream == [("notes", "write_note")]


async def test_block_rule_hidden_from_tools_list_and_call_denied(
    client, store, upstream, monkeypatch
):
    from zof_neutral.server.routes import sessions as sessions_mod

    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    listed = await client.post(
        "/v1/mcp/notes",
        headers={"X-Zof-Neutral-Session-Id": session_id},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert [t["name"] for t in listed.json()["result"]["tools"]] == ["search", "write_note"]

    def runner_response(request):
        return httpx.Response(200, json={"result": {"schemas": []}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_response), base_url="http://runner.test"
    ) as runner:
        monkeypatch.setattr(sessions_mod, "_get_runner_client", AsyncMock(return_value=runner))
        proxied = await client.post(
            f"/v1/sessions/{session_id}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert [t["name"] for t in proxied.json()["result"]["tools"]] == [
        "notes__search",
        "notes__write_note",
    ]

    denied = await _call(client, session_id, "notes__purge")
    assert denied["error"]["message"] == "Workspace rule: block", denied
    direct = await client.post(
        "/v1/mcp/notes",
        headers={"X-Zof-Neutral-Session-Id": session_id},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "purge", "arguments": {}},
        },
    )
    assert direct.json()["error"]["message"] == "Workspace rule: block", direct.text
    assert upstream == []


async def test_call_with_no_rule_row_is_denied(client, store, upstream, db_uri):
    _add_notes(store, {"search": "allow", "write_note": "allow", "purge": "allow"})
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(sa.delete(SqlConnectorRule))
    session_id = await _session_with(client, "notes")
    denied = await _call(client, session_id, "notes__search")
    assert denied["error"]["message"] == "No rule for this tool", denied
    assert upstream == []


async def test_session_policy_can_tighten_not_loosen(client, store, upstream, monkeypatch):
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    # Connector block with the default session ALLOW stays denied.
    denied = await _call(client, session_id, "notes__purge")
    assert denied["error"]["message"] == "Workspace rule: block", denied
    # Connector allow with a session DENY is denied by the session.
    _deny_session(monkeypatch)
    tightened = await _call(client, session_id, "notes__search")
    assert "Operator blocked" in tightened["error"]["message"], tightened
    assert upstream == []


async def test_rule_change_applies_on_retry(client, store, upstream):
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    asked = await _call(client, session_id, "notes__write_note")
    assert "requestState" in asked.get("result", {}), asked
    store.set_rule(_rule("write_note", "block", at=int(time.time()) + 10))
    retried = await _accept(client, session_id, "notes__write_note", asked)
    assert retried["error"]["message"] == "Workspace rule: block", retried
    assert upstream == []


async def test_operator_yaml_service_unchanged(client, upstream):
    session_id = await _session_with(client, "tracker")
    listed = await client.post(
        "/v1/mcp/tracker",
        headers={"X-Zof-Neutral-Session-Id": session_id},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert [t["name"] for t in listed.json()["result"]["tools"]] == ["whoami", "read_ticket"]
    for turn, tool in enumerate(("whoami", "read_ticket")):
        # Each call in its own runner turn; a second call in one turn asks (untrusted result).
        await _runner_turn(session_id, f"turn-{turn}")
        called = await _call(client, session_id, f"tracker__{tool}")
        assert called["result"]["content"][0]["text"] == f"{tool} ran", called
    assert upstream == [("tracker", "whoami"), ("tracker", "read_ticket")]


class _CountingEngine:
    """An ALLOW session policy that INCREMENTs a counter, applying it like the real engine."""

    def __init__(self, *, deny: bool = False) -> None:
        self.count = 0
        self.evaluations = 0
        self.deny = deny

    def _updates(self) -> list[Any]:
        from zof_neutral.spec.types import StateUpdate, StateUpdateAction

        return [StateUpdate(key="calls", action=StateUpdateAction.INCREMENT, value=1)]

    async def evaluate(self, ctx: Any, read_only: bool = False) -> Any:
        from zof_neutral.policies.types import PolicyResult
        from zof_neutral.spec.types import Phase, PolicyAction

        if ctx.phase != Phase.TOOL_CALL:
            return PolicyResult(action=PolicyAction.ALLOW)
        self.evaluations += 1
        updates = self._updates()
        if not read_only:
            self.apply_state_updates(updates)
        if self.deny:
            return PolicyResult(
                action=PolicyAction.DENY, reason="Session denies", state_updates=updates
            )
        return PolicyResult(action=PolicyAction.ALLOW, state_updates=updates)

    def apply_label_writes(self, set_labels: dict[str, str]) -> None:
        pass

    def apply_state_updates(self, updates: list[Any], *, approved: bool = False) -> None:
        self.count += sum(u.value for u in updates)


@pytest.mark.parametrize("approval", ["accept", "decline"])
async def test_connector_ask_applies_session_state_once(
    client, store, upstream, monkeypatch, approval
):
    from tests.server.routes.test_sessions_mcp_proxy_policy_retry import (
        _engine_factory_expecting_preload,
    )
    from zof_neutral.server.routes import sessions as sessions_mod

    engine = _CountingEngine()
    monkeypatch.setattr(
        sessions_mod, "_build_policy_engine_from_spec", _engine_factory_expecting_preload(engine)
    )
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    asked = await _call(client, session_id, "notes__write_note")
    assert "requestState" in asked.get("result", {}), asked
    assert engine.count == 0
    state = asked["result"]["requestState"]
    elicitation_id = json.loads(state)["elicitation_id"]
    await _call(
        client,
        session_id,
        "notes__write_note",
        requestState=state,
        inputResponses={elicitation_id: {"action": approval}},
    )
    assert engine.count == (1 if approval == "accept" else 0)
    assert upstream == ([("notes", "write_note")] if approval == "accept" else [])


async def test_unreadable_rules_deny_the_call(client, app, store, upstream, monkeypatch):
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(app.state.mcp_registry.catalog.store, "rules", broken)
    denied = await _call(client, session_id, "notes__search")
    assert denied["error"]["message"] == "Connector policy could not be read", denied
    assert upstream == []


async def test_connector_disabled_during_approval_denies_retry(client, store, upstream):
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    asked = await _call(client, session_id, "notes__write_note")
    assert "requestState" in asked.get("result", {}), asked
    store.disable("notes", actor="user@example.com")
    retried = await _accept(client, session_id, "notes__write_note", asked)
    assert retried["error"]["message"] == "MCP service is unavailable for this user", retried
    assert upstream == []


async def test_decisions_block_without_a_registry_or_service():
    from types import SimpleNamespace

    from zof_neutral.server.mcp_policy_adapter import (
        connector_decision,
        registry_connector_decision,
    )
    from zof_neutral.server.mcp_registry import McpService
    from zof_neutral.tools.connectors.types import ToolRule

    bare = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    service = McpService(
        id="notes", title="Notes", url="https://notes.example.com/mcp", tools=["s"]
    )
    for decision in (
        await connector_decision(
            bare,
            service,
            "s",
            "user@example.com",
            untrusted_in_turn=False,
            for_outside_agent=False,
        ),
        await registry_connector_decision(
            bare, "notes", "s", "user@example.com", untrusted_in_turn=False
        ),
    ):
        assert decision.rule is ToolRule.BLOCK
        assert decision.reason == "MCP gateway is not configured"

    async def lookup_fails(*args: Any) -> Any:
        raise RuntimeError("lookup failed")

    failing = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(mcp_registry=SimpleNamespace(aservice=lookup_fails))
        )
    )
    decision = await registry_connector_decision(
        failing, "notes", "s", "user@example.com", untrusted_in_turn=False
    )
    assert (decision.rule, decision.reason) == (
        ToolRule.BLOCK,
        "Connector policy could not be read",
    )


async def test_connector_ask_with_session_deny_evaluates_once(
    client, store, upstream, monkeypatch
):
    from tests.server.routes.test_sessions_mcp_proxy_policy_retry import (
        _engine_factory_expecting_preload,
    )
    from zof_neutral.server.routes import sessions as sessions_mod

    engine = _CountingEngine(deny=True)
    monkeypatch.setattr(
        sessions_mod, "_build_policy_engine_from_spec", _engine_factory_expecting_preload(engine)
    )
    _add_notes(store, {"search": "allow", "write_note": "ask", "purge": "block"})
    session_id = await _session_with(client, "notes")
    denied = await _call(client, session_id, "notes__write_note")
    assert "Session denies" in denied["error"]["message"], denied
    assert (engine.evaluations, engine.count) == (1, 1)
    assert upstream == []
