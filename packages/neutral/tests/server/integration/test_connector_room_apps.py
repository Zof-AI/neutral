"""Connected apps in a room: the owner's agents follow the room, and prompts name the owner."""

from __future__ import annotations

import time
from typing import Any

import pytest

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
from zof_neutral.stores.mcp_selection import MCP_SELECTION_PREFIX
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
KEY = MCP_SELECTION_PREFIX + "notes"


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
def upstream(app, monkeypatch) -> None:
    from mcp.types import CallToolResult, TextContent, Tool

    async def execute(service_id, user_id, app_state, *, tool=None, arguments=None):
        if tool is None:
            return [Tool(name="search", inputSchema={"type": "object"})]
        return CallToolResult(content=[TextContent(type="text", text=f"{tool} ran")])

    monkeypatch.setattr(app.state.mcp_registry, "execute", execute)


def _add_notes(db_uri: str) -> None:
    now = int(time.time())
    ConnectorStore(db_uri).create(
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
        [ConnectorTool("notes", "search", ToolRisk.READ, "a" * 64, now, False, False)],
        [RuleRow("notes", "search", "workspace", None, "allow", OWNER, now)],
        actor=OWNER,
    )


def _only(perms: SqlAlchemyPermissionStore, session_id: str, grants: dict[str, int]) -> None:
    rows, _cursor = perms.list_for_session(session_id)
    for row in rows:
        perms.revoke(row.user_id, session_id)
    for user, level in grants.items():
        perms.grant(user, session_id, level)


def _as(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


async def _room_with_two_agents(client, db_uri: str) -> tuple[str, str, str]:
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.neutral_rooms import RoomAgent, encode_member, member_label

    room = (await create_test_session(client, name="connector-agent"))["id"]
    mine = (await create_test_session(client, name="connector-agent"))["id"]
    theirs = (await create_test_session(client, name="connector-agent"))["id"]
    perms = SqlAlchemyPermissionStore(db_uri)
    _only(perms, room, {OWNER: LEVEL_OWNER, GUEST: LEVEL_EDIT})
    _only(perms, mine, {OWNER: LEVEL_OWNER})
    _only(perms, theirs, {GUEST: LEVEL_OWNER})
    get_conversation_store().set_labels(
        room,
        {
            member_label("claude"): encode_member(
                RoomAgent("claude", "claude-native", OWNER, mine, added_at=1)
            ),
            member_label("codex"): encode_member(
                RoomAgent("codex", "codex-native", GUEST, theirs, added_at=2)
            ),
        },
    )
    return room, mine, theirs


async def test_the_owners_toggle_reaches_their_own_room_agents_only(client, db_uri):
    from zof_neutral.runtime import get_conversation_store

    _add_notes(db_uri)
    room, mine, theirs = await _room_with_two_agents(client, db_uri)
    store = get_conversation_store()

    on = await client.post(
        f"/v1/sessions/{room}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
        headers=_as(OWNER),
    )
    assert on.status_code == 200, on.text
    assert store.get_conversation(mine).labels.get(KEY) == "1"
    assert KEY not in store.get_conversation(theirs).labels

    off = await client.delete(f"/v1/sessions/{room}/agent/mcp-servers/notes", headers=_as(OWNER))
    assert off.status_code == 204, off.text
    assert store.get_conversation(mine).labels.get(KEY) == "0"
    assert KEY not in store.get_conversation(theirs).labels


async def test_an_editor_cannot_turn_apps_on_for_the_room_or_its_agents(client, db_uri):
    from zof_neutral.runtime import get_conversation_store

    _add_notes(db_uri)
    room, mine, theirs = await _room_with_two_agents(client, db_uri)
    store = get_conversation_store()

    on = await client.post(
        f"/v1/sessions/{room}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
        headers=_as(GUEST),
    )
    assert on.status_code in (403, 404), on.text
    for session in (room, mine, theirs):
        assert KEY not in store.get_conversation(session).labels


async def test_a_shared_chats_app_prompt_names_the_owner(client, db_uri, upstream, monkeypatch):
    from zof_neutral.runtime import session_stream

    _add_notes(db_uri)
    session_id = (await create_test_session(client, name="connector-agent"))["id"]
    attached = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    _only(SqlAlchemyPermissionStore(db_uri), session_id, {OWNER: LEVEL_OWNER, GUEST: LEVEL_EDIT})
    published: list[dict[str, Any]] = []
    real = session_stream.publish

    def record(sid: str, event: dict[str, Any]) -> None:
        published.append(event)
        real(sid, event)

    monkeypatch.setattr(session_stream, "publish", record)
    asked = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=TEST_RUNNER_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": in_runner_turn({"name": "notes__search", "arguments": {"q": "x"}}),
        },
    )
    assert "requestState" in asked.json().get("result", {}), asked.text
    prompts = [e for e in published if e.get("type") == "response.elicitation_request"]
    assert prompts, published
    assert prompts[-1]["params"]["answered_by"] == OWNER


async def test_the_rooms_own_agent_gets_the_toggle_in_its_main_lane(client, db_uri, monkeypatch):
    """The room's default agent replies from its main-lane session, which isn't a member entry."""
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.neutral_rooms import MAIN_LABEL, MEMBER_ROOM_LABEL
    from zof_neutral.server.routes import session_mcp_servers

    reset: list[str] = []

    async def record(session_id, agent_id, runner_router):
        reset.append(session_id)

    monkeypatch.setattr(session_mcp_servers, "_reset_runner_session_agent_cache", record)
    _add_notes(db_uri)
    room, mine, theirs = await _room_with_two_agents(client, db_uri)
    lane = (await create_test_session(client, name="connector-agent"))["id"]
    _only(SqlAlchemyPermissionStore(db_uri), lane, {OWNER: LEVEL_OWNER})
    store = get_conversation_store()
    store.set_labels(room, {MAIN_LABEL: lane})
    store.set_labels(lane, {MEMBER_ROOM_LABEL: room})

    on = await client.post(
        f"/v1/sessions/{room}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
        headers=_as(OWNER),
    )
    assert on.status_code == 200, on.text
    assert store.get_conversation(lane).labels.get(KEY) == "1"
    assert store.get_conversation(mine).labels.get(KEY) == "1"
    assert KEY not in store.get_conversation(theirs).labels
    assert lane in reset and mine in reset and theirs not in reset

    off = await client.delete(f"/v1/sessions/{room}/agent/mcp-servers/notes", headers=_as(OWNER))
    assert off.status_code == 204, off.text
    assert store.get_conversation(lane).labels.get(KEY) == "0"


async def test_a_main_lane_someone_else_owns_is_left_alone(client, db_uri):
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    _add_notes(db_uri)
    room, _mine, _theirs = await _room_with_two_agents(client, db_uri)
    lane = (await create_test_session(client, name="connector-agent"))["id"]
    _only(SqlAlchemyPermissionStore(db_uri), lane, {GUEST: LEVEL_OWNER})
    store = get_conversation_store()
    store.set_labels(room, {MAIN_LABEL: lane})

    on = await client.post(
        f"/v1/sessions/{room}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
        headers=_as(OWNER),
    )
    assert on.status_code == 200, on.text
    assert KEY not in store.get_conversation(lane).labels
