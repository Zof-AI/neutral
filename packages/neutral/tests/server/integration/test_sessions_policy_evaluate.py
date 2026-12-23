"""
Integration tests for ``POST /v1/sessions/{id}/policies/evaluate``.

The endpoint receives proto-compatible ``EvaluationRequest`` JSON,
evaluates policies via the policy engine, and returns an
``EvaluationResponse`` with the verdict. Used by Claude Code's
``PreToolUse`` / ``PostToolUse`` command hooks to enforce admin
policies on native tools.

Tests cover:

- TOOL_CALL ALLOW: no matching policy → ``POLICY_ACTION_ALLOW``.
- TOOL_CALL DENY: ``default_policies`` deny → ``POLICY_ACTION_DENY``
  with reason.
- TOOL_RESULT DENY: tool result policy fires.
- Missing session → 404.
- Malformed body → 400.
- Unknown event type → 400.

Uses the shared ``client`` fixture from ``packages/neutral/tests/server/conftest.py``
(real stores + mock LLM).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from tests.server.helpers import (
    HANDED_OFF_SENTENCE,
    ROOM_STATES,
    CapturingRunnerClient,
    create_test_agent,
    handed_off_state,
    room_state,
)
from tests.server.helpers import create_session_for_agent as _create_session
from tests.server.helpers import policy_tool_call_request as _tool_call_request
from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS
from zof_neutral.policies.builtins._shell_calls import shell_call
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.runtime import get_caps, session_stream
from zof_neutral.runtime.caps import RuntimeCaps
from zof_neutral.server.room_direct_writes import (
    ROOM_JOINING,
    ROOM_TERMINAL_CLOSED,
    room_joining,
)
from zof_neutral.server.routes import sessions as sessions_routes
from zof_neutral.spec.types import FunctionPolicySpec, FunctionRef
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.terminal_line import TERMINAL_LINE_KEY, TERMINAL_LINE_PARAM, TerminalLine

pytestmark = pytest.mark.asyncio


# ── Policy callables ────────────────────────────────────────


def _deny_bash_tool(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies Bash tool calls.

    :param event: V0 event dict.
    :returns: DENY for Bash tool calls, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return {"result": "ALLOW"}
    data = event.get("data")
    tool = data.get("name", "") if isinstance(data, dict) else ""
    if tool == "Bash":
        return {
            "result": "DENY",
            "reason": "Bash is blocked by admin policy.",
        }
    return {"result": "ALLOW"}


def _deny_bash_tool_result(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies tool RESULTS from Bash, scoped by tool name.

    Reads the name from the container the engine populates, so it fires only
    when the route resolved a tool name for this phase — which is what makes
    the normalization of alternative wire spellings observable.

    :param event: V0 event dict.
    :returns: DENY for Bash tool results, ALLOW otherwise.
    """
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    # ``target`` is the resolved tool name in the V0 event dict.
    if event.get("target") == "Bash":
        return {"result": "DENY", "reason": "Bash results are blocked."}
    return {"result": "ALLOW"}


def _deny_sensitive_output(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies tool results containing ``SECRET``.

    :param event: V0 event dict.
    :returns: DENY if tool result contains SECRET, ALLOW otherwise.
    """
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    data = event.get("data")
    result = data.get("result", "") if isinstance(data, dict) else str(data)
    if isinstance(result, str) and "SECRET" in result:
        return {
            "result": "DENY",
            "reason": "Output contains sensitive data.",
        }
    return {"result": "ALLOW"}


def _deny_large_llm_request(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies LLM requests with more than 100 messages.

    :param event: V0 event dict.
    :returns: DENY for large requests, ALLOW otherwise.
    """
    if event.get("type") != "llm_request":
        return {"result": "ALLOW"}
    data = event.get("data")
    count = data.get("messages_count", 0) if isinstance(data, dict) else 0
    if isinstance(count, int) and count > 100:
        return {
            "result": "DENY",
            "reason": f"LLM request too large: {count} messages",
        }
    return {"result": "ALLOW"}


def _deny_llm_response_with_pii(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies LLM responses containing ``SSN``.

    :param event: V0 event dict.
    :returns: DENY if response text contains SSN, ALLOW otherwise.
    """
    if event.get("type") != "llm_response":
        return {"result": "ALLOW"}
    data = event.get("data")
    text = data.get("text_preview", "") if isinstance(data, dict) else ""
    if isinstance(text, str) and "SSN" in text:
        return {
            "result": "DENY",
            "reason": "LLM response contains PII.",
        }
    return {"result": "ALLOW"}


def _deny_blocked_actor(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies if ``run_as`` is ``blocked@test.com``.

    :param event: V0 event dict.
    :returns: DENY when actor matches, ALLOW otherwise.
    """
    actor = event.get("context", {}).get("actor", {})
    if actor.get("run_as") == "blocked@test.com":
        return {"result": "DENY", "reason": "Blocked user"}
    return {"result": "ALLOW"}


def _ask_for_bash(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that requires human approval (ASK) for Bash tool calls.

    :param event: V0 event dict.
    :returns: ASK for Bash tool calls, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return {"result": "ALLOW"}
    data = event.get("data")
    tool = data.get("name", "") if isinstance(data, dict) else ""
    if tool == "Bash":
        return {"result": "ASK", "reason": "Approve running Bash?"}
    return {"result": "ALLOW"}


# ── Helpers ─────────────────────────────────────────────────


def _tool_result_request(
    result: str = "",
    tool_name: str = "Bash",
) -> dict[str, Any]:
    """
    Build a PHASE_TOOL_RESULT EvaluationRequest.

    :param result: Tool result string.
    :param tool_name: Original tool name for request_data.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_TOOL_RESULT",
            "target": "",
            "data": {"result": result},
            "context": {},
            "request_data": {"name": tool_name, "arguments": {}},
        },
    }


def _llm_request_payload(
    model: str = "gpt-4o",
    messages_count: int = 10,
) -> dict[str, Any]:
    """
    Build a PHASE_LLM_REQUEST EvaluationRequest.

    :param model: Model name for the LLM call.
    :param messages_count: Number of messages in the prompt.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_LLM_REQUEST",
            "data": {
                "model": model,
                "messages_count": messages_count,
                "tools_count": 5,
                "system_prompt_preview": "You are a helpful assistant.",
            },
            "context": {},
        },
    }


def _llm_response_payload(
    text_preview: str = "Hello!",
    tool_calls_count: int = 0,
) -> dict[str, Any]:
    """
    Build a PHASE_LLM_RESPONSE EvaluationRequest.

    :param text_preview: Preview of the LLM response text.
    :param tool_calls_count: Number of tool calls in the response.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_LLM_RESPONSE",
            "data": {
                "model": "gpt-4o",
                "text_preview": text_preview,
                "tool_calls_count": tool_calls_count,
            },
            "context": {},
        },
    }


# ── Tests ───────────────────────────────────────────────────


async def test_tool_call_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A tool call with no matching policy returns ALLOW.

    The agent has no guardrails and no default_policies are configured,
    so the engine returns ALLOW for any tool call. If the endpoint
    crashed or returned the wrong action, this would fail.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    # No policies → ALLOW (the default engine result).
    assert body["result"] == "POLICY_ACTION_ALLOW"
    assert "reason" not in body
    # The allow cache is opt-in: no window unless the operator configures one.
    assert "allow_cache_seconds" not in body


def _patch_allow_cache(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Any,
    default_policies: list[FunctionPolicySpec] | None = None,
) -> None:
    """Install *resolver* as the caps' native hook allow-cache window."""
    patched_caps = RuntimeCaps(
        execution_timeout=get_caps().execution_timeout,
        default_policies=default_policies or [],
        native_hook_allow_cache_seconds=resolver,
    )
    monkeypatch.setattr("zof_neutral.server.routes.sessions.get_caps", lambda: patched_caps)


async def test_no_policy_allow_carries_configured_cache_window(
    app: Any,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no policies and rooms off, ALLOW tells the runner how long it may reuse the answer."""
    _patch_allow_cache(monkeypatch, lambda: 30.0)
    # With rooms on every call is asked about (test_with_rooms_on_no_answer_opens_the_allow_cache).
    room_state(app.state, "flag_off")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "result": "POLICY_ACTION_ALLOW",
        "allow_cache_seconds": 30.0,
        "policy_applies": False,
    }


async def test_the_answer_says_whether_any_policy_applies(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking only that judges no call, so it never opens an approval."""
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    lookup = {"event": {"type": "PHASE_POLICY_LOOKUP", "data": {}}}
    url = f"/v1/sessions/{session_id}/policies/evaluate"

    assert (await client.post(url, json=lookup)).json()["policy_applies"] is False
    called = await client.post(url, json=_tool_call_request("Read"))
    assert called.json()["policy_applies"] is False

    function = FunctionRef(path=f"{__name__}._deny_bash_tool")
    policy = FunctionPolicySpec(name="p", on=None, function=function)
    _patch_allow_cache(monkeypatch, lambda: 0.0, default_policies=[policy])

    assert (await client.post(url, json=lookup)).json()["policy_applies"] is True
    called = await client.post(url, json=_tool_call_request("Read"))
    assert called.json().get("policy_applies") is not False


async def test_engine_allow_never_carries_cache_window(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ALLOW decided by real policies must not let the runner skip later calls.

    Read is allowed by the deny-Bash policy, but a cached ALLOW would let the
    next Bash call through without evaluation.
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    _patch_allow_cache(monkeypatch, lambda: 30.0, default_policies=[deny_bash_policy])
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_ALLOW"
    assert "allow_cache_seconds" not in body


async def test_tool_call_deny_with_default_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A default_policy that denies Bash returns DENY with reason.

    This exercises the full path: route handler → get_conversation →
    agent lookup → build_policy_engine(default_policies=...) → evaluate
    → DENY response. If any link in this chain breaks (e.g. the
    conversation_store.get() bug), this test fails.
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_bash_policy],
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Bash → DENY by the admin policy.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Bash"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert (
        body["reason"] == "Denied by policy 'admin__deny_bash': Bash is blocked by admin policy."
    )

    # Read → ALLOW (the policy only denies Bash).
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp2.status_code == 200
    assert resp2.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_deny_verdict_log_carries_deciding_policy_workspace_id(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    The DENY verdict log names the *deciding policy's own* workspace id.

    The denying policy carries ``workspace_id`` (as ``_stored_policy_to_spec``
    stamps it from the stored row). The value logged is sourced from the
    policy, not the ambient request — proven here by giving the policy a
    distinctive id while the request context stays at the OSS default (0).
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        # Stand in for a stored row owned by this workspace; distinct from
        # the request's current_workspace_id() (0) so the source is provable.
        workspace_id=7780,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_bash_policy],
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    with caplog.at_level(logging.INFO, logger="zof_neutral.server.routes.sessions"):
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    assert resp.status_code == 200
    assert resp.json()["result"] == "POLICY_ACTION_DENY"

    verdict_logs = [
        r.getMessage() for r in caplog.records if "policy_eval_verdict" in r.getMessage()
    ]
    assert verdict_logs, "expected a policy_eval_verdict log for the DENY"
    assert "policy_workspace=7780" in verdict_logs[0], verdict_logs[0]


async def test_tool_result_deny_with_default_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A TOOL_RESULT phase policy that denies sensitive output returns DENY.

    Verifies the endpoint correctly handles PHASE_TOOL_RESULT events
    and passes ``request_data`` through to the engine context.
    """
    deny_sensitive = FunctionPolicySpec(
        name="admin__deny_sensitive_output",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_sensitive_output"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_sensitive],
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Tool result with SECRET → DENY.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_result_request("output contains SECRET data"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert (
        body["reason"]
        == "Denied by policy 'admin__deny_sensitive_output': Output contains sensitive data."
    )

    # Clean tool result → ALLOW.
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_result_request("normal output"),
    )
    assert resp2.status_code == 200
    assert resp2.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_missing_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    Evaluating a policy against a non-existent session returns 404.

    If the endpoint silently defaulted to ALLOW on missing sessions,
    an attacker could bypass policies by guessing session ids.
    """
    resp = await client.post(
        "/v1/sessions/nonexistent_session_id/policies/evaluate",
        json=_tool_call_request(),
    )
    assert resp.status_code == 404


async def test_malformed_body_returns_400(
    client: httpx.AsyncClient,
) -> None:
    """
    A malformed body (missing ``event``) returns 400.

    If the endpoint silently accepted bad input, policy bypasses
    could go undetected.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Missing event field entirely.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"not_event": {}},
    )
    assert resp.status_code == 400

    # Unknown event type.
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"event": {"type": "PHASE_UNKNOWN", "data": {}}},
    )
    assert resp2.status_code == 400


async def test_unknown_event_type_returns_400(
    client: httpx.AsyncClient,
) -> None:
    """
    An unknown event type returns 400.

    Only PHASE_TOOL_CALL, PHASE_TOOL_RESULT, PHASE_LLM_REQUEST, and
    PHASE_LLM_RESPONSE are recognized. Anything else is a client error.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"event": {"type": "PHASE_INVALID", "data": {}}},
    )
    assert resp.status_code == 400


# ── Actor wiring tests ────────────────────────────────────────


def test_build_actor_with_user_id() -> None:
    """
    ``_build_actor`` returns ``{"run_as": user_id}`` when a user is
    authenticated. Without this, ``event.context.actor`` is always empty
    and policies that gate on identity are blind.
    """
    from zof_neutral.server.routes.sessions import _build_actor

    assert _build_actor("alice@example.com") == {"run_as": "alice@example.com"}


def test_build_actor_without_user_id() -> None:
    """
    ``_build_actor`` returns ``None`` when no user is authenticated (tests,
    legacy callers). Policies should see an empty actor dict.
    """
    from zof_neutral.server.routes.sessions import _build_actor

    assert _build_actor(None) is None


async def test_evaluate_endpoint_passes_actor_to_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The evaluate endpoint threads the authenticated user's identity into
    ``event.context.actor`` so policy callables can inspect it.

    A policy that inspects ``event["context"]["actor"]["run_as"]``
    and denies if the user is ``"blocked@test.com"`` verifies the full
    wiring from HTTP request → ``_build_actor`` → ``EvaluationContext``
    → ``FunctionPolicy`` event dict.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[policy],
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )
    # Patch _get_user_id to simulate an authenticated user.
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._get_user_id",
        lambda _req, _auth: "blocked@test.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


async def test_evaluate_server_stashed_turn_actor_overrides_request_user_id(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the server has stashed a turn-initiating actor for the session
    (set at forward time from the human's verified ``created_by``), that
    identity is used for policy evaluation instead of the HTTP request's
    ``user_id`` (the runner's service-account credential).

    No actor field in the request body is needed or trusted.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    # HTTP request carries the runner's service-account identity.
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._get_user_id",
        lambda _req, _auth: "runner-svc@example.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Simulate the server persisting the turn-initiating human's identity
    # (normally written by _forward_event_to_runner via set_labels).
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes.sessions import _TURN_ACTOR_LABEL

    await asyncio.to_thread(
        get_conversation_store().set_labels,
        session_id,
        {_TURN_ACTOR_LABEL: "blocked@test.com"},
    )

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY", (
        "persisted turn actor label should override the request user_id"
    )
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


async def test_evaluate_body_actor_field_is_ignored(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A caller cannot spoof the policy actor by injecting ``context.actor``
    into the event payload — the body field is ignored; only the
    server-stashed turn actor (or the request ``user_id``) is used.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    # HTTP request is unauthenticated; no turn actor stashed server-side.
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._get_user_id",
        lambda _req, _auth: None,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Caller tries to spoof actor via the event context body field.
    payload = _tool_call_request("Read")
    payload["event"]["context"] = {"actor": {"run_as": "blocked@test.com"}}

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=payload,
    )
    assert resp.status_code == 200
    # Policy should NOT fire — the body field is ignored, actor is None.
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW", (
        "body-injected context.actor must not influence the policy actor"
    )


async def test_evaluate_falls_back_to_request_user_id_when_no_turn_actor(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When no turn actor is stashed (direct API callers, no-auth mode),
    the HTTP request's ``user_id`` is used — no regression.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._get_user_id",
        lambda _req, _auth: "blocked@test.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


# ── Native ASK gate (URL-based elicitation) ──────────────────


async def _drain_elicitation_id(session_id: str, *, timeout_s: float = 5.0) -> str:
    """
    Block on the session SSE stream until a
    ``response.elicitation_request`` arrives; return its id.

    :param session_id: Session to subscribe to.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The published ``elicitation_id``.
    """
    async with asyncio.timeout(timeout_s):
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                eid = event.get("elicitation_id")
                assert isinstance(eid, str) and eid, f"missing id: {event!r}"
                return eid
    raise AssertionError("subscribe loop ended without an elicitation event")


def _patch_default_policies(monkeypatch: pytest.MonkeyPatch, fn_path: str) -> None:
    """
    Install a single function policy as the runtime default_policies.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param fn_path: Dotted path to the policy callable, e.g.
        ``"<module>._ask_for_bash"``.
    """
    policy = FunctionPolicySpec(
        name="admin__ask_bash",
        on=None,
        function=FunctionRef(path=fn_path),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[policy],
    )
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_create", "sys_scheduled_task_update"])
@pytest.mark.parametrize("legacy", [False, True], ids=["complete-review", "legacy"])
async def test_scheduled_changes_require_explicit_approval_without_custom_policies(
    client: httpx.AsyncClient,
    tool_name: str,
    legacy: bool,
) -> None:
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    arguments = {"prompt": "Review every issue.", "permission_mode": None}
    if tool_name == "sys_scheduled_task_update":
        arguments.update(
            {"scheduled_task_id": "0123456789abcdef0123456789abcdef", "state": "paused"}
        )
        if legacy:
            arguments.pop("prompt")
    if legacy:
        arguments.pop("permission_mode")
    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request(tool_name, arguments),
        )
    )
    try:
        # The built-in scheduled-task gate must fire even with no custom policies.
        elicitation_id = await asyncio.wait_for(drain, timeout=5)
        assert not evaluate.done()
        response = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert response.status_code == 202, response.text
        response = await asyncio.wait_for(evaluate, timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()["result"] == "POLICY_ACTION_ALLOW"
    finally:
        for task in (drain, evaluate):
            if not task.done():
                task.cancel()
        await asyncio.gather(drain, evaluate, return_exceptions=True)


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "sys_scheduled_task_create",
            {"name": "triage", "prompt": "Review every issue.", "permission_mode": None},
        ),
        ("sys_reminder_set", {"message": "Check the deploy.", "delay_seconds": 1800}),
    ],
)
async def test_scheduled_changes_skip_the_review_in_a_session_whose_mode_does_not_ask(
    client: httpx.AsyncClient,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """A Claude Code session in auto mode schedules work as it runs its other tools.

    Its launch settings reach the policy builder from the session row; no approval parks.
    """
    from zof_neutral.runtime import get_conversation_store

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    store = get_conversation_store()
    await asyncio.to_thread(
        store.update_conversation,
        session_id,
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["auto"],
    )
    await asyncio.to_thread(
        store.set_labels, session_id, {"zof_neutral.claude_native.permission_mode": "auto"}
    )
    # A regression that still asks would park the request; fail fast instead.
    response = await asyncio.wait_for(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request(tool_name, arguments),
        ),
        timeout=5,
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "POLICY_ACTION_ALLOW"


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_list", "sys_scheduled_task_delete"])
async def test_schedule_read_and_removal_do_not_require_new_approval(
    client: httpx.AsyncClient,
    tool_name: str,
) -> None:
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    # A regression that gates these tools would park the request; fail fast instead.
    response = await asyncio.wait_for(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request(tool_name),
        ),
        timeout=5,
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_tool_call_ask_holds_gate_and_returns_allow_on_accept(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A TOOL_CALL ASK holds the gate server-side and collapses to
    ``POLICY_ACTION_ALLOW`` when the human accepts via the resolve URL.

    This is the native anti-bypass: the evaluate endpoint must NOT
    return ``POLICY_ACTION_ASK`` (which the hook would map to ``defer``,
    letting a permissive permission_mode auto-approve). Instead it
    parks, publishes an elicitation, and waits for the URL-based
    verdict. If the parking regressed, the POST would return ASK
    immediately and the drain below would still see the event but the
    final result would be ASK, not ALLOW.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # The evaluate POST parks until the verdict arrives — run it
    # concurrently and learn the elicitation id from the stream.
    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )

    elicitation_id = await drain
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_tool_call_ask_returns_deny_on_decline(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A declined TOOL_CALL ASK collapses to ``POLICY_ACTION_DENY`` —
    fail-closed. If the human refuses at the approve URL, the native
    tool must not run.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )

    elicitation_id = await drain
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "decline"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_DENY"


async def test_tool_call_ask_forwards_popup_event_to_runner(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A parked TOOL_CALL ASK forwards a ``cost_approval_popup`` to the runner.

    This closes the gap where native tool-policy ASKs moved server-side
    and stopped showing in the TUI. The gate must now also forward a popup
    event so the native terminal can answer it — carrying the SAME
    ``elicitation_id`` it parks on, so resolving via the popup's endpoint
    releases the gate. Without the forward, native-terminal users would see
    nothing and the gate would hold until the web card or timeout.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Capture the runner forward. Installed after session creation (which
    # itself touches the runner snapshot path); the forward falls back to
    # the global runner client when no runner is bound for the session.
    capturing = CapturingRunnerClient()
    monkeypatch.setattr("zof_neutral.runtime._globals._runner_client", capturing)

    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    elicitation_id = await drain

    # The popup forward fires as a task when the gate parks; wait on the
    # capturing client's event rather than polling a sleep.
    await asyncio.wait_for(capturing.popup_seen.wait(), timeout=5.0)
    popups = [e for e in capturing.posted if e["json"].get("type") == "cost_approval_popup"]
    assert popups, "parked tool-policy ASK forwarded no popup — native terminal sees nothing"
    popup = popups[0]
    assert popup["url"] == f"/v1/sessions/{session_id}/events"
    # Same id the gate parked on, so the popup's resolve releases this gate.
    assert popup["json"]["elicitation_id"] == elicitation_id
    # Carries the policy's reason (the engine prefixes the deciding policy
    # name) so the popup is meaningful.
    assert "Approve running Bash?" in popup["json"]["message"]

    # Resolve via the same endpoint the popup uses → the gate collapses to ALLOW.
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW"


# ── Concurrent ASK-gate serialization (parallel tool calls) ──


def test_native_ask_gate_lock_keys_by_session_and_policy() -> None:
    """
    ``_native_ask_gate_lock`` returns one lock per (session, policy).

    The same ``(conversation_id, deciding_policy)`` pair must return the
    *same* lock object (so concurrent asks for one checkpoint serialize),
    while a different session OR a different policy returns a *different*
    lock (so unrelated approvals are not forced into a single global
    queue). If the helper ignored either key dimension, two of these
    asserts would see the same object and fail.
    """
    from zof_neutral.server.routes.sessions import _native_ask_gate_lock

    lock_a = _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "session_cost_guard")
    # Same key → same lock: this is what makes parallel tool calls that
    # all trip one checkpoint share a single gate.
    assert (
        _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "session_cost_guard") is lock_a
    )
    # Different policy on the same session → different lock, so a cost ask
    # and (say) a destructive-file ask can prompt concurrently.
    assert _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "other_policy") is not lock_a
    # Different session → different lock, so sessions stay independent.
    assert (
        _native_ask_gate_lock("19b2d8e5c4e1733f25034907cb7d05ed", "session_cost_guard")
        is not lock_a
    )


async def test_concurrent_cost_asks_serialize_and_collapse_sibling(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Parallel native tool calls that trip one cost checkpoint prompt once.

    Reproduces the reported bug: a claude/codex-native agent fires several
    tool calls at once; each spawns a ``PreToolUse`` hook that lands here
    concurrently, and every one independently crosses the same cost
    warning threshold. Without the per-(session, policy) lock, each would
    publish its own approval gate and the human would be asked N times for
    one decision.

    The gate is stubbed to stand in for the human-approval wait (the real
    gate's elicitation parking is covered by the accept/decline tests
    above). The stub holds the *first* entrant — and therefore the real
    lock the route handler acquires around it — until the test releases
    it, then records the ASKing policy's checkpoint exactly as the real
    gate does on accept. The assertions prove (1) a second concurrent ask
    can NOT enter the gate while the first is pending (the lock serializes
    them) and (2) once the first records approval, the sibling
    re-evaluates to ALLOW and never prompts. Delete the
    ``async with _native_ask_gate_lock(...)`` wrapper (or the re-evaluate
    inside it) and this test fails: ``entries`` reaches 2 and the second
    request would prompt again.
    """
    agent = await create_test_agent(
        client,
        guardrails={
            "policies": {
                "session_cost_guard": {
                    "type": "function",
                    "function": {
                        "path": "zof_neutral.policies.builtins.cost.cost_budget",
                        "arguments": {
                            # Hard cap far above the seeded cost so only the
                            # soft warning (ASK) fires, never a DENY.
                            "max_cost_usd": 1000.0,
                            "ask_thresholds_usd": [0.10],
                        },
                    },
                }
            }
        },
    )
    session_id = await _create_session(client, agent["id"])

    # Seed cumulative cost just past the $0.10 warning checkpoint (the
    # engine reads total_cost_usd from the conversation's session_usage).
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_usage(session_id, {"total_cost_usd": 0.13})

    entries = 0
    first_in_gate = asyncio.Event()
    second_in_gate = asyncio.Event()
    release_first = asyncio.Event()

    async def _controllable_gate(
        request: Any,
        *,
        session_id: str,
        phase: Any,
        data: dict[str, Any],
        engine: Any,
        result: Any,
        conversation_store: Any,
        elicitation_id: str | None = None,
        harness: str | None = None,
    ) -> bool:
        """
        Stand-in for ``_hold_native_ask_gate`` that simulates accept.

        The first entrant blocks (holding the route handler's lock) until
        the test releases it; a second entrant trips ``second_in_gate`` so
        the test can detect a serialization failure. Every entrant then
        records the ASKing policy's ``state_updates`` exactly as the real
        gate does on accept (POLICIES.md §7.2) and returns ``True``.

        :param request: FastAPI request (unused by the stub).
        :param session_id: Session id (unused by the stub).
        :param phase: Enforcement phase (unused by the stub).
        :param data: Proto event data (unused by the stub).
        :param engine: The policy engine — used to persist the approved
            checkpoint so a sibling's rebuild observes it.
        :param result: The composed ASK result carrying ``state_updates``.
        :param conversation_store: Conversation store (unused by the stub).
        :returns: ``True`` (accept) for every entrant.
        """
        nonlocal entries
        entries += 1
        if entries == 1:
            first_in_gate.set()
            await release_first.wait()
        elif entries == 2:
            second_in_gate.set()
        if result.state_updates:
            engine.apply_state_updates(result.state_updates, approved=True)
        return True

    monkeypatch.setattr(sessions_routes, "_hold_native_ask_gate", _controllable_gate)

    first = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    # First request reaches the gate and is now holding the lock.
    await asyncio.wait_for(first_in_gate.wait(), timeout=5.0)

    second = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    # The second request crosses the same checkpoint, so without the lock
    # it would enter the gate immediately. With the lock it blocks on lock
    # acquisition and cannot reach the gate while the first holds it. A
    # generous bounded wait: in the broken (no-lock) world the second entry
    # fires in milliseconds; in the correct world it can never fire here.
    second_entered = False
    try:
        await asyncio.wait_for(second_in_gate.wait(), timeout=1.0)
        second_entered = True
    except TimeoutError:
        second_entered = False
    assert not second_entered, (
        "A second concurrent cost ask entered the gate while the first was "
        "still pending. The per-(session, policy) lock failed to serialize "
        "them, so the human would be prompted twice for one $0.10 checkpoint."
    )

    # Release the first ask: it records the checkpoint and returns ALLOW.
    release_first.set()
    first_resp = await asyncio.wait_for(first, timeout=5.0)
    second_resp = await asyncio.wait_for(second, timeout=5.0)

    # 1 = the single prompt the human should ever see. If 2, the sibling
    # re-evaluated to ASK instead of ALLOW (the recorded checkpoint was not
    # observed) or the lock did not serialize the two requests.
    assert entries == 1, (
        f"Expected exactly one ASK gate entry for two concurrent tool calls "
        f"crossing the same checkpoint, got {entries}."
    )
    # First ask was accepted → ALLOW.
    assert first_resp.json()["result"] == "POLICY_ACTION_ALLOW", first_resp.text
    # Sibling re-evaluated under the lock against the recorded checkpoint →
    # ALLOW with no second prompt.
    assert second_resp.json()["result"] == "POLICY_ACTION_ALLOW", second_resp.text


# ── LLM_REQUEST / LLM_RESPONSE phase tests ───────────────────


async def test_llm_request_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    PHASE_LLM_REQUEST with no policies returns ALLOW (unspecified
    pass-through).

    Verifies the proto mapping ``PHASE_LLM_REQUEST`` →
    ``Phase.LLM_REQUEST`` is correct. If the mapping still pointed
    at ``Phase.REQUEST``, the policy engine would route to the wrong
    phase and possibly match session-level REQUEST policies instead.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=10),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # No policies registered → ALLOW (unspecified pass-through).
    assert body["result"] in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"), (
        f"Expected ALLOW or UNSPECIFIED for no-policy session, got {body['result']}. "
        "If DENY, a default policy may be incorrectly matching LLM_REQUEST."
    )


async def test_llm_request_deny_by_function_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A function policy targeting ``llm_request`` correctly denies
    large prompt payloads.

    The policy checks ``messages_count > 100`` in the data dict.
    This verifies that ``_build_evaluation_context`` passes the
    full data dict as ``content`` for LLM_REQUEST (not just text).
    """
    _patch_default_policies(monkeypatch, f"{__name__}._deny_large_llm_request")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Small request → ALLOW
    resp_allow = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=50),
    )
    assert resp_allow.status_code == 200, resp_allow.text
    assert resp_allow.json()["result"] == "POLICY_ACTION_ALLOW", (
        "50 messages should be allowed by the policy (threshold is 100). "
        "If DENY, the policy condition is wrong or the data wasn't passed correctly."
    )

    # Large request → DENY
    resp_deny = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=200),
    )
    assert resp_deny.status_code == 200, resp_deny.text
    deny_body = resp_deny.json()
    assert deny_body["result"] == "POLICY_ACTION_DENY", (
        "200 messages should be denied by the policy (threshold is 100). "
        "If ALLOW, the messages_count data wasn't passed through to the policy callable."
    )
    assert "200 messages" in deny_body.get("reason", ""), (
        "Reason should mention the message count to confirm data propagation."
    )


async def test_llm_response_deny_by_function_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A function policy targeting ``llm_response`` correctly denies
    responses containing PII markers.

    The policy checks for ``SSN`` in ``text_preview``. This
    verifies the ``_build_evaluation_context`` passes the data dict
    as ``content`` for ``LLM_RESPONSE``.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._deny_llm_response_with_pii")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Clean response → ALLOW
    resp_allow = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(text_preview="Hello, how can I help?"),
    )
    assert resp_allow.status_code == 200, resp_allow.text
    assert resp_allow.json()["result"] == "POLICY_ACTION_ALLOW", (
        "Clean response should be allowed. "
        "If DENY, the policy fired incorrectly on non-PII content."
    )

    # PII response → DENY
    resp_deny = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(text_preview="Your SSN is 123-45-6789"),
    )
    assert resp_deny.status_code == 200, resp_deny.text
    deny_body = resp_deny.json()
    assert deny_body["result"] == "POLICY_ACTION_DENY", (
        "Response containing SSN should be denied. "
        "If ALLOW, the text_preview wasn't passed to the policy callable."
    )
    assert "PII" in deny_body.get("reason", ""), (
        "Reason should mention PII to confirm the correct policy fired."
    )


async def test_llm_response_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    PHASE_LLM_RESPONSE with no policies returns ALLOW.

    Symmetric with the LLM_REQUEST no-policy test.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"), (
        f"Expected ALLOW or UNSPECIFIED for no-policy session, got {body['result']}."
    )


# The wire phases the evaluate route accepts, and whether ``event.data`` may
# be a bare string on that phase. Both the guard and this table are derived
# from the same rule, so a phase cannot be validated in production and left
# out of the oracle — which is how null and empty-string survived a round.
_EVALUATE_PHASES: tuple[tuple[str, bool], ...] = (
    ("PHASE_TOOL_CALL", False),
    ("PHASE_TOOL_RESULT", False),
    ("PHASE_LLM_REQUEST", False),
    ("PHASE_LLM_RESPONSE", False),
    ("PHASE_REQUEST", True),
)

# Everything that is not an object, including the two that normalize to an
# empty object rather than erroring. A non-empty list is included alongside
# the empty one deliberately: both are non-dict and must be rejected the
# same way, but a mutation that special-cased "falsy" values (None, False,
# 0, "", []) while accepting any truthy non-dict would have passed with only
# the empty list present — [] is falsy, [1] is not.
_NON_OBJECT_DATA: tuple[tuple[object, str], ...] = (
    (None, "null"),
    (False, "false"),
    (0, "zero"),
    ("", "empty-string"),
    ("a string", "raw-string"),
    ([], "empty-list"),
    ([1], "non-empty-list"),
    (7, "int"),
)


def _valid_name_fields(phase: str) -> dict[str, object]:
    """Fields that satisfy the tool-name rule for *phase*, if it has one."""
    if phase == "PHASE_TOOL_RESULT":
        return {"request_data": {"name": "Bash"}}
    return {}


def _malformed_evaluate_events() -> list[tuple[dict[str, object], str]]:
    """Build the malformed-payload table from the rules being enforced.

    Generated rather than hand-listed so neither rule can be covered for one
    phase and missed for another — the defect this guard was written for, and
    then repeated twice: once by validating raw ``data`` only on phases that
    keep their tool name there, and once by accepting every falsy value that
    normalizes to an empty object.
    """
    cases: list[tuple[dict[str, object], str]] = [
        ({"type": ["not", "hashable"]}, "unhashable event.type"),
    ]
    for phase, allows_string in _EVALUATE_PHASES:
        for bad, why in _NON_OBJECT_DATA:
            if allows_string and isinstance(bad, str):
                continue  # a legitimate wire form on this phase
            event: dict[str, object] = {"type": phase, **_valid_name_fields(phase)}
            if bad is not None:
                event["data"] = bad
            cases.append((event, f"{why} data on {phase}"))
    cases += [
        ({"type": "PHASE_TOOL_CALL", "data": {}}, "no name key in TOOL_CALL data"),
        ({"type": "PHASE_TOOL_CALL", "data": {"name": ""}}, "empty TOOL_CALL name"),
        ({"type": "PHASE_TOOL_CALL", "data": {"name": 7}}, "non-string TOOL_CALL name"),
        ({"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}}, "no name source at all"),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "request_data": {"name": ""}},
            "empty request_data.name and no target",
        ),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "target": ""},
            "empty target and no request_data",
        ),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "request_data": "a string"},
            "non-object request_data with no target",
        ),
        (
            {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash"}, "context": 7},
            "non-object context",
        ),
    ]
    return cases


@pytest.mark.asyncio
async def test_policy_evaluate_rejects_malformed_event_shapes(
    client: httpx.AsyncClient,
) -> None:
    """
    Malformed hook payloads must be rejected with a structured 400.

    Every falsy ``data`` here used to normalize to ``{}`` before validation
    and return 200/ALLOW — on a tool phase that means tool-name-scoped
    policies were skipped entirely on a BLOCKING hook, which is worse than
    the 500s the earliest guards were added for. The phase strings are the
    wire values (``PHASE_*``); using the internal names short-circuits at the
    unknown-type check and never reaches these guards, so the suite once
    stayed green with the validation deleted.

    One session for the whole table: each case is an independent request, so a
    fresh session per case bought nothing but setup time. Every acceptance is
    collected before asserting, so one run reports every case that regressed,
    and the structured error code is checked rather than the status alone.
    """
    from tests.server.helpers import create_test_session

    snap = await create_test_session(client, title="malformed-events")
    accepted: list[str] = []
    for event, why in _malformed_evaluate_events():
        resp = await client.post(
            f"/v1/sessions/{snap['id']}/policies/evaluate",
            json={"event": event},
        )
        if resp.status_code != 400:
            accepted.append(f"{why}: {resp.status_code} {resp.text[:120]}")
            continue
        body = resp.json()
        code = (body.get("error") or {}).get("code") if isinstance(body, dict) else None
        if code != "invalid_input":
            accepted.append(f"{why}: 400 but code={code!r}")
    assert not accepted, "malformed payloads accepted:\n" + "\n".join(accepted)


@pytest.mark.asyncio
async def test_policy_evaluate_gates_every_first_party_tool_result_shape(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Both established spellings of the tool name are accepted AND gated.

    Requiring ``request_data.name`` rejected the OpenCode plugin's shape,
    which sends the tool in ``event.target`` — and that producer converts any
    non-2xx into ALLOW, so a stricter guard silently disabled its policies
    instead of tightening them.

    Asserting a 200 would not be enough: the guard could accept the shape
    while the engine still saw no tool name, leaving tool-scoped policies
    skipped exactly as before. A tool-scoped DENY is asserted instead, so the
    resolved name has to reach the container the engine reads.
    """
    deny_policy = FunctionPolicySpec(
        name="admin__deny_bash_result",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool_result"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[deny_policy],
        ),
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    shapes = {
        "request_data.name (claude-native, tool dispatch)": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": "ok"},
            "request_data": {"name": "Bash"},
        },
        "target (opencode plugin)": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": "ok"},
            "target": "Bash",
        },
    }
    for why, event in shapes.items():
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json={"event": event},
        )
        assert resp.status_code == 200, f"{why}: {resp.status_code} {resp.text[:160]}"
        assert resp.json()["result"] == "POLICY_ACTION_DENY", (
            f"{why}: the tool-scoped policy did not see a tool name — {resp.text[:160]}"
        )


_EVALUATE_USER = "alice@example.com"


@pytest.fixture()
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """App with permissions + header auth, for route-level SQL budgeting."""
    from zof_neutral.runtime.agent_cache import AgentCache
    from zof_neutral.server.app import create_app
    from zof_neutral.server.auth import UnifiedAuthProvider
    from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


@pytest_asyncio.fixture()
async def auth_client(auth_app: FastAPI, mock_llm: Any, tmp_path: Path):
    """Async client against the auth-enabled app."""
    from zof_neutral.runtime import set_harness_process_manager
    from zof_neutral.runtime.harnesses.process_manager import HarnessProcessManager

    pm = HarnessProcessManager(tmp_parent=tmp_path / "harness_pm")
    await pm.start()
    set_harness_process_manager(pm)
    transport = httpx.ASGITransport(app=auth_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    mock_llm.release_all()
    set_harness_process_manager(None)
    await pm.shutdown()


async def _seed_authenticated_session(auth_client: httpx.AsyncClient, db_uri: str) -> str:
    """Create a real agent-bound session and grant it to the test user.

    Uses the real create path (a genuine uploaded bundle) so the agent
    cache can load the spec — a fabricated agent row with a fake bundle
    location cannot be loaded and the route would bail before the work
    this budget measures.
    """
    import json as _json

    from tests.server.helpers import build_agent_bundle
    from zof_neutral.server.auth import LEVEL_OWNER
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(_EVALUATE_USER)
    headers = {"X-Forwarded-Email": _EVALUATE_USER}
    resp = await auth_client.post(
        "/v1/sessions",
        data={"metadata": _json.dumps({"title": "budget"})},
        files={
            "bundle": (
                "agent.tar.gz",
                # The agent MUST declare a policy: with no policies the route
                # short-circuits via ``any_policies_apply`` before building an
                # engine, so a budget measured without one would not cover the
                # preload path at all (it silently didn't, first time round).
                build_agent_bundle(
                    name="budget-agent",
                    guardrails={
                        "policies": {
                            "allow_all": {
                                "type": "function",
                                "on": ["tool_call"],
                                "function": "zof_neutral.policies.builtins.safety.ask_on_os_tools",
                            }
                        }
                    },
                ),
                "application/gzip",
            )
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["session_id"]
    perms.grant(_EVALUATE_USER, session_id, LEVEL_OWNER)
    return session_id


# Measured SQL-statement budget for the AUTHENTICATED evaluate route — the
# blocking PreToolUse hook. Counted as executed statements, not store-method
# calls: a store-call oracle cannot see that one call fans out to three
# statements (conversation + metadata + labels), which is exactly how an
# earlier "6 queries" claim survived being wrong by five.
#
# Measured (both dialects) for the seed below: one owner grant, one agent
# declaring one tool_call policy, one conversation, no declared labels, no
# children. Composition: the handler's conversation load 3, session-policy
# lookup, agent row, spawn-tree scan 3.
#
# ACL resolution used to add 3 more (users + the user and public grants). The
# warm-up request below now also warms the permission store's resolve_access
# cache, so the steady-state route serves the access decision from memory —
# which is the production hot path, since the check re-runs on every event of a
# turn. A cold process still pays those 3.
#
# This is the number the PR must quote — an earlier description claimed 6.
# It is also the oracle for the preload optimisation: dropping the
# ``conversation=`` argument makes the builder re-read the conversation and
# pushes this up, which no behavioural assertion can see because both
# variants return the same verdict.
_EVALUATE_ROUTE_SQL_BUDGET = 8


@pytest.mark.asyncio
async def test_authenticated_evaluate_route_sql_budget(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Pin the route's SQL count so the description cannot drift from the code,
    and so removing the preload is detectable.

    This is the oracle for the preload optimisation: dropping the
    ``conversation=`` argument in ``_build_engine`` makes the builder read
    the conversation again, which changes this count. A behavioural
    assertion alone cannot see that, because both variants return the same
    verdict.
    """
    from sqlalchemy import event as sa_event

    from zof_neutral.db.utils import _engine_cache

    session_id = await _seed_authenticated_session(auth_client, db_uri)
    headers = {"X-Forwarded-Email": _EVALUATE_USER}
    payload = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "data": {"name": "echo", "arguments": {}},
        }
    }
    # Warm the spec / policy / ACL caches so the count is the steady-state one.
    await auth_client.post(
        f"/v1/sessions/{session_id}/policies/evaluate", json=payload, headers=headers
    )

    engine = _engine_cache[db_uri]
    statements: list[str] = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("PRAGMA"):
            statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        resp = await auth_client.post(
            f"/v1/sessions/{session_id}/policies/evaluate", json=payload, headers=headers
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", _on_exec)

    assert resp.status_code == 200, resp.text
    assert len(statements) == _EVALUATE_ROUTE_SQL_BUDGET, [
        s.split("\n")[0][:80] for s in statements
    ]


def _typed_prompt() -> dict[str, Any]:
    return {"event": {"type": "PHASE_REQUEST", "target": "", "data": {"text": "rm -rf build"}}}


@pytest.mark.parametrize("state", [*ROOM_STATES, "handed_off", "joining"])
async def test_a_prompt_is_refused_once_the_room_has_agents(
    app: Any, client: httpx.AsyncClient, db_uri: str, state: str
) -> None:
    """The agent's prompt hook asks here for every prompt."""
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    if state == "handed_off":
        labels = handed_off_state(app.state)
    else:
        labels = room_state(app.state, "no_members" if state == "joining" else state)
    if labels:
        SqlAlchemyConversationStore(db_uri).set_labels(session_id, labels)
    joining = room_joining(session_id) if state == "joining" else contextlib.nullcontext()

    with joining:
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate", json=_typed_prompt()
        )

    assert resp.status_code == 200, resp.text
    expected = {
        "closed": ROOM_TERMINAL_CLOSED,
        "handed_off": HANDED_OFF_SENTENCE,
        "joining": ROOM_JOINING,
    }.get(state)
    if expected is None:
        assert resp.json()["result"] == "POLICY_ACTION_ALLOW"
    else:
        assert resp.json() == {"result": "POLICY_ACTION_DENY", "reason": expected}


@pytest.mark.parametrize("state", ["flag_off", "no_members"])
async def test_with_rooms_on_no_answer_opens_the_allow_cache(
    app: Any,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """With rooms on, every prompt and tool call is asked about."""
    _patch_allow_cache(monkeypatch, lambda: 30.0)
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    room_state(app.state, state)

    for request in (_tool_call_request("Read"), _typed_prompt()):
        resp = await client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=request)
        assert resp.json()["result"] == "POLICY_ACTION_ALLOW"
        assert ("allow_cache_seconds" in resp.json()) is (state == "flag_off")


def _deny_split_command(event: dict[str, Any]) -> dict[str, Any]:
    """Deny a send once the runner says what is already on the terminal's line."""
    call = shell_call(event["data"])
    whole = call is not None and "rm -rf /" in call.commands
    return {"result": "DENY" if whole else "ALLOW", "reason": "whole"}


@pytest.mark.parametrize("route", ["evaluate", "mcp"])
@pytest.mark.parametrize("from_runner", [True, False])
async def test_only_the_sessions_runner_reports_a_terminals_line(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    from_runner: bool,
) -> None:
    _patch_default_policies(monkeypatch, f"{__name__}._deny_split_command")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    token = "made-up-tunnel-token"
    SqlAlchemyConversationStore(db_uri).replace_runner_id(session_id, token_bound_runner_id(token))
    call = {
        "name": "sys_terminal_send",
        "arguments": {"terminal": "bash", "session": "s1", "text": "f /"},
    }
    line = TerminalLine(("rm -r",)).to_wire()
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: token} if from_runner else {}
    if route == "evaluate":
        body = {"event": {"type": "PHASE_TOOL_CALL", "data": {**call, TERMINAL_LINE_KEY: line}}}
        url = f"/v1/sessions/{session_id}/policies/evaluate"
    else:
        params = {**call, TERMINAL_LINE_PARAM: line}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        url = f"/v1/sessions/{session_id}/mcp"
    response = await client.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert ("whole" in response.text) is from_runner


@pytest.mark.parametrize(
    ("from_runner", "answer", "judged"),
    [
        (True, {}, TerminalLine(("ec",))),
        # Pi without its relay calls the server itself, so the server asks the runner.
        (False, {"result": TerminalLine(("asked",)).to_wire()}, TerminalLine(("asked",))),
        # An older runner doesn't know the question.
        (False, {"error": {"code": -32601, "message": "Method not found"}}, TerminalLine()),
    ],
)
async def test_runner_gets_back_the_line_a_send_was_judged_with(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    from_runner: bool,
    answer: dict[str, Any],
    judged: TerminalLine,
) -> None:
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    token = "made-up-tunnel-token"
    SqlAlchemyConversationStore(db_uri).replace_runner_id(session_id, token_bound_runner_id(token))
    executed: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "terminal/line":
            assert not from_runner
            return httpx.Response(200, json=answer)
        executed.append(body["params"])
        return httpx.Response(200, json={"result": {"output": "ok"}})

    transport = httpx.MockTransport(runner)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner_client:
        monkeypatch.setattr(
            "zof_neutral.server.routes.sessions._get_runner_client",
            AsyncMock(return_value=runner_client),
        )
        line = TerminalLine(("ec",)).to_wire()
        for name in ("sys_terminal_send", "sys_terminal_read"):
            params = {"name": name, "arguments": {}, TERMINAL_LINE_PARAM: line}
            await client.post(
                f"/v1/sessions/{session_id}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                headers={RUNNER_TUNNEL_TOKEN_HEADER: token} if from_runner else {},
            )
    send, read = executed
    assert send[TERMINAL_LINE_PARAM] == judged.to_wire()
    assert TERMINAL_LINE_PARAM not in read


@pytest.mark.parametrize("route", ["evaluate", "mcp"])
async def test_approval_card_leaves_out_typed_text(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _patch_default_policies(monkeypatch, "zof_neutral.policies.builtins.safety.ask_on_os_tools")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    call = {
        "name": "sys_terminal_send",
        "arguments": {"terminal": "bash", "session": "s1", "text": "hunter2", "keys": "h u"},
    }

    async def card() -> dict[str, Any]:
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                return event
        raise AssertionError("no card")

    waiting = asyncio.create_task(card())
    await asyncio.sleep(0.05)
    if route == "evaluate":
        data = {**call, TERMINAL_LINE_KEY: TerminalLine(("hunter2",)).to_wire()}
        body: dict[str, Any] = {"event": {"type": "PHASE_TOOL_CALL", "data": data}}
        url = f"/v1/sessions/{session_id}/policies/evaluate"
    else:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        url = f"/v1/sessions/{session_id}/mcp"
    asked = asyncio.create_task(client.post(url, json=body))
    async with asyncio.timeout(5):
        event = await waiting
    shown = json.dumps(event)
    assert "hunter2" not in shown
    assert "text typed in the terminal" in shown
    assert "s1" in shown
    if route == "evaluate":
        resolve = f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}/resolve"
        assert (await client.post(resolve, json={"action": "decline"})).status_code == 202
    assert "hunter2" not in (await asked).text


@pytest.mark.parametrize("route", ["evaluate", "mcp"])
@pytest.mark.parametrize("text", ["make install", None])
async def test_older_hosts_card_shows_the_text_or_says_why_not(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    text: str | None,
) -> None:
    _patch_default_policies(monkeypatch, "zof_neutral.policies.builtins.safety.ask_on_os_tools")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    token = "runner-token-for-this-test"
    SqlAlchemyConversationStore(db_uri).replace_runner_id(session_id, token_bound_runner_id(token))
    arguments = {"terminal": "bash", "session": "s1", "keys": "Enter"}
    call = {"name": "sys_terminal_send", "arguments": arguments | ({"text": text} if text else {})}

    def old_runner(request: httpx.Request) -> httpx.Response:
        error = {"code": -32601, "message": "Method not found: 'terminal/line'"}
        return httpx.Response(200, json={"error": error})

    async def card() -> dict[str, Any]:
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                return event
        raise AssertionError("no card")

    waiting = asyncio.create_task(card())
    await asyncio.sleep(0.05)
    headers = {}
    if route == "evaluate":
        body: dict[str, Any] = {"event": {"type": "PHASE_TOOL_CALL", "data": call}}
        url = f"/v1/sessions/{session_id}/policies/evaluate"
        headers = {RUNNER_TUNNEL_TOKEN_HEADER: token}
    else:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        url = f"/v1/sessions/{session_id}/mcp"
    transport = httpx.MockTransport(old_runner)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner_client:
        monkeypatch.setattr(
            "zof_neutral.server.routes.sessions._get_runner_client",
            AsyncMock(return_value=runner_client),
        )
        asked = asyncio.create_task(client.post(url, json=body, headers=headers))
        async with asyncio.timeout(5):
            event = await waiting
        shown = json.dumps(event)
        assert (text or "the command can't be shown. Update it to check commands") in shown
        assert "older_host" not in shown
        if route == "evaluate":
            resolve = f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}/resolve"
            await client.post(resolve, json={"action": "decline"})
        await asked


async def test_approved_send_runs_on_the_line_it_was_asked_about(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line that changes while the card waits is not the one the person approved."""
    _patch_default_policies(monkeypatch, "zof_neutral.policies.builtins.safety.ask_on_os_tools")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    lines = iter([TerminalLine(("first",)), TerminalLine(("second",))])
    executed: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "terminal/line":
            return httpx.Response(200, json={"result": next(lines).to_wire()})
        if request.url.path.endswith("/mcp/execute"):
            executed.append(body["params"])
        return httpx.Response(200, json={"result": {"output": "ok"}})

    transport = httpx.MockTransport(runner)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner_client:
        monkeypatch.setattr(
            "zof_neutral.server.routes.sessions._get_runner_client",
            AsyncMock(return_value=runner_client),
        )
        params: dict[str, Any] = {
            "name": "sys_terminal_send",
            "arguments": {"terminal": "bash", "session": "s1", "text": "ls"},
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        asked = (await client.post(f"/v1/sessions/{session_id}/mcp", json=body)).json()["result"]
        (elicitation_id,) = asked["inputRequests"]
        resolve = f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve"
        assert (await client.post(resolve, json={"action": "accept"})).status_code == 202
        params |= {
            "requestState": asked["requestState"],
            "inputResponses": {elicitation_id: {"action": "accept"}},
        }
        done = await client.post(f"/v1/sessions/{session_id}/mcp", json=body)
    assert "error" not in done.json(), done.text
    assert [params[TERMINAL_LINE_PARAM] for params in executed] == [
        TerminalLine(("first",)).to_wire()
    ]
