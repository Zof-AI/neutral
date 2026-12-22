"""Link one Neutral person to their own Zof account, so the tokens minted for them name them.

The person approves in the Zof Console. Neutral sends only its own user id, taken from the
session, and the Control Plane refuses a code finished for anyone else.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from typing import Final
from urllib.parse import quote

import httpx

from zof_neutral.server import zof_test_availability
from zof_neutral.server.zof_connect import (
    _CODE,
    _COMPANY,
    _NONCE,
    PENDING_SECONDS,
    ConnectRefused,
    Pending,
    _console_url_ok,
    _control_plane,
    _post,
    _refusal,
    _seconds_left,
    attempt_digest,
)
from zof_neutral.server.zof_instance_credential import control_plane_bearer

CALLBACK_PATH: Final = "/v1/zof/link/callback"
_MAX_PENDING: Final = 4_096
_LINK_ID: Final = re.compile(r"[0-9a-fA-F-]{32,36}")
_LABEL_MAX: Final = 100

# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_pending: dict[tuple[int, str], Pending] = {}


def clear_pending() -> None:
    _pending.clear()


def valid_user(user: str) -> bool:
    """The Control Plane's rule for a Neutral user id."""
    return 1 <= len(user) <= 200 and user.isprintable()


def user_label(user: str) -> str:
    """The id as the consent page shows it; the Control Plane caps labels at 100 characters."""
    return user if len(user) <= _LABEL_MAX else user[: _LABEL_MAX - 1] + "…"


def pending_for(user: str, workspace_id: int, cookie: str | None, now: float) -> Pending | None:
    found = _pending.get((workspace_id, user))
    if found is None or found.deadline <= now or not cookie:
        return None
    return found if secrets.compare_digest(found.attempt, attempt_digest(cookie)) else None


def forget(user: str, workspace_id: int) -> None:
    _pending.pop((workspace_id, user), None)


async def start(
    *,
    user: str,
    workspace_id: int,
    cookie: str,
    callback: str,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> Pending:
    """Ask the Control Plane for the page where *user* approves the link."""
    if not valid_user(user):
        raise ConnectRefused("invalid_request", status=422)
    origin, console = _control_plane()
    bearer = await control_plane_bearer()
    if bearer is None:
        raise ConnectRefused("not_configured")
    status, payload, retry_after = await _post(
        f"{origin}/internal/neutral/workspaces/{workspace_id}/member-link-intents",
        bearer,
        {"neutral_user_id": user, "neutral_user_label": user_label(user), "return_url": callback},
        transport,
    )
    if status not in (200, 201):
        raise _refusal(status, payload, retry_after)
    now = clock()
    record = payload if isinstance(payload, dict) else {}
    nonce, console_url = record.get("nonce"), record.get("console_url")
    left = _seconds_left(record.get("expires_at"), now)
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
        flow="link",
        nonce=nonce,
        origin=origin,
        console_url=console_url,
        deadline=now + min(left, PENDING_SECONDS),
    )
    if len(_pending) >= _MAX_PENDING:
        for key in [key for key, value in _pending.items() if value.deadline <= now]:
            del _pending[key]
    if len(_pending) >= _MAX_PENDING:
        raise ConnectRefused("too_many_pending", status=429, retry_after=60)
    _pending[(workspace_id, user)] = pending
    return pending


async def complete(
    pending: Pending, code: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """Finish the link for the person who started it; anything but a valid answer raises."""
    if not _CODE.fullmatch(code):
        raise ConnectRefused("invalid_code", status=409)
    bearer = await control_plane_bearer()
    if bearer is None:
        raise ConnectRefused("not_configured")
    status, payload, retry_after = await _post(
        f"{pending.origin}/internal/neutral/member-link-intents/"
        f"{quote(pending.nonce, safe='')}/complete",
        bearer,
        {"code": code, "neutral_user_id": pending.user},
        transport,
    )
    if status not in (200, 201):
        raise _refusal(status, payload, retry_after)
    record = payload if isinstance(payload, dict) else {}
    company, link_id = record.get("company_id"), record.get("link_id")
    if (
        record.get("schema_version") != 1
        or record.get("workspace_id") != str(pending.workspace_id)
        or not isinstance(company, str)
        or not _COMPANY.fullmatch(company)
        or not isinstance(link_id, str)
        or not _LINK_ID.fullmatch(link_id)
        or not isinstance(record.get("linked_at"), str)
    ):
        raise ConnectRefused("invalid_answer")
    # The next badge read mints a token for this person and shows them as linked.
    zof_test_availability.clear_cache(pending.user)
