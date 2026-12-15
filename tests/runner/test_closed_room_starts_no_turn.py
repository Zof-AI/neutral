"""An agent whose room closed starts no turn by itself when its runner reconnects."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.budgets import budget
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.test_stranded_wake_retry_on_reconnect import (
    _OutageServerClient,
    _strand_a_completion,
)
from tests.runner.test_suppress_recovery_turn import (
    AGENT_ID,
    SESSION_ID,
    _build_sdk_app,
    _CatchUpServerClient,
)
from zof_neutral.runner import create_runner_app, subagent_work

# What the server answers about the session, and whether its agent may then start a turn.
ANSWERS = {
    "closed": ({"starts_turns": False}, 200, False),
    "open": ({"starts_turns": True}, 200, True),
    "older server": ({}, 200, True),
    "unreadable": ({}, 503, False),
}
each_answer = pytest.mark.parametrize("answer", list(ANSWERS))


def _answering(server: Any) -> Any:
    """*server*, whose answer about its sessions is ``server.labels``."""
    server.labels = ({}, 200)
    get = server.get

    async def answer(url: str, **kwargs: Any) -> Any:
        if url.endswith("/labels"):
            body, status = server.labels
            return httpx.Response(status, request=httpx.Request("GET", "http://test"), json=body)
        return await get(url, **kwargs)

    server.get = answer
    return server


@each_answer
async def test_a_message_found_after_a_reconnect(answer: str) -> None:
    body, status, starts = ANSWERS[answer]
    server = _answering(_CatchUpServerClient())
    app, pm, _ = _build_sdk_app(server)
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": SESSION_ID, "agent_id": AGENT_ID}
        )
        assert created.status_code == 201, created.text
        before = len(pm.get_client_calls)
        server.expose_item, server.labels = True, (body, status)
        await app.state.catch_up_scan()
        assert (SESSION_ID in app.state.active_turns) is starts
        if answer == "unreadable":
            # It isn't lost: the next reconnect finds it, once the server can answer.
            server.labels = ({"starts_turns": True}, 200)
            await app.state.catch_up_scan()
            assert SESSION_ID in app.state.active_turns
        elif not starts:
            assert len(pm.get_client_calls) == before
        if turn := app.state.active_turns.get(SESSION_ID):
            await asyncio.wait_for(turn, timeout=budget(5.0))


@each_answer
async def test_a_sub_agents_result_kept_until_a_reconnect(
    answer: str, _no_wake_backoff: list[float]
) -> None:
    body, status, starts = ANSWERS[answer]
    parent, child = "conv_closed_parent", "conv_closed_child"
    server = _answering(_OutageServerClient(parent))
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=server,
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent] = inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent, child_session_id=child, agent="researcher", title="t"
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_completion(client, server, parent, child)
            server.down, server.labels = False, (body, status)
            await app.state.catch_up_scan()
            if starts:
                await asyncio.wait_for(server.delivered_seen.wait(), timeout=budget(5.0))
            else:
                await asyncio.sleep(0.3)
            assert len(server.delivered_posts) == (1 if starts else 0)
            assert inbox.qsize() == 1
    finally:
        subagent_work.unregister_subagent_work(child)
        subagent_work._session_inboxes_ref.pop(parent, None)
