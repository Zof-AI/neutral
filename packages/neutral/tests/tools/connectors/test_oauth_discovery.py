"""OAuth discovery, client registration and token requests for connector sign-in."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server.auth import RESERVED_USER_LOCAL
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.tools.connectors import oauth_discovery
from zof_neutral.tools.connectors.egress import EgressBoundary
from zof_neutral.tools.connectors.oauth_discovery import (
    AuthServerInfo,
    ClientSlots,
    OAuthClient,
    OAuthFlowError,
    Upstream,
    client_for,
    discover,
    token_request,
)

PUBLIC = EgressBoundary(mode="public")
RESOURCE = "https://mcp.example.com/mcp"
REDIRECT = "https://neutral.example.com/v1/connectors/oauth/callback"
CLIENT_SECRET = "registered-client-secret-4b7e"


class Upstreams:
    """Answers by URL and records every request and the boundary each transport was built for."""

    def __init__(self, routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]]):
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.boundaries: list[EgressBoundary] = []

    def factory(self, boundary: EgressBoundary, **_: Any) -> httpx.MockTransport:
        self.boundaries.append(boundary)

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            route = self.routes.get((request.method, str(request.url)))
            return route(request) if route else httpx.Response(404)

        return httpx.MockTransport(handle)

    def count(self, method: str, url: str) -> int:
        return sum(1 for r in self.requests if r.method == method and str(r.url) == url)


def ok(body: dict[str, Any], status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(status, json=body)


def server_metadata(**over: Any) -> dict[str, Any]:
    return {
        "issuer": "https://auth.example.com",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
        "scopes_supported": ["read", "write"],
        **over,
    }


def standard_routes(**metadata: Any) -> dict[tuple[str, str], Any]:
    return {
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"): ok(
            {"resource": RESOURCE, "authorization_servers": ["https://auth.example.com"]}
        ),
        ("GET", "https://auth.example.com/.well-known/oauth-authorization-server"): ok(
            server_metadata(**metadata)
        ),
        ("POST", "https://auth.example.com/register"): ok(
            {"client_id": "client-1", "client_secret": CLIENT_SECRET}, status=201
        ),
    }


@pytest.fixture
def upstreams(monkeypatch: pytest.MonkeyPatch) -> Upstreams:
    fake = Upstreams(standard_routes())
    monkeypatch.setattr(oauth_discovery, "guarded_transport", fake.factory)
    return fake


@pytest.fixture
def credentials(db_uri: str) -> CredentialStore:
    return CredentialStore(db_uri, _FakeCipher())


async def test_discovery_reads_resource_then_server_metadata(upstreams: Upstreams) -> None:
    info = await discover(RESOURCE, Upstream(PUBLIC))
    assert info == AuthServerInfo(
        issuer="https://auth.example.com",
        authorize_url="https://auth.example.com/authorize",
        token_url="https://auth.example.com/token",
        registration_url="https://auth.example.com/register",
        scopes_supported=["read", "write"],
        resource=RESOURCE,
        token_auth_methods=("client_secret_post", "none"),
    )
    assert [str(r.url) for r in upstreams.requests] == [
        "https://mcp.example.com/.well-known/oauth-protected-resource/mcp",
        "https://auth.example.com/.well-known/oauth-authorization-server",
    ]
    # Every request went through a transport built for the operator boundary.
    assert upstreams.boundaries and all(b is PUBLIC for b in upstreams.boundaries)


async def test_discovery_falls_back_to_root_resource_metadata(upstreams: Upstreams) -> None:
    upstreams.routes.pop(
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp")
    )
    upstreams.routes[("GET", "https://mcp.example.com/.well-known/oauth-protected-resource")] = ok(
        {
            "resource": "https://mcp.example.com",
            "authorization_servers": ["https://auth.example.com"],
        }
    )
    info = await discover(RESOURCE, Upstream(PUBLIC))
    assert info.resource == "https://mcp.example.com"


async def test_discovery_uses_path_aware_server_metadata(upstreams: Upstreams) -> None:
    upstreams.routes[
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp")
    ] = ok({"resource": RESOURCE, "authorization_servers": ["https://auth.example.com/tenant-a"]})
    upstreams.routes[
        ("GET", "https://auth.example.com/.well-known/oauth-authorization-server/tenant-a")
    ] = ok(server_metadata(issuer="https://auth.example.com/tenant-a"))
    info = await discover(RESOURCE, Upstream(PUBLIC))
    assert info.issuer == "https://auth.example.com/tenant-a"


@pytest.mark.parametrize(
    "resource",
    ["http://mcp.example.com/mcp", "https://user:pw@mcp.example.com/mcp", "ftp://example.com"],
)
async def test_discovery_refuses_http_and_redirects(upstreams: Upstreams, resource: str) -> None:
    with pytest.raises(OAuthFlowError) as refused:
        await discover(resource, Upstream(PUBLIC))
    assert refused.value.reason == "discovery_invalid"
    assert upstreams.requests == []


async def test_discovery_does_not_follow_redirects(upstreams: Upstreams) -> None:
    upstreams.routes[
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp")
    ] = lambda _r: httpx.Response(302, headers={"Location": "https://evil.example.com/meta"})
    with pytest.raises(OAuthFlowError) as refused:
        await discover(RESOURCE, Upstream(PUBLIC))
    assert refused.value.reason == "discovery_invalid"
    assert all("evil" not in str(r.url) for r in upstreams.requests)


@pytest.mark.parametrize(
    "metadata",
    [
        {"token_endpoint": "http://auth.example.com/token"},
        {"authorization_endpoint": "http://auth.example.com/authorize"},
        {"registration_endpoint": "http://auth.example.com/register"},
        {"issuer": "https://other.example.com"},
        {"code_challenge_methods_supported": ["plain"]},
        {"code_challenge_methods_supported": None},
        {"token_endpoint": None},
    ],
)
async def test_discovery_refuses_unsafe_server_metadata(
    upstreams: Upstreams, metadata: dict[str, Any]
) -> None:
    upstreams.routes.update(standard_routes(**metadata))
    with pytest.raises(OAuthFlowError) as refused:
        await discover(RESOURCE, Upstream(PUBLIC))
    assert refused.value.reason == "discovery_invalid"


async def test_discovery_refuses_resource_on_another_origin(upstreams: Upstreams) -> None:
    upstreams.routes[
        ("GET", "https://mcp.example.com/.well-known/oauth-protected-resource/mcp")
    ] = ok(
        {
            "resource": "https://other.example.com/mcp",
            "authorization_servers": ["https://auth.example.com"],
        }
    )
    with pytest.raises(OAuthFlowError) as refused:
        await discover(RESOURCE, Upstream(PUBLIC))
    assert refused.value.reason == "discovery_invalid"


async def test_discovery_network_failure_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(boundary: EgressBoundary, **_: Any) -> httpx.MockTransport:
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        return httpx.MockTransport(fail)

    monkeypatch.setattr(oauth_discovery, "guarded_transport", broken)
    with pytest.raises(OAuthFlowError) as refused:
        await discover(RESOURCE, Upstream(PUBLIC))
    assert refused.value.reason == "discovery_unreachable"
    assert refused.value.retryable


async def test_discovery_egress_refusal_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refusing(httpx.MockTransport):
        refusal = "Destination mcp.example.com is outside this server's allowed network."

    def refusing(boundary: EgressBoundary, **_: Any) -> httpx.MockTransport:
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        return Refusing(fail)

    monkeypatch.setattr(oauth_discovery, "guarded_transport", refusing)
    with pytest.raises(OAuthFlowError) as refused:
        await discover(RESOURCE, Upstream(PUBLIC))
    assert refused.value.reason == "egress_refused"


def slots(provider: str = "mcp-client:notes") -> ClientSlots:
    return ClientSlots(entered=(1, provider), registered=(0, provider))


async def test_registration_happens_once_and_is_reused(
    upstreams: Upstreams, credentials: CredentialStore
) -> None:
    info = await discover(RESOURCE, Upstream(PUBLIC))
    first = await client_for(
        ClientSlots(entered=(1, "mcp-client:notes"), registered=(0, "mcp-client:notes")),
        info,
        REDIRECT,
        credentials=credentials,
        upstream=Upstream(PUBLIC),
    )
    second = await client_for(
        ClientSlots(entered=(2, "mcp-client:notes"), registered=(0, "mcp-client:notes")),
        info,
        REDIRECT,
        credentials=credentials,
        upstream=Upstream(PUBLIC),
    )
    assert first == second == OAuthClient("client-1", CLIENT_SECRET, "client_secret_post")
    assert upstreams.count("POST", "https://auth.example.com/register") == 1
    sent = json.loads(upstreams.requests[-1].content)
    assert sent["redirect_uris"] == [REDIRECT]
    assert sent["token_endpoint_auth_method"] == "client_secret_post"
    # Stored once, operator-owned, in workspace 0; no tenant row exists.
    with workspace_scope(0):
        row = credentials.get(RESERVED_USER_LOCAL, "mcp-client:notes", with_secret=True)
    assert row is not None and row.secret == {
        "client_id": "client-1",
        "client_secret": CLIENT_SECRET,
    }
    with workspace_scope(1):
        assert credentials.get(RESERVED_USER_LOCAL, "mcp-client:notes") is None


async def test_registration_is_redone_when_the_issuer_changes(
    upstreams: Upstreams, credentials: CredentialStore
) -> None:
    info = await discover(RESOURCE, Upstream(PUBLIC))
    await client_for(slots(), info, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC))
    moved = AuthServerInfo(**{**info.__dict__, "issuer": "https://auth2.example.com"})
    await client_for(slots(), moved, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC))
    assert upstreams.count("POST", "https://auth.example.com/register") == 2


async def test_registered_client_secret_never_logged(
    upstreams: Upstreams, credentials: CredentialStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    info = await discover(RESOURCE, Upstream(PUBLIC))
    client = await client_for(
        slots(), info, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC)
    )
    assert CLIENT_SECRET not in repr(client)
    upstreams.routes[("POST", "https://auth.example.com/register")] = ok(
        {"error": CLIENT_SECRET}, status=400
    )
    with workspace_scope(0):
        credentials.delete(RESERVED_USER_LOCAL, "mcp-client:notes")
    with pytest.raises(OAuthFlowError) as refused:
        await client_for(
            slots(), info, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC)
        )
    assert CLIENT_SECRET not in str(refused.value)
    assert CLIENT_SECRET not in caplog.text


async def test_no_registration_endpoint_needs_admin_client(
    upstreams: Upstreams, credentials: CredentialStore
) -> None:
    upstreams.routes.update(standard_routes(registration_endpoint=None))
    info = await discover(RESOURCE, Upstream(PUBLIC))
    with pytest.raises(OAuthFlowError) as refused:
        await client_for(
            slots(), info, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC)
        )
    assert refused.value.reason == "oauth_client_required"
    with workspace_scope(1):
        credentials.upsert(
            RESERVED_USER_LOCAL,
            "mcp-client:notes",
            secret={"client_id": "admin-app", "client_secret": "admin-app-secret"},
            metadata={"source": "admin"},
        )
    client = await client_for(
        slots(), info, REDIRECT, credentials=credentials, upstream=Upstream(PUBLIC)
    )
    assert client == OAuthClient("admin-app", "admin-app-secret", "client_secret_post")
    assert upstreams.count("POST", "https://auth.example.com/register") == 0


def token_route(body: dict[str, Any], status: int = 200) -> Any:
    return ok(body, status)


async def test_token_request_posts_the_client_and_validates_the_grant(
    upstreams: Upstreams,
) -> None:
    upstreams.routes[("POST", "https://auth.example.com/token")] = token_route(
        {"access_token": "tok-1", "token_type": "Bearer", "expires_in": 3600}
    )
    tokens = await token_request(
        "https://auth.example.com/token",
        OAuthClient("client-1", CLIENT_SECRET, "client_secret_post"),
        {"grant_type": "authorization_code", "code": "c"},
        Upstream(PUBLIC),
    )
    assert tokens["access_token"] == "tok-1"
    form = dict(httpx.QueryParams(upstreams.requests[-1].content.decode()))
    assert form["client_id"] == "client-1" and form["client_secret"] == CLIENT_SECRET


async def test_token_request_basic_auth_keeps_the_secret_out_of_the_form(
    upstreams: Upstreams,
) -> None:
    upstreams.routes[("POST", "https://auth.example.com/token")] = token_route(
        {"access_token": "tok-1", "token_type": "bearer"}
    )
    await token_request(
        "https://auth.example.com/token",
        OAuthClient("client-1", CLIENT_SECRET, "client_secret_basic"),
        {"grant_type": "refresh_token", "refresh_token": "r"},
        Upstream(PUBLIC),
    )
    request = upstreams.requests[-1]
    assert request.headers["authorization"].startswith("Basic ")
    assert CLIENT_SECRET not in request.content.decode()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, {"error": "invalid_grant"}),
        (200, {"access_token": "has space", "token_type": "Bearer"}),
        (200, {"access_token": "tok", "token_type": "mac"}),
        (200, {"token_type": "Bearer"}),
        (302, {}),
    ],
)
async def test_token_request_refuses_bad_answers(
    upstreams: Upstreams, status: int, body: dict[str, Any]
) -> None:
    upstreams.routes[("POST", "https://auth.example.com/token")] = token_route(body, status)
    with pytest.raises(OAuthFlowError) as refused:
        await token_request(
            "https://auth.example.com/token",
            OAuthClient("client-1", None, "none"),
            {"grant_type": "authorization_code", "code": "c"},
            Upstream(PUBLIC),
        )
    assert refused.value.reason == "token_rejected"


async def test_token_request_refuses_http_endpoint(upstreams: Upstreams) -> None:
    with pytest.raises(OAuthFlowError):
        await token_request(
            "http://auth.example.com/token",
            OAuthClient("client-1", None, "none"),
            {"grant_type": "authorization_code", "code": "c"},
            Upstream(PUBLIC),
        )
    assert upstreams.requests == []
