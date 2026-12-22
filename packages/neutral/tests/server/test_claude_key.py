"""A person's own Claude key: stored encrypted, read only for them, refused when unusable."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.server.test_credential_store import _store
from zof_neutral.server.claude_key import (
    ClaudeKeyRejectedError,
    ClaudeKeys,
    check_claude_key,
)
from zof_neutral.server.routes._agent_origin import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server.routes.connections_claude import PREFIX, create_claude_key_router

KEY = "sk-ant-api03-fake-person-key-0001112223334445556667"
SAME_ORIGIN = {"Origin": "http://localhost:8000"}


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("sk-ant-oat01-fake-subscription-token-000111222333", "subscription_token"),
        ("short", "malformed"),
        ("has spaces in the middle of it 0123456789", "malformed"),
    ],
)
def test_only_api_keys_are_accepted(value: str, problem: str) -> None:
    with pytest.raises(ClaudeKeyRejectedError) as caught:
        check_claude_key(value)
    assert caught.value.problem == problem
    assert value not in str(caught.value)


def test_a_key_resolves_only_for_its_owner_and_only_while_switched_on(db_uri: str) -> None:
    switch = {"on": True}
    keys = ClaudeKeys(_store(db_uri), lambda _user: switch["on"])
    keys.save("alice@example.com", f"  {KEY}\n")
    assert keys.resolve("alice@example.com") == {"api_key": KEY}
    assert keys.resolve("bob@example.com") is None
    status = keys.status("alice@example.com")
    assert status is not None and status.secret is None
    switch["on"] = False
    assert keys.resolve("alice@example.com") is None
    switch["on"] = True
    assert keys.remove("alice@example.com") is True
    assert keys.resolve("alice@example.com") is None


def _client(db_uri: str, *, enabled: bool = True) -> TestClient:
    app = FastAPI()
    app.state.claude_keys = ClaudeKeys(_store(db_uri), lambda _user: enabled)
    app.include_router(create_claude_key_router(None))
    return TestClient(app)


def test_settings_save_show_and_remove_a_key_without_ever_returning_it(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = _client(db_uri)
    assert client.get(f"{PREFIX}/status").json() == {
        "enabled": True,
        "connected": False,
        "connected_at": None,
        "server_credential": None,
        "sandboxes_without_claude": [],
    }
    saved = client.put(PREFIX, json={"api_key": KEY}, headers=SAME_ORIGIN)
    assert saved.status_code == 200, saved.text
    status = client.get(f"{PREFIX}/status")
    assert status.json()["connected"] is True
    assert status.headers["cache-control"] == "no-store"
    assert KEY not in status.text + saved.text
    removed = client.delete(PREFIX, headers=SAME_ORIGIN)
    assert removed.json() == {"disconnected": True}
    assert client.get(f"{PREFIX}/status").json()["connected"] is False
    assert KEY not in caplog.text


def test_a_subscription_token_is_refused_with_a_plain_reason(db_uri: str) -> None:
    client = _client(db_uri)
    token = "sk-ant-oat01-fake-subscription-token-000111222333"
    reply = client.put(PREFIX, json={"api_key": token}, headers=SAME_ORIGIN)
    assert reply.status_code == 400
    assert "subscription token" in reply.json()["detail"]
    assert token not in reply.text
    assert client.get(f"{PREFIX}/status").json()["connected"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"api_key": "sk-ant-api03-" + "x" * 2000},
        {"api_key": KEY, "extra": KEY},
        {"key": KEY},
        {"api_key": 12345},
    ],
    ids=["too-long", "extra-field", "wrong-field", "not-a-string"],
)
def test_a_bad_body_gets_a_plain_422_that_never_echoes_it(db_uri: str, body: object) -> None:
    client = _client(db_uri)
    reply = client.put(PREFIX, json=body, headers=SAME_ORIGIN)
    assert reply.status_code == 422
    assert reply.json() == {
        "code": "invalid_claude_key_request",
        "detail": "That doesn't look like a Claude API key. Copy it again from the Claude "
        "Console.",
    }
    assert reply.headers["cache-control"] == "no-store"
    assert KEY not in reply.text and "xxxxxxxx" not in reply.text
    assert client.get(f"{PREFIX}/status").json()["connected"] is False


def test_a_body_that_is_not_json_gets_the_same_plain_422(db_uri: str) -> None:
    client = _client(db_uri)
    reply = client.put(
        PREFIX,
        content=f'{{"api_key": "{KEY}"',
        headers={**SAME_ORIGIN, "Content-Type": "application/json"},
    )
    assert reply.status_code == 422
    assert reply.json()["code"] == "invalid_claude_key_request"
    assert KEY not in reply.text


def test_an_agent_cannot_read_set_or_remove_a_key(db_uri: str) -> None:
    client = _client(db_uri)
    agent = {**SAME_ORIGIN, ORCHESTRATION_SOURCE_HEADER: "session-1"}
    assert client.get(f"{PREFIX}/status", headers=agent).status_code == 403
    assert client.put(PREFIX, json={"api_key": KEY}, headers=agent).status_code == 403
    assert client.delete(PREFIX, headers=agent).status_code == 403


def test_a_cross_site_write_is_refused(db_uri: str) -> None:
    client = _client(db_uri)
    reply = client.put(PREFIX, json={"api_key": KEY}, headers={"Origin": "https://evil.example"})
    assert reply.status_code == 403
    assert client.get(f"{PREFIX}/status").json()["connected"] is False


def test_with_the_admin_switch_off_nothing_can_be_saved_but_a_key_can_be_removed(
    db_uri: str,
) -> None:
    on = _client(db_uri)
    assert on.put(PREFIX, json={"api_key": KEY}, headers=SAME_ORIGIN).status_code == 200
    off = _client(db_uri, enabled=False)
    assert off.get(f"{PREFIX}/status").json() == {
        "enabled": False,
        "connected": False,
        "connected_at": None,
        "server_credential": None,
        "sandboxes_without_claude": [],
    }
    assert off.put(PREFIX, json={"api_key": KEY}, headers=SAME_ORIGIN).status_code == 403
    assert off.delete(PREFIX, headers=SAME_ORIGIN).json() == {"disconnected": True}


def test_without_a_credential_store_settings_says_so(db_uri: str) -> None:
    app = FastAPI()
    app.state.claude_keys = None
    app.include_router(create_claude_key_router(None))
    client = TestClient(app)
    assert client.get(f"{PREFIX}/status").json()["enabled"] is False
    assert client.put(PREFIX, json={"api_key": KEY}, headers=SAME_ORIGIN).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "features", "offered"),
    [
        ("kubernetes", None, True),
        ("kubernetes", "-own_claude_key", False),
        ("agent_sandbox", None, False),
    ],
    ids=["proxied-boxes", "admin-switched-off", "boxes-without-a-proxy"],
)
async def test_settings_offer_the_key_only_where_the_proxy_can_add_it(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    provider: str,
    features: str | None,
    offered: bool,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from zof_neutral.runtime.agent_cache import AgentCache
    from zof_neutral.server.app import create_app
    from zof_neutral.server.claude_key import CLAUDE_KEY_CREDENTIAL
    from zof_neutral.server.feature_flags import resolve_feature_flags
    from zof_neutral.server.managed_hosts import parse_sandbox_config
    from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.host_store import HostStore

    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    store = _store(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {"provider": provider, "server_url": "https://test.example.com"}
        ),
        claude_key_store=store,
        feature_flags=resolve_feature_flags(
            {} if features is None else {"ZOF_NEUTRAL_FEATURES": features}
        ),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        info = (await client.get("/v1/info")).json()
    assert ("claude" in info["enabled_connections"]) is offered
    resolver = app.state.sandbox_config.owner_credentials.get(CLAUDE_KEY_CREDENTIAL)
    assert (resolver is not None) is (provider == "kubernetes")
    if resolver is not None:
        app.state.claude_keys._store.upsert(
            "local", "claude-api-key", secret={"api_key": KEY}, metadata={}
        )
        # Switched off, a saved key is never handed to a box.
        assert (resolver("local") is not None) is offered


def test_status_says_whether_the_server_has_its_own_credential_never_its_value(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from zof_neutral.server.claude_key import ServerClaudeCredential

    token = "sk-ant-oat01-fake-server-subscription-token-0001112223"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    client = _client(db_uri)
    client.app.state.sandbox_config = SimpleNamespace(  # type: ignore[attr-defined]
        server_claude=ServerClaudeCredential("subscription_token", "env:CLAUDE_CODE_OAUTH_TOKEN")
    )
    status = client.get(f"{PREFIX}/status")
    assert status.json()["server_credential"] == "subscription_token"
    assert token not in status.text and "CLAUDE_CODE_OAUTH_TOKEN" not in status.text


def test_status_names_the_sandboxes_where_this_person_has_no_claude(db_uri: str) -> None:
    from zof_neutral.server.claude_key import CLAUDE_KEY_CREDENTIAL
    from zof_neutral.server.managed_hosts import parse_sandbox_config

    client = _client(db_uri)
    deployment = parse_sandbox_config(
        {"provider": "docker", "server_url": "https://test.example.com"}
    )
    assert deployment is not None
    keys = client.app.state.claude_keys  # type: ignore[attr-defined]
    deployment.owner_credentials = {CLAUDE_KEY_CREDENTIAL: keys.resolve}
    client.app.state.sandbox_config = deployment  # type: ignore[attr-defined]
    assert client.get(f"{PREFIX}/status").json()["sandboxes_without_claude"] == ["docker"]
    client.put(PREFIX, json={"api_key": KEY}, headers=SAME_ORIGIN)
    assert client.get(f"{PREFIX}/status").json()["sandboxes_without_claude"] == []
