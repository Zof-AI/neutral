from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import shutil
import socket
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from zof_neutral.inner.credential_lifecycle import CredentialUnavailableError
from zof_neutral.model_relay.config import RelayConfig, SocketsConfig, parse_relay_config
from zof_neutral.model_relay.limits import RelayLimits
from zof_neutral.model_relay.server import ModelRelay

UPSTREAM_HOST = "example.openai.azure.com"
UPSTREAM_BASE = f"https://{UPSTREAM_HOST}/openai/v1"
START = 1_767_225_600.0

type Scope = dict[str, Any]
type Receive = Callable[[], Awaitable[dict[str, Any]]]
type Send = Callable[[dict[str, Any]], Awaitable[None]]
type UpstreamHandler = Callable[[Scope, Receive, Send], Awaitable[None]]


def fake_jwt(label: str) -> str:
    """A made-up three-part token shaped like an Entra access token."""

    def part(data: dict[str, object]) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part({'exp': START + 86_400, 'sub': label})}.c2lnbmF0dXJl"


@dataclass
class UpstreamCall:
    method: str
    path: str
    query: bytes
    headers: dict[str, str]
    body: bytes


@dataclass
class FakeUpstream:
    """An in-process ASGI model provider on a loopback TCP port; tests swap its handler."""

    calls: list[UpstreamCall] = field(default_factory=list)
    handler: UpstreamHandler | None = None
    disconnected: asyncio.Event = field(default_factory=asyncio.Event)
    port: int = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.calls.append(
            UpstreamCall(
                method=scope["method"],
                path=scope["path"],
                query=scope["query_string"],
                headers={k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]},
                body=body,
            )
        )
        handler = self.handler or json_handler(200, {"id": "resp_1", "usage": {"total_tokens": 7}})
        await handler(scope, receive, send)

    async def wait_disconnect(self, receive: Receive) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        self.disconnected.set()


def json_handler(status: int, payload: dict[str, Any]) -> UpstreamHandler:
    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        body = json.dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})

    return handle


def sse_event(payload: dict[str, Any], event: str | None = None) -> bytes:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(payload)}\n\n".encode()


class _QuietServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@pytest.fixture
async def upstream() -> AsyncIterator[FakeUpstream]:
    fake = FakeUpstream()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    fake.port = sock.getsockname()[1]
    config = uvicorn.Config(
        fake, lifespan="off", log_config=None, access_log=False, http="h11", ws="none"
    )
    server = _QuietServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    yield fake
    server.should_exit = True
    server.force_exit = True
    await task


class LoopbackTransport(httpx.AsyncBaseTransport):
    """Sends the relay's https requests to the fake upstream, leaving Host and path untouched."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self._port)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class FakeCredential:
    """Hands out made-up tokens; each forced refresh moves to the next one."""

    def __init__(self, tokens: list[str] | None = None, *, available: bool = True) -> None:
        self.tokens = tokens or [fake_jwt("first")]
        self.index = 0
        self.available = available
        self.invalidations = 0
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def current(self) -> str:
        if not self.available:
            raise CredentialUnavailableError("unavailable")
        return self.tokens[min(self.index, len(self.tokens) - 1)]

    async def is_ready(self) -> bool:
        return self.available

    def invalidate_after_unauthorized(self) -> None:
        self.invalidations += 1
        self.index += 1

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    # macOS caps unix socket paths near 104 bytes, so pytest's tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="zr", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def relay_config(socket_dir: Path, **limit_overrides: int) -> RelayConfig:
    config = parse_relay_config(
        {
            "upstream": {"base_url": UPSTREAM_BASE, "auth": "bearer"},
            "credential": {"source": "imds", "resource": "https://cognitiveservices.example.com"},
            "models": [
                {"name": "gpt-main", "aliases": ["zof-fast"]},
                {"name": "gpt-other"},
            ],
        }
    )
    return replace(
        config,
        limits=replace(RelayLimits(), **limit_overrides),
        sockets=SocketsConfig(
            control=socket_dir / "control.sock", data=socket_dir / "data.sock", mode=0o660
        ),
    )


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@dataclass
class RunningRelay:
    relay: ModelRelay
    config: RelayConfig
    credential: Any
    clock: Clock
    task: asyncio.Task[None]
    control: httpx.AsyncClient
    data: httpx.AsyncClient

    async def register(
        self, session_id: str = "session-1", models: list[str] | None = None
    ) -> str:
        response = await self.control.post(
            "/sessions",
            json={"session_id": session_id, "harness": "codex", "models": models or ["gpt-main"]},
        )
        assert response.status_code == 200, response.text
        return str(response.json()["token"])

    async def stop(self) -> None:
        await self.control.aclose()
        await self.data.aclose()
        self.relay.request_stop()
        await asyncio.wait_for(self.task, 10)


def _uds_client(path: Path) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=str(path)), base_url="http://relay", timeout=10
    )


async def start_relay(
    config: RelayConfig,
    credential: Any,
    *,
    upstream_port: int | None = None,
    clock: Clock | None = None,
    drain_timeout_s: float = 5.0,
) -> RunningRelay:
    clock = clock or Clock()
    relay = ModelRelay(
        config,
        credential,
        clock=clock,
        upstream_transport=None if upstream_port is None else LoopbackTransport(upstream_port),
        drain_timeout_s=drain_timeout_s,
    )
    task = asyncio.create_task(relay.serve())
    await asyncio.wait_for(relay.wait_started(), 10)
    return RunningRelay(
        relay=relay,
        config=config,
        credential=credential,
        clock=clock,
        task=task,
        control=_uds_client(config.sockets.control),
        data=_uds_client(config.sockets.data),
    )


@pytest.fixture
async def relay_factory(
    socket_dir: Path, upstream: FakeUpstream
) -> AsyncIterator[Callable[..., Awaitable[RunningRelay]]]:
    running: list[RunningRelay] = []

    async def make(
        credential: Any | None = None, clock: Clock | None = None, **limit_overrides: int
    ) -> RunningRelay:
        started = await start_relay(
            relay_config(socket_dir, **limit_overrides),
            credential or FakeCredential(),
            upstream_port=upstream.port,
            clock=clock,
        )
        running.append(started)
        return started

    yield make
    for item in running:
        if not item.task.done():
            await item.stop()
