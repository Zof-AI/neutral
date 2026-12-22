"""Whether this workspace is connected to a Zof company, for the home "Tests" section.

Reads ``GET /internal/neutral/workspaces/{workspace}`` on the Control Plane with the same
client and credential as the repository check. Only a valid 200 is ``connected``; only
404 ``workspace_not_bound``, or a server set up for Zof with no credential yet, is
``not_connected``. A timeout, 429, 5xx, an unexpected status
or a bad body is ``couldnt_check``: Zof's state is unknown, never shown as not connected.
``connected`` stays ``True`` only for ``state == "connected"``, for callers that predate
``state``.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from typing import Final, Literal

import httpx
from pydantic import BaseModel

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.server.zof_console_connection import console_origin
from zof_neutral.server.zof_instance_credential import enrollment_blocker
from zof_neutral.server.zof_repository_binding import (
    _COULDNT_CHECK_STATUS,
    _TIMEOUT_SECONDS,
    CONTROL_PLANE_URL_ENV,
    ControlPlaneRepositories,
    RepositoryLookup,
    _TooLarge,
    _valid_origin,
    lookup_from_env,
)

_CACHE_SECONDS: Final = 30.0
_CACHE_LIMIT: Final = 4_096
_MAX_COMPANY_NAME: Final = 200

type ZofState = Literal[
    "not_configured", "not_connected", "connected", "revoked", "expired", "couldnt_check"
]

# Explicit Control Plane refusals that end a connection. A bare 401 stays couldn't check:
# the Control Plane answers the same for an unknown and a revoked credential.
_ENDED_CODES: Final[dict[str, ZofState]] = {
    "credential_revoked": "revoked",
    "credential_expired": "expired",
}


class ZofStatus(BaseModel):
    connected: bool
    state: ZofState
    company_name: str | None = None
    console_origin: str | None = None
    reason: str | None = None
    # Seconds the Control Plane asked us to wait (Retry-After), only with ``couldnt_check``.
    retry_after: int | None = None
    # Seconds until Retry asks the Control Plane again, only with ``couldnt_check``: what is
    # left of its Retry-After, else of the 30 s this answer is reused.
    retry_in: int | None = None


def _couldnt_check(reason: str, retry_after: float | None = None) -> ZofStatus:
    return ZofStatus(
        connected=False,
        state="couldnt_check",
        reason=reason,
        retry_after=math.ceil(retry_after) if retry_after else None,
    )


def configured_console_origin() -> str | None:
    value = os.environ.get("ZOF_CONSOLE_ORIGIN", "").strip()
    if not value:
        return None
    try:
        return console_origin(value)
    except (ValueError, httpx.InvalidURL):
        return None


def parse_status(
    status: int, payload: object, workspace_id: int, *, retry_after: float | None = None
) -> ZofStatus:
    code = payload.get("code") if isinstance(payload, dict) else None
    if status == 404 and code == "workspace_not_bound":
        return ZofStatus(connected=False, state="not_connected", reason="workspace_not_bound")
    if status in (401, 403, 404, 410) and isinstance(code, str) and code in _ENDED_CODES:
        return ZofStatus(connected=False, state=_ENDED_CODES[code], reason=code)
    if status in (429, 503):
        return _couldnt_check(_COULDNT_CHECK_STATUS[status], retry_after)
    if status in _COULDNT_CHECK_STATUS:
        return _couldnt_check(_COULDNT_CHECK_STATUS[status])
    if status != 200:
        return _couldnt_check("unexpected_status")
    name = payload.get("company_name") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version", 1) != 1
        or payload.get("workspace_id") != str(workspace_id)
        or not isinstance(payload.get("company_id"), str)
        or (name is not None and not isinstance(name, str))
    ):
        return _couldnt_check("invalid_answer")
    name = name.strip()[:_MAX_COMPANY_NAME] if name else None
    return ZofStatus(
        connected=True,
        state="connected",
        company_name=name or None,
        console_origin=configured_console_origin(),
    )


async def _read(
    lookup: ControlPlaneRepositories, workspace_id: int
) -> tuple[ZofStatus, str | None]:
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            status, payload, retry_after = await lookup.get(
                f"/internal/neutral/workspaces/{workspace_id}"
            )
    except (TimeoutError, httpx.TimeoutException):
        return _couldnt_check("timeout"), None
    except _TooLarge:
        return _couldnt_check("invalid_answer"), None
    except httpx.HTTPError:
        return _couldnt_check("unreachable"), None
    answer = parse_status(status, payload, workspace_id, retry_after=retry_after)
    company = payload.get("company_id") if answer.connected and isinstance(payload, dict) else None
    return answer, company if isinstance(company, str) else None


# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_cache: dict[tuple[str, int], tuple[float, ZofStatus, str | None]] = {}


def clear_cache() -> None:
    _cache.clear()


async def workspace_binding(
    lookup: ControlPlaneRepositories, workspace_id: int
) -> tuple[ZofStatus, str | None]:
    """The connection and its company id, reused for 30 s per Control Plane and workspace.

    A couldn't-check answer with ``Retry-After`` is kept exactly that long instead: the
    Control Plane isn't asked again before it said to, and Retry works once it may be.
    """
    key = (lookup.origin, workspace_id)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached is not None and cached[0] > now:
        return _waiting(cached[1], cached[0] - now), cached[2]
    answer, company = await _read(lookup, workspace_id)
    if len(_cache) >= _CACHE_LIMIT:
        _cache.clear()
    keep = answer.retry_after or _CACHE_SECONDS
    _cache[key] = (now + keep, answer, company)
    return _waiting(answer, keep), company


def _waiting(answer: ZofStatus, remaining: float) -> ZofStatus:
    """A couldn't-check answer with the seconds left before the Control Plane is asked again."""
    if answer.state != "couldnt_check":
        return answer
    seconds = max(1, math.ceil(remaining))
    update: dict[str, int] = {"retry_in": seconds}
    if answer.retry_after is not None:
        update["retry_after"] = seconds
    return answer.model_copy(update=update)


def _not_connected_reason() -> str | None:
    """Why a server set up for Zof but holding no credential isn't connected, or ``None`` when
    Zof isn't set up here. Without a credential store, Connect can't save what it gets."""
    origin = os.environ.get(CONTROL_PLANE_URL_ENV, "").strip()
    if not _valid_origin(origin) or configured_console_origin() is None:
        return None
    blocker = enrollment_blocker()
    if blocker is None:
        return "instance_not_connected"
    return blocker if blocker == "credential_store_not_configured" else None


async def workspace_status(lookup: RepositoryLookup | None = None) -> ZofStatus:
    """The current workspace's connection, reused for 30 s per Control Plane and workspace."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    if not isinstance(lookup, ControlPlaneRepositories):
        reason = _not_connected_reason()
        if reason is not None:
            return ZofStatus(connected=False, state="not_connected", reason=reason)
        return ZofStatus(connected=False, state="not_configured", reason="not_configured")
    answer, _ = await workspace_binding(lookup, current_workspace_id())
    return answer
