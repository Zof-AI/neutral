"""The live view of a Zof test run, relayed from the Zof Console for one signed-in person.

Mints a ``zof-console-mcp`` workspace token naming the person, then forwards the lease, one
frame at a time and the end to the console's ``/api/neutral/v1/runs/{run}/live`` routes. The
token never reaches the browser. Frames are passed through and never written anywhere.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Final

import httpx

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.server.zof_repository_binding import (
    _TIMEOUT_SECONDS,
    ControlPlaneRepositories,
    RepositoryLookup,
    lookup_from_env,
)
from zof_neutral.server.zof_status import configured_console_origin, workspace_binding
from zof_neutral.zof.copilot_client import _untraced_send

_AUDIENCE: Final = "zof-console-mcp"
_RUN_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ETAG: Final = re.compile(r'"\d{1,18}"')
_MAX_FRAME: Final = 2 * 1024 * 1024
_MAX_JSON: Final = 16_384
_WIDTHS: Final = frozenset({640, 960, 1280})
# A token is dropped this long before it expires, so a frame request never carries a dying one.
_TOKEN_MARGIN_SECONDS: Final = 60.0
_TOKEN_CACHE_LIMIT: Final = 4_096
# Only these console answers pass through; anything else is "paused", never a frame.
_KNOWN_ERRORS: Final = frozenset({
    "live_off", "live_starting", "live_paused", "live_hidden", "live_unsteady", "live_busy",
    "lease_required", "session_ended", "not_found", "forbidden", "link_zof_account",
    "bad_request", "rate_limited",
})  # fmt: skip
_RELINK: Final = "Zof needs a fresher sign-in for your company. Link your Zof account again."
_NOT_A_MEMBER: Final = (
    "Your Zof account isn't an active member of this company. Ask your Zof admin."
)
# Why the console says a linked person isn't an active member, and what they can do about it.
_MEMBER_WORDS: Final[dict[str, str]] = {
    "link_too_old": _RELINK,
    "two_factor_required": (
        "Your company requires two-step sign-in. Turn it on in Zof, then try again."
    ),
    "ip_allowlist": "Your company only allows Zof from approved networks. Ask your Zof admin.",
    "suspended": _NOT_A_MEMBER,
    "no_membership": _NOT_A_MEMBER,
}
_logger = logging.getLogger(__name__)
_PASS_HEADERS: Final = (
    "etag", "x-zof-frame-seq", "x-zof-step-index", "x-zof-captured-at", "x-zof-live-source",
    "x-zof-live-fps", "x-zof-cursor", "x-zof-action",
)  # fmt: skip


@dataclass(frozen=True)
class LiveAnswer:
    """What the browser gets: a status, the safe headers, and JSON or a JPEG."""

    status: int
    body: bytes = b""
    media_type: str | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _error(status: int, code: str, message: str, retry_after: int | None = None) -> LiveAnswer:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    body = json.dumps({"error": code, "message": message}, separators=(",", ":")).encode()
    return LiveAnswer(status, body, "application/json", headers)


def not_member(
    payload: dict[str, object], logger: logging.Logger
) -> tuple[str | None, str | None]:
    """The console's ``actor_not_member`` reason and its words; ``(None, None)`` when unknown."""
    reason = payload.get("reason")
    known = reason if isinstance(reason, str) and reason in _MEMBER_WORDS else None
    logger.info("Zof console answered actor_not_member, reason=%s", known or "unknown")
    return known, _MEMBER_WORDS[known] if known else None


def _paused() -> LiveAnswer:
    return _error(503, "live_paused", "Live view paused, reconnecting.", 2)


NOT_CONNECTED: Final = _error(404, "live_off", "This workspace isn't connected to Zof.")
NOT_LINKED: Final = _error(403, "link_zof_account", "Link your Zof account to watch this run.")


class _NotLinked(Exception):
    """The Control Plane answered and the person has no active link to a Zof account."""


# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace and the person
_tokens: dict[tuple[str, int, str], tuple[float, str]] = {}


def clear_cache() -> None:
    _tokens.clear()


def valid_run_id(run_id: str) -> bool:
    return _RUN_ID.fullmatch(run_id) is not None


async def _mint(lookup: ControlPlaneRepositories, workspace_id: int, user_id: str) -> str | None:
    """A console token naming *user_id*; ``None`` when minting failed for now (retry later).

    :raises _NotLinked: only when the Control Plane says the person has no active link.
    """
    key = (lookup.origin, workspace_id, user_id)
    now = time.monotonic()
    cached = _tokens.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]
    body = json.dumps(
        {"audience": _AUDIENCE, "neutral_user_id": user_id}, separators=(",", ":")
    ).encode()
    async with asyncio.timeout(_TIMEOUT_SECONDS):
        status, payload, _ = await lookup.post(
            f"/internal/neutral/workspaces/{workspace_id}/tokens", body
        )
    if status != 201 or not isinstance(payload, dict):
        return None
    token, expires_in = payload.get("token"), payload.get("expires_in")
    if (
        payload.get("schema_version") != 1
        or payload.get("token_type") != "Bearer"
        or payload.get("audience") != _AUDIENCE
    ):
        return None
    if payload.get("actor_status") == "not_linked":
        raise _NotLinked
    if (
        payload.get("actor_status") != "linked"
        or not isinstance(token, str)
        or not token
        or type(expires_in) is not int
        or expires_in <= _TOKEN_MARGIN_SECONDS
    ):
        return None
    if len(_tokens) >= _TOKEN_CACHE_LIMIT:
        _tokens.clear()
    _tokens[key] = (now + expires_in - _TOKEN_MARGIN_SECONDS, token)
    return token


def _forget(lookup: ControlPlaneRepositories, workspace_id: int, user_id: str) -> None:
    _tokens.pop((lookup.origin, workspace_id, user_id), None)


async def _read_capped(response: httpx.Response, limit: int) -> bytes | None:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) > limit:
            return None
    return bytes(data)


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("retry-after", "")
    return int(raw) if raw.isdigit() and 0 < int(raw) <= 60 else None


def _console_error(status: int, raw: bytes | None, retry_after: int | None) -> LiveAnswer:
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = None
    code = payload.get("error") if isinstance(payload, dict) else None
    message = payload.get("message") if isinstance(payload, dict) else None
    if code == "link_required":
        return NOT_LINKED
    if code == "actor_not_member" and isinstance(payload, dict):
        reason, words = not_member(payload, _logger)
        if reason is None or words is None:
            return _error(403, "forbidden", "You can't watch this run.")
        body = {
            "error": "link_zof_account" if reason == "link_too_old" else "forbidden",
            "message": words,
            "reason": reason,
        }
        return LiveAnswer(
            403, json.dumps(body, separators=(",", ":")).encode(), "application/json"
        )
    if code not in _KNOWN_ERRORS or not isinstance(message, str) or len(message) > 200:
        return _paused()
    return _error(status, str(code), message, retry_after)


async def _answer(response: httpx.Response, *, frame: bool) -> LiveAnswer:
    status = response.status_code
    headers = {name: response.headers[name] for name in _PASS_HEADERS if name in response.headers}
    if "etag" in headers and not _ETAG.fullmatch(headers["etag"]):
        return _paused()
    if frame and status == 304:
        return LiveAnswer(304, headers=headers) if "etag" in headers else _paused()
    if frame and status == 200:
        kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
        jpeg = await _read_capped(response, _MAX_FRAME) if kind == "image/jpeg" else None
        # A JPEG starts with FF D8; anything else is not a frame, whatever its header says.
        if jpeg is None or not jpeg.startswith(b"\xff\xd8") or "etag" not in headers:
            return _paused()
        return LiveAnswer(200, jpeg, "image/jpeg", headers)
    if status == 204 and not frame:
        return LiveAnswer(204)
    raw = await _read_capped(response, _MAX_JSON)
    if status == 200 and not frame:
        return _lease(raw)
    return _console_error(status, raw, _retry_after(response))


def _lease(raw: bytes | None) -> LiveAnswer:
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        return _paused()
    if not isinstance(payload, dict):
        return _paused()
    renew, fps, viewport = payload.get("renewEveryS"), payload.get("fps"), payload.get("viewport")
    if (
        type(renew) is not int
        or not 0 < renew <= 60
        or type(fps) not in (int, float)
        or not 0 < fps <= 10
        or not isinstance(viewport, dict)
        or type(viewport.get("width")) is not int
        or type(viewport.get("height")) is not int
    ):
        return _paused()
    lease = {
        "renewEveryS": renew,
        "fps": fps,
        "viewport": {"width": viewport["width"], "height": viewport["height"]},
    }
    return LiveAnswer(200, json.dumps(lease).encode(), "application/json")


async def relay(
    method: str,
    run_id: str,
    user_id: str,
    *,
    width: int | None = None,
    if_none_match: str | None = None,
    lookup: RepositoryLookup | None = None,
) -> LiveAnswer:
    """One live view call for *user_id*: ``PUT`` lease, ``GET`` frame or ``DELETE`` end."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    if not isinstance(lookup, ControlPlaneRepositories):
        return NOT_CONNECTED
    workspace_id = current_workspace_id()
    console = configured_console_origin()
    try:
        status, company_id = await workspace_binding(lookup, workspace_id)
        if not status.connected or company_id is None or console is None:
            return NOT_CONNECTED
        token = await _mint(lookup, workspace_id, user_id)
    except _NotLinked:
        return NOT_LINKED
    except (TimeoutError, httpx.HTTPError):
        return _paused()
    if token is None:
        return _paused()
    frame = method == "GET"
    url = f"{console}/api/neutral/v1/runs/{run_id}/live" + ("/frame" if frame else "")
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    body: bytes | None = None
    if frame:
        headers["Accept"] = "image/jpeg"
        if if_none_match is not None and _ETAG.fullmatch(if_none_match):
            headers["If-None-Match"] = if_none_match
    elif method == "PUT":
        headers["Content-Type"] = "application/json"
        body = json.dumps({"width": width} if width in _WIDTHS else {}).encode()
    try:
        with _untraced_send():
            async with (
                asyncio.timeout(_TIMEOUT_SECONDS),
                httpx.AsyncClient(
                    transport=lookup.transport, trust_env=False, follow_redirects=False
                ) as client,
                client.stream(method, url, headers=headers, content=body) as response,
            ):
                if response.status_code == 401:
                    _forget(lookup, workspace_id, user_id)
                    return _paused()
                answer = await _answer(response, frame=frame)
    except (TimeoutError, httpx.HTTPError):
        return _paused()
    if answer.status == 403:
        # A relink or a membership change mints a different token, so drop the cached one.
        _forget(lookup, workspace_id, user_id)
    return answer
