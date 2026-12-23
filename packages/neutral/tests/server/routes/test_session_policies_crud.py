"""Tests for the session policies CRUD routes.

Routes: ``/v1/sessions/{session_id}/policies[/{policy_id}]``

The session policies router is only mounted when ``create_app`` receives
a ``policy_store``. These tests use the shared policy app with a route-only client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from zof_neutral.db.utils import generate_agent_id
from zof_neutral.runtime import get_caps
from zof_neutral.runtime.policies.builder import invalidate_default_policy_specs_cache
from zof_neutral.runtime.policies.command_check import CODEX_HOOKS_NOTICE, CODEX_LIMITS_NOTICE
from zof_neutral.server.routes import session_policies
from zof_neutral.spec.types import FunctionPolicySpec, FunctionRef
from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from zof_neutral.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from zof_neutral.util.command_check import HOOK_LABEL_KEY, HOOK_REASON_LABEL_KEY


@pytest_asyncio.fixture()
async def client(policy_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the policy-enabled app."""
    transport = httpx.ASGITransport(app=policy_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture()
async def session_id(db_uri: str) -> str:
    """Seed a test agent and conversation, return the session ID."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="policy-test-agent", bundle_location="test:///bundle")
    conv = conv_store.create_conversation(agent_id=agent_id)
    return conv.id


def _policy_payload(**overrides: object) -> dict:
    """Build a valid CreateSessionPolicyRequest payload."""
    base: dict = {
        "name": "test_url_policy",
        "type": "url",
        "handler": "https://example.com/policies/eval",
    }
    base.update(overrides)  # type: ignore[arg-type]
    return base


# ── POST /sessions/{session_id}/policies ──────────────────────────────


async def test_create_session_policy(client: httpx.AsyncClient, session_id: str) -> None:
    """Creating a session URL policy returns the policy object."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "test_url_policy"
    assert body["type"] == "url"
    assert body["object"] == "session.policy"
    assert body["source"] == "session"
    assert len(body["id"]) == 32


async def test_create_session_policy_duplicate_name(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """Duplicate policy name within a session returns 409."""
    await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload(name="dup"))
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies", json=_policy_payload(name="dup")
    )
    assert resp.status_code == 409


async def test_create_session_policy_nonexistent_session(
    client: httpx.AsyncClient,
) -> None:
    """Creating a policy for a nonexistent session returns 404."""
    resp = await client.post(
        "/v1/sessions/ad563e906854634c49e1a6fd2fbb31d4/policies",
        json=_policy_payload(),
    )
    assert resp.status_code == 404


async def test_create_session_policy_unregistered_python(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """A python policy with unregistered handler is rejected."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(
            name="bad_py",
            type="python",
            handler="some.unregistered.handler",
        ),
    )
    assert resp.status_code == 400


@pytest.mark.usefixtures("restore_recursion_limit")
async def test_create_session_cel_policy_rejects_expression_failing_on_a_phase(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """A CEL policy that cannot evaluate on some event type is not stored."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(
            name="unguarded_cel",
            type="python",
            handler="zof_neutral.policies.builtins.cel.cel_policy",
            factory_params={
                "expression": 'event.data.name == "sys_os_shell" ? {"result": "DENY"} : null'
            },
        ),
    )
    assert resp.status_code == 400
    assert "fails to evaluate a request event" in resp.json()["error"]["message"]
    listed = await client.get(f"/v1/sessions/{session_id}/policies")
    assert [p for p in listed.json()["data"] if p["source"] == "session"] == []


@pytest.mark.usefixtures("restore_recursion_limit")
async def test_create_session_cel_policy_accepts_guarded_expression(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """A CEL policy that evaluates on every event type is stored."""
    expression = (
        'event.type == "tool_call" && event.data.name == "sys_os_shell"'
        ' ? {"result": "DENY"} : null'
    )
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(
            name="guarded_cel",
            type="python",
            handler="zof_neutral.policies.builtins.cel.cel_policy",
            factory_params={"expression": expression},
        ),
    )
    assert resp.status_code == 200
    assert resp.json()["factory_params"] == {"expression": expression}


# ── GET /sessions/{session_id}/policies ───────────────────────────────


async def test_list_session_policies(client: httpx.AsyncClient, session_id: str) -> None:
    """Listing session policies returns an object list."""
    resp = await client.get(f"/v1/sessions/{session_id}/policies")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    assert isinstance(body["data"], list)


async def test_list_session_policies_after_create(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """Created policies appear in the list with source='session'."""
    create_resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    pid = create_resp.json()["id"]

    resp = await client.get(f"/v1/sessions/{session_id}/policies")
    assert resp.status_code == 200
    session_policies = [p for p in resp.json()["data"] if p["source"] == "session"]
    ids = [p["id"] for p in session_policies]
    assert pid in ids


async def test_list_session_policies_nonexistent_session(
    client: httpx.AsyncClient,
) -> None:
    """Listing policies for a nonexistent session returns 404."""
    resp = await client.get("/v1/sessions/ad563e906854634c49e1a6fd2fbb31d4/policies")
    assert resp.status_code == 404


# ── GET /sessions/{session_id}/policies/{policy_id} ───────────────────


async def test_get_session_policy(client: httpx.AsyncClient, session_id: str) -> None:
    """Get a specific session policy by ID."""
    create_resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    pid = create_resp.json()["id"]

    resp = await client.get(f"/v1/sessions/{session_id}/policies/{pid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == pid


async def test_get_session_policy_not_found(client: httpx.AsyncClient, session_id: str) -> None:
    """Getting a nonexistent policy returns 404."""
    resp = await client.get(f"/v1/sessions/{session_id}/policies/087a5ba1a5c50583fc5bd2e3f035d3df")
    assert resp.status_code == 404


# ── PATCH /sessions/{session_id}/policies/{policy_id} ─────────────────


async def test_update_session_policy(client: httpx.AsyncClient, session_id: str) -> None:
    """Patching a policy's name returns the updated policy."""
    create_resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    pid = create_resp.json()["id"]

    resp = await client.patch(
        f"/v1/sessions/{session_id}/policies/{pid}",
        json={"name": "renamed"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed"


async def test_update_session_policy_not_found(client: httpx.AsyncClient, session_id: str) -> None:
    """Patching a nonexistent policy returns 404."""
    resp = await client.patch(
        f"/v1/sessions/{session_id}/policies/087a5ba1a5c50583fc5bd2e3f035d3df",
        json={"name": "new_name"},
    )
    assert resp.status_code == 404


async def test_update_session_policy_toggle_enabled(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """Disabling a session policy."""
    create_resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    pid = create_resp.json()["id"]

    resp = await client.patch(
        f"/v1/sessions/{session_id}/policies/{pid}",
        json={"enabled": False},
    )
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


# ── DELETE /sessions/{session_id}/policies/{policy_id} ────────────────


async def test_delete_session_policy(client: httpx.AsyncClient, session_id: str) -> None:
    """Deleting a session policy returns deleted: true."""
    create_resp = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json=_policy_payload(),
    )
    pid = create_resp.json()["id"]

    resp = await client.delete(f"/v1/sessions/{session_id}/policies/{pid}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    # Verify it's gone from the session policies
    get_resp = await client.get(f"/v1/sessions/{session_id}/policies/{pid}")
    assert get_resp.status_code == 404


# ── Telemetry ─────────────────────────────────────────────────────────


async def test_create_session_policy_emits_telemetry(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """``POST /v1/sessions/{id}/policies`` emits a ``PolicyRegisteredEvent`` with scope='session'."""  # noqa: E501
    from zof_neutral.telemetry.events import PolicyRegisteredEvent

    with patch("zof_neutral.server.routes.session_policies._tel_emit") as mock_emit:
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies",
            json=_policy_payload(),
        )
    assert resp.status_code == 200

    mock_emit.assert_called_once()
    event = mock_emit.call_args[0][0]
    assert isinstance(event, PolicyRegisteredEvent)
    assert event.scope == "session"
    assert event.session_id == session_id
    assert event.handler == "https://example.com/policies/eval"
    assert event.policy_type == "url"


async def test_create_session_policy_no_telemetry_on_error(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """``POST /v1/sessions/{id}/policies`` does not emit telemetry when the request fails."""
    with patch("zof_neutral.server.routes.session_policies._tel_emit") as mock_emit:
        # Duplicate name → 409 before the emit block is reached.
        await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload(name="dup"))
        mock_emit.reset_mock()
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies", json=_policy_payload(name="dup")
        )
    assert resp.status_code == 409
    mock_emit.assert_not_called()


# ── Audit logging ─────────────────────────────────────────────────────


async def test_create_session_policy_logs_audit(
    client: httpx.AsyncClient,
    session_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``POST /v1/sessions/{id}/policies`` emits an audit log line."""
    import logging

    with caplog.at_level(logging.INFO, logger="zof_neutral.server.routes.session_policies"):
        resp = await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload())
    assert resp.status_code == 200
    pid = resp.json()["id"]
    assert "session_policies/create" in caplog.text
    assert pid in caplog.text
    assert session_id in caplog.text
    assert "(single-user)" in caplog.text


async def test_update_session_policy_logs_audit(
    client: httpx.AsyncClient,
    session_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``PATCH /v1/sessions/{id}/policies/{pid}`` emits an audit log line."""
    import logging

    create_resp = await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload())
    pid = create_resp.json()["id"]
    with caplog.at_level(logging.INFO, logger="zof_neutral.server.routes.session_policies"):
        resp = await client.patch(
            f"/v1/sessions/{session_id}/policies/{pid}", json={"name": "renamed"}
        )
    assert resp.status_code == 200
    assert "session_policies/update" in caplog.text
    assert pid in caplog.text
    assert session_id in caplog.text
    assert "(single-user)" in caplog.text


async def test_delete_session_policy_logs_audit(
    client: httpx.AsyncClient,
    session_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``DELETE /v1/sessions/{id}/policies/{pid}`` emits an audit log line."""
    import logging

    create_resp = await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload())
    pid = create_resp.json()["id"]
    with caplog.at_level(logging.INFO, logger="zof_neutral.server.routes.session_policies"):
        resp = await client.delete(f"/v1/sessions/{session_id}/policies/{pid}")
    assert resp.status_code == 200
    assert "session_policies/delete" in caplog.text
    assert pid in caplog.text
    assert session_id in caplog.text
    assert "(single-user)" in caplog.text


# ── What command policies can't do in a session ───────────────────────

_BLAST_RADIUS = "zof_neutral.policies.builtins.orchestration.blast_radius"


async def _command_check(client: httpx.AsyncClient, session_id: str) -> dict | None:
    resp = await client.get(f"/v1/sessions/{session_id}/policies")
    assert resp.status_code == 200
    return resp.json()["command_check"]


@pytest.fixture()
def codex_session_id(db_uri: str, session_id: str) -> str:
    SqlAlchemyConversationStore(db_uri).update_conversation(session_id, harness_override="codex")
    return session_id


async def test_a_session_policy_on_commands_brings_the_notice(
    client: httpx.AsyncClient, codex_session_id: str
) -> None:
    before = await _command_check(client, codex_session_id)
    assert before is not None
    assert before["policy_notice"].startswith("Codex SDK doesn't check")
    assert before["session_notice"] is None

    created = await client.post(
        f"/v1/sessions/{codex_session_id}/policies",
        json={"name": "p", "type": "python", "handler": _BLAST_RADIUS, "factory_params": {}},
    )
    assert created.status_code == 200

    after = await _command_check(client, codex_session_id)
    assert after is not None
    assert after["session_notice"].startswith("Codex SDK doesn't check")


@pytest.mark.parametrize("where", ["admin", "config"])
async def test_a_server_policy_on_commands_brings_the_notice(
    client: httpx.AsyncClient, codex_session_id: str, where: str
) -> None:
    config = []
    if where == "admin":
        created = await client.post(
            "/v1/policies",
            json={"name": "p", "type": "python", "handler": _BLAST_RADIUS, "factory_params": {}},
        )
        assert created.status_code == 200
    else:
        config = [
            FunctionPolicySpec(
                name="p", on=None, function=FunctionRef(path=_BLAST_RADIUS, arguments={})
            )
        ]
    with patch.object(get_caps(), "default_policies", config):
        check = await _command_check(client, codex_session_id)

    assert check is not None
    assert check["session_notice"].startswith("Codex SDK doesn't check")


async def test_a_fully_checked_agent_brings_no_notice(
    client: httpx.AsyncClient, db_uri: str, session_id: str
) -> None:
    SqlAlchemyConversationStore(db_uri).update_conversation(
        session_id, harness_override="claude-sdk"
    )

    assert await _command_check(client, session_id) is None


async def test_an_agent_whose_policy_hook_is_off_brings_the_notice(
    client: httpx.AsyncClient, db_uri: str, session_id: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(session_id, harness_override="cursor")
    assert await _command_check(client, session_id) is None

    for hook_off, noticed in (("cursor", True), ("hermes", False), ("", False)):
        patched = await client.patch(
            f"/v1/sessions/{session_id}", json={"labels": {HOOK_LABEL_KEY: hook_off}}
        )
        assert patched.status_code == 200
        check = await _command_check(client, session_id)
        assert (check is not None) == noticed, hook_off
        assert not noticed or check["policy_notice"].startswith("Cursor doesn't check")


async def test_a_checked_codex_session_says_what_is_off(
    client: httpx.AsyncClient, codex_session_id: str
) -> None:
    """The person hears it, not only the agent, and about their hooks only under a policy."""
    invalidate_default_policy_specs_cache()
    patched = await client.patch(
        f"/v1/sessions/{codex_session_id}", json={"labels": {HOOK_LABEL_KEY: "codex:on"}}
    )
    assert patched.status_code == 200
    check = await _command_check(client, codex_session_id)
    assert check == {"policy_notice": None, "session_notice": CODEX_LIMITS_NOTICE}

    created = await client.post(
        f"/v1/sessions/{codex_session_id}/policies",
        json={"name": "p", "type": "python", "handler": _BLAST_RADIUS, "factory_params": {}},
    )
    assert created.status_code == 200

    check = await _command_check(client, codex_session_id)
    both = f"{CODEX_LIMITS_NOTICE} {CODEX_HOOKS_NOTICE}"
    assert check == {"policy_notice": None, "session_notice": both}


async def test_an_agent_that_cannot_be_loaded_counts_as_unchecked(
    client: httpx.AsyncClient, session_id: str
) -> None:
    check = await _command_check(client, session_id)

    assert check is not None
    assert check["policy_notice"].startswith("This agent doesn't check")


async def test_a_sub_agent_that_is_not_checked_brings_the_notice(
    client: httpx.AsyncClient, db_uri: str, session_id: str
) -> None:
    """A policy on a session also applies to the agents it starts."""
    invalidate_default_policy_specs_cache()
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.update_conversation(session_id, harness_override="claude-sdk")
    assert parent is not None
    assert await _command_check(client, session_id) is None
    for _ in range(2):
        child = store.create_conversation(
            kind="sub_agent", parent_conversation_id=session_id, agent_id=parent.agent_id
        )
        store.update_conversation(child.id, harness_override="codex")

    before = await _command_check(client, session_id)
    assert before is not None
    assert before["policy_notice"].startswith("Codex SDK doesn't check")
    assert before["policy_notice"].count("Codex SDK") == 1
    assert before["session_notice"] is None

    created = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json={"name": "p", "type": "python", "handler": _BLAST_RADIUS, "factory_params": {}},
    )
    assert created.status_code == 200
    after = await _command_check(client, session_id)
    assert after is not None
    assert after["session_notice"].startswith("Codex SDK doesn't check")


async def test_a_hook_that_is_off_counts_for_every_policy(
    client: httpx.AsyncClient, db_uri: str, session_id: str
) -> None:
    """Without its hook an agent skips the policies on its other tools too."""
    invalidate_default_policy_specs_cache()
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(session_id, harness_override="codex-native")
    created = await client.post(f"/v1/sessions/{session_id}/policies", json=_policy_payload())
    assert created.status_code == 200
    labels = {HOOK_LABEL_KEY: "codex-native", HOOK_REASON_LABEL_KEY: "Upgrade Codex."}
    store.set_labels(session_id, labels)

    check = await _command_check(client, session_id)

    assert check is not None
    assert check["session_notice"].endswith("so your policies can't stop them. Upgrade Codex.")


async def test_a_session_with_more_agents_than_are_read_says_so(
    client: httpx.AsyncClient, db_uri: str, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalidate_default_policy_specs_cache()
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.update_conversation(session_id, harness_override="claude-sdk")
    assert parent is not None
    for _ in range(2):
        child = store.create_conversation(
            kind="sub_agent", parent_conversation_id=session_id, agent_id=parent.agent_id
        )
        store.update_conversation(child.id, harness_override="claude-sdk")
    monkeypatch.setattr(session_policies, "_MAX_TREE", 3)
    assert await _command_check(client, session_id) is None

    monkeypatch.setattr(session_policies, "_MAX_TREE", 2)
    unread = "This session has too many agents to look at each, so some may not be checked."
    assert await _command_check(client, session_id) == {
        "policy_notice": unread,
        "session_notice": None,
    }

    created = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json={"name": "p", "type": "python", "handler": _BLAST_RADIUS, "factory_params": {}},
    )
    assert created.status_code == 200
    after = await _command_check(client, session_id)
    assert after is not None
    assert after["session_notice"] == unread
