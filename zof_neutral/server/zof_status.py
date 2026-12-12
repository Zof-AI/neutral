"""Whether this workspace is connected to a Zof company, for the home "Tests" section.

Reads ``GET /internal/neutral/workspaces/{workspace}`` on the Control Plane with the same
client and credential as the repository check. Only a valid 200 is "connected"; every
other answer is "not connected" with a reason, so the page never shows an error.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Final

import httpx
from pydantic import BaseModel

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.server.zof_console_connection import console_origin
from zof_neutral.server.zof_repository_binding import (
    _COULDNT_CHECK_STATUS,
    _TIMEOUT_SECONDS,
    ControlPlaneRepositories,
    RepositoryLookup,
    _TooLarge,
    lookup_from_env,
)

_CACHE_SECONDS: Final = 30.0
_CACHE_LIMIT: Final = 4_096
_MAX_COMPANY_NAME: Final = 200


class ZofStatus(BaseModel):
    connected: bool
    company_name: str | None = None
    console_origin: str | None = None
    reason: str | None = None


def configured_console_origin() -> str | None:
    value = os.environ.get("ZOF_CONSOLE_ORIGIN", "").strip()
    if not value:
        return None
    try:
        return console_origin(value)
    except (ValueError, httpx.InvalidURL):
        return None


def parse_status(status: int, payload: object, workspace_id: int) -> ZofStatus:
    code = payload.get("code") if isinstance(payload, dict) else None
    if status == 404 and code == "workspace_not_bound":
        return ZofStatus(connected=False, reason="workspace_not_bound")
    if status in _COULDNT_CHECK_STATUS:
        return ZofStatus(connected=False, reason=_COULDNT_CHECK_STATUS[status])
    if status != 200:
        return ZofStatus(connected=False, reason="unexpected_status")
    name = payload.get("company_name") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version", 1) != 1
        or payload.get("workspace_id") != str(workspace_id)
        or not isinstance(payload.get("company_id"), str)
        or (name is not None and not isinstance(name, str))
    ):
        return ZofStatus(connected=False, reason="invalid_answer")
    name = name.strip()[:_MAX_COMPANY_NAME] if name else None
    return ZofStatus(
        connected=True, company_name=name or None, console_origin=configured_console_origin()
    )


async def _read(
    lookup: ControlPlaneRepositories, workspace_id: int
) -> tuple[ZofStatus, str | None]:
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            status, payload, _ = await lookup.get(f"/internal/neutral/workspaces/{workspace_id}")
    except (TimeoutError, httpx.TimeoutException):
        return ZofStatus(connected=False, reason="timeout"), None
    except _TooLarge:
        return ZofStatus(connected=False, reason="invalid_answer"), None
    except httpx.HTTPError:
        return ZofStatus(connected=False, reason="unreachable"), None
    answer = parse_status(status, payload, workspace_id)
    company = payload.get("company_id") if answer.connected and isinstance(payload, dict) else None
    return answer, company if isinstance(company, str) else None


# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_cache: dict[tuple[str, int], tuple[float, ZofStatus, str | None]] = {}


def clear_cache() -> None:
    _cache.clear()


async def workspace_binding(
    lookup: ControlPlaneRepositories, workspace_id: int
) -> tuple[ZofStatus, str | None]:
    """The connection and its company id, reused for 30 s per Control Plane and workspace."""
    key = (lookup.origin, workspace_id)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached is not None and cached[0] > now:
        return cached[1], cached[2]
    answer, company = await _read(lookup, workspace_id)
    if len(_cache) >= _CACHE_LIMIT:
        _cache.clear()
    _cache[key] = (now + _CACHE_SECONDS, answer, company)
    return answer, company


async def workspace_status(lookup: RepositoryLookup | None = None) -> ZofStatus:
    """The current workspace's connection, reused for 30 s per Control Plane and workspace."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    if not isinstance(lookup, ControlPlaneRepositories):
        return ZofStatus(connected=False, reason="not_configured")
    answer, _ = await workspace_binding(lookup, current_workspace_id())
    return answer
