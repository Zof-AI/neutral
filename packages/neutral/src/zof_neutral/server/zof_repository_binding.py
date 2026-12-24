"""Whether Zof may check a commit's repository for this workspace, read from the Control Plane.

The Control Plane owns which company a Neutral workspace is connected to and which
repositories that company connected. Neutral asks once per posted commit, with the
commit link's own ``owner/name``:
``GET /internal/neutral/workspaces/{workspace}/repositories/{owner}/{name}``.

Only a 200 about this workspace and repository lets an action through. The two 404
refusals, ``workspace_not_bound`` and ``repository_not_connected``, are the only "not
connected" answers. Anything else (503, 429, a timeout, an unexpected status or body)
is "couldn't check": never allowed and never reported as not connected.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol
from urllib.parse import quote

import httpx

from zof_neutral.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id
from zof_neutral.server.zof_instance_credential import control_plane_bearer, never_connected
from zof_neutral.server.zof_verification import REPOSITORY
from zof_neutral.stores.entities import Conversation
from zof_neutral.util.http_retry import bounded_retry_after_seconds
from zof_neutral.zof.copilot_client import _untraced_send

WORKSPACE_NOT_BOUND: Final = (
    "This workspace isn't connected to Zof yet. "
    "A workspace admin can connect it in the Zof Console."
)
NOT_CONFIGURED: Final = (
    "Zof can't check commits on this server: its Zof Control Plane connection isn't set up. "
    "Ask your Neutral administrator."
)

# Local development only. Read only while no Control Plane lookup is configured, so a
# real binding always wins and production never consults it.
DEV_ONLY_REPO_ENV: Final = "ZOF_DEV_ONLY_VERIFICATION_REPO"
CONTROL_PLANE_URL_ENV: Final = "ZOF_CONTROL_PLANE_URL"

_COMPANY: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")  # the Control Plane's company id rule
_MAX_BODY: Final = 16_384
_TIMEOUT_SECONDS: Final = 3.0
_CACHE_SECONDS: Final = 30.0
_CACHE_LIMIT: Final = 4_096
_MAX_RETRY_AFTER: Final = 3_600.0

type CouldntCheckReason = Literal[
    "unavailable",
    "rate_limited",
    "timeout",
    "unreachable",
    "unauthorized",
    "forbidden",
    "invalid_request",
    "unexpected_status",
    "invalid_answer",
    "not_configured",
]


@dataclass(frozen=True)
class Allowed:
    """The Control Plane answered 200: the workspace's company connected this repository."""

    repo: str
    company_id: str | None


@dataclass(frozen=True)
class NotBound:
    """404 ``workspace_not_bound``: the workspace isn't connected to a Zof company."""

    message: str = WORKSPACE_NOT_BOUND


@dataclass(frozen=True)
class NotConnected:
    """404 ``repository_not_connected``: the company hasn't connected this repository."""

    repo: str

    @property
    def message(self) -> str:
        return f"{self.repo} isn't connected to Zof for this workspace."


@dataclass(frozen=True)
class CouldntCheck:
    """No usable answer. The action waits; this is never read as allowed or not connected."""

    reason: CouldntCheckReason
    repo: str | None = None
    retry_after: float | None = None

    @property
    def message(self) -> str:
        if self.reason == "not_configured":
            return NOT_CONFIGURED
        if self.reason == "invalid_request" and self.repo is not None:
            return f"Zof couldn't check {self.repo}: it isn't a repository name Zof accepts."
        what = f"whether {self.repo} is connected" if self.repo else "this commit"
        wait = _wait_words(self.retry_after) if self.retry_after is not None else "a minute"
        return f"Zof couldn't check {what} right now, so Zof is waiting. Try again in {wait}."


type RepositoryAnswer = Allowed | NotBound | NotConnected | CouldntCheck


def _wait_words(seconds: float) -> str:
    if seconds < 60:
        whole = max(1, math.ceil(seconds))
        return f"{whole} second" if whole == 1 else f"{whole} seconds"
    minutes = math.ceil(seconds / 60)
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


class RepositoryLookup(Protocol):
    async def lookup(self, workspace_id: int, repo: str) -> RepositoryAnswer: ...


_COULDNT_CHECK_STATUS: Final[Mapping[int, CouldntCheckReason]] = {
    401: "unauthorized",
    403: "forbidden",
    422: "invalid_request",
    429: "rate_limited",
    503: "unavailable",
}


def parse_answer(
    status: int,
    payload: object,
    workspace_id: int,
    repo: str,
    *,
    retry_after: float | None = None,
) -> RepositoryAnswer:
    """The Control Plane's answer, checked at the boundary. Anything unexpected: couldn't check."""
    code = payload.get("code") if isinstance(payload, dict) else None
    if status == 404 and code == "workspace_not_bound":
        return NotBound()
    if status == 404 and code == "repository_not_connected":
        return NotConnected(repo)
    if status == 404 and code == "invalid_request":
        return CouldntCheck("invalid_request", repo)
    if status in (429, 503):
        return CouldntCheck(_COULDNT_CHECK_STATUS[status], repo, retry_after)
    if status in _COULDNT_CHECK_STATUS:
        return CouldntCheck(_COULDNT_CHECK_STATUS[status], repo)
    if status != 200:
        return CouldntCheck("unexpected_status", repo)
    if not isinstance(payload, dict):
        return CouldntCheck("invalid_answer", repo)
    answered, company = payload.get("repository"), payload.get("company_id")
    if (
        payload.get("schema_version", 1) != 1
        or payload.get("workspace_id") != str(workspace_id)
        or not isinstance(answered, str)
        or not REPOSITORY.fullmatch(answered)
        or answered.lower() != repo.lower()
        or not isinstance(company, str)
        or not _COMPANY.fullmatch(company)
    ):
        return CouldntCheck("invalid_answer", repo)
    return Allowed(answered.lower(), company)


def repository_path(workspace_id: int, repo: str) -> str | None:
    """The route for *repo*, or ``None`` for a name that isn't one ``owner/name``.

    ``.`` and ``..`` would be resolved as dot segments and ask about another path.
    """
    if not REPOSITORY.fullmatch(repo):
        return None
    owner, name = repo.split("/")
    if owner in (".", "..") or name in (".", ".."):
        return None
    return (
        f"/internal/neutral/workspaces/{workspace_id}/repositories/"
        f"{quote(owner, safe='')}/{quote(name, safe='')}"
    )


def neutral_user_field(user_id: str) -> dict[str, str]:
    """``neutral_user_id`` for a token mint, so the token names the person once they linked
    Zof. An id the Control Plane would refuse is left out: the mint then names no one."""
    if 1 <= len(user_id) <= 200 and user_id.isprintable():
        return {"neutral_user_id": user_id}
    return {}


def _valid_origin(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        return False
    return bool(
        url.host
        and not url.userinfo
        and url.path in ("", "/")
        and not url.query
        and not url.fragment
        and (url.scheme == "https" or (url.scheme == "http" and url.host in {"127.0.0.1", "::1"}))
    )


class ControlPlaneRepositories:
    """`GET /internal/neutral/workspaces/{workspace}/repositories/{owner}/{name}`."""

    def __init__(
        self, origin: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.origin = origin.rstrip("/")
        self._token = token
        self.transport = transport

    def __repr__(self) -> str:
        return f"ControlPlaneRepositories({self.origin!r})"

    async def lookup(self, workspace_id: int, repo: str) -> RepositoryAnswer:
        path = repository_path(workspace_id, repo)
        if path is None:
            return CouldntCheck("invalid_request", repo)
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS):
                status, payload, retry_after = await self.get(path)
        except (TimeoutError, httpx.TimeoutException):
            return CouldntCheck("timeout", repo)
        except _TooLarge:
            return CouldntCheck("invalid_answer", repo)
        except httpx.HTTPError:
            return CouldntCheck("unreachable", repo)
        return parse_answer(status, payload, workspace_id, repo, retry_after=retry_after)

    async def get(self, path: str) -> tuple[int, object, float | None]:
        return await bounded_request(self.origin + path, self._token, transport=self.transport)

    async def post(self, path: str, body: bytes) -> tuple[int, object, float | None]:
        return await bounded_request(
            self.origin + path, self._token, transport=self.transport, body=body
        )


async def bounded_request(
    url: str,
    bearer: str | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    body: bytes | None = None,
) -> tuple[int, object, float | None]:
    """A GET (or a JSON POST with *body*) whose answer is capped, never redirected or traced."""
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    # Only the enrollment routes go without one: PKCE proves the caller there.
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    with _untraced_send():
        async with (
            httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=2.0,
            ) as client,
            client.stream(
                "GET" if body is None else "POST", url, headers=headers, content=body
            ) as response,
        ):
            answer = bytearray()
            async for chunk in response.aiter_bytes():
                answer.extend(chunk)
                if len(answer) > _MAX_BODY:
                    raise _TooLarge
            retry_after = (
                bounded_retry_after_seconds(response, fallback=0.0, max_delay=_MAX_RETRY_AFTER)
                or None
            )
            status = response.status_code
    return status, _json_or_none(answer), retry_after


class _TooLarge(Exception):
    pass


def _json_or_none(body: bytes | bytearray) -> object:
    """The decoded body, or ``None`` when it isn't JSON: :func:`parse_answer` then fails closed."""
    try:
        return json.loads(body) if body else None
    except (ValueError, UnicodeError):
        return None


class FixedRepositories:
    """Local setups without a Control Plane: one dev-only repository, or why none is checked."""

    def __init__(
        self,
        repo: str | None,
        problem: NotBound | CouldntCheck | None = None,
        *,
        never_connected: bool = False,
    ) -> None:
        self.repo = repo
        self.problem = problem
        # The Control Plane's address is set, but nobody has connected this server to it yet.
        self.never_connected = never_connected

    def workspace_problem(self, workspace_id: int) -> NotBound | CouldntCheck | None:
        """Why no commit can be checked in this workspace, known without asking anyone."""
        if self.problem is not None:
            return self.problem
        # One repository for every room is a single-company local setup, never multi-tenant.
        if self.repo is None or workspace_id != DEFAULT_WORKSPACE_ID:
            return NotBound()
        return None

    async def lookup(self, workspace_id: int, repo: str) -> RepositoryAnswer:
        if (problem := self.workspace_problem(workspace_id)) is not None:
            return problem
        assert self.repo is not None
        if repo.lower() != self.repo.lower():
            return NotConnected(repo)
        return Allowed(self.repo.lower(), None)


def lookup_configured() -> bool:
    """Whether "not connected" comes from a real lookup, not from one that was never set up."""
    if os.environ.get(CONTROL_PLANE_URL_ENV, "").strip():
        return True
    return REPOSITORY.fullmatch(os.environ.get(DEV_ONLY_REPO_ENV, "").strip()) is not None


async def lookup_from_env() -> RepositoryLookup:
    """Read at the point of use so a configuration change applies without a restart."""
    origin = os.environ.get(CONTROL_PLANE_URL_ENV, "").strip()
    if origin:
        token = await control_plane_bearer()
        if not _valid_origin(origin) or not token:
            return FixedRepositories(
                None,
                CouldntCheck("not_configured"),
                never_connected=_valid_origin(origin) and await never_connected(),
            )
        return ControlPlaneRepositories(origin, token)
    dev_repo = os.environ.get(DEV_ONLY_REPO_ENV, "").strip()
    return FixedRepositories(dev_repo if REPOSITORY.fullmatch(dev_repo) else None)


_MAX_SIDE_CHAT_DEPTH: Final = 8


def room_of(
    conversation: Conversation, get_conversation: Callable[[str], Conversation | None]
) -> Conversation | None:
    """A sub-agent belongs to the root of its tree, and a side chat to the room it forked from.

    Blocking: reads the store. ``None`` when a side chat's room is gone or too deep.
    """
    for _ in range(_MAX_SIDE_CHAT_DEPTH):
        root_id = conversation.root_conversation_id or conversation.id
        if root_id != conversation.id:
            root = get_conversation(root_id)
            if root is None:
                return None
            conversation = root
        if conversation.side_chat_parent_id is None:
            return conversation
        parent = get_conversation(conversation.side_chat_parent_id)
        if parent is None:
            return None
        conversation = parent
    return None


def session_repository(labels: Mapping[str, str]) -> str | None:
    """The one GitHub ``owner/name`` a managed session's workspace was cloned from.

    ``None`` when the session has no repository workspace, or more than one: the caller
    then asks the person which repository they mean instead of guessing.
    """
    from zof_neutral.host.workspace_git.context import sanitize_remote_url
    from zof_neutral.server.managed_hosts import read_managed_repo_workspaces

    found: set[str] = set()
    for workspace in read_managed_repo_workspaces(labels):
        identity = sanitize_remote_url(workspace.partition("#")[0])
        if identity is not None and identity.host == "github.com":
            repo = f"{identity.owner}/{identity.repo}"
            if REPOSITORY.fullmatch(repo):
                found.add(repo.lower())
    return found.pop() if len(found) == 1 else None


type _Key = tuple[str, int, str]  # (Control Plane origin, workspace id, owner/name)

# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_allowed: dict[_Key, tuple[float, Allowed]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_backoff: dict[_Key, tuple[float, CouldntCheck]] = {}
# Each key's stamp from the last refusal or couldn't-check answer. A slow 200 is cached only
# if no such answer for its key arrived while it was in flight.
# custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
_overtaken: dict[_Key, int] = {}
_stamp = 0
# The stamp of a key missing from _overtaken: the clock when that map was last emptied.
_overtaken_floor = 0


def clear_cache() -> None:
    _allowed.clear()
    _backoff.clear()
    _forget_stamps()


def _forget_stamps() -> None:
    global _overtaken_floor
    _overtaken.clear()
    _overtaken_floor = _stamp


def _mark_overtaken(key: _Key) -> None:
    global _stamp
    if len(_overtaken) >= _CACHE_LIMIT:
        _forget_stamps()
    _stamp += 1
    _overtaken[key] = _stamp


def _remember[T](cache: dict[_Key, tuple[float, T]], key: _Key, until: float, value: T) -> None:
    if len(cache) >= _CACHE_LIMIT:
        cache.clear()
    cache[key] = (until, value)


async def repository_binding(
    repo: str, lookup: RepositoryLookup | None = None, *, fresh: bool = False
) -> RepositoryAnswer:
    """Whether the current workspace may check *repo*.

    An allowed answer is reused for 30 s unless *fresh*, and only if no refusal or
    couldn't-check answer for the same key arrived while it was asked. Refusals are never reused. A
    429 or 503 with ``Retry-After`` is reused until then, even when *fresh*: Neutral
    doesn't ask again before the Control Plane said to, and the action keeps waiting.
    """
    lookup = lookup if lookup is not None else await lookup_from_env()
    workspace_id = current_workspace_id()
    if not isinstance(lookup, ControlPlaneRepositories):
        return await lookup.lookup(workspace_id, repo)
    key = (lookup.origin, workspace_id, repo.lower())
    now = time.monotonic()
    waiting = _backoff.get(key)
    if waiting is not None and waiting[0] > now:
        return CouldntCheck(waiting[1].reason, repo, waiting[0] - now)
    allowed = _allowed.get(key)
    if allowed is not None and allowed[0] > now and not fresh:
        return allowed[1]
    asked_at = _stamp
    answer = await lookup.lookup(workspace_id, repo)
    if isinstance(answer, Allowed):
        if _overtaken.get(key, _overtaken_floor) <= asked_at:
            _backoff.pop(key, None)
            _remember(_allowed, key, now + _CACHE_SECONDS, answer)
        return answer
    _mark_overtaken(key)
    _allowed.pop(key, None)
    _backoff.pop(key, None)
    if isinstance(answer, CouldntCheck) and answer.retry_after is not None:
        _remember(_backoff, key, now + answer.retry_after, answer)
    return answer
