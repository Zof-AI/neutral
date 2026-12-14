"""The relay's control and data apps, upstream forwarding, and uvicorn on its own sockets."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import signal
import socket
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from pathlib import Path
from typing import Any, Final, Protocol

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route as StarletteRoute

from zof_neutral.inner.credential_lifecycle import CredentialUnavailableError
from zof_neutral.model_relay.codes import RefusalCode, Refuse, error_body, status_for
from zof_neutral.model_relay.config import (
    RelayConfig,
    RelayConfigError,
    TcpAddress,
    load_relay_config,
)
from zof_neutral.model_relay.core import (
    Forward,
    LocalModels,
    RegisterRequest,
    RelayRequest,
    new_limit_state,
    new_token_table,
    plan_request,
    register_session,
)
from zof_neutral.model_relay.credentials import RelayCredential, build_source
from zof_neutral.model_relay.redact import RedactingFilter

logger = logging.getLogger(__name__)
logger.addFilter(RedactingFilter())

type Scope = MutableMapping[str, Any]  # type: ignore[explicit-any]  # ASGI scopes are untyped
type Message = MutableMapping[str, Any]  # type: ignore[explicit-any]  # ASGI messages are untyped
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]

UPSTREAM_TIMEOUT: Final = httpx.Timeout(600.0, connect=10.0)
DRAIN_TIMEOUT_S: Final = 30.0
CREDENTIAL_RETRY_AFTER_S: Final = 5
# umask during bind so the socket file is never wider than 0660 before the chmod.
_BIND_UMASK: Final = 0o117
_CONTROL_BODY_LIMIT: Final = 64 * 1024
# Bounds what is held to read usage from; past it usage is unknown and the reservation stays.
_USAGE_SCAN_LIMIT: Final = 8 * 1024 * 1024
_NAME_RE: Final = re.compile(r"[\x21-\x7e]{1,256}\Z")
_MAX_REQUESTED_MODELS: Final = 64
# Client headers that may reach the provider; auth, cookies and hop-by-hop headers are dropped.
_FORWARDED_REQUEST_HEADERS: Final = frozenset({"accept", "user-agent", "openai-beta"})
_PRINTABLE_HEADER_RE: Final = re.compile(r"[\x20-\x7e]*\Z")
_RETURNED_RESPONSE_HEADERS: Final = frozenset(
    {"content-type", "retry-after", "x-request-id", "apim-request-id"}
)
_FINAL_RESPONSE_EVENTS: Final = frozenset(
    {"response.completed", "response.incomplete", "response.failed"}
)


class RelayStartError(RuntimeError):
    """The relay cannot bind its sockets; the message names the path, never config content."""


class RelayCredentialSource(Protocol):
    async def start(self) -> None: ...

    async def current(self) -> str: ...

    async def is_ready(self) -> bool: ...

    def invalidate_after_unauthorized(self) -> None: ...

    async def close(self) -> None: ...


def _refusal_response(refusal: Refuse) -> Response:
    headers = {} if refusal.retry_after_s is None else {"Retry-After": str(refusal.retry_after_s)}
    return JSONResponse(
        error_body(refusal.code), status_code=status_for(refusal.code), headers=headers
    )


def _log_request(
    *,
    started: float,
    status: int,
    token_id: str | None = None,
    session_id: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    route: str | None = None,
    usage: int | None = None,
    code: RefusalCode | None = None,
    forward: Forward | None = None,
) -> None:
    if forward is not None:
        token_id, session_id, harness = forward.token_id, forward.session_id, forward.harness
        model, route = forward.model, forward.route.value
    latency_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "relay_request token_id=%s session_id=%s harness=%s model=%s route=%s status=%d "
        "latency_ms=%d usage=%s code=%s",
        token_id or "-",
        session_id or "-",
        harness or "-",
        model or "-",
        route or "-",
        status,
        latency_ms,
        "-" if usage is None else usage,
        "-" if code is None else code.value,
    )


def _valid_name(value: object) -> str | None:
    return value if isinstance(value, str) and _NAME_RE.fullmatch(value) else None


def _usage_total(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if usage is None and payload.get("type") in _FINAL_RESPONSE_EVENTS:
        response = payload.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return None
    return total


class UsageTracker:
    """Reads ``usage`` from an SSE stream or a JSON body as it passes, without holding it back."""

    def __init__(self, *, event_stream: bool) -> None:
        self._event_stream = event_stream
        self._pending = bytearray()
        self._data_lines: list[bytes] = []
        self._overflow = False
        self.total: int | None = None

    def feed(self, chunk: bytes) -> None:
        if self._overflow:
            return
        self._pending.extend(chunk)
        if not self._event_stream:
            self._overflow = len(self._pending) > _USAGE_SCAN_LIMIT
            return
        while (end := self._pending.find(b"\n")) >= 0:
            line = bytes(self._pending[:end]).rstrip(b"\r")
            del self._pending[: end + 1]
            self._line(line)
        if len(self._pending) > _USAGE_SCAN_LIMIT:
            self._overflow = True

    def _line(self, line: bytes) -> None:
        if not line:
            data = b"\n".join(self._data_lines)
            self._data_lines = []
            if data and data != b"[DONE]":
                self._record(data)
        elif line.startswith(b"data:"):
            self._data_lines.append(line[5:].removeprefix(b" "))

    def _record(self, data: bytes) -> None:
        try:
            total = _usage_total(json.loads(data))
        except (ValueError, RecursionError):
            return
        if total is not None:
            self.total = total

    def finish(self) -> int | None:
        if self._overflow:
            return None
        if not self._event_stream and self._pending:
            self._record(bytes(self._pending))
        return self.total


def _sse_error(code: RefusalCode) -> bytes:
    body = error_body(code)
    payload = {"type": "error", "code": code.value, "message": body["error"]["message"], **body}
    return b"event: error\ndata: " + json.dumps(payload).encode() + b"\n\n"


async def _read_body(receive: Receive, limit: int) -> bytes | None:
    """Reads at most ``limit`` bytes (a longer body comes back cut, which the caller refuses).

    ``None`` means the client left before the body was complete, so nothing may be planned.
    """
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        body.extend(message.get("body", b""))
        if len(body) >= limit or not message.get("more_body", False):
            break
    return bytes(body[:limit])


async def _wait_for_disconnect(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class ModelRelay:
    """One relay process: a token table, limits, the credential and the upstream client."""

    def __init__(
        self,
        config: RelayConfig,
        credential: RelayCredentialSource,
        *,
        clock: Callable[[], float] = time.time,
        random_bytes: Callable[[int], bytes] = os.urandom,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        drain_timeout_s: float = DRAIN_TIMEOUT_S,
    ) -> None:
        self.config = config
        self.core = config.core_config()
        self.table = new_token_table(config.limits)
        self.limits = new_limit_state(config.limits)
        self._credential = credential
        self._clock = clock
        self._random_bytes = random_bytes
        self._upstream_transport = upstream_transport
        self._drain_timeout_s = drain_timeout_s
        self._client: httpx.AsyncClient | None = None
        self._servers: list[uvicorn.Server] = []
        self._stop_requested = False
        self._started = asyncio.Event()
        self.control_app = self._build_control_app()

    # Control app: health, register, revoke.

    def _build_control_app(self) -> Starlette:
        async def not_found(_request: Request, _exc: Exception) -> Response:
            _log_request(started=time.monotonic(), status=404, code=RefusalCode.ROUTE_NOT_ALLOWED)
            return _refusal_response(Refuse(RefusalCode.ROUTE_NOT_ALLOWED))

        return Starlette(
            routes=[
                StarletteRoute("/health", self._health, methods=["GET"]),
                StarletteRoute("/sessions", self._register, methods=["POST"]),
                StarletteRoute("/sessions/{session_id}", self._revoke, methods=["DELETE"]),
            ],
            exception_handlers={404: not_found, 405: not_found, HTTPException: not_found},
        )

    async def _health(self, _request: Request) -> Response:
        try:
            ready = await self._credential.is_ready()
        except Exception as error:  # noqa: BLE001 - health must answer, never 500
            logger.warning("relay health check failed: %s", type(error).__name__)
            ready = False
        return JSONResponse({"ok": ready, "credential": "ready" if ready else "unavailable"})

    async def _register(self, request: Request) -> Response:
        started = time.monotonic()
        body = await _read_body(request.receive, _CONTROL_BODY_LIMIT + 1)
        registration = None if body is None else self._parse_registration(body)
        if registration is None:
            refusal = Refuse(RefusalCode.BODY_INVALID)
            _log_request(started=started, status=400, route="/sessions", code=refusal.code)
            return _refusal_response(refusal)
        now = self._clock()
        issued = register_session(registration, self.table, self.core, now, self._random_bytes)
        if isinstance(issued, Refuse):
            _log_request(
                started=started,
                status=status_for(issued.code),
                session_id=registration.session_id,
                harness=registration.harness,
                route="/sessions",
                code=issued.code,
            )
            return _refusal_response(issued)
        entry = issued.entry
        aliases = {alias for alias, target in self.core.aliases.items() if target in entry.models}
        limits = self.config.limits
        _log_request(
            started=started,
            status=200,
            token_id=entry.token_id,
            session_id=entry.session_id,
            harness=entry.harness,
            route="/sessions",
        )
        return JSONResponse(
            {
                "token": issued.token,
                "models": sorted(entry.models | aliases),
                "expires_at": int(entry.expires_at(limits.token_idle_s, limits.token_hard_max_s)),
            }
        )

    @staticmethod
    def _parse_registration(body: bytes) -> RegisterRequest | None:
        if len(body) > _CONTROL_BODY_LIMIT:
            return None
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict) or set(payload) != {"session_id", "harness", "models"}:
            return None
        session_id = _valid_name(payload["session_id"])
        harness = _valid_name(payload["harness"])
        models = payload["models"]
        if (
            session_id is None
            or harness is None
            or not isinstance(models, list)
            or not 0 < len(models) <= _MAX_REQUESTED_MODELS
            or not all(_valid_name(model) for model in models)
        ):
            return None
        return RegisterRequest(session_id, harness, tuple(models))

    async def _revoke(self, request: Request) -> Response:
        started = time.monotonic()
        session_id = _valid_name(request.path_params.get("session_id"))
        if session_id is None:
            refusal = Refuse(RefusalCode.BODY_INVALID)
            _log_request(started=started, status=400, route="/sessions", code=refusal.code)
            return _refusal_response(refusal)
        # Revoking an unknown or already revoked session is fine: the caller's goal is met.
        revoked = self.table.revoke_session(session_id)
        _log_request(started=started, status=200, session_id=session_id, route="/sessions")
        return JSONResponse({"revoked": revoked})

    # Data app: model calls.

    async def data_app(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        started = time.monotonic()
        response_start: Message | None = None

        async def tracked_send(message: Message) -> None:
            nonlocal response_start
            if message["type"] == "http.response.start":
                response_start = message
            await send(message)

        try:
            await self._handle_data(scope, receive, tracked_send, started)
        except Exception as error:  # noqa: BLE001 - a caller gets a coded answer, never a 500
            code = RefusalCode.UPSTREAM_UNAVAILABLE
            logger.error(
                "relay request failed: code=%s error=%s", code.value, type(error).__name__
            )
            if response_start is None:
                _log_request(started=started, status=status_for(code), code=code)
                await _refusal_response(Refuse(code))(scope, receive, send)
                return
            content_type = dict(response_start.get("headers", [])).get(b"content-type", b"")
            tail = _sse_error(code) if content_type.startswith(b"text/event-stream") else b""
            await send({"type": "http.response.body", "body": tail, "more_body": False})

    async def _handle_data(
        self, scope: Scope, receive: Receive, send: Send, started: float
    ) -> None:
        headers = tuple(
            (key.decode("latin-1"), value.decode("latin-1")) for key, value in scope["headers"]
        )
        body = await _read_body(receive, self.config.limits.max_body_bytes + 1)
        if body is None:
            # Nobody is left to answer; planning a cut body could forward the wrong request.
            _log_request(started=started, status=400, code=RefusalCode.BODY_INVALID)
            return
        request = RelayRequest(
            method=scope["method"], path=scope["path"], headers=headers, body=body
        )
        plan = plan_request(request, self.table, self.limits, self.core, self._clock())
        if isinstance(plan, Refuse):
            _log_request(started=started, status=status_for(plan.code), code=plan.code)
            await _refusal_response(plan)(scope, receive, send)
        elif isinstance(plan, LocalModels):
            _log_request(
                started=started,
                status=200,
                token_id=plan.token_id,
                session_id=plan.session_id,
                route="/v1/models",
            )
            listing = [
                {"id": model, "object": "model", "created": 0, "owned_by": "zof-relay"}
                for model in plan.model_ids
            ]
            await JSONResponse({"object": "list", "data": listing})(scope, receive, send)
        else:
            await self._forward(plan, headers, started, scope, receive, send)

    def _upstream_headers(
        self, client_headers: tuple[tuple[str, str], ...], credential: str
    ) -> dict[str, str]:
        headers = {
            name: value
            for name, value in ((key.lower(), value) for key, value in client_headers)
            # Non-ASCII values (h11 allows obs-text) would make httpx raise, so they are dropped.
            if name in _FORWARDED_REQUEST_HEADERS and _PRINTABLE_HEADER_RE.fullmatch(value)
        }
        headers["content-type"] = "application/json"
        # Identity keeps raw bytes equal to what the client gets: nothing is decoded or buffered.
        headers["accept-encoding"] = "identity"
        if self.config.upstream.auth == "bearer":
            headers["authorization"] = f"Bearer {credential}"
        else:
            headers["api-key"] = credential
        return headers

    async def _open_upstream(
        self, plan: Forward, client_headers: tuple[tuple[str, str], ...]
    ) -> httpx.Response | Refuse:
        """Opens the upstream response; on 401/403 before any byte, refreshes once and retries."""
        assert self._client is not None
        url = self.config.upstream.base_url + plan.route.value.removeprefix("/v1")
        for attempt in range(2):
            try:
                credential = await self._credential.current()
            except CredentialUnavailableError:
                return Refuse(RefusalCode.CREDENTIAL_UNAVAILABLE, CREDENTIAL_RETRY_AFTER_S)
            upstream_request = self._client.build_request(
                "POST",
                url,
                headers=self._upstream_headers(client_headers, credential),
                content=plan.body,
            )
            response = await self._client.send(upstream_request, stream=True)
            if response.status_code not in (401, 403):
                return response
            await response.aclose()
            self._credential.invalidate_after_unauthorized()
            if attempt == 1:
                break
        return Refuse(RefusalCode.UPSTREAM_AUTH_FAILED)

    async def _forward(
        self,
        plan: Forward,
        client_headers: tuple[tuple[str, str], ...],
        started: float,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        try:
            try:
                opened = await self._open_upstream(plan, client_headers)
            except httpx.HTTPError as error:
                # A refused connection reached no provider; anything later may have used tokens.
                nothing_sent = isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)
                opened = Refuse(RefusalCode.UPSTREAM_UNAVAILABLE)
                self.limits.settle(plan.reservation, 0 if nothing_sent else None, self._clock())
            else:
                if isinstance(opened, Refuse):
                    self.limits.settle(plan.reservation, 0, self._clock())
            if isinstance(opened, Refuse):
                _log_request(
                    started=started, status=status_for(opened.code), code=opened.code, forward=plan
                )
                await _refusal_response(opened)(scope, receive, send)
                return
            usage = await self._stream_back(opened, receive, send)
            if usage is None and 400 <= opened.status_code < 500:
                # The provider rejected the request before generating anything.
                usage = 0
            self.limits.settle(plan.reservation, usage, self._clock())
            _log_request(started=started, status=opened.status_code, usage=usage, forward=plan)
        finally:
            # Settling is idempotent; this keeps the full reservation if we were cancelled.
            self.limits.settle(plan.reservation, None, self._clock())

    async def _stream_back(
        self, response: httpx.Response, receive: Receive, send: Send
    ) -> int | None:
        """Streams the provider's answer as it arrives; returns usage, or ``None`` when unknown."""
        content_type = response.headers.get("content-type", "")
        tracker = UsageTracker(event_stream=content_type.startswith("text/event-stream"))
        headers = [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in response.headers.items()
            if name.lower() in _RETURNED_RESPONSE_HEADERS
            or name.lower().startswith("x-ratelimit-")
        ]
        reset = False

        async def pump() -> None:
            nonlocal reset
            await send(
                {"type": "http.response.start", "status": response.status_code, "headers": headers}
            )
            try:
                async for chunk in response.aiter_raw():
                    tracker.feed(chunk)
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            except httpx.HTTPError:
                reset = True
                if content_type.startswith("text/event-stream"):
                    error = _sse_error(RefusalCode.UPSTREAM_UNAVAILABLE)
                    await send({"type": "http.response.body", "body": error, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        pump_task = asyncio.create_task(pump())
        watch_task = asyncio.create_task(_wait_for_disconnect(receive))
        try:
            await asyncio.wait({pump_task, watch_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                for task in (pump_task, watch_task):
                    if not task.done():
                        task.cancel()
                with contextlib.suppress(asyncio.CancelledError, OSError, httpx.HTTPError):
                    await watch_task
                with contextlib.suppress(asyncio.CancelledError, OSError, httpx.HTTPError):
                    await pump_task
            finally:
                # Closing an unfinished response drops the connection, so the provider stops too.
                await response.aclose()
        completed = (
            pump_task.done() and not pump_task.cancelled() and pump_task.exception() is None
        )
        if not completed or reset:
            return tracker.total
        return tracker.finish()

    # Lifecycle.

    async def wait_started(self) -> None:
        await self._started.wait()

    def request_stop(self) -> None:
        """Stops accepting connections; uvicorn then drains open streams up to the timeout."""
        self._stop_requested = True
        for server in self._servers:
            server.should_exit = True

    def _uvicorn_config(self, app: Callable[..., Awaitable[None]]) -> uvicorn.Config:
        return uvicorn.Config(
            app,
            interface="asgi3",
            lifespan="off",
            log_config=None,
            access_log=False,
            http="h11",
            ws="none",
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=int(self._drain_timeout_s) or 1,
        )

    async def serve(self, *, install_signal_handlers: bool = False) -> None:
        """Binds the sockets, serves until stopped, then drains and unlinks them."""
        await self._credential.start()
        sockets_config = self.config.sockets
        bound: list[tuple[socket.socket, Callable[..., Awaitable[None]], Path | None]] = []
        try:
            bound.append(
                (
                    bind_unix_socket(sockets_config.control, sockets_config.mode),
                    self.control_app,
                    sockets_config.control,
                )
            )
            bound.append(
                (
                    bind_unix_socket(sockets_config.data, sockets_config.mode),
                    self.data_app,
                    sockets_config.data,
                )
            )
            if sockets_config.data_tcp is not None:
                bound.append((bind_tcp_socket(sockets_config.data_tcp), self.data_app, None))
        except BaseException:
            for sock, _, path in bound:
                sock.close()
                if path is not None:
                    _unlink_socket(path)
            await self._credential.close()
            raise
        self._client = httpx.AsyncClient(
            timeout=UPSTREAM_TIMEOUT,
            trust_env=False,
            follow_redirects=False,
            transport=self._upstream_transport,
        )
        self._servers = [_RelayServer(self._uvicorn_config(app)) for _, app, _ in bound]
        if self._stop_requested:
            self.request_stop()
        loop = asyncio.get_running_loop()
        handled: list[signal.Signals] = []
        if install_signal_handlers:
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(signum, self.request_stop)
                handled.append(signum)
        tasks = [
            asyncio.create_task(server.serve(sockets=[sock]))
            for server, (sock, _, _) in zip(self._servers, bound, strict=True)
        ]
        try:
            while not all(server.started for server in self._servers):
                if any(task.done() for task in tasks):
                    break
                await asyncio.sleep(0.01)
            self._started.set()
            await asyncio.gather(*tasks)
        finally:
            for signum in handled:
                loop.remove_signal_handler(signum)
            self.request_stop()
            for task in tasks:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for sock, _, path in bound:
                sock.close()
                if path is not None:
                    _unlink_socket(path)
            await self._client.aclose()
            await self._credential.close()


class _RelayServer(uvicorn.Server):
    """uvicorn without its own signal handlers; the relay stops every server together."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _unlink_socket(path: Path) -> None:
    with contextlib.suppress(OSError):
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            path.unlink()


def _remove_stale_socket(path: Path) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError:
        raise RelayStartError(f"cannot inspect socket path {path}") from None
    if not stat.S_ISSOCK(mode):
        raise RelayStartError(f"{path} exists and is not a socket; remove it by hand")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(os.fspath(path))
    except OSError as error:
        if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
            raise RelayStartError(f"cannot check socket {path}") from None
    else:
        raise RelayStartError(f"another process is serving {path}")
    finally:
        probe.close()
    path.unlink(missing_ok=True)


def bind_unix_socket(path: Path, mode: int) -> socket.socket:
    """Binds under a narrow umask, then sets the configured mode, so it is never wider first."""
    _remove_stale_socket(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        previous = os.umask(_BIND_UMASK)
        try:
            sock.bind(os.fspath(path))
        finally:
            os.umask(previous)
        os.chmod(path, mode)
    except OSError:
        sock.close()
        raise RelayStartError(f"cannot bind socket {path}") from None
    return sock


def bind_tcp_socket(address: TcpAddress) -> socket.socket:
    family = socket.AF_INET6 if ":" in address.host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((address.host, address.port))
    except OSError:
        sock.close()
        raise RelayStartError(f"cannot bind {address.host}:{address.port}") from None
    return sock


def _configure_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            stream=sys.stderr,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    for handler in root.handlers:
        if not any(isinstance(item, RedactingFilter) for item in handler.filters):
            handler.addFilter(RedactingFilter())


def run_relay_from_path(config_path: Path) -> int:
    """Entry for ``python -m zof_neutral.model_relay`` and ``zof-neutral model-relay``."""
    _configure_logging()
    try:
        config = load_relay_config(config_path)
    except RelayConfigError as error:
        logger.error("relay not started: %s", error)
        return 2
    relay = ModelRelay(config, RelayCredential(build_source(config.credential)))
    try:
        asyncio.run(relay.serve(install_signal_handlers=True))
    except RelayStartError as error:
        logger.error("relay not started: %s", error)
        return 1
    return 0
