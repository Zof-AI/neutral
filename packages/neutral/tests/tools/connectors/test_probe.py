"""The custom-URL probe runs inside the egress boundary and never echoes upstream text."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from zof_neutral.tools.connectors import probe as probe_module
from zof_neutral.tools.connectors.egress import EgressBoundary
from zof_neutral.tools.connectors.probe import probe, tool_risk
from zof_neutral.tools.connectors.types import SignIn, ToolRisk

LOCAL = EgressBoundary(mode="allowlist", allow=["127.0.0.1/32"])
PUBLIC = EgressBoundary(mode="public")
UPSTREAM_SECRET = "upstream-body-secret-7f3a"
KEY = "example-probe-key-91c2"
METADATA = "https://auth.example.com/.well-known/oauth-protected-resource"


@contextmanager
def serving(app: Any) -> Iterator[str]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on", ws="none")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "test server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


def _mcp() -> FastMCP:
    server = FastMCP("probe-test", host="127.0.0.1", stateless_http=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def search(query: str) -> str:
        return query

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def write_note(text: str) -> str:
        return text

    return server


def _unauthorized(header: str | None) -> Starlette:
    async def deny(request: Request) -> PlainTextResponse:
        headers = {"WWW-Authenticate": header} if header else {}
        return PlainTextResponse(f"denied {UPSTREAM_SECRET}", status_code=401, headers=headers)

    return Starlette(routes=[Route("/mcp", deny, methods=["GET", "POST"])])


class _NeedsKey:
    """Streamable MCP that answers 401 unless the probe key is sent."""

    def __init__(self) -> None:
        self.inner = _mcp().streamable_http_app()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if headers.get(b"authorization") != f"Bearer {KEY}".encode():
                await PlainTextResponse(UPSTREAM_SECRET, status_code=401)(scope, receive, send)
                return
        await self.inner(scope, receive, send)


async def test_custom_url_probe_streamable_then_sse() -> None:
    with serving(_mcp().streamable_http_app()) as base:
        streamable = await probe(f"{base}/mcp", LOCAL)
    with serving(_mcp().sse_app()) as base:
        sse = await probe(f"{base}/sse", LOCAL)

    for result, transport in ((streamable, "streamable_http"), (sse, "sse")):
        assert result.refusal is None, result
        assert result.transport == transport
        assert result.sign_in is SignIn.NONE
        assert result.tools is not None
        assert sorted(t.name for t in result.tools) == ["search", "write_note"]
        assert result.server_name == "probe-test"


async def test_probe_401_with_resource_metadata_selects_oauth() -> None:
    header = f'Bearer realm="mcp", resource_metadata="{METADATA}"'
    with serving(_unauthorized(header)) as base:
        result = await probe(f"{base}/mcp", LOCAL)
    assert result.refusal is None
    assert result.sign_in is SignIn.OAUTH
    assert result.oauth_metadata_url == METADATA
    assert result.tools is None


async def test_probe_401_without_metadata_asks_for_a_key() -> None:
    with serving(_unauthorized('Bearer realm="mcp"')) as base:
        result = await probe(f"{base}/mcp", LOCAL)
    assert result.refusal is None
    assert result.sign_in is SignIn.BEARER
    assert result.tools is None


async def test_probe_lists_tools_with_the_admin_key() -> None:
    with serving(_NeedsKey()) as base:
        result = await probe(f"{base}/mcp", LOCAL, key=KEY)
        rejected = await probe(f"{base}/mcp", LOCAL, key="wrong-key-value")
    assert result.refusal is None and result.sign_in is SignIn.BEARER
    assert result.tools is not None and {t.name for t in result.tools} == {"search", "write_note"}
    assert rejected.reason == "key_rejected"
    assert "wrong-key-value" not in (rejected.refusal or "")


async def test_probe_refused_by_egress_before_any_request() -> None:
    result = await probe("https://10.0.0.5/mcp", PUBLIC)
    assert result.reason == "egress_refused"
    assert result.tools is None
    assert "10.0.0.5" in (result.refusal or "")


async def test_probe_http_needs_an_operator_allowlist() -> None:
    result = await probe("http://mcp.example.com/mcp", PUBLIC)
    assert result.reason == "https_required"


async def test_probe_timeout_reports_timeout() -> None:
    async def slow(request: Request) -> PlainTextResponse:
        await asyncio.sleep(5)
        return PlainTextResponse("late")

    with serving(Starlette(routes=[Route("/mcp", slow, methods=["GET", "POST"])])) as base:
        result = await probe(f"{base}/mcp", LOCAL, timeout=0.5)
    assert result.reason == "probe_timeout"


async def test_errors_never_echo_upstream_body_or_key() -> None:
    async def broken(request: Request) -> PlainTextResponse:
        return PlainTextResponse(f"{UPSTREAM_SECRET} {KEY}", status_code=500)

    with serving(Starlette(routes=[Route("/mcp", broken, methods=["GET", "POST"])])) as base:
        failed = await probe(f"{base}/mcp", LOCAL, key=KEY)
    with serving(_unauthorized(None)) as base:
        denied = await probe(f"{base}/mcp", LOCAL, key=KEY)
    for result in (failed, denied):
        assert result.refusal is not None
        assert UPSTREAM_SECRET not in result.refusal and KEY not in result.refusal
        assert UPSTREAM_SECRET not in repr(result) and KEY not in repr(result)


async def test_probe_uses_the_guarded_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[EgressBoundary] = []
    real = probe_module.guarded_transport

    def spy(boundary: EgressBoundary, **kwargs: Any) -> Any:
        built.append(boundary)
        return real(boundary, **kwargs)

    monkeypatch.setattr(probe_module, "guarded_transport", spy)
    with serving(_mcp().streamable_http_app()) as base:
        await probe(f"{base}/mcp", LOCAL)
    assert built and all(b is LOCAL for b in built)


def test_tool_risk_follows_annotation_defaults() -> None:
    assert tool_risk(ToolAnnotations(readOnlyHint=True)) is ToolRisk.READ
    assert tool_risk(ToolAnnotations(destructiveHint=False)) is ToolRisk.WRITE
    # No hints means the protocol's default: may destroy.
    assert tool_risk(None) is ToolRisk.DESTRUCTIVE
    assert tool_risk(ToolAnnotations()) is ToolRisk.DESTRUCTIVE
