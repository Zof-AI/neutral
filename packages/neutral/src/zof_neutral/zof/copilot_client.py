"""HTTP client shared by the Zof chat harness and the advisory tool."""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from typing import Any, Final, Literal
from uuid import uuid4

import httpx
from httpx_sse import EventSource

MAX_MESSAGE_CHARS = 8000
MAX_RESPONSE_BYTES = 1024 * 1024
TURN_TIMEOUT_S = 45.0
ADVISORY_NOTICE = "_This is advice from Zof, not a recorded test result._"
GENERIC_NOTICE = "General advice only. This reply has no access to your Zof Console workspace."

COPILOT_AUDIENCE: Final = "zof-copilot"
# Mint a new workspace token this long before the old one expires.
_TOKEN_MARGIN_S: Final = 60.0
_TOKEN_CACHE_LIMIT: Final = 4_096
_MAX_TOKEN_SECONDS: Final = 3_600

_logger = logging.getLogger(__name__)

ErrorKind = Literal["not_configured", "not_bound", "unauthorized", "unavailable"]
_MESSAGES = {
    "not_configured": "Zof isn't set up on this server yet.",
    "not_bound": (
        "This workspace isn't connected to Zof yet. "
        "A workspace admin can connect it in the Zof Console."
    ),
    "unauthorized": (
        "Zof couldn't sign in to the Zof service. "
        "An admin needs to check this server's Zof connection."
    ),
    "unavailable": "Zof is unavailable right now. Try again in a minute.",
}


class ZofCopilotError(Exception):
    def __init__(self, kind: ErrorKind):
        self.kind = kind
        self.user_message = _MESSAGES[kind]
        super().__init__(self.user_message)


@dataclass(frozen=True)
class ZofCopilotSettings:
    url: str = field(repr=False)


_warned_off = False


def load_settings() -> ZofCopilotSettings | None:
    """Copilot's URL, or ``None`` (Zof off) when this server can't mint Copilot tokens."""
    global _warned_off
    from zof_neutral.server.zof_instance_credential import has_instance_credential

    url = os.environ.get("ZOF_COPILOT_URL", "").strip()
    if not url:
        return None
    if not has_instance_credential():
        if not _warned_off:
            _warned_off = True
            _logger.warning(
                "ZOF_COPILOT_URL is set but Zof stays off: Copilot needs this server's Zof "
                "instance credential (ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL)"
            )
        return None
    _warned_off = False
    return ZofCopilotSettings(url)


# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_tokens: dict[tuple[str, int, str], tuple[float, str]] = {}


def clear_token_cache() -> None:
    _tokens.clear()


def _safe_header_value(value: str) -> bool:
    # httpcore can include malformed header values in its own debug logs.
    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()


def _minted(status: int, payload: object) -> tuple[str, int]:
    if status == 404:
        raise ZofCopilotError("not_bound")
    if status in (401, 403):
        raise ZofCopilotError("unauthorized")
    if status != 201 or not isinstance(payload, dict):
        raise ZofCopilotError("unavailable")
    token, expires_in = payload.get("token"), payload.get("expires_in")
    if (
        payload.get("schema_version") != 1
        or payload.get("token_type") != "Bearer"
        or payload.get("audience") != COPILOT_AUDIENCE
        or not isinstance(token, str)
        or not _safe_header_value(token)
        or type(expires_in) is not int
        or not 0 < expires_in <= _MAX_TOKEN_SECONDS
    ):
        raise ZofCopilotError("unavailable")
    return token, expires_in


async def _workspace_token(actor_id: str, *, fresh: bool = False) -> str:
    """A ``zof-copilot`` token for *actor_id* in the current workspace, reused until a minute
    before expiry. It names the person only when they linked their Zof account."""
    from zof_neutral.db.db_models import current_workspace_id
    from zof_neutral.server import zof_repository_binding as binding

    lookup = await binding.lookup_from_env()
    if not isinstance(lookup, binding.ControlPlaneRepositories):
        raise ZofCopilotError("not_configured")
    workspace_id = current_workspace_id()
    key = (lookup.origin, workspace_id, actor_id)
    cached = _tokens.get(key)
    now = time.monotonic()
    if cached is not None and not fresh and cached[0] > now:
        return cached[1]
    body = json.dumps(
        {"audience": COPILOT_AUDIENCE, **binding.neutral_user_field(actor_id)},
        separators=(",", ":"),
    ).encode()
    try:
        async with asyncio.timeout(binding._TIMEOUT_SECONDS):
            status, payload, _ = await lookup.post(
                f"/internal/neutral/workspaces/{workspace_id}/tokens", body
            )
    except (TimeoutError, httpx.HTTPError, binding._TooLarge):
        raise ZofCopilotError("unavailable") from None
    token, expires_in = _minted(status, payload)
    if len(_tokens) >= _TOKEN_CACHE_LIMIT:
        _tokens.clear()
    _tokens[key] = (now + expires_in - _TOKEN_MARGIN_S, token)
    return token


def message_units(text: str) -> int:
    """Count UTF-16 units, matching the service's JavaScript message limit."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def trim_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    if limit < 0:
        raise ValueError("limit must be nonnegative")
    end = min(len(text), limit)
    units = message_units(text[:end])
    if end == len(text) and units <= limit:
        return text
    while True:
        note = f"\n[Trimmed: {len(text) - end} characters left out to fit Zof's limit.]"
        if not end or units + len(note) <= limit:
            return text[:end] + note[:limit]
        end -= 1
        units -= 2 if ord(text[end]) > 0xFFFF else 1


def _endpoint(settings: ZofCopilotSettings, *, stream: bool) -> httpx.URL:
    try:
        url = httpx.URL(settings.url)
    except (httpx.InvalidURL, ValueError):
        raise ZofCopilotError("not_configured") from None
    loopback_http = url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
    if (
        not url.host
        or (url.scheme != "https" and not loopback_http)
        or url.userinfo
        or "?" in str(url)
        or "#" in str(url)
    ):
        raise ZofCopilotError("not_configured")
    suffix = "/api/v1/chat" if stream else "/api/v1/chat/sync"
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/") + suffix.encode("ascii"))


def _untraced_send() -> AbstractContextManager[None]:
    try:
        from opentelemetry.instrumentation.utils import suppress_http_instrumentation
    except ImportError:
        return nullcontext()
    return suppress_http_instrumentation()


async def _bounded_content(response: httpx.Response) -> AsyncGenerator[bytes, None]:
    # Identity transfer bounds decoded bytes before HTTPX or the SSE parser can expand them.
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise ZofCopilotError("unavailable")
    remaining = MAX_RESPONSE_BYTES
    length = response.headers.get("content-length", "")
    if length.isdigit() and int(length) > remaining:
        raise ZofCopilotError("unavailable")
    async for chunk in response.aiter_bytes():
        remaining -= len(chunk)
        if remaining < 0:
            raise ZofCopilotError("unavailable")
        yield chunk


@asynccontextmanager
async def _response(
    settings: ZofCopilotSettings,
    *,
    stream: bool,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> AsyncIterator[httpx.Response]:
    # Copilot takes the company and the caller from the workspace token minted for *actor_id*.
    endpoint = _endpoint(settings, stream=stream)
    body = {
        "conversationId": conversation_id,
        "message": trim_message(message),
        "context": context,
    }
    try:
        async with (
            httpx.AsyncClient(
                timeout=TURN_TIMEOUT_S, trust_env=False, follow_redirects=False
            ) as client,
            AsyncExitStack() as stack,
        ):
            for attempt in range(2):
                # An expired or rotated token is minted again and the turn retried once.
                token = await _workspace_token(actor_id, fresh=attempt > 0)
                headers = {
                    "accept": "text/event-stream" if stream else "application/json",
                    "accept-encoding": "identity",
                    "authorization": f"Bearer {token}",
                    "x-zof-service": "neutral",
                    "x-zof-correlation-id": uuid4().hex,
                }
                with _untraced_send():
                    response = await stack.enter_async_context(
                        client.stream("POST", endpoint, headers=headers, json=body)
                    )
                if response.status_code != 401:
                    break
                await response.aclose()
            if response.status_code == 401:
                raise ZofCopilotError("unauthorized")
            if not response.is_success and response.status_code != 503:
                raise ZofCopilotError("unavailable")
            content = await stack.enter_async_context(aclosing(_bounded_content(response)))
            bounded = httpx.Response(
                response.status_code, headers=response.headers, content=content
            )
            if bounded.status_code == 503:
                await bounded.aread()
                details = bounded.json()
                if isinstance(details, dict) and details.get("code") == "not_configured":
                    raise ZofCopilotError("not_configured")
                raise ZofCopilotError("unavailable")
            yield bounded
    except (httpx.HTTPError, ValueError):
        # Transport and response errors may contain headers or private provider details.
        raise ZofCopilotError("unavailable") from None


async def chat_sync(
    settings: ZofCopilotSettings,
    *,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> str:
    try:
        async with asyncio.timeout(TURN_TIMEOUT_S):
            async with _response(
                settings,
                stream=False,
                conversation_id=conversation_id,
                actor_id=actor_id,
                message=message,
                context=context,
            ) as response:
                await response.aread()
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get("content"), str):
                    return payload["content"]
                raise ZofCopilotError("unavailable")
    except TimeoutError:
        raise ZofCopilotError("unavailable") from None


async def _deltas(response: httpx.Response) -> AsyncGenerator[str, None]:
    async with aclosing(EventSource(response).aiter_sse()) as events:
        async for event in events:
            if event.event == "done":
                return
            if event.event == "error":
                raise ZofCopilotError("unavailable")
            if event.event == "token":
                data = event.json()
                if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                    raise ZofCopilotError("unavailable")
                yield data["text"]
    raise ZofCopilotError("unavailable")  # EOF without Dash's terminal event.


async def stream_chat(
    settings: ZofCopilotSettings,
    *,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> AsyncGenerator[str, None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TURN_TIMEOUT_S

    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout_at(deadline):
                response = await stack.enter_async_context(
                    _response(
                        settings,
                        stream=True,
                        conversation_id=conversation_id,
                        actor_id=actor_id,
                        message=message,
                        context=context,
                    )
                )
            async with aclosing(_deltas(response)) as deltas:
                while True:
                    # Keep the timeout outside the consumer's work on the previous delta.
                    async with asyncio.timeout_at(deadline):
                        if loop.time() >= deadline:
                            raise TimeoutError
                        delta = await anext(deltas, None)
                    if delta is None:
                        return
                    yield delta
    except TimeoutError:
        raise ZofCopilotError("unavailable") from None
