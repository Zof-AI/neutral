from __future__ import annotations

import asyncio
import json
import math
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.model_relay.conftest import (
    FakeCredential,
    FakeUpstream,
    Receive,
    RunningRelay,
    Scope,
    Send,
    fake_jwt,
    json_handler,
    relay_config,
    sse_event,
    start_relay,
)
from zof_neutral.model_relay import server

pytestmark = pytest.mark.posix_only

type RelayFactory = Callable[..., Awaitable[RunningRelay]]

_SSE = [(b"content-type", b"text/event-stream")]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _start(send: Send, status: int = 200) -> None:
    await send({"type": "http.response.start", "status": status, "headers": _SSE})


async def _chunk(send: Send, body: bytes, more: bool = True) -> None:
    await send({"type": "http.response.body", "body": body, "more_body": more})


def _first_settle(running: RunningRelay) -> asyncio.Event:
    """Set once the relay settles a call; it settles after the client has the last byte."""
    settled = asyncio.Event()
    limits = running.relay.limits
    settle = limits.settle

    def record(*args: Any) -> None:
        settle(*args)
        settled.set()

    limits.settle = record  # type: ignore[method-assign]  # observe the real settle
    return settled


def _reservation(body: dict[str, Any], output: int = 32_768) -> int:
    # httpx sends compact JSON, which is what the relay measures.
    return math.ceil(len(json.dumps(body, separators=(",", ":")).encode()) / 3) + output


async def test_sse_arrives_chunk_by_chunk(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    second_allowed = asyncio.Event()

    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"type": "response.created"}))
        await second_allowed.wait()
        await _chunk(send, sse_event({"type": "response.output_text.delta"}), more=False)

    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()

    async with running.data.stream(
        "POST",
        "/v1/responses",
        headers=_auth(token),
        json={"model": "gpt-main", "input": "hi", "stream": True},
    ) as response:
        assert response.headers["content-type"] == "text/event-stream"
        stream = response.aiter_raw()
        first = await asyncio.wait_for(anext(stream), 5)
        second_allowed.set()
        rest = b"".join([chunk async for chunk in stream])

    assert b"response.created" in first
    assert b"output_text.delta" not in first
    assert b"output_text.delta" in rest


async def test_responses_usage_from_the_final_event_settles(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"type": "response.created"}, "response.created"))
        done = {"type": "response.completed", "response": {"usage": {"total_tokens": 42}}}
        await _chunk(send, sse_event(done, "response.completed"), more=False)

    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()
    settled = _first_settle(running)

    async with running.data.stream(
        "POST",
        "/v1/responses",
        headers=_auth(token),
        json={"model": "gpt-main", "input": "hi", "stream": True},
    ) as response:
        await response.aread()

    await asyncio.wait_for(settled.wait(), 10)
    assert running.relay.limits.relay_committed(running.clock.now) == 42


async def test_chat_usage_chunk_settles_and_include_usage_is_forced(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"choices": [{"delta": {"content": "x"}}]}))
        await _chunk(send, sse_event({"choices": [], "usage": {"total_tokens": 17}}))
        await _chunk(send, b"data: [DONE]\n\n", more=False)

    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()
    settled = _first_settle(running)

    async with running.data.stream(
        "POST",
        "/v1/chat/completions",
        headers=_auth(token),
        json={"model": "gpt-main", "messages": [], "stream": True},
    ) as response:
        await response.aread()

    sent = json.loads(upstream.calls[0].body)
    assert sent["stream_options"] == {"include_usage": True}
    await asyncio.wait_for(settled.wait(), 10)
    assert running.relay.limits.relay_committed(running.clock.now) == 17


async def test_missing_usage_keeps_the_full_reservation(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    upstream.handler = json_handler(200, {"id": "resp_1"})
    running = await relay_factory()
    token = await running.register()
    body = {"model": "gpt-main", "input": "hi"}

    response = await running.data.post("/v1/responses", headers=_auth(token), json=body)

    assert response.status_code == 200
    assert running.relay.limits.relay_committed(running.clock.now) == _reservation(body)


async def test_client_disconnect_closes_the_upstream_request(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"type": "response.created"}))
        await upstream.wait_disconnect(receive)

    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()
    body = {"model": "gpt-main", "input": "hi", "stream": True}

    async with running.data.stream(
        "POST", "/v1/responses", headers=_auth(token), json=body
    ) as response:
        await anext(response.aiter_raw())

    await asyncio.wait_for(upstream.disconnected.wait(), 5)
    for _ in range(50):
        if running.relay.limits.open_streams("session-1") == 0:
            break
        await asyncio.sleep(0.02)
    assert running.relay.limits.open_streams("session-1") == 0
    assert running.relay.limits.relay_committed(running.clock.now) == _reservation(body)


async def test_upstream_reset_mid_stream_ends_with_an_error_event(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"type": "response.created"}))
        raise RuntimeError("simulated upstream reset")

    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()
    body = {"model": "gpt-main", "input": "hi", "stream": True}

    async with running.data.stream(
        "POST", "/v1/responses", headers=_auth(token), json=body
    ) as response:
        text = (await response.aread()).decode()

    assert "response.created" in text
    tail = text.rstrip().rsplit("\n\n", 1)[-1]
    assert tail.startswith("event: error\ndata: ")
    error = json.loads(tail.split("data: ", 1)[1])
    assert error["type"] == "error"
    assert error["error"]["code"] == "upstream_unavailable"
    assert running.relay.limits.relay_committed(running.clock.now) == _reservation(body)


async def test_upstream_401_refreshes_once_and_retries(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    stale, fresh = fake_jwt("stale"), fake_jwt("fresh")

    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        good = upstream.calls[-1].headers["authorization"] == f"Bearer {fresh}"
        payload = {"usage": {"total_tokens": 5}} if good else {"error": {"code": "401"}}
        await json_handler(200 if good else 401, payload)(scope, receive, send)

    upstream.handler = handler
    credential = FakeCredential([stale, fresh])
    running = await relay_factory(credential=credential)
    token = await running.register()

    response = await running.data.post(
        "/v1/responses", headers=_auth(token), json={"model": "gpt-main", "input": "hi"}
    )

    assert response.status_code == 200
    assert credential.invalidations == 1
    assert len(upstream.calls) == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_second_upstream_auth_refusal_is_502(
    relay_factory: RelayFactory, upstream: FakeUpstream, status: int
) -> None:
    upstream.handler = json_handler(status, {"error": {"code": "denied"}})
    credential = FakeCredential([fake_jwt("a"), fake_jwt("b"), fake_jwt("c")])
    running = await relay_factory(credential=credential)
    token = await running.register()

    response = await running.data.post(
        "/v1/responses", headers=_auth(token), json={"model": "gpt-main", "input": "hi"}
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_auth_failed"
    assert len(upstream.calls) == 2
    assert running.relay.limits.relay_committed(running.clock.now) == 0


async def test_credential_unavailable_is_503_with_retry_after(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    running = await relay_factory(credential=FakeCredential(available=False))
    token = await running.register()

    response = await running.data.post(
        "/v1/responses", headers=_auth(token), json={"model": "gpt-main", "input": "hi"}
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "credential_unavailable"
    assert int(response.headers["retry-after"]) > 0
    assert upstream.calls == []
    assert running.relay.limits.relay_committed(running.clock.now) == 0


async def test_unreachable_upstream_is_502(socket_dir: Path) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    running = await start_relay(
        relay_config(socket_dir), FakeCredential(), upstream_port=closed_port
    )
    try:
        token = await running.register()
        response = await running.data.post(
            "/v1/responses", headers=_auth(token), json={"model": "gpt-main", "input": "hi"}
        )
    finally:
        await running.stop()

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    # Nothing reached the provider, so nothing is charged.
    assert running.relay.limits.relay_committed(running.clock.now) == 0


async def test_unexpected_error_mid_stream_ends_with_an_error_event(
    relay_factory: RelayFactory, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        await _start(send)
        await _chunk(send, sse_event({"type": "response.created"}), more=False)

    def broken_feed(self: object, chunk: bytes) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(server.UsageTracker, "feed", broken_feed)
    upstream.handler = handler
    running = await relay_factory()
    token = await running.register()
    body = {"model": "gpt-main", "input": "hi", "stream": True}

    async with running.data.stream(
        "POST", "/v1/responses", headers=_auth(token), json=body
    ) as response:
        text = (await response.aread()).decode()

    assert response.status_code == 200
    assert text.startswith("event: error\ndata: ")
    assert running.relay.limits.relay_committed(running.clock.now) == _reservation(body)
