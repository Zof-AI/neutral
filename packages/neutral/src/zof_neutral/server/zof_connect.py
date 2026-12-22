"""Connect a workspace to Zof from Neutral, through an admin's approval in the Zof Console.

A server with no instance credential enrolls first (flow A, PKCE S256): the Control Plane issues
its ``zni_`` credential once, in the complete answer. A server that holds one asks for a connect
intent with it (flow B). Either way only a valid status read afterwards counts as connected, and
every other answer is "couldn't connect".
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal
from urllib.parse import quote, urlsplit

import httpx

from zof_neutral.server import zof_repository_binding, zof_status
from zof_neutral.server.zof_instance_credential import (
    control_plane_bearer,
    enrollment_blocker,
    has_instance_credential,
    save_instance_credential,
)
from zof_neutral.server.zof_repository_binding import (
    _TIMEOUT_SECONDS,
    CONTROL_PLANE_URL_ENV,
    ControlPlaneRepositories,
    _TooLarge,
    _valid_origin,
    bounded_request,
)
from zof_neutral.server.zof_status import configured_console_origin
from zof_neutral.util.env_credentials import INSTANCE_CREDENTIAL

CALLBACK_PATH: Final = "/v1/zof/connect/callback"
# The Control Plane keeps an intent 10 minutes; the verifier never outlives that here.
PENDING_SECONDS: Final = 600.0
_MAX_PENDING: Final = 1_024
_MAX_TEXT: Final = 200
_NONCE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")
_CODE: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_COMPANY: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LOOPBACK: Final = frozenset({"localhost", "127.0.0.1", "::1"})

type Flow = Literal["enroll", "intent", "link"]


class ConnectRefused(Exception):
    """Couldn't connect, with the reason code shown to the admin. Never carries a secret."""

    def __init__(self, code: str, *, status: int = 503, retry_after: float | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = math.ceil(retry_after) if retry_after else None


@dataclass(frozen=True)
class Pending:
    """One admin's open connect, bound to their browser by ``attempt`` (a cookie's sha256)."""

    user: str
    workspace_id: int
    attempt: str
    flow: Flow
    nonce: str
    origin: str
    console_url: str
    deadline: float
    verifier: str | None = field(default=None, repr=False)


# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_pending: dict[tuple[int, str], Pending] = {}


def clear_pending() -> None:
    _pending.clear()


def attempt_digest(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()


def pending_for(user: str, workspace_id: int, cookie: str | None, now: float) -> Pending | None:
    """The open connect of this admin in this browser, or ``None``."""
    found = _pending.get((workspace_id, user))
    if found is None or found.deadline <= now:
        return None
    if not cookie or not secrets.compare_digest(found.attempt, attempt_digest(cookie)):
        return None
    return found


def forget(user: str, workspace_id: int) -> None:
    _pending.pop((workspace_id, user), None)


def _remember(pending: Pending, now: float) -> None:
    if len(_pending) >= _MAX_PENDING:
        for key in [key for key, value in _pending.items() if value.deadline <= now]:
            del _pending[key]
    if len(_pending) >= _MAX_PENDING:
        raise ConnectRefused("too_many_pending", status=429, retry_after=60)
    _pending[(pending.workspace_id, pending.user)] = pending


def pkce_pair() -> tuple[str, str]:
    """A verifier (64 RFC 7636 characters) and its S256 challenge (43 characters)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def return_url(
    public_url: str | None, base_path: str, callback_path: str = CALLBACK_PATH
) -> str | None:
    """Where the Console sends the admin back: https, or http on an exact loopback host only."""
    parts = urlsplit((public_url or "").strip())
    try:
        host = parts.hostname
        parts.port  # noqa: B018 — raises on a malformed port
    except ValueError:
        return None
    if (
        not host
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK))
    ):
        return None
    path = parts.path.rstrip("/")
    if base_path and not path.endswith(base_path):
        path += base_path
    return f"{parts.scheme}://{parts.netloc}{path}{callback_path}"


def _console_url_ok(value: object, console: str) -> bool:
    if not isinstance(value, str) or len(value) > 2_048:
        return False
    parts = urlsplit(value)
    return (
        not parts.username
        and not parts.password
        and f"{parts.scheme}://{parts.netloc}".lower() == console.lower()
    )


def _seconds_left(value: object, now: float) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    left = when.timestamp() - now
    return left if 0 < left <= 3_600 else None


def _refusal(status: int, payload: object, retry_after: float | None) -> ConnectRefused:
    code = payload.get("code") if isinstance(payload, dict) else None
    known = isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) is not None
    if status in (429, 503):
        return ConnectRefused(code if known else "unavailable", retry_after=retry_after)
    if status in (404, 409, 410, 422) and known:
        return ConnectRefused(str(code), status=409)
    return ConnectRefused("unexpected_status")


async def _post(
    url: str,
    bearer: str | None,
    body: dict[str, object],
    transport: httpx.AsyncBaseTransport | None,
) -> tuple[int, object, float | None]:
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            return await bounded_request(
                url, bearer, transport=transport, body=json.dumps(body).encode()
            )
    except (TimeoutError, httpx.TimeoutException):
        raise ConnectRefused("timeout") from None
    except _TooLarge:
        raise ConnectRefused("invalid_answer") from None
    except httpx.HTTPError:
        raise ConnectRefused("unreachable") from None


def _control_plane() -> tuple[str, str]:
    origin = os.environ.get(CONTROL_PLANE_URL_ENV, "").strip().rstrip("/")
    console = configured_console_origin()
    if not origin or not _valid_origin(origin) or console is None:
        raise ConnectRefused("not_configured")
    return origin, console


def _text(value: str) -> str:
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    return cleaned[:_MAX_TEXT] or "Neutral"


async def start(
    *,
    user: str,
    workspace_id: int,
    cookie: str,
    callback: str,
    initiator: str,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> Pending:
    """Ask the Control Plane for an approval page; the verifier stays in this process."""
    origin, console = _control_plane()
    label = _text(urlsplit(callback).netloc)
    workspace_name = "Default workspace" if workspace_id == 0 else f"Workspace {workspace_id}"
    bearer = await control_plane_bearer()
    verifier: str | None = None
    if bearer is not None:
        flow: Flow = "intent"
        url = f"{origin}/internal/neutral/workspaces/{workspace_id}/connect-intents"
        body: dict[str, object] = {
            "workspace_name": workspace_name,
            "initiator": _text(initiator),
            "return_url": callback,
        }
    else:
        if (blocker := enrollment_blocker()) is not None:
            raise ConnectRefused(blocker)
        flow = "enroll"
        verifier, challenge = pkce_pair()
        url = f"{origin}/internal/neutral/enrollments"
        body = {
            "schema_version": 1,
            "label": label,
            "return_url": callback,
            "workspace_id": str(workspace_id),
            "workspace_name": workspace_name,
            "initiator": _text(initiator),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    status, payload, retry_after = await _post(url, bearer, body, transport)
    if status not in (200, 201):
        raise _refusal(status, payload, retry_after)
    now = clock()
    nonce = payload.get("nonce") if isinstance(payload, dict) else None
    console_url = payload.get("console_url") if isinstance(payload, dict) else None
    left = _seconds_left(payload.get("expires_at"), now) if isinstance(payload, dict) else None
    if (
        not isinstance(nonce, str)
        or not _NONCE.fullmatch(nonce)
        or not isinstance(console_url, str)
        or not _console_url_ok(console_url, console)
        or left is None
    ):
        raise ConnectRefused("invalid_answer")
    pending = Pending(
        user=user,
        workspace_id=workspace_id,
        attempt=attempt_digest(cookie),
        flow=flow,
        nonce=nonce,
        origin=origin,
        console_url=console_url,
        deadline=now + min(left, PENDING_SECONDS),
        verifier=verifier,
    )
    _remember(pending, now)
    return pending


def _enrolled_credential(status: int, payload: object, workspace_id: int) -> str | None:
    """The issued credential, ``None`` on a valid replay; raises on anything else."""
    if status not in (200, 201) or not isinstance(payload, dict):
        raise ConnectRefused("invalid_answer")
    workspace = payload.get("workspace")
    if (
        payload.get("schema_version") != 1
        or not isinstance(workspace, dict)
        or workspace.get("workspace_id") != str(workspace_id)
        or not isinstance(workspace.get("company_id"), str)
        or not _COMPANY.fullmatch(workspace["company_id"])
    ):
        raise ConnectRefused("invalid_answer")
    credential = payload.get("credential")
    if credential is None and status == 200:
        return None
    if not isinstance(credential, str) or not INSTANCE_CREDENTIAL.fullmatch(credential):
        raise ConnectRefused("invalid_answer")
    return credential


async def complete(
    pending: Pending,
    code: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> zof_status.ZofStatus:
    """Finish the connect, then read the status; only a connected read is returned."""
    if not _CODE.fullmatch(code):
        raise ConnectRefused("invalid_code", status=409)
    nonce = quote(pending.nonce, safe="")
    if pending.flow == "enroll":
        if pending.verifier is None:
            raise ConnectRefused("invalid_request", status=409)
        status, payload, retry_after = await _post(
            f"{pending.origin}/internal/neutral/enrollments/{nonce}/complete",
            None,
            {"code": code, "code_verifier": pending.verifier},
            transport,
        )
        if status not in (200, 201):
            raise _refusal(status, payload, retry_after)
        credential = _enrolled_credential(status, payload, pending.workspace_id)
        if credential is not None:
            try:
                await save_instance_credential(credential)
            except RuntimeError:
                raise ConnectRefused("credential_store_not_configured") from None
        elif not has_instance_credential():
            # A replay never resends the credential: without a stored copy nothing is connected.
            raise ConnectRefused("credential_not_received", status=409)
    else:
        bearer = await control_plane_bearer()
        if bearer is None:
            raise ConnectRefused("not_configured")
        status, payload, retry_after = await _post(
            f"{pending.origin}/internal/neutral/connect-intents/{nonce}/complete",
            bearer,
            {"code": code},
            transport,
        )
        if status not in (200, 201):
            raise _refusal(status, payload, retry_after)
    zof_status.clear_cache()
    zof_repository_binding.clear_cache()
    bearer = await control_plane_bearer()
    if bearer is None:
        raise ConnectRefused("not_configured")
    lookup = ControlPlaneRepositories(pending.origin, bearer, transport=transport)
    answer, _ = await zof_status.workspace_binding(lookup, pending.workspace_id)
    if answer.state != "connected":
        raise ConnectRefused(answer.reason or answer.state)
    return answer
