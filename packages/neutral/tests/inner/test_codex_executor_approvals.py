"""Codex SDK sessions that ask the person before a tool runs."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from zof_neutral.inner.codex_executor import CodexExecutor, _CodexAppServerSession
from zof_neutral.inner.executor import ExecutorConfig

from .test_codex_executor import _FakeAppSession, _FakeProcess, _run


def _session(*, tool_executor: Any = None) -> _CodexAppServerSession:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=tool_executor
    )
    session.start = AsyncMock()  # type: ignore[method-assign]
    session._proc = _FakeProcess()  # type: ignore[assignment]
    session._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"result": {"thread": {"id": "thread-1"}}},
            {"result": {"turn": {"id": "turn-1"}}},
        ]
    )
    session._send_response = AsyncMock()  # type: ignore[method-assign]
    return session


async def _drive(
    session: _CodexAppServerSession, frames: list[dict[str, Any]], **kwargs: Any
) -> list[object]:
    async def feed() -> None:
        await asyncio.sleep(0.01)
        for frame in frames:
            session._events.put_nowait(frame)
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
        )

    task = asyncio.create_task(feed())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"name": "sys_os_shell", "description": "Shell"}],
            system_prompt="",
            model="test-model",
            cwd=".",
            sandbox="read-only",
            **kwargs,
        )
    ]
    await task
    return events


def _command_request(request_id: int = 7) -> dict[str, Any]:
    return {
        "id": request_id,
        "method": "item/commandExecution/requestApproval",
        "params": {"threadId": "thread-1", "turnId": "turn-1", "command": "rm -rf build"},
    }


def test_asking_thread_starts_with_user_approvals() -> None:
    session = _session()
    _run(_drive(session, [], approval_policy="on-request", approval_handler=AsyncMock()))
    params = session._request.await_args_list[0].args[1]
    assert params["approvalPolicy"] == "on-request"
    assert params["approvalsReviewer"] == "user"
    assert params["sandbox"] == "read-only"


def test_default_thread_keeps_never_policy() -> None:
    session = _session()
    _run(_drive(session, []))
    params = session._request.await_args_list[0].args[1]
    assert params["approvalPolicy"] == "never"
    assert "approvalsReviewer" not in params


@pytest.mark.parametrize(("allowed", "decision"), [(True, "accept"), (False, "decline")])
def test_command_approval_asks_the_person(allowed: bool, decision: str) -> None:
    session = _session()
    handler = AsyncMock(return_value=allowed)
    _run(
        _drive(
            session, [_command_request()], approval_policy="on-request", approval_handler=handler
        )
    )
    handler.assert_awaited_once()
    assert handler.await_args.args[1]["command"] == "rm -rf build"
    session._send_response.assert_awaited_once_with(7, {"decision": decision})


def test_command_approval_without_a_handler_declines() -> None:
    session = _session()
    _run(_drive(session, [_command_request()], approval_policy="on-request"))
    session._send_response.assert_awaited_once_with(7, {"decision": "decline"})


def test_permissions_request_declined_grants_nothing() -> None:
    session = _session()
    frame = {
        "id": 9,
        "method": "item/permissions/requestApproval",
        "params": {"turnId": "turn-1", "permissions": {"network": {"enabled": True}}},
    }
    handler = AsyncMock(return_value=False)
    _run(_drive(session, [frame], approval_policy="on-request", approval_handler=handler))
    session._send_response.assert_awaited_once_with(9, {"permissions": {}, "scope": "turn"})


def test_dynamic_tool_asks_before_running_and_skips_when_denied() -> None:
    tool = AsyncMock(return_value={"result": "ran"})
    session = _session(tool_executor=tool)
    frame = {
        "id": 11,
        "method": "item/tool/call",
        "params": {
            "turnId": "turn-1",
            "callId": "call-1",
            "tool": "sys_os_shell",
            "arguments": {"command": "ls"},
        },
    }
    handler = AsyncMock(return_value=False)
    _run(_drive(session, [frame], approval_policy="on-request", approval_handler=handler))
    handler.assert_awaited_once()
    tool.assert_not_awaited()
    request_id, payload = session._send_response.await_args.args
    assert request_id == 11
    assert payload["success"] is False


def test_executor_passes_asking_policy_and_strict_sandbox() -> None:
    fake = _FakeAppSession(scripted_turns=[[]])
    executor = CodexExecutor(
        codex_path="/bin/echo",
        app_session_factory=lambda **_kwargs: fake,  # type: ignore[arg-type,return-value]
        approval_policy="on-request",
        sandbox_mode="read-only",
    )

    async def run() -> None:
        _ = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi"}], [], "", ExecutorConfig()
            )
        ]

    _run(run())
    call = fake.calls[0]
    assert call["approval_policy"] == "on-request"
    assert call["sandbox"] == "read-only"
    assert call["approval_handler"] is not None


def test_executor_rejects_an_unknown_policy() -> None:
    with pytest.raises(ValueError, match="approval_policy"):
        CodexExecutor(codex_path="/bin/echo", approval_policy="sometimes")
    with pytest.raises(ValueError, match="sandbox_mode"):
        CodexExecutor(codex_path="/bin/echo", sandbox_mode="danger-full-access-ish")
