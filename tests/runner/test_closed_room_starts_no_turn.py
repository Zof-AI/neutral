"""An agent whose room closed starts no turn by itself when its runner reconnects."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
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
    _HistoryServerClient,
    _session_init_payload,
)
from zof_neutral.runner import create_runner_app, subagent_work
from zof_neutral.runner.app import _session_histories_ref

# What the server answers about the session, and whether its agent may then start a turn.
ANSWERS = {
    "closed": ({"starts_turns": False}, 200, False),
    "open": ({"starts_turns": True}, 200, True),
    "older server": ({}, 200, True),
    "unreadable": ({}, 503, False),
    "can't tell yet": ({"starts_turns": None}, 200, False),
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
async def test_a_message_found_after_a_reconnect(
    answer: str, _no_wake_backoff: list[float]
) -> None:
    body, status, starts = ANSWERS[answer]
    server = _answering(_CatchUpServerClient())
    app, _, harness = _build_sdk_app(server)

    async def turns() -> int:
        for task in list(app.state.active_turns.values()):
            await asyncio.wait_for(asyncio.shield(task), timeout=budget(5.0))
        return len(harness.posted_bodies)

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": SESSION_ID, "agent_id": AGENT_ID}
        )
        assert created.status_code == 201, created.text
        _session_histories_ref[SESSION_ID] = []
        try:
            server.expose_item, server.labels = True, (body, status)
            await app.state.catch_up_scan()
            assert await turns() == (1 if starts else 0)
            if answer in ("unreadable", "can't tell yet"):
                # It isn't lost: the next reconnect finds it, once the server can answer.
                assert _session_histories_ref[SESSION_ID] == []
                server.labels = ({"starts_turns": True}, 200)
                await app.state.catch_up_scan()
                assert await turns() == 1
        finally:
            _session_histories_ref.pop(SESSION_ID, None)


@each_answer
@pytest.mark.parametrize("resume", [False, True], ids=["unanswered message", "interrupted turn"])
async def test_an_agent_joining_while_the_session_starts(
    answer: str, resume: bool, _no_wake_backoff: list[float]
) -> None:
    """The join interrupts a session that has no turn yet, and would start one a moment later."""
    body, status, starts = ANSWERS[answer]
    reading, joined = asyncio.Event(), asyncio.Event()

    class _Joining(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            if url.rstrip("/").endswith("/items"):
                reading.set()
                await joined.wait()
            return await super().get(url, **kwargs)

    server = _answering(_Joining())
    server.labels = (body, status)
    app, _, harness = _build_sdk_app(server)
    payload = _session_init_payload(suppress_recovery_turn=False)
    if resume:
        payload["session_init"].update(resume_interrupted_turn=True, recovery_id="r1")
    async with _runner_client(app) as client:
        starting = asyncio.create_task(client.post("/v1/sessions", json=payload))
        await asyncio.wait_for(reading.wait(), timeout=budget(5.0))
        interrupted = await client.post(
            f"/v1/sessions/{SESSION_ID}/events", json={"type": "interrupt"}
        )
        assert interrupted.status_code < 400, interrupted.text
        joined.set()
        assert (await starting).status_code == 201
        for task in list(app.state.active_turns.values()):
            await asyncio.wait_for(asyncio.shield(task), timeout=budget(5.0))
        assert len(harness.posted_bodies) == (1 if starts else 0)


async def test_one_failed_answer_does_not_delay_a_sub_agents_result(
    _no_wake_backoff: list[float],
) -> None:
    """An ordinary chat hears about it now, not at the next reconnect."""
    parent, child = "conv_open_parent", "conv_open_child"
    server = _answering(_OutageServerClient(parent))
    server.down = False
    answers = iter([({}, 503), ({}, 503), ({"starts_turns": True}, 200)])
    answered = server.get

    async def flaky(url: str, **kwargs: Any) -> Any:
        if url.endswith(f"/{parent}/labels"):
            server.labels = next(answers)
        return await answered(url, **kwargs)

    server.get = flaky
    async with _parent_with_child(server, parent, child) as (_, client, _inbox):
        reported = await client.post(
            f"/v1/sessions/{child}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": "CHILD_DONE"},
            },
        )
        assert reported.status_code == 204, reported.text
        await asyncio.wait_for(server.delivered_seen.wait(), timeout=budget(5.0))
        assert len(server.delivered_posts) == 1


@contextlib.asynccontextmanager
async def _parent_with_child(server: Any, parent: str, child: str) -> AsyncIterator[Any]:
    """A runner app where *parent* waits for *child*; yields the app, a client and the inbox."""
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
            yield app, client, inbox
    finally:
        subagent_work.unregister_subagent_work(child)
        subagent_work._session_inboxes_ref.pop(parent, None)


@each_answer
async def test_a_sub_agents_result_kept_until_a_reconnect(
    answer: str, _no_wake_backoff: list[float]
) -> None:
    body, status, starts = ANSWERS[answer]
    parent, child = "conv_closed_parent", "conv_closed_child"
    server = _answering(_OutageServerClient(parent))
    async with _parent_with_child(server, parent, child) as (app, client, inbox):
        await _strand_a_completion(client, server, parent, child)
        server.down, server.labels = False, (body, status)
        await app.state.catch_up_scan()
        if starts:
            await asyncio.wait_for(server.delivered_seen.wait(), timeout=budget(5.0))
        else:
            await asyncio.sleep(0.3)
        assert len(server.delivered_posts) == (1 if starts else 0)
        assert inbox.qsize() == 1
