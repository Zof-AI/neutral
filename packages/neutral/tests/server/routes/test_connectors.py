"""Admin catalog API: templates, custom URLs behind a probe, rules, refresh and shared keys."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from mcp.types import Tool, ToolAnnotations

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import SqlConnector, workspace_scope
from zof_neutral.db.utils import get_or_create_engine
from zof_neutral.server import mcp_registry as mcp_registry_module
from zof_neutral.server.mcp_registry import (
    SHARED_ACCOUNT_USER,
    McpRegistry,
    McpRegistryConfig,
    McpService,
    McpUpstreamError,
)
from zof_neutral.server.registry_gateway import connector_tool_policy
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.server.routes.connectors import create_connectors_router
from zof_neutral.server.routes.mcp_registry import create_mcp_registry_router
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.stores.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.tools.connectors.catalog import ConnectorCatalog
from zof_neutral.tools.connectors.egress import EgressBoundary, plain_http_allowed
from zof_neutral.tools.connectors.probe import ProbeResult
from zof_neutral.tools.connectors.templates import ConnectorTemplate
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRisk,
)

ADMIN = "admin@example.com"
MEMBER = "user@example.com"
KEY = "example-connector-key-5d1e"
UPSTREAM_SECRET = "upstream-body-secret-7f3a"

TICKETS = ConnectorTemplate(
    id="tickets",
    version="1.0.0",
    title="Tickets",
    description="Example ticket tracker",
    vendor="Example",
    official_server_docs="https://example.com/docs",
    url="https://mcp.example.com/tickets",
    sign_in=SignIn.NONE,
    tools={"read_ticket": ToolRisk.READ, "close_ticket": ToolRisk.WRITE},
    egress_host="mcp.example.com",
)


def _tool(name: str, *, read_only: bool | None = None, schema: str = "a") -> Tool:
    annotations = None if read_only is None else ToolAnnotations(readOnlyHint=read_only)
    return Tool(
        name=name,
        inputSchema={"type": "object", "properties": {schema: {"type": "string"}}},
        annotations=annotations,
    )


class FakeProber:
    def __init__(self, result: ProbeResult) -> None:
        self.result = result
        self.calls: list[tuple[str, EgressBoundary, str | None]] = []

    async def __call__(self, url: str, boundary: EgressBoundary, **kwargs: Any) -> ProbeResult:
        self.calls.append((url, boundary, kwargs.get("key")))
        return self.result


def listed(*tools: Tool, sign_in: SignIn = SignIn.NONE) -> ProbeResult:
    return ProbeResult(
        transport="streamable_http",
        sign_in=sign_in,
        oauth_metadata_url=None,
        tools=list(tools),
        refusal=None,
        reason=None,
    )


def refused(reason: str, refusal: str = "Probe failed.") -> ProbeResult:
    return ProbeResult(
        transport=None,
        sign_in=SignIn.NONE,
        oauth_metadata_url=None,
        tools=None,
        refusal=refusal,
        reason=reason,
    )


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


class _Permissions:
    def is_admin(self, user_id: str) -> bool:
        return user_id == ADMIN


@pytest.fixture
def registry(db_uri: str) -> McpRegistry:
    tracker = McpService(
        id="tracker", title="Tracker", url="https://ops.example.com/mcp", auth="none", tools=["x"]
    )
    reg = McpRegistry(
        McpRegistryConfig(services=[tracker]),
        CredentialStore(db_uri, _FakeCipher()),
        connectors=ConnectorStore(db_uri),
    )
    reg.catalog = ConnectorCatalog(reg.catalog.store, reg.config, templates={"tickets": TICKETS})
    return reg


@pytest.fixture
def prober() -> FakeProber:
    return FakeProber(listed(_tool("search", read_only=True), _tool("drop")))


@pytest.fixture
def app(registry: McpRegistry, prober: FakeProber) -> FastAPI:
    app = FastAPI()
    app.state.mcp_registry = registry
    auth = _Auth()
    app.include_router(
        create_connectors_router(registry, auth, _Permissions(), prober=prober), prefix="/v1"
    )
    app.include_router(create_mcp_registry_router(registry, auth), prefix="/v1")
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def as_user(user: str) -> dict[str, str]:
    return {"x-test-user": user}


async def create_custom(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    payload = {"url": "https://notes.example.com/mcp", "title": "Notes", **body}
    return await client.post("/v1/connectors", json=payload, headers=as_user(ADMIN))


async def tools_of(client: httpx.AsyncClient, connector_id: str, user: str) -> dict[str, Any]:
    response = await client.get("/v1/connectors", headers=as_user(user))
    assert response.status_code == 200, response.text
    entry = next(c for c in response.json()["data"] if c["id"] == connector_id)
    return {t["name"]: t for t in entry["tools"]}


def assert_refusal(response: httpx.Response, status: int, reason: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"reason", "message"}, body
    assert body["reason"] == reason
    return body


async def test_non_admin_cannot_create_or_set_rule(client: httpx.AsyncClient) -> None:
    created = await create_custom(client)
    assert created.status_code == 201, created.text
    attempts = [
        client.post("/v1/connectors", json={"template_id": "tickets"}, headers=as_user(MEMBER)),
        client.put(
            "/v1/connectors/notes/tools/search/rule",
            json={"rule": "allow"},
            headers=as_user(MEMBER),
        ),
        client.post("/v1/connectors/notes/refresh", headers=as_user(MEMBER)),
        client.put(
            "/v1/connectors/notes/shared-account",
            json={"enabled": False},
            headers=as_user(MEMBER),
        ),
        client.delete("/v1/connectors/notes", headers=as_user(MEMBER)),
        client.get("/v1/connectors/notes/events", headers=as_user(MEMBER)),
    ]
    for attempt in attempts:
        assert_refusal(await attempt, 403, "admin_required")
    anonymous = await client.post("/v1/connectors", json={"template_id": "tickets"})
    assert_refusal(anonymous, 401, "unauthenticated")


async def test_templates_are_listed_for_members(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/connectors/templates", headers=as_user(MEMBER))
    assert response.status_code == 200
    [template] = response.json()["data"]
    assert template["id"] == "tickets"
    assert template["tools"] == [
        {"name": "close_ticket", "title": None, "risk": "write", "default_rule": "block"},
        {"name": "read_ticket", "title": None, "risk": "read", "default_rule": "allow"},
    ]


async def test_retry_template_sign_in_reuses_connector(client: httpx.AsyncClient) -> None:
    import asyncio

    async def add(**extra: str) -> str:
        response = await client.post(
            "/v1/connectors",
            json={"template_id": "tickets", "reuse_existing": True, **extra},
            headers=as_user(ADMIN),
        )
        assert response.status_code == 201
        return response.json()["id"]

    assert await asyncio.gather(add(), add()) == ["tickets", "tickets"]
    assert await add(id="other") == "other"


async def test_create_from_template_applies_defaults(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    response = await client.post(
        "/v1/connectors", json={"template_id": "tickets"}, headers=as_user(ADMIN)
    )
    assert response.status_code == 201, response.text
    assert response.json()["id"] == "tickets"
    assert prober.calls == []
    tools = await tools_of(client, "tickets", MEMBER)
    assert tools["read_ticket"]["workspace_rule"] == "allow"
    assert tools["read_ticket"]["effective_rule"] == "allow"
    assert tools["close_ticket"]["workspace_rule"] == "block"
    assert tools["close_ticket"]["effective_rule"] == "block"
    assert registry.service("tickets", MEMBER).url == "https://mcp.example.com/tickets"
    unknown = await client.post(
        "/v1/connectors", json={"template_id": "nope"}, headers=as_user(ADMIN)
    )
    assert_refusal(unknown, 404, "template_not_found")


async def test_create_custom_url_probes_first_and_stores_normalised_url(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    response = await create_custom(client, url="  https://Notes.Example.COM/mcp  ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["url"] == "https://notes.example.com/mcp"
    assert body["source"] == "custom"
    assert prober.calls == [("https://notes.example.com/mcp", registry.egress, None)]
    tools = await tools_of(client, "notes", ADMIN)
    # Custom servers are untrusted: read tools ask, unannotated tools may destroy.
    assert tools["search"]["workspace_rule"] == "ask"
    assert tools["drop"]["workspace_rule"] == "block"


@pytest.mark.parametrize(
    "url",
    [
        "http://notes.example.com/mcp",
        "https://user:pw@notes.example.com/mcp",
        "https://notes.example.com\\@evil.example.com/mcp",
        "https://notes.example.com/m\ncp",
        "https://notes.example.com/mcp#frag",
        "ftp://notes.example.com/mcp",
        "https:///mcp",
        "https://notes.example.com:99999/mcp",
    ],
)
async def test_custom_url_is_validated_before_any_probe(
    client: httpx.AsyncClient, prober: FakeProber, url: str
) -> None:
    assert_refusal(await create_custom(client, url=url), 400, "invalid_url")
    assert prober.calls == []


async def test_allowlist_boundary_admits_a_plain_http_server_on_this_machine(
    db_uri: str, prober: FakeProber
) -> None:
    # The probe already speaks plain HTTP under an allowlist; the route and catalog must agree.
    reg = McpRegistry(
        McpRegistryConfig(services=[]),
        CredentialStore(db_uri, _FakeCipher()),
        connectors=ConnectorStore(db_uri),
        egress=EgressBoundary(mode="allowlist", allow=["127.0.0.1/32"]),
    )
    app = FastAPI()
    app.state.mcp_registry = reg
    app.include_router(
        create_connectors_router(reg, _Auth(), _Permissions(), prober=prober), prefix="/v1"
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as local:
        response = await create_custom(local, url="http://127.0.0.1:8765/mcp")
        assert response.status_code == 201, response.text
        assert response.json()["url"] == "http://127.0.0.1:8765/mcp"
        assert prober.calls[0][0] == "http://127.0.0.1:8765/mcp"
    service = await reg.alisting_service("notes", ADMIN)
    assert service.url == "http://127.0.0.1:8765/mcp"


async def test_http_connector_is_hidden_once_the_boundary_is_public(db_uri: str) -> None:
    store = ConnectorStore(db_uri)
    now = int(time.time())
    store.create(
        Connector(
            id="notes",
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title="Notes",
            url="http://127.0.0.1:8765/mcp",
            sign_in=SignIn.NONE,
            source=ConnectorSource.CUSTOM,
            template_id=None,
            template_version=None,
            shared_account=False,
            egress_host=None,
            created_by=ADMIN,
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        ),
        [ConnectorTool("notes", "read", ToolRisk.READ, "a" * 64, now, False, False)],
        [RuleRow("notes", "read", "workspace", None, "allow", ADMIN, now)],
        actor=ADMIN,
    )
    loopback = EgressBoundary(mode="allowlist", allow=["127.0.0.1/32"])
    named = EgressBoundary(mode="allowlist", allow=["mcp.example.com"])
    assert ConnectorCatalog(store, None, boundary=loopback).service("notes") is not None
    assert ConnectorCatalog(store, None).service("notes") is None
    # A name entry admits HTTPS to that host only; it never makes plain HTTP acceptable.
    assert plain_http_allowed(named, "http://mcp.example.com/mcp") is False


async def test_allowlisted_host_name_never_admits_plain_http(
    db_uri: str, prober: FakeProber
) -> None:
    reg = McpRegistry(
        McpRegistryConfig(services=[]),
        CredentialStore(db_uri, _FakeCipher()),
        connectors=ConnectorStore(db_uri),
        egress=EgressBoundary(mode="allowlist", allow=["mcp.example.com", "10.0.0.0/8"]),
    )
    app = FastAPI()
    app.state.mcp_registry = reg
    app.include_router(
        create_connectors_router(reg, _Auth(), _Permissions(), prober=prober), prefix="/v1"
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as local:
        refused = await create_custom(local, url="http://mcp.example.com/mcp")
        assert_refusal(refused, 400, "invalid_url")
        assert prober.calls == []
        inside = await create_custom(local, url="http://10.1.2.3:8080/mcp", title="Inside")
        assert inside.status_code == 201, inside.text


async def test_custom_connector_cannot_use_github_sign_in(
    client: httpx.AsyncClient, prober: FakeProber
) -> None:
    assert_refusal(await create_custom(client, sign_in="github"), 400, "github_sign_in_reserved")
    assert prober.calls == []


async def test_create_refuses_reserved_operator_and_invalid_ids(
    client: httpx.AsyncClient,
) -> None:
    for taken in ("tracker", FACTORY_MCP_SERVICE):
        response = await client.post(
            "/v1/connectors",
            json={"template_id": "tickets", "id": taken},
            headers=as_user(ADMIN),
        )
        assert_refusal(response, 400, "connector_id_taken")
    for bad in ("Bad", "a__b", "x" * 41):
        assert_refusal(await create_custom(client, id=bad), 400, "invalid_connector_id")


async def test_invalid_body_gets_a_reason(client: httpx.AsyncClient) -> None:
    for content in (b"{not json", b"[]", b'{"template_id": "tickets", "url": "https://x.com"}'):
        response = await client.post(
            "/v1/connectors",
            content=content,
            headers={**as_user(ADMIN), "content-type": "application/json"},
        )
        assert_refusal(response, 400, "invalid_request")
    bad_rule = await client.put(
        "/v1/connectors/notes/tools/search/rule", json={"rule": "yes"}, headers=as_user(ADMIN)
    )
    assert_refusal(bad_rule, 400, "invalid_request")


async def test_probe_refused_by_egress_returns_400_egress_refused(
    registry: McpRegistry,
) -> None:
    # The real probe: a literal internal address is refused at connect, before any request.
    app = FastAPI()
    app.include_router(create_connectors_router(registry, _Auth(), _Permissions()), prefix="/v1")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        response = await create_custom(c, url="https://10.0.0.5/mcp")
    assert_refusal(response, 400, "egress_refused")
    assert registry.catalog.store is not None and registry.catalog.store.get("notes") is None


async def test_probe_timeout_returns_503_with_retry_after(
    client: httpx.AsyncClient, prober: FakeProber
) -> None:
    prober.result = refused("probe_timeout")
    response = await create_custom(client)
    assert_refusal(response, 503, "probe_timeout")
    assert int(response.headers["Retry-After"]) > 0


@pytest.mark.parametrize(
    ("reason", "status"),
    [("not_mcp", 400), ("key_rejected", 400), ("unreachable", 503), ("https_required", 400)],
)
async def test_probe_failures_map_to_handled_answers(
    client: httpx.AsyncClient, prober: FakeProber, reason: str, status: int
) -> None:
    prober.result = refused(reason, refusal=f"{UPSTREAM_SECRET} {KEY}")
    response = await create_custom(client, key=KEY)
    body = assert_refusal(response, status, reason)
    assert UPSTREAM_SECRET not in response.text and KEY not in response.text
    assert body["message"]


async def test_oauth_server_is_created_without_tools_until_sign_in(
    client: httpx.AsyncClient, prober: FakeProber
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.OAUTH,
        oauth_metadata_url="https://auth.example.com/.well-known/oauth-protected-resource",
        tools=None,
        refusal=None,
        reason=None,
    )
    response = await create_custom(client)
    assert response.status_code == 201, response.text
    assert response.json()["sign_in"] == "oauth"
    assert response.json()["tools"] == []


async def test_bearer_server_needs_a_key_to_list_tools(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.BEARER,
        oauth_metadata_url=None,
        tools=None,
        refusal=None,
        reason=None,
    )
    assert_refusal(await create_custom(client), 400, "key_required")
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    created = await create_custom(client, key=KEY)
    assert created.status_code == 201, created.text
    assert KEY not in created.text
    assert prober.calls[-1][2] == KEY
    # The key becomes the creating admin's own credential, never a shared one.
    assert registry.store is not None
    own = registry.store.get(ADMIN, "mcp:notes", with_secret=True)
    assert own is not None and own.secret == {"access_token": KEY}
    assert registry.store.get(MEMBER, "mcp:notes") is None


async def test_refresh_marks_new_tools_and_resets_changed_schema(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber, monkeypatch
) -> None:
    prober.result = listed(
        _tool("search", read_only=True, schema="q"),
        _tool("write", read_only=False, schema="body"),
    )
    assert (await create_custom(client)).status_code == 201
    set_rule = await client.put(
        "/v1/connectors/notes/tools/search/rule", json={"rule": "allow"}, headers=as_user(ADMIN)
    )
    assert set_rule.status_code == 200, set_rule.text

    async def relist(service_id, user_id, app_state, *, tool=None, arguments=None, **kw):
        assert kw == {"all_tools": True}
        return [
            _tool("search", read_only=True, schema="query"),
            _tool("archive", read_only=True),
        ]

    monkeypatch.setattr(registry, "execute", relist)
    response = await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json()["new"] == ["archive"]
    assert response.json()["changed"] == ["search"]
    assert response.json()["removed"] == ["write"]

    tools = await tools_of(client, "notes", ADMIN)
    assert set(tools) == {"search", "archive"}
    assert tools["search"]["needs_review"] is True
    assert tools["search"]["workspace_rule"] == "ask"
    assert tools["archive"]["needs_review"] is True
    assert tools["archive"]["workspace_rule"] == "ask"
    reviewed = await client.put(
        "/v1/connectors/notes/tools/search/rule", json={"rule": "allow"}, headers=as_user(ADMIN)
    )
    assert reviewed.status_code == 200
    assert (await tools_of(client, "notes", ADMIN))["search"]["needs_review"] is False
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    assert "connector.tools_refreshed" in [e["kind"] for e in events.json()["data"]]


async def test_refresh_failures_are_handled_without_echo(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch
) -> None:
    assert (await create_custom(client)).status_code == 201
    failures: list[tuple[Exception, int, str]] = [
        (McpUpstreamError("MCP request timed out.", kind="timeout"), 503, "upstream_timeout"),
        (McpUpstreamError("refused", kind="egress"), 400, "egress_refused"),
        (McpUpstreamError("401", kind="http", status_code=401), 400, "upstream_auth_failed"),
        (McpUpstreamError("boom", kind="http", status_code=502), 503, "upstream_unavailable"),
        (ConnectionError("Connect this MCP account in Settings > MCP"), 400, "not_connected"),
        (RuntimeError(f"{UPSTREAM_SECRET} {KEY}"), 503, "upstream_unavailable"),
    ]
    for exc, status, reason in failures:

        async def fail(*args: Any, _exc: Exception = exc, **kwargs: Any) -> Any:
            raise _exc

        monkeypatch.setattr(registry, "execute", fail)
        response = await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN))
        assert_refusal(response, status, reason)
        assert UPSTREAM_SECRET not in response.text and KEY not in response.text
        if status == 503:
            assert int(response.headers["Retry-After"]) > 0
    store = registry.catalog.store
    assert store is not None
    connector = store.get("notes")
    assert connector is not None and connector.last_error_kind is not None


async def test_member_rule_cannot_loosen(client: httpx.AsyncClient) -> None:
    assert (await create_custom(client)).status_code == 201
    loosen = await client.put(
        "/v1/connectors/notes/tools/search/my-rule",
        json={"rule": "allow"},
        headers=as_user(MEMBER),
    )
    assert_refusal(loosen, 400, "rule_would_loosen")
    tighten = await client.put(
        "/v1/connectors/notes/tools/search/my-rule",
        json={"rule": "block"},
        headers=as_user(MEMBER),
    )
    assert tighten.status_code == 200, tighten.text
    member = await tools_of(client, "notes", MEMBER)
    assert member["search"]["my_rule"] == "block"
    assert member["search"]["effective_rule"] == "block"
    admin = await tools_of(client, "notes", ADMIN)
    assert admin["search"]["effective_rule"] == "ask"
    missing = await client.put(
        "/v1/connectors/notes/tools/nope/my-rule", json={"rule": "block"}, headers=as_user(MEMBER)
    )
    assert_refusal(missing, 404, "tool_not_found")


async def test_every_change_writes_event_in_same_transaction(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch
) -> None:
    assert (await create_custom(client)).status_code == 201
    store = registry.catalog.store
    assert store is not None

    def broken_event(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("event insert failed")

    monkeypatch.setattr(ConnectorStore, "_event", broken_event)
    rule = await client.put(
        "/v1/connectors/notes/tools/search/rule", json={"rule": "allow"}, headers=as_user(ADMIN)
    )
    assert_refusal(rule, 503, "store_unavailable")
    assert "Retry-After" in rule.headers
    shared = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": False}, headers=as_user(ADMIN)
    )
    assert shared.status_code in (400, 503)
    disabled = await client.delete("/v1/connectors/notes", headers=as_user(ADMIN))
    assert_refusal(disabled, 503, "store_unavailable")
    monkeypatch.undo()

    rules = {r.tool: r.rule for r in store.rules("notes", None)}
    assert rules["search"] == "ask"
    connector = store.get("notes")
    assert connector is not None and connector.disabled is False


async def test_changes_apply_without_restart(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    assert (await create_custom(client)).status_code == 201
    service = registry.service("notes", MEMBER)
    for rule in ("allow", "block", "ask"):
        response = await client.put(
            "/v1/connectors/notes/tools/search/rule", json={"rule": rule}, headers=as_user(ADMIN)
        )
        assert response.status_code == 200
        policy = await connector_tool_policy(
            registry,
            service,
            MEMBER,
            now=int(time.time()),
            untrusted_in_turn=False,
            for_outside_agent=False,
        )
        assert policy("search").rule.value == rule


async def test_unreadable_connector_row_never_500s(
    client: httpx.AsyncClient, registry: McpRegistry, db_uri: str
) -> None:
    assert (await create_custom(client)).status_code == 201
    assert (
        await client.post(
            "/v1/connectors", json={"template_id": "tickets"}, headers=as_user(ADMIN)
        )
    ).status_code == 201
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(sa.update(SqlConnector).where(SqlConnector.id == "notes").values(sign_in=99))

    listing = await client.get("/v1/connectors", headers=as_user(MEMBER))
    assert listing.status_code == 200, listing.text
    entries = {c["id"]: c for c in listing.json()["data"]}
    assert entries["notes"] == {
        "id": "notes",
        "unreadable": True,
        "reason": "connector_unreadable",
        "message": entries["notes"]["message"],
    }
    assert entries["tickets"]["tools"]
    rule = await client.put(
        "/v1/connectors/notes/tools/search/rule", json={"rule": "allow"}, headers=as_user(ADMIN)
    )
    assert_refusal(rule, 409, "connector_unreadable")
    refresh = await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN))
    assert_refusal(refresh, 409, "connector_unreadable")
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    assert events.status_code == 200
    # Disabling is always possible: it only removes access.
    disabled = await client.delete("/v1/connectors/notes", headers=as_user(ADMIN))
    assert disabled.status_code == 200, disabled.text
    catalog = await client.get("/v1/mcp-registry/services", headers=as_user(MEMBER))
    assert catalog.status_code == 200


async def test_disable_revokes_credentials_and_reused_ids_start_clean(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    assert registry.store is not None
    # A credential left behind under a free id must never bind to a new connector.
    registry.store.upsert(MEMBER, "mcp:notes", secret={"access_token": "old"}, metadata={})
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert (await create_custom(client, key=KEY)).status_code == 201
    assert registry.store.get(MEMBER, "mcp:notes") is None
    registry.store.upsert(MEMBER, "mcp:notes", secret={"access_token": "mine"}, metadata={})

    response = await client.delete("/v1/connectors/notes", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert registry.store.get(MEMBER, "mcp:notes") is None
    assert registry.store.get(ADMIN, "mcp:notes") is None
    with pytest.raises(ConnectionError):
        registry.service("notes", MEMBER)
    again = await client.delete("/v1/connectors/notes", headers=as_user(ADMIN))
    assert again.status_code == 200

    recreated = await create_custom(client, key=KEY)
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == "notes-2"
    service = registry.service("notes-2", MEMBER)
    assert registry.connected(service, MEMBER, None) is False
    explicit = await create_custom(client, key=KEY, id="notes")
    assert_refusal(explicit, 409, "connector_exists")
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    assert [e["kind"] for e in events.json()["data"]][-1] == "connector.disabled"


async def test_listing_shows_the_callers_token_expiry(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    assert registry.store is not None
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert (await create_custom(client, key=KEY)).status_code == 201

    async def expiry_for(user: str) -> object:
        listing = await client.get("/v1/connectors", headers=as_user(user))
        assert listing.status_code == 200, listing.text
        return next(c for c in listing.json()["data"] if c["id"] == "notes")["token_expires_at"]

    registry.store.upsert(
        MEMBER, "mcp:notes", secret={"access_token": "t"}, metadata={"expires_at": 1_900_000_000.5}
    )
    assert await expiry_for(MEMBER) == 1_900_000_000
    # Another user's connection is not the caller's; no expiry means null.
    registry.store.upsert(ADMIN, "mcp:notes", secret={"access_token": "t"}, metadata={})
    assert await expiry_for(ADMIN) is None
    registry.store.upsert(
        ADMIN, "mcp:notes", secret={"access_token": "t"}, metadata={"expires_at": "soon"}
    )
    assert await expiry_for(ADMIN) is None

    # A shared-account connector reads the shared connection, never the caller's own row.
    enabled = await client.put(
        "/v1/connectors/notes/shared-account",
        json={"enabled": True, "key": "shared-key-value-3"},
        headers=as_user(ADMIN),
    )
    assert enabled.status_code == 200, enabled.text
    assert await expiry_for(MEMBER) is None
    registry.store.upsert(
        SHARED_ACCOUNT_USER,
        "mcp:notes#shared",
        secret={"access_token": "s"},
        metadata={"expires_at": 1_800_000_000},
    )
    assert await expiry_for(MEMBER) == 1_800_000_000


async def test_shared_account_key_is_write_only(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert (await create_custom(client, key=KEY)).status_code == 201
    no_key = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": True}, headers=as_user(ADMIN)
    )
    assert_refusal(no_key, 400, "key_required")
    enabled = await client.put(
        "/v1/connectors/notes/shared-account",
        json={"enabled": True, "key": "shared-key-value-2"},
        headers=as_user(ADMIN),
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["shared_account"] is True
    assert "every member" in enabled.json()["warning"].lower()
    assert "shared-key-value-2" not in enabled.text
    listing = await client.get("/v1/connectors", headers=as_user(MEMBER))
    assert "shared-key-value-2" not in listing.text
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    assert "shared-key-value-2" not in events.text

    service = registry.service("notes", MEMBER)
    assert service.shared_account is True
    assert registry.connected(service, MEMBER, None) is True
    assert await registry.token(service, MEMBER, None) == "shared-key-value-2"

    off = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": False}, headers=as_user(ADMIN)
    )
    assert off.status_code == 200 and off.json()["shared_account"] is False
    service = registry.service("notes", MEMBER)
    with pytest.raises(ConnectionError):
        await registry.token(service, MEMBER, None)


async def test_shared_account_only_for_key_connectors(
    client: httpx.AsyncClient,
) -> None:
    assert (await create_custom(client)).status_code == 201
    response = await client.put(
        "/v1/connectors/notes/shared-account",
        json={"enabled": True, "key": KEY},
        headers=as_user(ADMIN),
    )
    assert_refusal(response, 400, "shared_account_not_applicable")


async def test_connectors_are_workspace_scoped(client: httpx.AsyncClient) -> None:
    assert (await create_custom(client)).status_code == 201
    with workspace_scope(7):
        for response in (
            await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN)),
            await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN)),
            await client.delete("/v1/connectors/notes", headers=as_user(ADMIN)),
            await client.put(
                "/v1/connectors/notes/tools/search/my-rule",
                json={"rule": "block"},
                headers=as_user(MEMBER),
            ),
        ):
            assert_refusal(response, 404, "connector_not_found")
        listing = await client.get("/v1/connectors", headers=as_user(ADMIN))
        assert listing.json()["data"] == []


async def test_registry_catalog_includes_connector_rules_for_the_caller(
    client: httpx.AsyncClient,
) -> None:
    assert (await create_custom(client)).status_code == 201
    await client.put(
        "/v1/connectors/notes/tools/search/my-rule",
        json={"rule": "block"},
        headers=as_user(MEMBER),
    )
    response = await client.get("/v1/mcp-registry/services", headers=as_user(MEMBER))
    assert response.status_code == 200, response.text
    services = {s["id"]: s for s in response.json()["data"]}
    assert services["notes"]["tool_rules"] == {
        "drop": {"rule": "block", "reason": "Workspace rule: block"},
        "search": {"rule": "block", "reason": "Your rule: block"},
    }
    assert services["tracker"]["tool_rules"] == {
        "x": {"rule": "allow", "reason": "Workspace rule: allow"}
    }
    # Only a connector made from a packaged template names one.
    assert services["notes"]["template_id"] is None
    assert services["tracker"]["template_id"] is None


async def test_several_rules_are_saved_together_or_not_at_all(client: httpx.AsyncClient) -> None:
    assert (await create_custom(client)).status_code == 201
    url = "/v1/connectors/notes/rules"
    body = {"rules": {"search": "ask", "drop": "ask"}}
    assert (await client.put(url, json=body, headers=as_user(MEMBER))).status_code == 403

    async def rules() -> dict[str, str]:
        rows = (await client.get("/v1/connectors", headers=as_user(MEMBER))).json()["data"]
        return {t["name"]: t["workspace_rule"] for t in rows[0]["tools"]}

    before = await rules()
    unknown = {"rules": {"search": "allow", "gone": "allow"}}
    assert_refusal(
        await client.put(url, json=unknown, headers=as_user(ADMIN)), 404, "tool_not_found"
    )
    for bad in ({"rules": {}}, {"rules": {"search": "yes"}}):
        assert_refusal(
            await client.put(url, json=bad, headers=as_user(ADMIN)), 400, "invalid_request"
        )
    assert await rules() == before

    saved = await client.put(url, json=body, headers=as_user(ADMIN))
    assert saved.status_code == 200, saved.text
    assert await rules() == {"search": "ask", "drop": "ask"}


async def test_a_member_can_tighten_several_tools_for_themselves_and_undo_it(
    client: httpx.AsyncClient,
) -> None:
    assert (await create_custom(client)).status_code == 201
    everyone = {"rules": {"search": "allow", "drop": "ask"}}
    await client.put("/v1/connectors/notes/rules", json=everyone, headers=as_user(ADMIN))
    url = "/v1/connectors/notes/my-rules"

    async def effective(user: str) -> dict[str, str]:
        rows = (await client.get("/v1/connectors", headers=as_user(user))).json()["data"]
        return {t["name"]: t["effective_rule"] for t in rows[0]["tools"]}

    loose = {"rules": {"search": "block", "drop": "allow"}}
    assert_refusal(
        await client.put(url, json=loose, headers=as_user(MEMBER)), 400, "rule_would_loosen"
    )
    assert await effective(MEMBER) == everyone["rules"]

    stricter = {"rules": {"search": "block", "drop": "block"}}
    assert (await client.put(url, json=stricter, headers=as_user(MEMBER))).status_code == 200
    assert await effective(MEMBER) == stricter["rules"]
    assert await effective(ADMIN) == everyone["rules"]

    assert (await client.put(url, json=everyone, headers=as_user(MEMBER))).status_code == 200
    assert await effective(MEMBER) == everyone["rules"]


QUERY_SECRET = "vendor-query-secret-48ab"


async def test_url_query_never_leaves_the_credential_store(
    client: httpx.AsyncClient,
    registry: McpRegistry,
    prober: FakeProber,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    prober.result = refused("not_mcp")
    failed = await create_custom(client, url=f"https://notes.example.com/mcp?key={QUERY_SECRET}")
    assert_refusal(failed, 400, "not_mcp")
    assert QUERY_SECRET not in failed.text

    prober.result = listed(_tool("search", read_only=True))
    created = await create_custom(client, url=f"https://notes.example.com/mcp?key={QUERY_SECRET}")
    assert created.status_code == 201, created.text
    assert created.json()["url"] == "https://notes.example.com/mcp"
    assert created.json()["url_query_set"] is True
    # The probe needs the real address; nothing else gets it.
    assert prober.calls[-1][0] == f"https://notes.example.com/mcp?key={QUERY_SECRET}"

    member = await client.get("/v1/connectors", headers=as_user(MEMBER))
    admin = await client.get("/v1/connectors", headers=as_user(ADMIN))
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    catalog = await client.get("/v1/mcp-registry/services", headers=as_user(MEMBER))
    for response in (created, member, admin, events, catalog):
        assert QUERY_SECRET not in response.text
    assert "url_query_set" not in member.json()["data"][0]
    assert admin.json()["data"][0]["url_query_set"] is True
    store = registry.catalog.store
    assert store is not None
    stored = store.get("notes")
    assert stored is not None and stored.url == "https://notes.example.com/mcp"

    called: list[str] = []

    @asynccontextmanager
    async def upstream(url: str, **kwargs: Any) -> AsyncIterator[Any]:
        called.append(url)
        raise RuntimeError("stop before the network")
        yield

    monkeypatch.setattr(mcp_registry_module, "streamable_http_client", upstream)
    with pytest.raises(McpUpstreamError):
        await registry.execute("notes", MEMBER, None)
    assert called == [f"https://notes.example.com/mcp?key={QUERY_SECRET}"]
    assert all(QUERY_SECRET not in record.getMessage() for record in caplog.records)

    assert (await client.delete("/v1/connectors/notes", headers=as_user(ADMIN))).status_code == 200
    assert registry.store is not None
    assert registry.store.list_all(provider="mcp:notes#url-query") == []


async def test_sharing_off_deletes_the_key_before_the_flag(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber, monkeypatch
) -> None:
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert (await create_custom(client, key=KEY)).status_code == 201
    on = await client.put(
        "/v1/connectors/notes/shared-account",
        json={"enabled": True, "key": "shared-key-value-3"},
        headers=as_user(ADMIN),
    )
    assert on.status_code == 200
    assert registry.store is not None

    def broken_delete(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("delete failed")

    monkeypatch.setattr(registry.store, "delete", broken_delete)
    off = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": False}, headers=as_user(ADMIN)
    )
    assert_refusal(off, 503, "store_unavailable")
    assert "nothing was changed" not in off.text
    store = registry.catalog.store
    assert store is not None
    connector = store.get("notes")
    # Still on, with the key it had: nothing half-off that a later enable could revive.
    assert connector is not None and connector.shared_account is True
    monkeypatch.undo()

    off = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": False}, headers=as_user(ADMIN)
    )
    assert off.status_code == 200
    again = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": True}, headers=as_user(ADMIN)
    )
    assert_refusal(again, 400, "key_required")


async def test_losing_create_never_purges_the_winners_credentials(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    raced: list[httpx.Response] = []

    async def racing(url: str, boundary: EgressBoundary, **kwargs: Any) -> ProbeResult:
        # While this create probes, another create takes the same id and saves its key.
        raced.append(await create_custom(client, key="winner-key-value", id="notes"))
        return await prober(url, boundary, **kwargs)

    app = FastAPI()
    app.include_router(
        create_connectors_router(registry, _Auth(), _Permissions(), prober=racing), prefix="/v1"
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as loser:
        late = await create_custom(loser, key="loser-key-value", id="notes")
    assert raced[0].status_code == 201, raced[0].text
    assert_refusal(late, 409, "connector_exists")
    assert registry.store is not None
    kept = registry.store.get(ADMIN, "mcp:notes", with_secret=True)
    assert kept is not None and kept.secret == {"access_token": "winner-key-value"}


async def test_key_save_failure_after_create_says_the_connector_exists(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber, monkeypatch
) -> None:
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert registry.store is not None

    def broken_upsert(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("cipher down")

    monkeypatch.setattr(registry.store, "upsert", broken_upsert)
    response = await create_custom(client, key=KEY)
    body = assert_refusal(response, 503, "connector_key_not_saved")
    assert "was added" in body["message"]
    assert KEY not in response.text


async def test_signed_in_oauth_connector_without_tools_can_be_refreshed(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber, monkeypatch
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.OAUTH,
        oauth_metadata_url="https://auth.example.com/.well-known/oauth-protected-resource",
        tools=None,
        refusal=None,
        reason=None,
    )
    assert (await create_custom(client)).status_code == 201
    listed_as: list[str] = []

    async def relist(service_id, user_id, app_state, *, tool=None, arguments=None, **kw):
        assert kw == {"all_tools": True}
        listed_as.append(user_id)
        return [_tool("search", read_only=True), _tool("drop", read_only=False)]

    monkeypatch.setattr(registry, "execute", relist)
    response = await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json()["new"] == ["drop", "search"]
    assert listed_as == [ADMIN]
    tools = await tools_of(client, "notes", ADMIN)
    assert {n: (t["workspace_rule"], t["needs_review"]) for n, t in tools.items()} == {
        "search": ("ask", True),
        "drop": ("block", True),
    }
    assert registry.service("notes", MEMBER).tools == ["drop", "search"]


async def test_listing_view_of_a_toolless_connector_uses_the_egress_guard(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.OAUTH,
        oauth_metadata_url="https://auth.example.com/.well-known/oauth-protected-resource",
        tools=None,
        refusal=None,
        reason=None,
    )
    assert (await create_custom(client)).status_code == 201
    with pytest.raises(ConnectionError):
        registry.service("notes", MEMBER)
    view = registry.listing_service("notes", MEMBER)
    assert view.tools == []
    assert registry._transport(view) is not None


async def test_member_key_records_the_member_for_refresh(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    assert (await create_custom(client, key=KEY)).status_code == 201
    connected = await client.put(
        "/v1/mcp-registry/services/notes/connection",
        json={"token": "member-key"},
        headers=as_user(MEMBER),
    )
    assert connected.status_code == 200, connected.text
    store = registry.catalog.store
    assert store is not None
    assert store.connected_members("notes") == [MEMBER]
    events = await client.get("/v1/connectors/notes/events", headers=as_user(ADMIN))
    assert "member-key" not in events.text


def test_operator_services_still_need_a_tool() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="at least one tool"):
        McpService(id="ops", title="Ops", url="https://ops.example.com/mcp", tools=[])


async def test_manual_refresh_racing_another_refresh_does_not_write_twice(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch
) -> None:
    assert (await create_custom(client)).status_code == 201
    store = registry.catalog.store
    assert store is not None

    async def relist(service_id, user_id, app_state, *, tool=None, arguments=None, **kw):
        # Another replica's refresh lands while this request is listing.
        seen = store.get("notes")
        assert seen is not None
        store.apply_refresh(
            "notes",
            lambda current, existing: (existing, [], {"listed": len(existing)}),
            at=int(time.time()) + 5,
            actor="system",
            seen_refreshed_at=seen.tools_refreshed_at,
        )
        return [_tool("archive", read_only=True)]

    monkeypatch.setattr(registry, "execute", relist)
    response = await client.post("/v1/connectors/notes/refresh", headers=as_user(ADMIN))
    assert_refusal(response, 409, "refresh_conflict")
    assert "archive" not in await tools_of(client, "notes", ADMIN)
    kinds = [e["kind"] for e in store.events("notes", 50)]
    assert kinds.count("connector.tools_refreshed") == 1


async def check(client: httpx.AsyncClient, user: str = ADMIN, **body: Any) -> httpx.Response:
    payload = {"url": "https://notes.example.com/mcp", **body}
    return await client.post("/v1/connectors/check", json=payload, headers=as_user(user))


def assert_nothing_stored(registry: McpRegistry) -> None:
    store = registry.catalog.store
    assert store is not None and registry.store is not None
    assert store.list_readable() == ([], [])
    assert registry.store.list_all() == []


async def test_check_reports_what_add_would_find_and_saves_nothing(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    edit = Tool(
        name="edit",
        title="Edit a note",
        inputSchema={"type": "object"},
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    )
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.NONE,
        oauth_metadata_url=None,
        tools=[_tool("search", read_only=True), _tool("drop"), edit],
        refusal=None,
        reason=None,
        server_name="Notes server",
    )
    response = await check(client, url="  https://Notes.Example.COM/mcp  ")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "url": "https://notes.example.com/mcp",
        "transport": "streamable_http",
        "sign_in": "none",
        "server_name": "Notes server",
        "tool_count": 3,
        "tools": [
            {"name": "drop", "title": None, "risk": "destructive", "default_rule": "block"},
            {"name": "edit", "title": "Edit a note", "risk": "write", "default_rule": "block"},
            {"name": "search", "title": None, "risk": "read", "default_rule": "ask"},
        ],
    }
    assert prober.calls == [("https://notes.example.com/mcp", registry.egress, None)]
    assert_nothing_stored(registry)


async def test_check_with_a_key_never_stores_or_echoes_it(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.BEARER,
        oauth_metadata_url=None,
        tools=None,
        refusal=None,
        reason=None,
    )
    assert_refusal(await check(client), 400, "key_required")
    prober.result = listed(_tool("search", read_only=True), sign_in=SignIn.BEARER)
    response = await check(client, url="https://notes.example.com/mcp?token=abc", key=KEY)
    assert response.status_code == 200, response.text
    assert KEY not in response.text and "abc" not in response.text
    assert response.json()["sign_in"] == "bearer"
    assert prober.calls[-1][2] == KEY
    assert_nothing_stored(registry)


async def test_check_of_an_oauth_server_lists_no_tools_yet(
    client: httpx.AsyncClient, prober: FakeProber
) -> None:
    prober.result = ProbeResult(
        transport="streamable_http",
        sign_in=SignIn.OAUTH,
        oauth_metadata_url="https://auth.example.com/.well-known/oauth-protected-resource",
        tools=None,
        refusal=None,
        reason=None,
    )
    response = await check(client)
    assert response.status_code == 200, response.text
    assert response.json()["sign_in"] == "oauth"
    assert response.json()["tools"] == [] and response.json()["tool_count"] == 0


async def test_check_refuses_an_invalid_url_before_any_probe(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    assert_refusal(await check(client, url="http://notes.example.com/mcp"), 400, "invalid_url")
    assert_refusal(await check(client, title="Notes"), 400, "invalid_request")
    assert prober.calls == []
    assert_nothing_stored(registry)


async def test_check_refused_by_egress_returns_400(registry: McpRegistry) -> None:
    app = FastAPI()
    app.include_router(create_connectors_router(registry, _Auth(), _Permissions()), prefix="/v1")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        response = await check(c, url="https://10.0.0.5/mcp")
    assert_refusal(response, 400, "egress_refused")
    assert_nothing_stored(registry)


async def test_check_unreachable_is_503_with_retry_after(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    prober.result = refused("unreachable", refusal=f"{UPSTREAM_SECRET}")
    response = await check(client)
    assert_refusal(response, 503, "unreachable")
    assert int(response.headers["Retry-After"]) > 0
    assert UPSTREAM_SECRET not in response.text
    assert_nothing_stored(registry)


async def test_check_unexpected_failure_is_a_check_answer_not_a_save_one(
    client: httpx.AsyncClient,
    registry: McpRegistry,
    prober: FakeProber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(self: FakeProber, url: str, boundary: EgressBoundary, **kwargs: Any) -> Any:
        raise RuntimeError(UPSTREAM_SECRET)

    monkeypatch.setattr(FakeProber, "__call__", broken)
    body = assert_refusal(await check(client), 503, "check_failed")
    assert "saved" not in body["message"]
    assert UPSTREAM_SECRET not in body["message"]
    assert_nothing_stored(registry)


async def test_check_is_for_admins_only(
    client: httpx.AsyncClient, registry: McpRegistry, prober: FakeProber
) -> None:
    assert_refusal(await check(client, user=MEMBER), 403, "admin_required")
    unsigned = await client.post("/v1/connectors/check", json={"url": "https://x.example.com"})
    assert_refusal(unsigned, 401, "unauthenticated")
    assert prober.calls == []
    assert_nothing_stored(registry)
