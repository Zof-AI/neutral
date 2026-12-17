"""Probe a custom MCP URL inside the operator egress boundary before an admin adds it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import ssl
from builtins import ExceptionGroup
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import LATEST_PROTOCOL_VERSION, Tool, ToolAnnotations

from zof_neutral.tools.connectors.egress import (
    EgressBoundary,
    GuardedTransport,
    guarded_transport,
    plain_http_allowed,
)
from zof_neutral.tools.connectors.types import SignIn, ToolRisk

if TYPE_CHECKING:
    import httpcore

    from zof_neutral.tools.connectors.egress import Resolver

_logger = logging.getLogger(__name__)

type Transport = Literal["streamable_http", "sse"]

PROBE_TIMEOUT_S = 15.0
_MAX_PAGES = 100
_RESOURCE_METADATA = re.compile(
    r'resource_metadata\s*=\s*"([^"]+)"|resource_metadata\s*=\s*([^\s,]+)'
)

# Fixed texts only: nothing an upstream server sends ever reaches the admin.
_REFUSALS = {
    "https_required": "Connector URLs must use HTTPS.",
    "invalid_url": "The connector URL is not valid.",
    "egress_refused": "Destination is outside this server's allowed network.",
    "probe_timeout": "The server did not answer in time.",
    "unreachable": "The server could not be reached.",
    "not_mcp": "The URL did not answer as an MCP server.",
    "key_rejected": "The server rejected the key.",
}


@dataclass(frozen=True)
class ProbeResult:
    transport: Transport | None
    sign_in: SignIn
    oauth_metadata_url: str | None
    tools: list[Tool] | None = field(repr=False)
    refusal: str | None
    reason: str | None = None
    # The server's self-reported name from ``initialize``; shown on Check, never trusted.
    server_name: str | None = None


def _refused(reason: str) -> ProbeResult:
    return ProbeResult(None, SignIn.NONE, None, None, _REFUSALS[reason], reason)


def tool_risk(annotations: ToolAnnotations | None) -> ToolRisk:
    """Server hints with the protocol's defaults: no read-only hint means it may destroy."""
    hints = annotations or ToolAnnotations()
    if hints.readOnlyHint is True:
        return ToolRisk.READ
    if hints.destructiveHint is False:
        return ToolRisk.WRITE
    return ToolRisk.DESTRUCTIVE


# Domain tag: a legacy digest hashes bare JSON (starting "{"), so the two can never be equal.
_DIGEST_V2 = b"zof-tool-v2\0"


def tool_schema_sha256(tool: Tool) -> str:
    """Covers what the model reads too, so a reworded description sends the tool back to review."""
    annotations = None if tool.annotations is None else tool.annotations.model_dump(mode="json")
    canonical = json.dumps(
        {
            "annotations": annotations,
            "description": tool.description,
            "inputSchema": tool.inputSchema,
            "title": tool.title,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(_DIGEST_V2 + canonical.encode()).hexdigest()


def legacy_tool_schema_sha256(tool: Tool) -> str:
    """The input-schema-only digest older builds stored; matching it is not a change."""
    canonical = json.dumps(tool.inputSchema, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def resource_metadata_url(header: str | None) -> str | None:
    """The RFC 9728 ``resource_metadata`` URL from a ``WWW-Authenticate`` header, HTTPS only."""
    match = _RESOURCE_METADATA.search(header or "")
    if match is None:
        return None
    url = match.group(1) or match.group(2)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return url


class _Probe:
    def __init__(
        self,
        url: str,
        boundary: EgressBoundary,
        *,
        resolver: Resolver | None,
        network_backend: httpcore.AsyncNetworkBackend | None,
        verify: ssl.SSLContext | bool,
        timeout: float,
    ) -> None:
        self.url = url
        self.boundary = boundary
        self.resolver = resolver
        self.network_backend = network_backend
        self.verify = verify
        self.timeout = timeout
        self.transports: list[GuardedTransport] = []
        self.server_name: str | None = None

    def client(
        self,
        headers: dict[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        transport = guarded_transport(
            self.boundary,
            resolver=self.resolver,
            network_backend=self.network_backend,
            verify=self.verify,
        )
        self.transports.append(transport)
        return httpx.AsyncClient(
            transport=transport,
            headers=headers,
            timeout=timeout or httpx.Timeout(self.timeout),
            auth=auth,
            follow_redirects=False,
        )

    @property
    def refused_by_egress(self) -> bool:
        return any(t.refusal is not None for t in self.transports)

    async def status(self, transport: Transport, headers: dict[str, str]) -> httpx.Response:
        """Status and headers only; the body is never read."""
        async with self.client(headers) as client:
            if transport == "sse":
                request = client.build_request(
                    "GET", self.url, headers={"Accept": "text/event-stream"}
                )
            else:
                request = client.build_request(
                    "POST",
                    self.url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": LATEST_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": "zof-neutral-probe", "version": "1"},
                        },
                    },
                    headers={"Accept": "application/json, text/event-stream"},
                )
            response = await client.send(request, stream=True)
            await response.aclose()
            session = response.headers.get("mcp-session-id")
            if session and transport == "streamable_http" and response.is_success:
                # Release the server-side session this probe opened; failure is harmless.
                with suppress(httpx.HTTPError):
                    await client.delete(self.url, headers={"mcp-session-id": session})
            return response

    @asynccontextmanager
    async def session(
        self, transport: Transport, headers: dict[str, str]
    ) -> AsyncIterator[ClientSession]:
        if transport == "sse":

            def factory(
                headers: dict[str, Any] | None = None,
                timeout: httpx.Timeout | None = None,
                auth: httpx.Auth | None = None,
            ) -> httpx.AsyncClient:
                return self.client(headers, timeout, auth)

            async with (
                sse_client(
                    self.url,
                    headers=headers,
                    timeout=self.timeout,
                    sse_read_timeout=self.timeout,
                    httpx_client_factory=factory,
                ) as (read, write),
                ClientSession(read, write) as session,
            ):
                yield session
            return
        async with (
            self.client(headers) as client,
            streamable_http_client(self.url, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            yield session

    async def list_tools(self, transport: Transport, headers: dict[str, str]) -> list[Tool]:
        async with self.session(transport, headers) as session:
            initialized = await session.initialize()
            self.server_name = initialized.serverInfo.name or None
            tools: list[Tool] = []
            cursor = None
            for _ in range(_MAX_PAGES):
                page = await session.list_tools(cursor=cursor)
                tools.extend(page.tools)
                cursor = page.nextCursor
                if not cursor:
                    return tools
        raise ValueError("tool list exceeded the pagination limit")

    async def run(self, key: str | None) -> ProbeResult:
        last_status = 0
        for transport in ("streamable_http", "sse"):
            response = await self.status(transport, {})
            last_status = response.status_code
            if response.status_code in (401, 403):
                return await self.authenticated(transport, response, key)
            if self.answers(transport, response):
                tools = await self.list_tools(transport, {})
                return ProbeResult(
                    transport, SignIn.NONE, None, tools, None, server_name=self.server_name
                )
        return _refused("unreachable" if last_status >= 500 else "not_mcp")

    @staticmethod
    def answers(transport: Transport, response: httpx.Response) -> bool:
        if not response.is_success:
            return False
        if transport == "sse":
            return response.headers.get("content-type", "").startswith("text/event-stream")
        return True

    async def authenticated(
        self, transport: Transport, response: httpx.Response, key: str | None
    ) -> ProbeResult:
        metadata = None
        if response.status_code == 401:
            metadata = resource_metadata_url(response.headers.get("www-authenticate"))
        if metadata is not None:
            return ProbeResult(transport, SignIn.OAUTH, metadata, None, None)
        if key is None:
            return ProbeResult(transport, SignIn.BEARER, None, None, None)
        headers = {"Authorization": f"Bearer {key}"}
        keyed = await self.status(transport, headers)
        if not self.answers(transport, keyed):
            return _refused("key_rejected" if keyed.status_code in (401, 403) else "not_mcp")
        tools = await self.list_tools(transport, headers)
        return ProbeResult(
            transport, SignIn.BEARER, None, tools, None, server_name=self.server_name
        )


def _failure_reason(exc: BaseException, key: str | None) -> str:
    errors: list[BaseException] = [exc]
    for error in errors:
        if isinstance(error, ExceptionGroup):
            errors.extend(error.exceptions)
    for error in errors:
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403):
            return "key_rejected" if key else "not_mcp"
    if any(isinstance(error, (TimeoutError, httpx.TimeoutException)) for error in errors):
        return "probe_timeout"
    if any(isinstance(error, httpx.RequestError) for error in errors):
        return "unreachable"
    return "not_mcp"


async def probe(
    url: str,
    boundary: EgressBoundary,
    *,
    key: str | None = None,
    timeout: float = PROBE_TIMEOUT_S,
    resolver: Resolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    verify: ssl.SSLContext | bool = True,
) -> ProbeResult:
    """Streamable HTTP first, then SSE; a 401 decides OAuth or key sign-in.

    Plain HTTP is only probed when the operator boundary is an explicit allowlist.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return _refused("invalid_url")
    if parsed.scheme == "http" and not plain_http_allowed(boundary, url):
        return _refused("https_required")
    attempt = _Probe(
        url,
        boundary,
        resolver=resolver,
        network_backend=network_backend,
        verify=verify,
        timeout=timeout,
    )
    try:
        async with asyncio.timeout(timeout):
            return await attempt.run(key)
    except TimeoutError:
        reason = "egress_refused" if attempt.refused_by_egress else "probe_timeout"
    except Exception as exc:
        reason = "egress_refused" if attempt.refused_by_egress else _failure_reason(exc, key)
    if reason == "egress_refused":
        refusal = next(t.refusal for t in attempt.transports if t.refusal is not None)
        _logger.warning("Connector probe refused by the egress boundary host=%s", parsed.hostname)
        return ProbeResult(None, SignIn.NONE, None, None, refusal, reason)
    _logger.warning("Connector probe failed host=%s reason=%s", parsed.hostname, reason)
    return _refused(reason)
