"""Behind a sign-in proxy, a secret shared with it proves where a request came from."""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from zof_neutral.server.auth import UnifiedAuthProvider
from zof_neutral.server.sign_in_proxy import (
    SECRET_ENV,
    SECRET_HEADER,
    SignInProxyMiddleware,
    missing_secret_warning,
    take_secret_from_environment,
)

SECRET = "fixture-proxy-secret-0123456789abcdef"
IDENTITY = {"X-Forwarded-Email": "owner@example.test"}
PROVEN = {**IDENTITY, SECRET_HEADER: SECRET}


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in (SECRET_ENV, "ZOF_NEUTRAL_LOCAL_SINGLE_USER"):
        monkeypatch.delenv(name, raising=False)


def _client(auth: UnifiedAuthProvider, base_path: str = "") -> TestClient:
    """An app that answers with who it thinks is asking and the headers it was left with."""

    def seen(connection: Any) -> dict[str, Any]:
        return {"user": auth.get_user_id(connection), "headers": list(connection.headers)}

    async def who(request: Request) -> JSONResponse:
        return JSONResponse(seen(request))

    async def socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json(seen(websocket))
        await websocket.close()

    app = Starlette(
        routes=[
            Route("/health", who),
            Route("/v1/me", who, methods=["GET", "POST"]),
            Route("/base/health", who),
            WebSocketRoute("/ws", socket),
        ]
    )
    app.add_middleware(SignInProxyMiddleware, auth_provider=auth, base_path=base_path)
    return TestClient(app)


def _header_auth(**options: Any) -> UnifiedAuthProvider:
    return UnifiedAuthProvider(source="header", **options)


@pytest.mark.parametrize(
    "headers",
    [
        IDENTITY,
        {},
        {**IDENTITY, SECRET_HEADER: ""},
        {**IDENTITY, SECRET_HEADER: SECRET[:-1]},
        {**IDENTITY, SECRET_HEADER: SECRET.upper()},
        {**IDENTITY, SECRET_HEADER: "é" * 40},
        # Two copies: one of them isn't the proxy's, and nothing says which.
        [*PROVEN.items(), (SECRET_HEADER, "another")],
        [*PROVEN.items(), ("X-Forwarded-Email", "someone-else@example.test")],
    ],
    ids=["missing", "nothing", "empty", "short", "case", "not-ascii", "twice", "two-people"],
)
def test_once_set_a_request_without_the_secret_is_refused(monkeypatch, headers):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    client = _client(_header_auth())
    pairs = headers.items() if isinstance(headers, dict) else headers
    raw = httpx.Headers([(name.encode(), value.encode()) for name, value in pairs])
    for method in ("GET", "POST"):
        answer = client.request(method, "/v1/me", headers=raw)
        assert answer.status_code == 401
        assert answer.json()["error"]["code"] == "unauthorized"
        assert SECRET not in answer.text
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=raw):
        pass


def test_a_proven_request_keeps_its_person_and_neither_header(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    client = _client(_header_auth())
    answer = client.get("/v1/me", headers=PROVEN).json()
    with client.websocket_connect("/ws", headers=PROVEN) as socket:
        over_socket = socket.receive_json()
    for seen in (answer, over_socket):
        assert seen["user"] == "owner@example.test"
        assert not {SECRET_HEADER.lower(), "x-forwarded-email"} & set(seen["headers"])


def test_the_configured_identity_header_and_prefix_still_apply(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    client = _client(
        _header_auth(header_name="X-Goog-Email", header_strip_prefix="accounts.google.com:")
    )
    headers = {"X-Goog-Email": "accounts.google.com:owner@example.test", SECRET_HEADER: SECRET}
    seen = client.get("/v1/me", headers=headers).json()
    assert seen["user"] == "owner@example.test"
    assert "x-goog-email" not in seen["headers"]


def test_a_proven_request_without_a_person_is_nobody(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    seen = _client(_header_auth()).get("/v1/me", headers={SECRET_HEADER: SECRET}).json()
    assert seen["user"] is None


def test_the_secret_also_closes_a_one_person_server(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert _client(_header_auth(local_single_user=True)).get("/v1/me").status_code == 401


def test_the_platforms_health_check_needs_no_secret_and_is_nobody(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    auth = _header_auth()
    assert _client(auth).get("/health", headers=IDENTITY).json()["user"] is None
    assert _client(auth, "/base").get("/base/health").status_code == 200
    assert _client(auth).get("/base/health").status_code == 401


def test_without_the_middleware_the_provider_believes_only_a_proven_request(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    auth = _header_auth()

    def request(headers: dict[str, str]) -> Request:
        raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
        return Request({"type": "http", "headers": raw})

    assert auth.get_user_id(request(IDENTITY)) is None
    assert auth.get_user_id(request(PROVEN)) == "owner@example.test"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_server_without_the_secret_works_as_before(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(SECRET_ENV, value)
    client = _client(_header_auth())
    assert client.get("/v1/me", headers=IDENTITY).json()["user"] == "owner@example.test"
    assert client.get("/v1/me").json()["user"] is None
    # A proxy that sends it already: it is dropped before anything can log it.
    seen = client.get("/v1/me", headers=PROVEN).json()
    assert seen["user"] == "owner@example.test"
    assert SECRET_HEADER.lower() not in seen["headers"]


@pytest.mark.parametrize("value", ["too-short", "é" * 40])
def test_a_weak_secret_stops_the_server_without_showing_it(monkeypatch, value):
    monkeypatch.setenv(SECRET_ENV, value)
    with pytest.raises(RuntimeError, match=SECRET_ENV) as refused:
        _header_auth()
    assert value not in str(refused.value)


def test_only_a_shared_server_without_the_secret_is_warned(monkeypatch):
    warning = missing_secret_warning(_header_auth())
    assert warning is not None and SECRET_ENV in warning
    assert missing_secret_warning(_header_auth(local_single_user=True)) is None
    assert missing_secret_warning(UnifiedAuthProvider(source="accounts")) is None
    assert missing_secret_warning(None) is None
    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert missing_secret_warning(_header_auth()) is None


def test_the_secret_leaves_the_environment_and_never_reaches_an_agent(monkeypatch):
    from zof_neutral.runner.identity import strip_runner_auth_secrets

    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert SECRET_ENV not in strip_runner_auth_secrets(os.environ)
    auth = _header_auth()
    take_secret_from_environment()
    assert SECRET_ENV not in os.environ
    assert _client(auth).get("/v1/me", headers=IDENTITY).status_code == 401


async def test_the_server_enforces_the_secret_warns_and_tells_the_admin(
    runtime_init, db_uri, tmp_path, monkeypatch, caplog
):
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server.app import create_app
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("owner@example.test", is_admin=True)

    def server() -> FastAPI:
        return create_app(
            agent_store=get_agent_store(),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=get_conversation_store(),
            artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
            agent_cache=get_agent_cache(),
            permission_store=permissions,
            auth_provider=_header_auth(),
        )

    async def sharing(app: FastAPI, headers: dict[str, str]) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/v1/sharing", headers=headers)

    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(tmp_path / "data"))
    with caplog.at_level(logging.WARNING):
        unproven = server()
    assert SECRET_ENV in caplog.text
    answer = await sharing(unproven, IDENTITY)
    assert (answer.status_code, answer.json()["sign_in_proxy_unproven"]) == (200, True)

    monkeypatch.setenv(SECRET_ENV, SECRET)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        proven = server()
        refused = await sharing(proven, IDENTITY)
        answer = await sharing(proven, PROVEN)
    assert refused.status_code == 401
    assert (answer.status_code, answer.json()["sign_in_proxy_unproven"]) == (200, False)
    assert SECRET not in caplog.text and "SECURITY" not in caplog.text
