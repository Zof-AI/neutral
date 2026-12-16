from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import httpx
import pytest

from tests.model_relay.conftest import FakeUpstream, RunningRelay, sse_event
from zof_neutral.model_relay.forwarder import ModelRelayForwarder

pytestmark = pytest.mark.posix_only

type RelayFactory = Callable[..., Awaitable[RunningRelay]]


@pytest.fixture
async def forwarder(socket_dir: Path) -> AsyncIterator[ModelRelayForwarder]:
    started = ModelRelayForwarder(socket_dir / "data.sock")
    await started.start()
    yield started
    await started.close()


async def test_listens_on_loopback_with_an_ephemeral_port(
    forwarder: ModelRelayForwarder,
) -> None:
    assert forwarder.port > 0
    assert forwarder.base_url == f"http://127.0.0.1:{forwarder.port}/v1"


async def test_missing_relay_socket_answers_503_in_the_openai_shape(
    forwarder: ModelRelayForwarder,
) -> None:
    async with httpx.AsyncClient(base_url=forwarder.base_url, trust_env=False) as client:
        response = await client.post("/responses", json={"model": "gpt-main", "input": "hi"})

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "model_relay_unavailable"
    assert error["type"] == "api_error"
    assert error["message"]


async def test_pipes_requests_and_streams_both_ways(
    relay_factory: RelayFactory, upstream: FakeUpstream, forwarder: ModelRelayForwarder
) -> None:
    running = await relay_factory()
    token = await running.register()
    second_sent = asyncio.Event()

    async def stream(scope: object, receive: object, send: Callable[..., Awaitable[None]]) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": sse_event({"n": 1}), "more_body": True})
        await second_sent.wait()
        await send({"type": "http.response.body", "body": sse_event({"n": 2})})

    upstream.handler = stream  # type: ignore[assignment]  # the fake takes any ASGI handler
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=forwarder.base_url, trust_env=False) as client:
        models = await client.get("/models", headers=headers)
        assert models.status_code == 200
        assert [item["id"] for item in models.json()["data"]] == ["gpt-main", "zof-fast"]

        async with client.stream(
            "POST", "/responses", headers=headers, json={"model": "gpt-main", "stream": True}
        ) as response:
            chunks = response.aiter_bytes()
            first = await asyncio.wait_for(anext(chunks), 5)
            assert b'"n": 1' in first
            second_sent.set()
            rest = b"".join([chunk async for chunk in chunks])
    assert b'"n": 2' in rest
    assert upstream.calls[-1].path == "/openai/v1/responses"


async def test_connects_per_connection_so_a_relay_restart_needs_no_forwarder_restart(
    relay_factory: RelayFactory, forwarder: ModelRelayForwarder
) -> None:
    first = await relay_factory()
    await first.stop()
    async with httpx.AsyncClient(base_url=forwarder.base_url, trust_env=False) as client:
        down = await client.get("/models")
    assert down.status_code == 503

    second = await relay_factory()
    token = await second.register()
    async with httpx.AsyncClient(base_url=forwarder.base_url, trust_env=False) as client:
        up = await client.get("/models", headers={"Authorization": f"Bearer {token}"})
    assert up.status_code == 200


async def test_holds_no_secret(forwarder: ModelRelayForwarder) -> None:
    # Only the socket path and its own listener: each harness sends its own relay token.
    assert set(vars(forwarder)) == {"_data_socket", "_host", "_port", "_server", "_connections"}
