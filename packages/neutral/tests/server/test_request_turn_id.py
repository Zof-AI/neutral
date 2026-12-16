"""The server honours a request's turn id only from the session's runner, and never forwards it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request

from tests.server.routes.test_sessions_mcp_execution_detach import (
    _SESSION_ID,
    _AllowPolicyEngine,
    _ConversationStore,
)
from zof_neutral.native.turn_identity import CARRIED_TURN_IDS_PARAM, TURN_ID_PARAM
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.server.mcp_identity import request_carried_turn_ids, request_turn_id
from zof_neutral.server.routes import sessions as sessions_mod
from zof_neutral.server.routes.sessions import _handle_mcp_tools_call
from zof_neutral.stores.entities import Conversation

_BOUND_TOKEN = "binding-token-for-tests"


def _conversation() -> Conversation:
    return Conversation(
        id="conv_turns",
        created_at=0,
        updated_at=0,
        root_conversation_id="conv_turns",
        agent_id="agent_turns",
        runner_id=token_bound_runner_id(_BOUND_TOKEN),
    )


def _request(token: str | None, server_tokens: frozenset[str] | None = None) -> Request:
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: token} if token is not None else {}
    app = SimpleNamespace(state=SimpleNamespace(runner_tunnel_tokens=server_tokens))
    return cast(Request, SimpleNamespace(headers=headers, app=app))


def test_bound_runner_names_the_turn() -> None:
    assert request_turn_id(_request(_BOUND_TOKEN), _conversation(), "resp_1") == "resp_1"


def test_server_token_runner_names_the_turn() -> None:
    request = _request("server-token", frozenset({"server-token"}))
    assert request_turn_id(request, _conversation(), "turn_2") == "turn_2"


@pytest.mark.parametrize("raw", [None, "", 3, "has space", "x" * 129, {"id": "t"}])
def test_missing_or_malformed_turn_is_unknown(raw: object) -> None:
    assert request_turn_id(_request(_BOUND_TOKEN), _conversation(), raw) is None


@pytest.mark.parametrize("token", [None, "", "another-runners-token"])
def test_a_caller_that_is_not_the_runner_cannot_name_a_turn(token: str | None) -> None:
    assert request_turn_id(_request(token), _conversation(), "resp_forged") is None


def test_runner_carries_earlier_turns() -> None:
    assert request_carried_turn_ids(_request(_BOUND_TOKEN), _conversation(), ["t1", "t2"]) == (
        "t1",
        "t2",
    )
    assert request_carried_turn_ids(_request(_BOUND_TOKEN), _conversation(), None) == ()


@pytest.mark.parametrize("raw", ["t1", ["bad id"], [1], ["t"] * 9, {"t": 1}])
def test_malformed_carry_is_untrusted(raw: object) -> None:
    assert request_carried_turn_ids(_request(_BOUND_TOKEN), _conversation(), raw) is None


def test_a_non_runner_carries_nothing() -> None:
    assert request_carried_turn_ids(_request(None), _conversation(), ["t1"]) == ()


class _CapturingRunnerClient:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, _url: str, *, json: dict[str, Any], **_kwargs: object) -> Any:
        import httpx

        self.bodies.append(json)
        return httpx.Response(
            200,
            json={"result": {"output": "done"}},
            request=httpx.Request("POST", "http://runner/mcp/execute"),
        )


@pytest.mark.asyncio
async def test_turn_id_is_not_forwarded_to_the_runner_or_a_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _CapturingRunnerClient()
    monkeypatch.setattr(
        sessions_mod, "_load_agent_spec_for_session", lambda conv, agent_store: object()
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        lambda spec, session_id, conversation_store, conversation=None: _AllowPolicyEngine(),
    )

    async def _runner_client(session_id: str, runner_router: Any) -> Any:
        del session_id, runner_router
        return runner

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _runner_client)

    await _handle_mcp_tools_call(
        rpc_id=1,
        session_id=_SESSION_ID,
        params={
            "name": "sys_os_shell",
            "arguments": {"a": 1},
            TURN_ID_PARAM: "resp_1",
            CARRIED_TURN_IDS_PARAM: ["resp_0"],
        },
        conversation_store=_ConversationStore(),  # type: ignore[arg-type]
        agent_store=object(),  # type: ignore[arg-type]
        runner_router=object(),  # type: ignore[arg-type]
    )

    assert runner.bodies, "the call never reached the runner"
    assert TURN_ID_PARAM not in json.dumps(runner.bodies)
    assert CARRIED_TURN_IDS_PARAM not in json.dumps(runner.bodies)
