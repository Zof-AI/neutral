"""Per-user OAuth sign-in for workspace connectors through one fixed callback."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import jwt
import pytest
from fastapi import FastAPI, Request

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import current_workspace_id, workspace_scope
from zof_neutral.server.auth import RESERVED_USER_LOCAL
from zof_neutral.server.mcp_registry import SHARED_ACCOUNT_USER, McpRegistry, McpRegistryConfig
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.server.routes.connector_oauth import STATE_AUDIENCE
from zof_neutral.server.routes.connectors import create_connectors_router
from zof_neutral.server.routes.mcp_registry import create_mcp_registry_router
from zof_neutral.stores.connector_store import ConnectorNotFoundError, ConnectorStore
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.tools.connectors import oauth_discovery
from zof_neutral.tools.connectors.catalog import ConnectorCatalog
from zof_neutral.tools.connectors.egress import EgressBoundary
from zof_neutral.tools.connectors.templates import ConnectorTemplate, load_templates
from zof_neutral.tools.connectors.types import ToolRisk

ADMIN = "admin@example.com"
MEMBER = "user@example.com"
OTHER = "other@example.com"
PUBLIC_URL = "https://neutral.example.com"
CALLBACK = f"{PUBLIC_URL}/v1/connectors/oauth/callback"
STATE_SECRET = "s" * 40
CLIENT_SECRET = "registered-client-secret-4b7e"
ADMIN_APP_SECRET = "admin-app-secret-9d2c"


def template(template_id: str, host: str, **over: Any) -> ConnectorTemplate:
    return ConnectorTemplate.model_validate(
        {
            "id": template_id,
            "version": "1.0.0",
            "title": template_id.title(),
            "description": "Example",
            "vendor": "Example",
            "official_server_docs": "https://example.com/docs",
            "url": f"https://{host}/mcp",
            "sign_in": "oauth",
            "oauth_scopes": ["read"],
            "tools": {"search": ToolRisk.READ, "create": ToolRisk.WRITE},
            "egress_host": host,
            **over,
        }
    )


NOTES = template("notes", "mcp.example.com")
DESK = template("desk", "desk.example.com", oauth_scopes=[])
KEYED = template("keyed", "keyed.example.com", sign_in="bearer", oauth_scopes=[])


class Upstreams:
    """The vendor's metadata, registration and token endpoints, recorded per request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        for host, auth_host, registers in (
            ("mcp.example.com", "auth.example.com", True),
            ("desk.example.com", "auth.desk.example.com", False),
        ):
            self.routes[("GET", f"https://{host}/.well-known/oauth-protected-resource/mcp")] = (
                self.json(
                    {
                        "resource": f"https://{host}/mcp",
                        "authorization_servers": [f"https://{auth_host}"],
                    }
                )
            )
            metadata = {
                "issuer": f"https://{auth_host}",
                "authorization_endpoint": f"https://{auth_host}/authorize",
                "token_endpoint": f"https://{auth_host}/token",
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["client_secret_post"],
            }
            if registers:
                metadata["registration_endpoint"] = f"https://{auth_host}/register"
                metadata["revocation_endpoint"] = f"https://{auth_host}/revoke"
                self.routes[("POST", f"https://{auth_host}/revoke")] = self.json({})
            self.routes[("GET", f"https://{auth_host}/.well-known/oauth-authorization-server")] = (
                self.json(metadata)
            )
            self.routes[("POST", f"https://{auth_host}/token")] = self.token
        self.routes[("POST", "https://auth.example.com/register")] = self.json(
            {"client_id": "client-1", "client_secret": CLIENT_SECRET}, status=201
        )

    @staticmethod
    def json(body: dict[str, Any], status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
        return lambda _request: httpx.Response(status, json=body)

    @staticmethod
    def token(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        if form.get("grant_type") == "refresh_token":
            return httpx.Response(
                200,
                json={"access_token": "tok-refreshed", "token_type": "Bearer", "expires_in": 3600},
            )
        return httpx.Response(
            200,
            json={
                "access_token": f"tok-{form['code']}",
                "refresh_token": f"refresh-{form['code']}",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    def factory(self, boundary: EgressBoundary, **_: Any) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            route = self.routes.get((request.method, str(request.url)))
            return route(request) if route else httpx.Response(404)

        return httpx.MockTransport(handle)

    def count(self, method: str, url: str) -> int:
        return sum(1 for r in self.requests if r.method == method and str(r.url) == url)


class _Auth:
    """Header identity; a (user, workspace) in ``removed`` is no longer a member there."""

    def __init__(self) -> None:
        self.removed: set[tuple[str, int]] = set()

    def get_user_id(self, request: Request) -> str | None:
        user = request.headers.get("x-test-user")
        if user is not None and (user, current_workspace_id()) in self.removed:
            return None
        return user


class _Permissions:
    def is_admin(self, user_id: str) -> bool:
        return user_id == ADMIN


class _WorkspaceFromHeader:
    """Stands in for the multi-tenant middleware that binds the caller's workspace."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        headers = dict(scope.get("headers") or [])
        with workspace_scope(int(headers.get(b"x-test-workspace", b"0"))):
            await self.app(scope, receive, send)


@pytest.fixture
def upstreams(monkeypatch: pytest.MonkeyPatch) -> Upstreams:
    fake = Upstreams()
    monkeypatch.setattr(oauth_discovery, "guarded_transport", fake.factory)
    return fake


@pytest.fixture
def registry(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> McpRegistry:
    monkeypatch.delenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", raising=False)
    reg = McpRegistry(
        McpRegistryConfig(public_url=PUBLIC_URL, services=[]),
        CredentialStore(db_uri, _FakeCipher()),
        connectors=ConnectorStore(db_uri),
    )
    reg.state_secret = STATE_SECRET
    reg.catalog = ConnectorCatalog(
        reg.catalog.store, reg.config, templates={"notes": NOTES, "desk": DESK, "keyed": KEYED}
    )
    return reg


@pytest.fixture
def auth() -> _Auth:
    return _Auth()


@pytest.fixture
async def client(
    registry: McpRegistry, upstreams: Upstreams, auth: _Auth
) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.state.mcp_registry = registry
    app.include_router(create_connectors_router(registry, auth, _Permissions()), prefix="/v1")
    app.include_router(create_mcp_registry_router(registry, None), prefix="/v1")
    transport = httpx.ASGITransport(app=_WorkspaceFromHeader(app), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://neutral.test") as c:
        yield c


def who(user: str, workspace: int = 0) -> dict[str, str]:
    return {"x-test-user": user, "x-test-workspace": str(workspace)}


async def add(client: httpx.AsyncClient, template_id: str = "notes", workspace: int = 0) -> None:
    response = await client.post(
        "/v1/connectors", json={"template_id": template_id}, headers=who(ADMIN, workspace)
    )
    assert response.status_code == 201, response.text


async def connect(
    client: httpx.AsyncClient,
    user: str = MEMBER,
    workspace: int = 0,
    connector_id: str = "notes",
    **body: Any,
) -> httpx.Response:
    return await client.post(
        f"/v1/connectors/{connector_id}/connect", json=body, headers=who(user, workspace)
    )


def query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def sign_in(
    client: httpx.AsyncClient,
    code: str,
    user: str = MEMBER,
    workspace: int = 0,
    callback_workspace: int | None = None,
    **body: Any,
) -> httpx.Response:
    started = await connect(client, user, workspace, **body)
    assert started.status_code == 200, started.text
    state = query(started.json()["authorize_url"])["state"]
    return await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": code, "state": state},
        headers=who(user, workspace if callback_workspace is None else callback_workspace),
    )


def landed(response: httpx.Response) -> dict[str, str]:
    assert response.status_code == 302, response.text
    return query(response.headers["location"])


def stored(registry: McpRegistry, user: str, provider: str, workspace: int = 0) -> Any:
    assert registry.store is not None
    with workspace_scope(workspace):
        return registry.store.get(user, provider, with_secret=True)


async def test_connector_added_at_runtime_can_connect_without_restart(
    client: httpx.AsyncClient,
) -> None:
    await add(client)
    response = await connect(client)
    assert response.status_code == 200, response.text
    url = response.json()["authorize_url"]
    assert url.startswith("https://auth.example.com/authorize?")
    params = query(url)
    assert params["client_id"] == "client-1"
    assert params["redirect_uri"] == CALLBACK
    assert params["response_type"] == "code"
    assert params["code_challenge_method"] == "S256" and params["code_challenge"]
    assert params["scope"] == "read"
    assert params["resource"] == "https://mcp.example.com/mcp"
    assert landed(
        await client.get(
            "/v1/connectors/oauth/callback",
            params={"code": "abc", "state": params["state"]},
            headers=who(MEMBER),
        )
    ) == {"connector": "notes", "connector_oauth": "connected"}


async def test_same_connector_id_in_two_workspaces_callback_lands_in_right_workspace(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client, workspace=1)
    await add(client, workspace=2)
    # A callback bound to another workspace is refused, so the grant can't land in workspace 1.
    crossed = await sign_in(client, "ws1", workspace=2, callback_workspace=1)
    assert landed(crossed) == {
        "connector": "notes",
        "connector_oauth": "error",
        "reason": "wrong_workspace",
    }
    result = await sign_in(client, "ws2", workspace=2)
    assert landed(result)["connector_oauth"] == "connected"
    row = stored(registry, MEMBER, "mcp:notes", workspace=2)
    assert row is not None and row.secret["access_token"] == "tok-ws2"
    assert stored(registry, MEMBER, "mcp:notes", workspace=1) is None


async def test_callback_refused_after_the_user_leaves_the_workspace(
    client: httpx.AsyncClient, registry: McpRegistry, auth: _Auth
) -> None:
    await add(client, workspace=2)
    started = await connect(client, workspace=2)
    state = query(started.json()["authorize_url"])["state"]
    auth.removed.add((MEMBER, 2))
    response = await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": "late", "state": state},
        headers=who(MEMBER, 2),
    )
    assert landed(response)["connector_oauth"] == "error"
    assert stored(registry, MEMBER, "mcp:notes", workspace=2) is None


async def test_state_with_a_boolean_workspace_is_refused(client: httpx.AsyncClient) -> None:
    forged = jwt.encode(
        {
            "aud": STATE_AUDIENCE,
            "sub": MEMBER,
            "ws": True,
            "cid": "notes",
            "nonce": "n",
            "exp": int(time.time()) + 60,
        },
        STATE_SECRET,
        algorithm="HS256",
    )
    response = await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": "c", "state": forged},
        headers=who(MEMBER, 1),
    )
    assert landed(response) == {"connector_oauth": "error", "reason": "invalid_state"}


async def test_cancelled_sign_in_survives_a_store_failure(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add(client)
    started = await connect(client)
    state = query(started.json()["authorize_url"])["state"]

    def broken(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("database is down")

    assert registry.store is not None
    monkeypatch.setattr(registry.store, "delete", broken)
    response = await client.get(
        "/v1/connectors/oauth/callback",
        params={"error": "access_denied", "state": state},
        headers=who(MEMBER),
    )
    assert landed(response)["reason"] == "store_unavailable"


async def test_workspace_admin_client_stays_in_its_workspace(client: httpx.AsyncClient) -> None:
    await add(client, "desk", workspace=1)
    await add(client, "desk", workspace=2)
    body = {"client_id": "ws1-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN, 1))
    assert saved.status_code == 200, saved.text
    mine = await connect(client, workspace=1, connector_id="desk")
    assert query(mine.json()["authorize_url"])["client_id"] == "ws1-app"
    other = await connect(client, workspace=2, connector_id="desk")
    assert other.status_code == 409
    assert other.json()["reason"] == "oauth_client_required"


async def test_workspace_zero_admin_client_stays_in_workspace_zero(
    client: httpx.AsyncClient,
) -> None:
    await add(client, "desk", workspace=0)
    await add(client, "desk", workspace=2)
    body = {"client_id": "ws0-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN, 0))
    assert saved.status_code == 200, saved.text
    mine = await connect(client, workspace=0, connector_id="desk")
    assert query(mine.json()["authorize_url"])["client_id"] == "ws0-app"
    other = await connect(client, workspace=2, connector_id="desk")
    assert other.status_code == 409
    assert other.json()["reason"] == "oauth_client_required"


async def test_workspace_zero_admin_client_leaves_registration_to_the_others(
    client: httpx.AsyncClient, upstreams: Upstreams
) -> None:
    await add(client, workspace=0)
    await add(client, workspace=1)
    body = {"client_id": "ws0-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/notes/oauth-client", json=body, headers=who(ADMIN, 0))
    assert saved.status_code == 200, saved.text
    other = await connect(client, workspace=1)
    assert other.status_code == 200, other.text
    assert query(other.json()["authorize_url"])["client_id"] == "client-1"
    assert upstreams.count("POST", "https://auth.example.com/register") == 1
    # Registering for workspace 1 leaves workspace 0's own app in place.
    mine = await connect(client, workspace=0)
    assert query(mine.json()["authorize_url"])["client_id"] == "ws0-app"


async def test_grant_from_another_workspaces_admin_client_asks_to_reconnect(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client, "desk", workspace=0)
    await add(client, "desk", workspace=2)
    body = {"client_id": "ws0-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN, 0))
    assert saved.status_code == 200, saved.text
    assert landed(await sign_in(client, "a", connector_id="desk"))["connector_oauth"] == (
        "connected"
    )
    # A workspace 2 grant made with workspace 0's app before each workspace kept its own.
    row = stored(registry, MEMBER, "mcp:desk")
    assert registry.store is not None
    with workspace_scope(2):
        registry.store.upsert(
            MEMBER,
            "mcp:desk",
            secret=row.secret,
            metadata={**row.metadata, "expires_at": time.time()},
        )
        with pytest.raises(ConnectionError, match="Reconnect"):
            await registry.token(registry.service("desk", MEMBER), MEMBER, None)


async def test_state_for_other_user_refused(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    await add(client)
    started = await connect(client, MEMBER)
    state = query(started.json()["authorize_url"])["state"]
    stolen = await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": "abc", "state": state},
        headers=who(OTHER),
    )
    assert landed(stolen)["connector_oauth"] == "error"
    tampered = await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": "abc", "state": state[:-4] + "AAAA"},
        headers=who(MEMBER),
    )
    assert landed(tampered)["connector_oauth"] == "error"
    assert stored(registry, MEMBER, "mcp:notes") is None
    assert stored(registry, OTHER, "mcp:notes") is None
    assert upstreams.count("POST", "https://auth.example.com/token") == 0


async def test_callback_state_cannot_be_replayed(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client)
    started = await connect(client)
    state = query(started.json()["authorize_url"])["state"]
    first = await client.get(
        "/v1/connectors/oauth/callback", params={"code": "a", "state": state}, headers=who(MEMBER)
    )
    assert landed(first)["connector_oauth"] == "connected"
    again = await client.get(
        "/v1/connectors/oauth/callback", params={"code": "b", "state": state}, headers=who(MEMBER)
    )
    assert landed(again)["connector_oauth"] == "error"
    assert stored(registry, MEMBER, "mcp:notes").secret["access_token"] == "tok-a"


@pytest.mark.parametrize("missing", ["secret", "public_url"])
async def test_missing_state_secret_or_public_url_returns_503(
    client: httpx.AsyncClient, registry: McpRegistry, missing: str
) -> None:
    await add(client)
    if missing == "secret":
        registry.state_secret = "short"
    else:
        registry.config = McpRegistryConfig(services=[])
    response = await connect(client)
    assert response.status_code == 503
    assert response.json()["reason"] == "oauth_not_configured"


async def test_local_callback_uses_listener_only_on_loopback(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add(client)
    registry.config = McpRegistryConfig(services=[])
    monkeypatch.delenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", raising=False)
    registry.set_local_connector_base("0.0.0.0", 54395, "")
    assert registry.connector_redirect_uri() is None
    registry.set_local_connector_base("127.0.0.1", 54395, "/local/")
    response = await connect(client)
    assert query(response.json()["authorize_url"])["redirect_uri"] == (
        "http://127.0.0.1:54395/local/v1/connectors/oauth/callback"
    )
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "https://console.example.com")
    assert (
        registry.connector_redirect_uri()
        == "https://console.example.com/v1/connectors/oauth/callback"
    )


async def test_public_url_falls_back_to_the_server_setting(
    client: httpx.AsyncClient, registry: McpRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add(client)
    registry.config = McpRegistryConfig(services=[])
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "https://console.example.com/")
    response = await connect(client)
    assert response.status_code == 200, response.text
    redirect = query(response.json()["authorize_url"])["redirect_uri"]
    assert redirect == "https://console.example.com/v1/connectors/oauth/callback"
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "http://0.0.0.0:8000")
    assert (await connect(client)).json()["reason"] == "oauth_not_configured"


async def test_registration_happens_once_and_is_reused(
    client: httpx.AsyncClient, upstreams: Upstreams, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await add(client, workspace=1)
    await add(client, workspace=2)
    for workspace in (1, 2):
        response = await connect(client, workspace=workspace)
        assert response.status_code == 200, response.text
        assert CLIENT_SECRET not in response.text
    assert upstreams.count("POST", "https://auth.example.com/register") == 1
    assert CLIENT_SECRET not in caplog.text


async def test_no_registration_endpoint_needs_admin_client(
    client: httpx.AsyncClient, upstreams: Upstreams, registry: McpRegistry
) -> None:
    await add(client, "desk")
    refused = await connect(client, connector_id="desk")
    assert refused.status_code == 409
    assert refused.json()["reason"] == "oauth_client_required"
    assert refused.json()["message"] == "Your admin needs to set up this app first."
    body = {"client_id": "admin-app", "client_secret": ADMIN_APP_SECRET}
    member = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(MEMBER))
    assert member.status_code == 403
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN))
    assert saved.status_code == 200, saved.text
    assert ADMIN_APP_SECRET not in saved.text
    started = await connect(client, connector_id="desk")
    assert started.status_code == 200, started.text
    assert query(started.json()["authorize_url"])["client_id"] == "admin-app"
    assert "scope" not in query(started.json()["authorize_url"])
    events = await client.get("/v1/connectors/desk/events", headers=who(ADMIN))
    assert "connector.oauth_client_set" in [e["kind"] for e in events.json()["data"]]
    assert ADMIN_APP_SECRET not in events.text
    state = query(started.json()["authorize_url"])["state"]
    result = await client.get(
        "/v1/connectors/oauth/callback", params={"code": "d", "state": state}, headers=who(MEMBER)
    )
    assert landed(result)["connector_oauth"] == "connected"
    form = dict(httpx.QueryParams(upstreams.requests[-1].content.decode()))
    assert form["client_id"] == "admin-app" and form["client_secret"] == ADMIN_APP_SECRET
    assert upstreams.count("POST", "https://auth.example.com/register") == 0


async def test_per_user_tokens_are_separate(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client)
    assert landed(await sign_in(client, "a", user=MEMBER))["connector_oauth"] == "connected"
    assert landed(await sign_in(client, "b", user=OTHER))["connector_oauth"] == "connected"
    service = registry.service("notes", MEMBER)
    assert service.auth == "oauth"
    assert await registry.token(service, MEMBER, None) == "tok-a"
    assert await registry.token(service, OTHER, None) == "tok-b"
    assert registry.connected(service, MEMBER, None)
    assert not registry.connected(service, ADMIN, None)


async def test_shared_account_uses_shared_row_and_shows_warning(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client)
    refused = await connect(client, MEMBER, shared=True)
    assert refused.status_code == 403
    assert landed(await sign_in(client, "team", user=ADMIN, shared=True))["connector_oauth"] == (
        "connected"
    )
    row = stored(registry, SHARED_ACCOUNT_USER, "mcp:notes#shared")
    assert row is not None and row.secret["access_token"] == "tok-team"
    assert stored(registry, ADMIN, "mcp:notes") is None
    turned_on = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": True}, headers=who(ADMIN)
    )
    assert turned_on.status_code == 200, turned_on.text
    assert turned_on.json()["warning"]
    service = registry.service("notes", MEMBER)
    assert await registry.token(service, MEMBER, None) == "tok-team"
    events = await client.get("/v1/connectors/notes/events", headers=who(ADMIN))
    assert "connector.shared_account_signed_in" in [e["kind"] for e in events.json()["data"]]


async def test_shared_account_needs_a_shared_sign_in_first(client: httpx.AsyncClient) -> None:
    await add(client)
    response = await client.put(
        "/v1/connectors/notes/shared-account", json={"enabled": True}, headers=who(ADMIN)
    )
    assert response.status_code == 400
    assert response.json()["reason"] == "shared_sign_in_required"


async def test_expired_grant_refreshes_with_the_stored_client(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    await add(client)
    await sign_in(client, "a")
    assert registry.store is not None
    row = stored(registry, MEMBER, "mcp:notes")
    registry.store.update_secret(
        MEMBER,
        "mcp:notes",
        secret=row.secret,
        metadata={**row.metadata, "expires_at": time.time()},
    )
    service = registry.service("notes", MEMBER)
    assert await registry.token(service, MEMBER, None) == "tok-refreshed"
    form = dict(httpx.QueryParams(upstreams.requests[-1].content.decode()))
    assert form == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-a",
        "resource": "https://mcp.example.com/mcp",
        "client_id": "client-1",
        "client_secret": CLIENT_SECRET,
    }
    assert stored(registry, MEMBER, "mcp:notes").secret["refresh_token"] == "refresh-a"


async def test_revoked_grant_asks_to_reconnect(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    await add(client)
    await sign_in(client, "a")
    assert registry.store is not None
    row = stored(registry, MEMBER, "mcp:notes")
    registry.store.update_secret(
        MEMBER,
        "mcp:notes",
        secret=row.secret,
        metadata={**row.metadata, "expires_at": time.time()},
    )
    upstreams.routes[("POST", "https://auth.example.com/token")] = Upstreams.json(
        {"error": "invalid_grant"}, status=400
    )
    with pytest.raises(ConnectionError, match="Reconnect"):
        await registry.token(registry.service("notes", MEMBER), MEMBER, None)


async def test_connect_refuses_a_connector_without_oauth(client: httpx.AsyncClient) -> None:
    await add(client, "keyed")
    response = await connect(client, connector_id="keyed")
    assert response.status_code == 400
    assert response.json()["reason"] == "oauth_not_applicable"


async def test_connect_unknown_connector_is_not_found(client: httpx.AsyncClient) -> None:
    response = await connect(client, connector_id="missing")
    assert response.status_code == 404


async def test_discovery_outage_is_retryable(
    client: httpx.AsyncClient, upstreams: Upstreams
) -> None:
    await add(client)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    upstreams.routes[
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp")
    ] = down
    response = await connect(client)
    assert response.status_code == 503
    assert response.json()["reason"] == "oauth_discovery_unreachable"
    assert response.headers["retry-after"]


async def test_callback_with_provider_error_stores_nothing(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client)
    started = await connect(client)
    state = query(started.json()["authorize_url"])["state"]
    response = await client.get(
        "/v1/connectors/oauth/callback",
        params={"error": "access_denied", "state": state},
        headers=who(MEMBER),
    )
    assert landed(response)["connector_oauth"] == "error"
    assert stored(registry, MEMBER, "mcp:notes") is None


async def test_registered_client_is_operator_owned(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client, workspace=3)
    assert (await connect(client, workspace=3)).status_code == 200
    provider = "mcp-client-registered:notes"
    row = stored(registry, RESERVED_USER_LOCAL, provider, workspace=0)
    assert row is not None and row.secret["client_id"] == "client-1"
    assert stored(registry, RESERVED_USER_LOCAL, provider, workspace=3) is None


def test_sign_in_event_and_credential_commit_together(registry: McpRegistry) -> None:
    store, credentials = registry.catalog.store, registry.store
    assert store is not None and credentials is not None
    with pytest.raises(ConnectorNotFoundError):
        credentials.upsert(
            SHARED_ACCOUNT_USER,
            "mcp:ghost#shared",
            secret={"access_token": "tok"},
            metadata={},
            also=store.event_writer(
                "ghost", "connector.shared_account_signed_in", actor=ADMIN, detail={}
            ),
        )
    # The failed event rolled the credential back: nothing is stored without its audit row.
    assert credentials.get(SHARED_ACCOUNT_USER, "mcp:ghost#shared") is None


async def test_templates_show_how_far_each_entry_was_verified(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/connectors/templates", headers=who(MEMBER))
    assert {t["id"]: t["verified"] for t in response.json()["data"]} == {
        "desk": "probe",
        "keyed": "probe",
        "notes": "probe",
    }


async def test_personal_sign_in_records_the_member_for_refresh(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client)
    assert landed(await sign_in(client, "a", user=OTHER))["connector_oauth"] == "connected"
    assert landed(await sign_in(client, "b", user=MEMBER))["connector_oauth"] == "connected"
    store = registry.catalog.store
    assert store is not None
    # The scheduled refresh lists tools as the latest member who connected.
    assert store.connected_members("notes") == [MEMBER, OTHER]


async def _land_from(
    client: httpx.AsyncClient, origin: str, *, user: str = MEMBER, callback_user: str = MEMBER
) -> httpx.Response:
    started = await client.post(
        "/v1/connectors/notes/connect",
        json={"return_to": "/settings/mcp"},
        headers={**who(user), "origin": origin},
    )
    assert started.status_code == 200, started.text
    state = query(started.json()["authorize_url"])["state"]
    return await client.get(
        "/v1/connectors/oauth/callback",
        params={"code": "abc", "state": state},
        headers=who(callback_user),
    )


@pytest.fixture
def loopback_registry(registry: McpRegistry) -> McpRegistry:
    registry.config = McpRegistryConfig(public_url="http://127.0.0.1:6767", services=[])
    return registry


async def test_sign_in_lands_back_on_the_local_web_app_origin(
    client: httpx.AsyncClient, loopback_registry: McpRegistry
) -> None:
    # A source checkout serves the web app from its own dev server, not the API address.
    await add(client)
    response = await _land_from(client, "http://localhost:5173")
    assert response.headers["location"].startswith("http://localhost:5173/settings/mcp?")
    assert landed(response)["connector_oauth"] == "connected"


async def test_a_failed_sign_in_also_lands_on_the_web_app(
    client: httpx.AsyncClient, loopback_registry: McpRegistry
) -> None:
    await add(client)
    response = await _land_from(client, "http://127.0.0.1:5173", callback_user=ADMIN)
    assert response.headers["location"].startswith("http://127.0.0.1:5173/settings/mcp?")
    assert landed(response)["reason"] == "wrong_user"


@pytest.mark.parametrize(
    "origin",
    ["https://evil.example.com", "http://localhost:5173", "null", "javascript:alert(1)"],
)
async def test_an_untrusted_origin_never_becomes_the_landing_page(
    client: httpx.AsyncClient, origin: str
) -> None:
    # The public deploy's own origin is not loopback, so a loopback page is not trusted either.
    await add(client)
    response = await _land_from(client, origin)
    assert response.headers["location"].startswith("/settings/mcp?")


async def test_an_allowlisted_web_origin_is_a_landing_page(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_WS_ALLOWED_ORIGINS", "https://app.example.com")
    await add(client)
    response = await _land_from(client, "https://app.example.com")
    assert response.headers["location"].startswith("https://app.example.com/settings/mcp?")


async def listed(client: httpx.AsyncClient, user: str = MEMBER) -> dict[str, dict[str, Any]]:
    response = await client.get("/v1/connectors", headers=who(user))
    assert response.status_code == 200, response.text
    assert response.json()["oauth_redirect_uri"] == CALLBACK
    return {row["id"]: row for row in response.json()["data"]}


async def test_an_app_that_needs_setup_says_so_before_anyone_connects(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    setup = load_templates()["slack"].setup
    registry.catalog.templates["desk"] = template("desk", "desk.example.com", setup=setup)
    for user in (ADMIN, MEMBER):
        shown = await client.get("/v1/connectors/templates", headers=who(user))
        desk = next(t for t in shown.json()["data"] if t["id"] == "desk")
        assert desk["needs_setup"] is True
        assert desk["setup"]["scopes"] == ["read"]
        assert quote(CALLBACK, safe="") in desk["setup"]["app_url"]
    await add(client, "desk")
    await add(client, "notes")
    rows = await listed(client)
    assert rows["desk"]["needs_setup"] is True and rows["notes"]["needs_setup"] is False

    body = {"client_id": "admin-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN))
    assert saved.status_code == 200, saved.text
    assert (await listed(client))["desk"]["needs_setup"] is False


async def test_a_server_found_to_need_an_app_is_remembered(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    await add(client, "desk")
    assert (await listed(client))["desk"]["needs_setup"] is False
    assert (await connect(client, connector_id="desk")).status_code == 409
    assert (await listed(client))["desk"]["needs_setup"] is True
    body = {"client_id": "admin-app", "client_secret": ADMIN_APP_SECRET}
    await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN))
    assert (await listed(client))["desk"]["needs_setup"] is False
    assert (await connect(client, connector_id="desk")).status_code == 200


def test_marking_a_missing_app_never_replaces_one_an_admin_entered(registry: McpRegistry) -> None:
    assert registry.store is not None
    slot = (0, "mcp-client:desk")
    oauth_discovery.store_admin_client(registry.store, slot, "admin-app", ADMIN_APP_SECRET)
    oauth_discovery.mark_client_needed(registry.store, slot)
    found = oauth_discovery.load_client(registry.store, slot)
    assert found is not None and found.client_id == "admin-app"


async def test_github_signs_in_through_an_admins_app_without_the_servers_own(
    client: httpx.AsyncClient, registry: McpRegistry
) -> None:
    setup = load_templates()["github"].setup
    registry.catalog.templates["desk"] = template(
        "desk", "desk.example.com", sign_in="github", oauth_scopes=[], setup=setup
    )
    await add(client, "desk")
    row = (await listed(client))["desk"]
    assert row["sign_in"] == "github" and row["needs_setup"] is False

    registry.catalog.github_connection = False
    row = (await listed(client))["desk"]
    assert row["sign_in"] == "oauth" and row["needs_setup"] is True
    body = {"client_id": "admin-app", "client_secret": ADMIN_APP_SECRET}
    saved = await client.put("/v1/connectors/desk/oauth-client", json=body, headers=who(ADMIN))
    assert saved.status_code == 200, saved.text
    started = await connect(client, connector_id="desk")
    assert query(started.json()["authorize_url"])["client_id"] == "admin-app"


async def test_only_an_admin_can_check_an_app_and_nothing_is_saved_or_echoed(
    client: httpx.AsyncClient,
    upstreams: Upstreams,
    registry: McpRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    url = "/v1/connectors/oauth-client/check"
    body = {"template_id": "desk", "client_id": "admin-app", "client_secret": ADMIN_APP_SECRET}
    assert (await client.post(url, json=body, headers=who(MEMBER))).status_code == 403
    assert not upstreams.requests

    token = ("POST", "https://auth.desk.example.com/token")
    upstreams.routes[token] = upstreams.json({"error": "invalid_client"}, status=401)
    refused = await client.post(url, json=body, headers=who(ADMIN))
    assert refused.status_code == 400 and refused.json()["reason"] == "client_rejected"
    upstreams.routes[token] = upstreams.json({"error": "invalid_grant"}, status=400)
    accepted = await client.post(url, json=body, headers=who(ADMIN))
    assert accepted.json() == {"accepted": True}
    assert stored(registry, RESERVED_USER_LOCAL, "mcp-client:desk") is None
    for shown in (refused.text, accepted.text, caplog.text):
        assert ADMIN_APP_SECRET not in shown

    for bad in (
        {**body, "connector_id": "desk"},
        {k: body[k] for k in body if k != "template_id"},
    ):
        assert (await client.post(url, json=bad, headers=who(ADMIN))).status_code == 400
    missing = await client.post(url, json={**body, "template_id": "nope"}, headers=who(ADMIN))
    assert missing.status_code == 404


REVOKE = "https://auth.example.com/revoke"


async def disconnect(client: httpx.AsyncClient, user: str = MEMBER) -> httpx.Response:
    return await client.delete("/v1/mcp-registry/services/notes/connection", headers=who(user))


async def test_disconnect_revokes_the_grant_at_the_provider(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    await add(client)
    await sign_in(client, "a", user=RESERVED_USER_LOCAL)
    response = await disconnect(client)
    assert response.status_code == 200, response.text
    assert response.json() == {"disconnected": True, "revoked": True}
    assert stored(registry, RESERVED_USER_LOCAL, "mcp:notes") is None
    sent = [r for r in upstreams.requests if str(r.url) == REVOKE]
    assert len(sent) == 1
    assert dict(httpx.QueryParams(sent[0].content.decode())) == {
        "token": "refresh-a",
        "token_type_hint": "refresh_token",
        "client_id": "client-1",
        "client_secret": CLIENT_SECRET,
    }


@pytest.mark.parametrize("answer", [500, None])
async def test_disconnect_still_removes_the_grant_when_revocation_fails(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams, answer: int | None
) -> None:
    await add(client)
    await sign_in(client, "a", user=RESERVED_USER_LOCAL)

    def refuse(_request: httpx.Request) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("unreachable")
        return httpx.Response(answer)

    upstreams.routes[("POST", REVOKE)] = refuse
    response = await disconnect(client)
    assert response.status_code == 200, response.text
    assert response.json() == {"disconnected": True, "revoked": False}
    assert stored(registry, RESERVED_USER_LOCAL, "mcp:notes") is None


async def test_disconnect_without_a_revocation_endpoint_only_removes_the_grant(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    metadata_url = "https://auth.example.com/.well-known/oauth-authorization-server"
    metadata = upstreams.routes[("GET", metadata_url)](httpx.Request("GET", metadata_url)).json()
    del metadata["revocation_endpoint"]
    upstreams.routes[("GET", metadata_url)] = Upstreams.json(metadata)
    await add(client)
    await sign_in(client, "a", user=RESERVED_USER_LOCAL)
    response = await disconnect(client)
    assert response.json() == {"disconnected": True, "revoked": False}
    assert stored(registry, RESERVED_USER_LOCAL, "mcp:notes") is None
    assert upstreams.count("POST", REVOKE) == 0


async def test_a_plain_http_revocation_endpoint_is_never_called(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    metadata_url = "https://auth.example.com/.well-known/oauth-authorization-server"
    metadata = upstreams.routes[("GET", metadata_url)](httpx.Request("GET", metadata_url)).json()
    metadata["revocation_endpoint"] = "http://auth.example.com/revoke"
    upstreams.routes[("GET", metadata_url)] = Upstreams.json(metadata)
    await add(client)
    assert landed(await sign_in(client, "a", user=RESERVED_USER_LOCAL))
    response = await disconnect(client)
    assert response.json() == {"disconnected": True, "revoked": False}
    assert not any(r.url.path == "/revoke" for r in upstreams.requests)


async def test_a_refresh_keeps_the_revocation_endpoint(
    client: httpx.AsyncClient, registry: McpRegistry, upstreams: Upstreams
) -> None:
    await add(client)
    await sign_in(client, "a", user=RESERVED_USER_LOCAL)
    assert registry.store is not None
    row = stored(registry, RESERVED_USER_LOCAL, "mcp:notes")
    registry.store.update_secret(
        RESERVED_USER_LOCAL,
        "mcp:notes",
        secret=row.secret,
        metadata={**row.metadata, "expires_at": time.time()},
    )
    service = registry.service("notes", RESERVED_USER_LOCAL)
    assert await registry.token(service, RESERVED_USER_LOCAL, None) == "tok-refreshed"
    response = await disconnect(client)
    assert response.json() == {"disconnected": True, "revoked": True}
