"""Local smoke test of the model relay: fake upstream, relay, forwarder, one Codex CLI turn.

No real model is called: the relay forwards to an in-process fake upstream. The Codex
turn runs only when the ``codex`` CLI is on PATH and is skipped otherwise. Prints
names, statuses and counts only, never a token.

Usage: uv run --no-sync python scripts/model_relay_smoke.py
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import shutil
import socket
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from zof_neutral.inner.codex_executor import CODEX_PROVIDER_KEY_ENV
from zof_neutral.model_relay.client import ModelRelayClient
from zof_neutral.model_relay.config import SocketsConfig, parse_relay_config
from zof_neutral.model_relay.forwarder import ModelRelayForwarder
from zof_neutral.model_relay.server import ModelRelay

UPSTREAM_BASE = "https://example.openai.azure.com/openai/v1"
MODEL = "gpt-main"
REPLY = "relay smoke reply"
CODEX_TIMEOUT_S = 120.0

type Receive = Callable[[], Awaitable[dict[str, Any]]]
type Send = Callable[[dict[str, Any]], Awaitable[None]]


def _sse(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode()


def _responses_stream() -> list[bytes]:
    message = {
        "type": "message",
        "id": "msg_smoke",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": REPLY, "annotations": []}],
    }
    usage = {"input_tokens": 3, "output_tokens": 3, "total_tokens": 6}
    return [
        _sse("response.created", {"type": "response.created", "response": {"id": "resp_smoke"}}),
        _sse(
            "response.output_item.added",
            {"type": "response.output_item.added", "output_index": 0, "item": message},
        ),
        _sse(
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": "msg_smoke",
                "output_index": 0,
                "content_index": 0,
                "delta": REPLY,
            },
        ),
        _sse(
            "response.output_item.done",
            {"type": "response.output_item.done", "output_index": 0, "item": message},
        ),
        _sse(
            "response.completed",
            {
                "type": "response.completed",
                "response": {"id": "resp_smoke", "status": "completed", "usage": usage},
            },
        ),
    ]


class FakeUpstream:
    """Answers Responses and Chat Completions like a model provider, and records each call."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.saw_relay_credential = 0

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {key.decode(): value.decode() for key, value in scope["headers"]}
        self.paths.append(scope["path"])
        if headers.get("authorization") == f"Bearer {FakeCredential.VALUE}":
            self.saw_relay_credential += 1
        request = json.loads(body or b"{}")
        if scope["path"].endswith("/responses") and request.get("stream"):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            for chunk in _responses_stream():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
            return
        payload: dict[str, Any] = {"id": "resp_smoke", "usage": {"total_tokens": 6}}
        if scope["path"].endswith("/chat/completions"):
            payload["choices"] = [{"index": 0, "message": {"role": "assistant", "content": REPLY}}]
        else:
            payload["output"] = [{"type": "message", "content": [{"text": REPLY}]}]
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})


class FakeCredential:
    """Stands in for the relay's real credential source; the value is made up."""

    VALUE = "smoke-upstream-credential"

    async def start(self) -> None:
        return None

    async def current(self) -> str:
        return self.VALUE

    async def is_ready(self) -> bool:
        return True

    def invalidate_after_unauthorized(self) -> None:
        return None

    async def close(self) -> None:
        return None


class LoopbackTransport(httpx.AsyncBaseTransport):
    """Sends the relay's https upstream calls to the fake upstream on loopback."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self._port)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _QuietServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Any:
        yield


@contextlib.asynccontextmanager
async def serve_upstream(app: FakeUpstream) -> AsyncIterator[int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(
        app, lifespan="off", log_config=None, access_log=False, http="h11", ws="none"
    )
    server = _QuietServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield port
    finally:
        server.should_exit = True
        await task


@contextlib.asynccontextmanager
async def serve_relay(socket_dir: Path, upstream_port: int) -> AsyncIterator[ModelRelay]:
    parsed = parse_relay_config(
        {
            "upstream": {"base_url": UPSTREAM_BASE, "auth": "bearer"},
            "credential": {"source": "env", "name": "SMOKE_UNUSED"},
            "models": [{"name": MODEL}],
        }
    )
    config = dataclasses.replace(
        parsed,
        sockets=SocketsConfig(
            control=socket_dir / "control.sock", data=socket_dir / "data.sock", mode=0o600
        ),
    )
    relay = ModelRelay(
        config, FakeCredential(), upstream_transport=LoopbackTransport(upstream_port)
    )
    task = asyncio.create_task(relay.serve())
    await asyncio.wait_for(relay.wait_started(), 10)
    try:
        yield relay
    finally:
        relay.request_stop()
        await asyncio.wait_for(task, 30)


async def check_routes(base_url: str, token: str) -> list[str]:
    """One Responses and one Chat Completions call through the forwarder."""
    failures: list[str] = []
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30) as client:
        for route, body in (
            ("/responses", {"model": MODEL, "input": "hi"}),
            (
                "/chat/completions",
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            ),
        ):
            response = await client.post(f"{base_url}{route}", json=body, headers=headers)
            print(f"route {route}: status {response.status_code}")
            if response.status_code != 200 or REPLY not in response.text:
                failures.append(route)
        refused = await client.post(
            f"{base_url}/responses", json={"model": MODEL, "input": "hi"}, headers={}
        )
        print(f"route /responses without a token: status {refused.status_code}")
        if refused.status_code != 401:
            failures.append("missing-token refusal")
    return failures


async def codex_turn(base_url: str, token: str, workdir: Path) -> str | None:
    """One ``codex exec`` turn through the relay; ``None`` when it passed or was skipped."""
    codex = shutil.which("codex")
    if codex is None:
        print("codex turn: skipped (codex CLI not on PATH)")
        return None
    codex_home = workdir / "codex-home"
    codex_home.mkdir()
    provider = (
        'model_providers.zof_neutral_provider={name="Zof Neutral Provider",'
        f"base_url={json.dumps(base_url)},env_key={json.dumps(CODEX_PROVIDER_KEY_ENV)},"
        'wire_api="responses"}'
    )
    # Only what Codex needs to start; no host model credential or Codex login rides along.
    env = {
        name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ
    }
    env.update({"CODEX_HOME": str(codex_home), CODEX_PROVIDER_KEY_ENV: token})
    process = await asyncio.create_subprocess_exec(
        codex,
        "exec",
        "--skip-git-repo-check",
        "-c",
        'model_provider="zof_neutral_provider"',
        "-c",
        provider,
        "-c",
        f"model={json.dumps(MODEL)}",
        "Reply with one word.",
        cwd=str(workdir),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(process.communicate(), CODEX_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        return "codex turn timed out"
    passed = process.returncode == 0 and REPLY in stdout.decode(errors="replace")
    print(f"codex turn: exit {process.returncode}, reply {'seen' if passed else 'missing'}")
    return None if passed else "codex turn"


async def main() -> int:
    upstream = FakeUpstream()
    # macOS caps unix socket paths near 104 bytes, so keep the directory short.
    socket_dir = Path(tempfile.mkdtemp(prefix="zr-smoke", dir="/tmp"))
    workdir = Path(tempfile.mkdtemp(prefix="zr-smoke-work"))
    failures: list[str] = []
    try:
        async with serve_upstream(upstream) as port, serve_relay(socket_dir, port):
            client = ModelRelayClient(socket_dir / "control.sock", socket_dir / "data.sock")
            print(f"relay health: {'ready' if await client.health() else 'down'}")
            registration = await client.register("smoke-session", "codex-native", (MODEL,))
            print(f"registered models: {', '.join(registration.models)}")
            forwarder = ModelRelayForwarder(socket_dir / "data.sock")
            await forwarder.start()
            try:
                failures += await check_routes(forwarder.base_url, registration.token)
                if failure := await codex_turn(forwarder.base_url, registration.token, workdir):
                    failures.append(failure)
            finally:
                await forwarder.close()
                await client.revoke("smoke-session")
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
        shutil.rmtree(workdir, ignore_errors=True)
    print(
        f"upstream calls: {len(upstream.paths)}, "
        f"with the relay's credential: {upstream.saw_relay_credential}"
    )
    if upstream.saw_relay_credential != len(upstream.paths):
        failures.append("upstream call without the relay's credential")
    print("FAILED: " + ", ".join(failures) if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
