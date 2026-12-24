"""A secretless local proxy: harnesses reach model and git upstreams without holding a key.

The real credential stays in this (parent) process. The harness gets a loopback base URL
and a per-session token that works only here; the proxy checks the token, drops every
client credential header and attaches the real one for the named upstream.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import stat
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, Protocol
from urllib.parse import urlsplit

import httpx
import uvicorn
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from zof_neutral.inner.claude_oauth import is_claude_oauth_token, with_oauth_beta
from zof_neutral.model_relay.redact import RedactingFilter

logger = logging.getLogger(__name__)
logger.addFilter(RedactingFilter())

# "anthropic": an API key in x-api-key, or a subscription token as a Bearer with the OAuth beta.
UpstreamAuth = Literal["bearer", "x-api-key", "basic", "anthropic"]

_NAME_RE: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_HEADER_VALUE_RE: Final = re.compile(r"[\x21-\x7e]+\Z")
# Client credentials never pass through; the proxy sets the upstream's own.
_CREDENTIAL_HEADERS: Final = frozenset(
    {"authorization", "x-api-key", "api-key", "proxy-authorization", "cookie"}
)
_HOP_BY_HOP: Final = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)
_UPSTREAM_TIMEOUT: Final = httpx.Timeout(connect=10.0, read=600.0, write=600.0, pool=10.0)


@dataclass(frozen=True)
class Unsigned:
    """A source's answer: send the request with no credential. *refused* is what the caller
    reads if the upstream then wants one."""

    refused: str


class CredentialRefused(Exception):
    """A source's refusal whose message is safe to show to the caller."""


@dataclass(frozen=True)
class Admission:
    """A gate's yes: the credential to send instead of the upstream's own, and an after-hook."""

    secret: str = field(repr=False)
    finish: Callable[[int], None] | None = None


class RequestGate(Protocol):
    """Decides requests ``permits`` refuses, such as a push the server allowed for a while."""

    def head_limit(self, method: str, path: str, query: str) -> int:
        """How many body bytes to read before :meth:`admit`; 0 reads none."""
        ...

    def release_head(self, method: str, path: str, query: str) -> None:
        """A body :meth:`head_limit` allowed was never handed to :meth:`admit`."""
        ...

    async def admit(
        self, method: str, path: str, query: str, headers: Mapping[str, str], head: bytes
    ) -> Admission | None: ...


@dataclass(frozen=True)
class Upstream:
    """One named upstream; ``secret`` is called per request so refreshing sources stay current.

    It may be async, so a source that mints tokens over the network never blocks the proxy loop.
    """

    name: str
    base_url: str
    auth: UpstreamAuth
    secret: Callable[[], str | Awaitable[str | Unsigned]]
    username: str | None = None
    # (method, path after the upstream name, query) -> whether the request may use the key.
    permits: Callable[[str, str, str], bool] | None = None
    # A local unix socket to send requests over, such as a model relay's data socket.
    unix_socket: str | None = None
    # Asked about requests ``permits`` refuses; it may admit one with its own credential.
    gate: RequestGate | None = None

    def __post_init__(self) -> None:
        if _NAME_RE.fullmatch(self.name) is None:
            raise ValueError("upstream name must be lower-case letters, digits and dashes")
        parts = urlsplit(self.base_url)
        if parts.scheme != "https" and not (
            parts.scheme == "http" and (self.unix_socket or _is_loopback(parts.hostname))
        ):
            # A key sent over plain HTTP to a remote host is a leak; only local test upstreams may.
            raise ValueError(f"upstream {self.name!r} must use https")
        if not parts.hostname or parts.query or parts.fragment or parts.username:
            raise ValueError(f"upstream {self.name!r} base_url must be a plain origin and path")
        if self.auth == "basic" and not self.username:
            raise ValueError(f"upstream {self.name!r} uses basic auth and needs a username")


def openai_compatible(name: str, base_url: str, secret: Callable[[], str]) -> Upstream:
    """Any OpenAI-compatible endpoint, including a hosted gateway, with a bearer key."""
    return Upstream(name=name, base_url=base_url, auth="bearer", secret=secret)


def anthropic(
    name: str, secret: Callable[[], str], base_url: str = "https://api.anthropic.com"
) -> Upstream:
    """The Messages API, which takes its key in ``x-api-key``."""
    return Upstream(name=name, base_url=base_url, auth="x-api-key", secret=secret)


def git_https(
    name: str,
    secret: Callable[[], str],
    base_url: str = "https://github.com",
    username: str = "x-access-token",
) -> Upstream:
    """Git smart HTTP with a token as the basic-auth password."""
    return Upstream(name=name, base_url=base_url, auth="basic", secret=secret, username=username)


class CredentialProxyApp:
    """The ASGI app; unknown upstreams, bad tokens and unresolvable secrets are refused."""

    def __init__(
        self,
        upstreams: Iterable[Upstream],
        *,
        session_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        table: dict[str, Upstream] = {}
        for upstream in upstreams:
            if upstream.name in table:
                raise ValueError(f"duplicate upstream name {upstream.name!r}")
            table[upstream.name] = upstream
        if len(session_token) < 32:
            raise ValueError("session token is too short")
        self._upstreams: Mapping[str, Upstream] = table
        self._session_token = session_token.encode()
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._socket_clients: dict[str, httpx.AsyncClient] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        response = await self._handle(Request(scope, receive))
        await response(scope, receive, send)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        clients, self._socket_clients = self._socket_clients, {}
        for client in clients.values():
            await client.aclose()

    def _client_for_requests(self, upstream: Upstream) -> httpx.AsyncClient:
        # An injected transport (tests) serves every upstream.
        if upstream.unix_socket is not None and self._transport is None:
            client = self._socket_clients.get(upstream.unix_socket)
            if client is None:
                client = httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=upstream.unix_socket),
                    timeout=_UPSTREAM_TIMEOUT,
                    follow_redirects=False,
                    trust_env=False,
                )
                self._socket_clients[upstream.unix_socket] = client
            return client
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=_UPSTREAM_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    def _authorized(self, request: Request) -> bool:
        presented = _presented_token(request.headers)
        return presented is not None and hmac.compare_digest(
            presented.encode(), self._session_token
        )

    async def _handle(self, request: Request) -> Response:
        # Token first, so a caller without one learns nothing about the upstream table.
        if not self._authorized(request):
            return _refuse(401, "session_token_invalid")
        # Route and check the raw path and forward that same string, so no decoding step
        # (ours or the upstream's) can turn an accepted path into one that leaves base_url.
        raw_path = request.scope.get("raw_path") or request.url.path.encode()
        name, _, rest = raw_path.decode("latin-1").lstrip("/").partition("/")
        upstream = self._upstreams.get(name)
        if upstream is None:
            return _refuse(404, "unknown_upstream")
        if not _safe_path(rest):
            return _refuse(400, "path_invalid")
        query = request.scope.get("query_string", b"").decode("latin-1")
        admission: Admission | None = None
        content: AsyncIterator[bytes] | None = _body(request) if _has_body(request) else None
        if upstream.permits is not None and not upstream.permits(request.method, rest, query):
            if upstream.gate is None:
                return _refuse(403, "request_not_permitted")
            head = b""
            limit = upstream.gate.head_limit(request.method, rest, query)
            admitting = False
            try:
                if limit > 0:
                    try:
                        head, content = await _read_head(request, limit)
                    except Exception:  # noqa: BLE001 - a dropped or broken body is refused
                        return _refuse(400, "body_unreadable")
                admitting = True
                try:
                    admission = await upstream.gate.admit(
                        request.method, rest, query, request.headers, head
                    )
                except Exception:  # noqa: BLE001 - a gate fault is a refusal, never a crash
                    logger.warning("gate failed for upstream %s", upstream.name)
                    admission = None
            finally:
                if limit > 0 and not admitting:
                    # Admit never saw the body, so the gate's read is given back here.
                    upstream.gate.release_head(request.method, rest, query)
            if admission is None:
                return _refuse(403, "request_not_permitted")
        unsigned: Unsigned | None = None
        real = ""
        try:
            if admission is not None:
                real = admission.secret.strip()
            else:
                value = upstream.secret()
                found = value if isinstance(value, str) else await value
                if isinstance(found, Unsigned):
                    unsigned = found
                else:
                    real = found.strip()
        except CredentialRefused as exc:
            logger.warning("credential refused for upstream %s", upstream.name)
            return _say(503, str(exc))
        except Exception:  # noqa: BLE001 - any source failure must refuse, not crash
            # The source's message may quote what it read, so only the code goes out.
            logger.warning("credential unavailable for upstream %s", upstream.name)
            _finish(admission, 503)
            return _refuse(503, "credential_unavailable", retry_after=True)
        if unsigned is None and _HEADER_VALUE_RE.fullmatch(real) is None:
            _finish(admission, 503)
            return _refuse(503, "credential_unavailable", retry_after=True)

        url = upstream.base_url.rstrip("/") + "/" + rest
        if query:
            url += "?" + query
        headers = [
            (key, value)
            for key, value in request.headers.items()
            if key.lower() not in _CREDENTIAL_HEADERS and key.lower() not in _HOP_BY_HOP
        ]
        if unsigned is None:
            headers = _with_auth(upstream, real, headers)
        client = self._client_for_requests(upstream)
        outbound = client.build_request(
            request.method,
            url,
            headers=headers,
            content=content,
        )
        try:
            upstream_response = await client.send(outbound, stream=True)
        except httpx.HTTPError:
            logger.warning("upstream %s unreachable", upstream.name)
            _finish(admission, 502)
            return _refuse(502, "upstream_unreachable", retry_after=True)
        logger.info("%s %s -> %d", request.method, upstream.name, upstream_response.status_code)
        _finish(admission, upstream_response.status_code)
        if unsigned is not None and upstream_response.status_code in (401, 403, 404):
            await upstream_response.aclose()
            # Never a 401: git would then ask the box's own helpers for a login.
            return _say(403, unsigned.refused)
        return StreamingResponse(
            upstream_response.aiter_raw(),
            status_code=upstream_response.status_code,
            headers={
                key: value
                for key, value in upstream_response.headers.items()
                if key.lower() not in _HOP_BY_HOP and key.lower() != "set-cookie"
            },
            background=BackgroundTask(upstream_response.aclose),
        )


def _safe_path(rest: str) -> bool:
    """No percent-encoding, backslashes or dot segments; model and git paths need none."""
    if not rest.isascii() or "%" in rest or "\\" in rest:
        return False
    return all(segment not in (".", "..") for segment in rest.split("/"))


def _finish(admission: Admission | None, status: int) -> None:
    if admission is not None and admission.finish is not None:
        try:
            admission.finish(status)
        except Exception:  # noqa: BLE001 - an audit hook never changes the answer
            logger.warning("gate finish hook failed")


async def _read_head(request: Request, limit: int) -> tuple[bytes, AsyncIterator[bytes]]:
    """Up to *limit* bytes of the body for a gate, and the whole body to forward after it."""
    stream = request.stream().__aiter__()
    buffered = bytearray()
    ended = False
    while len(buffered) < limit:
        try:
            buffered += await stream.__anext__()
        except StopAsyncIteration:
            ended = True
            break

    async def whole() -> AsyncIterator[bytes]:
        if buffered:
            yield bytes(buffered)
        if not ended:
            async for chunk in stream:
                if chunk:
                    yield chunk

    return bytes(buffered), whole()


def _has_body(request: Request) -> bool:
    length = request.headers.get("content-length")
    return "transfer-encoding" in request.headers or (length is not None and length != "0")


async def _body(request: Request) -> AsyncIterator[bytes]:
    async for chunk in request.stream():
        if chunk:
            yield chunk


def _presented_token(headers: Mapping[str, str]) -> str | None:
    """Accept the session token where each client kind sends its key."""
    api_key = headers.get("x-api-key")
    if api_key:
        return api_key
    authorization = headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer" and value:
        return value.strip()
    if scheme.lower() == "basic" and value:
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            return None
        return decoded.partition(":")[2] or None
    return None


def _with_auth(
    upstream: Upstream, real: str, headers: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    if upstream.auth != "anthropic" or not is_claude_oauth_token(real):
        return [*headers, _auth_header(upstream, real)]
    beta = ",".join(value for key, value in headers if key.lower() == "anthropic-beta")
    kept = [
        (key, value) for key, value in headers if key.lower() not in ("anthropic-beta", "x-app")
    ]
    # Claude Code sends x-app itself on a subscription; a box set up with a key may not.
    return [
        *kept,
        ("authorization", f"Bearer {real}"),
        ("anthropic-beta", with_oauth_beta(beta)),
        ("x-app", "cli"),
    ]


def _auth_header(upstream: Upstream, real: str) -> tuple[str, str]:
    if upstream.auth in ("x-api-key", "anthropic"):
        return ("x-api-key", real)
    if upstream.auth == "basic":
        pair = f"{upstream.username}:{real}".encode()
        return ("authorization", "Basic " + base64.b64encode(pair).decode())
    return ("authorization", f"Bearer {real}")


def _refuse(status: int, code: str, *, retry_after: bool = False) -> Response:
    headers = {"retry-after": "2"} if retry_after else None
    return JSONResponse({"error": {"code": code}}, status_code=status, headers=headers)


def _say(status: int, message: str) -> Response:
    """A plain-text answer, the only kind git repeats to the person ("remote: ...")."""
    return PlainTextResponse(message + "\n", status_code=status)


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_loopback(port: int = 0) -> socket.socket:
    """A TCP socket on 127.0.0.1 only; the session token is the second lock."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


def bind_unix(path: Path) -> socket.socket:
    """A Unix socket in a private 0700 directory of this uid; it is never chmod-ed by path.

    The directory check means no other user can swap the path between our checks and the
    bind, and the umask creates the socket 0600 without a later chmod that could follow a link.
    """
    parent = path.parent
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        raise ValueError("socket directory does not exist") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("socket directory must be a real directory, not a symlink")
    if info.st_uid != os.geteuid():
        raise ValueError("socket directory must be owned by this user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("socket directory must be mode 0700")
    with contextlib.suppress(FileNotFoundError):
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise ValueError("socket path exists and is not a socket")
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(os.fspath(path))
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(old)
    return sock


class LocalCredentialProxy:
    """One proxy per session, served on its own thread; stop() closes the socket."""

    def __init__(
        self,
        upstreams: Iterable[Upstream],
        *,
        sock: socket.socket | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.session_token = secrets.token_urlsafe(32)
        self._app = CredentialProxyApp(
            upstreams, session_token=self.session_token, transport=transport
        )
        self._sock = sock if sock is not None else bind_loopback()
        self._server = uvicorn.Server(
            uvicorn.Config(self._app, log_config=None, access_log=False, lifespan="on")
        )
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._sock.family == socket.AF_UNIX:
            return "http://localhost"
        host, port = self._sock.getsockname()[:2]
        return f"http://{host}:{port}"

    def url_for(self, upstream: str) -> str:
        return f"{self.base_url}/{upstream}"

    def start(self) -> None:
        self._sock.listen(128)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._sock]}, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._sock.close()


@dataclass(frozen=True)
class RoutedProxy:
    """One box's share of a router: its own path prefix, token and upstreams."""

    route: str
    session_token: str = field(repr=False)
    _router: CredentialProxyRouter = field(repr=False, compare=False)

    def stop(self) -> None:
        self._router.remove(self.route)


class CredentialProxyRouter:
    """``/<route>/<upstream>/...`` reaches only that box's proxy app; any other route is a 401."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._lock = threading.Lock()
        self._apps: dict[str, CredentialProxyApp] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def add(self, upstreams: Iterable[Upstream]) -> RoutedProxy:
        token = secrets.token_urlsafe(32)
        route = secrets.token_hex(16)
        app = CredentialProxyApp(upstreams, session_token=token, transport=self._transport)
        with self._lock:
            self._apps[route] = app
        return RoutedProxy(route, token, self)

    def remove(self, route: str) -> None:
        with self._lock:
            app = self._apps.pop(route, None)
            loop = self._loop
        # The app's clients belong to the serving loop, so they are closed there.
        if app is not None and loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(app.aclose(), loop)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        raw_path: bytes = scope.get("raw_path") or scope["path"].encode()
        route, _, rest = raw_path.lstrip(b"/").partition(b"/")
        with self._lock:
            app = self._apps.get(route.decode("latin-1"))
        if app is None:
            # Same answer as a wrong token, so routes cannot be probed.
            await _refuse(401, "session_token_invalid")(scope, receive, send)
            return
        path = scope["path"].lstrip("/").partition("/")[2]
        await app({**scope, "path": "/" + path, "raw_path": b"/" + rest}, receive, send)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                self._loop = asyncio.get_running_loop()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                with self._lock:
                    apps, self._apps = list(self._apps.values()), {}
                for app in apps:
                    await app.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return


class SharedCredentialProxy:
    """Many boxes on one fixed port: a cluster pod reaches the server on a Service port."""

    def __init__(
        self, sock: socket.socket, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._router = CredentialProxyRouter(transport=transport)
        self._sock = sock
        self._server = uvicorn.Server(
            uvicorn.Config(self._router, log_config=None, access_log=False, lifespan="on")
        )
        self._thread: threading.Thread | None = None

    def add(self, upstreams: Iterable[Upstream]) -> RoutedProxy:
        return self._router.add(upstreams)

    @property
    def port(self) -> int:
        return int(self._sock.getsockname()[1])

    def start(self) -> None:
        self._sock.listen(128)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._sock]}, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._sock.close()


__all__ = [
    "Admission",
    "CredentialProxyApp",
    "CredentialProxyRouter",
    "LocalCredentialProxy",
    "RequestGate",
    "RoutedProxy",
    "SharedCredentialProxy",
    "Upstream",
    "anthropic",
    "bind_loopback",
    "bind_unix",
    "git_https",
    "openai_compatible",
]
