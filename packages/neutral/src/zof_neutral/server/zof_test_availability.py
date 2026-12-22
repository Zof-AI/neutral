"""Which home Tests this workspace's Zof company can run now, read from the Zof Console.

Mints a ``zof-console-mcp`` workspace token on the Control Plane, then reads the console's
``GET /api/neutral/v1/test-availability``. Badges are hints: anything unexpected means no
badges, and the console checks everything again when a test page opens.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Final, Literal, get_args

import httpx
from pydantic import BaseModel

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.server.zof_repository_binding import (
    _TIMEOUT_SECONDS,
    ControlPlaneRepositories,
    RepositoryLookup,
    _TooLarge,
    bounded_request,
    lookup_from_env,
    neutral_user_field,
)
from zof_neutral.server.zof_status import configured_console_origin, workspace_binding

_CACHE_SECONDS: Final = 60.0
_CACHE_LIMIT: Final = 4_096
_AUDIENCE: Final = "zof-console-mcp"
_ROUTE: Final = "/api/neutral/v1/test-availability"
_MAX_LINK: Final = 512
# A console-relative path: one leading slash, then no slash, backslash, space or control first.
_LINK: Final = re.compile(r"/(?![/\\])[!-~]*")

type ActorStatus = Literal["linked", "not_linked"]
type TestKind = Literal["website", "mobile", "desktop", "security", "agent", "code"]
type TestState = Literal["ready", "needs_setup", "off", "paused", "coming_soon"]
type TestReason = Literal[
    "credits", "cap", "overdue", "no_app", "no_installer", "no_target", "no_repo",
    "switch_off", "staff_only",
]  # fmt: skip
_KINDS: Final = frozenset(get_args(TestKind.__value__))
_STATES: Final = frozenset(get_args(TestState.__value__))
_REASONS: Final = frozenset(get_args(TestReason.__value__))
_PAUSED_REASONS: Final = frozenset({"credits", "cap", "overdue"})


class ZofTestBadge(BaseModel):
    state: TestState
    reason: TestReason | None = None
    link: str | None = None


class ZofTestAvailability(BaseModel):
    tests: dict[TestKind, ZofTestBadge] = {}
    # Seconds until this answer is too old to show; the page drops badges after that.
    expires_in: int = 0
    # Whether the person asking linked their own Zof account, from the token mint.
    actor_status: ActorStatus | None = None


def _badge(entry: object) -> ZofTestBadge | None:
    if not isinstance(entry, dict):
        return None
    state, reason, link = entry.get("state"), entry.get("reason"), entry.get("link")
    if state not in _STATES or (reason is not None and reason not in _REASONS):
        return None
    if state == "paused" and reason not in _PAUSED_REASONS:
        return None
    if link is not None and (
        not isinstance(link, str) or len(link) > _MAX_LINK or not _LINK.fullmatch(link)
    ):
        return None
    return ZofTestBadge.model_validate({"state": state, "reason": reason, "link": link})


def parse_availability(payload: object, company_id: str) -> dict[TestKind, ZofTestBadge] | None:
    """The console's answer about *company_id*, or ``None`` when any part of it is unexpected."""
    if not isinstance(payload, dict):
        return None
    tests = payload.get("tests")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or payload.get("company_id") != company_id
        or not isinstance(payload.get("checked_at"), str)
        or not isinstance(tests, dict)
    ):
        return None
    badges: dict[TestKind, ZofTestBadge] = {}
    for kind, entry in tests.items():
        badge = _badge(entry)
        if badge is None:
            return None
        # A test kind this version doesn't know is a later card, not a bad answer.
        if kind in _KINDS:
            badges[kind] = badge
    return badges


def _token(status: int, payload: object) -> tuple[str | None, ActorStatus | None]:
    if status != 201 or not isinstance(payload, dict):
        return None, None
    token, actor = payload.get("token"), payload.get("actor_status")
    if (
        payload.get("schema_version") != 1
        or payload.get("token_type") != "Bearer"
        or payload.get("audience") != _AUDIENCE
        or not isinstance(token, str)
        or not token
    ):
        return None, None
    # Anything but the two answers about this person is unknown, never "linked".
    return token, actor if actor in ("linked", "not_linked") else None


async def _read(
    lookup: ControlPlaneRepositories,
    workspace_id: int,
    company_id: str,
    console: str,
    user_id: str,
) -> tuple[dict[TestKind, ZofTestBadge], ActorStatus | None]:
    body = json.dumps(
        {"audience": _AUDIENCE, **neutral_user_field(user_id)}, separators=(",", ":")
    ).encode()
    actor: ActorStatus | None = None
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            status, payload, _ = await lookup.post(
                f"/internal/neutral/workspaces/{workspace_id}/tokens", body
            )
        token, actor = _token(status, payload)
        if token is None:
            return {}, actor
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            status, payload, _ = await bounded_request(
                console + _ROUTE, token, transport=lookup.transport
            )
    except (TimeoutError, _TooLarge, httpx.HTTPError):
        return {}, actor
    if status != 200:
        return {}, actor
    return parse_availability(payload, company_id) or {}, actor


type _Key = tuple[str, int, str, str, str]
type _Entry = tuple[float, dict[TestKind, ZofTestBadge], ActorStatus | None]

# The key holds the person too: each answer comes from a token minted for them.
# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace and company ids
_cache: dict[_Key, _Entry] = {}


def clear_cache(user_id: str | None = None) -> None:
    """Forget every answer, or only *user_id*'s (after they link their Zof account)."""
    if user_id is None:
        _cache.clear()
        return
    for key in [key for key in _cache if key[4] == user_id]:
        del _cache[key]


async def read_test_availability(
    user_id: str, lookup: RepositoryLookup | None = None
) -> ZofTestAvailability:
    """*user_id*'s badges for the current workspace, reused for 60 s; none when not connected."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    if not isinstance(lookup, ControlPlaneRepositories):
        return ZofTestAvailability()
    workspace_id = current_workspace_id()
    status, company_id = await workspace_binding(lookup, workspace_id)
    console = configured_console_origin()
    if not status.connected or company_id is None or console is None:
        return ZofTestAvailability()
    key = (lookup.origin, workspace_id, company_id, console, user_id)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached is None or cached[0] <= now:
        tests, actor = await _read(lookup, workspace_id, company_id, console, user_id)
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        cached = _cache[key] = (now + _CACHE_SECONDS, tests, actor)
    expires_in = math.floor(cached[0] - now)
    if not cached[1] or expires_in <= 0:
        return ZofTestAvailability(actor_status=cached[2])
    return ZofTestAvailability(tests=cached[1], expires_in=expires_in, actor_status=cached[2])
