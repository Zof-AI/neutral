"""Where the credential proxy gets git tokens; a sandbox never sees one, only the proxy does."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal, Protocol, runtime_checkable

import httpx

from zof_neutral.inner.local_credential_proxy import CredentialRefused, Unsigned, Upstream

if TYPE_CHECKING:
    from zof_neutral.inner.local_credential_proxy import RequestGate

GitAccess = Literal["read", "write"]

REPOSITORY: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?\Z)[A-Za-z0-9._-]{1,100}\Z")
GIT_USERNAME: Final = "x-access-token"
# Mint again this long before expiry, so a long fetch never starts on a dying token.
_REFRESH_MARGIN_S: Final = 300.0
_MAX_LIFETIME_S: Final = 3600
_TOKEN_RE: Final = re.compile(r"[\x21-\x7e]{8,512}\Z")
# Control Plane refusals worth naming to the session; anything else is "unavailable".
_KNOWN_CODES: Final = frozenset(
    {
        "workspace_not_bound",
        "repository_not_connected",
        "installation_not_active",
        "git_permission_not_granted",
        "instance_credential_required",
        "rate_limited",
    }
)

# The Control Plane's refusals of a write token worth naming to the room.
_WRITE_CODES: Final = _KNOWN_CODES | frozenset(
    {"fix_app_not_installed", "not_configured", "installation_not_active"}
)
# The Control Plane's pattern for a write reason's ref.
_REASON_RE: Final = re.compile(r"[A-Za-z0-9._:/#-]{1,200}\Z")

# Read as "not connected" only on a 404, and for this long, so one clone asks once.
_NOT_CONNECTED_CODES: Final = frozenset({"workspace_not_bound", "repository_not_connected"})
_NOT_CONNECTED_S: Final = 30.0

_NEEDS_SIGN_IN: Final = "GitHub won't open this repository without signing in, and "
_CONNECT_ZOF: Final = "Ask an admin to press Connect to Zof on the Tests page, then try again."
# Refusals that mean "nothing is connected": the repo is then read with no credential at all,
# as anyone could, and this is said if GitHub refuses. Any other refusal stops the request.
_UNSIGNED: Final[Mapping[str, str]] = {
    "zof_not_connected": (
        f"{_NEEDS_SIGN_IN}this server isn't connected to Zof yet. {_CONNECT_ZOF}"
    ),
    "zof_setup_incomplete": (
        f"{_NEEDS_SIGN_IN}this server isn't connected to Zof yet. Ask an admin to set "
        "ZOF_CONSOLE_ORIGIN and ZOF_NEUTRAL_CREDENTIAL_CIPHER on it (docs/zof-setup.md), "
        "then connect it."
    ),
    "workspace_not_bound": (
        f"{_NEEDS_SIGN_IN}this workspace isn't connected to Zof. {_CONNECT_ZOF}"
    ),
    "repository_not_connected": (
        f"{_NEEDS_SIGN_IN}it isn't connected to Zof. "
        "Check its name. If that is right, connect this repository in Zof, then try again."
    ),
    "github_not_connected": (
        f"{_NEEDS_SIGN_IN}the person who started this session hasn't connected GitHub. "
        "Connect GitHub in Settings, then try again."
    ),
}
_REFUSED: Final[Mapping[str, str]] = {
    "zof_connection_broken": (
        "This server's Zof connection isn't working, so git can't reach GitHub from this "
        "sandbox. The files already here are safe. Ask an admin to check the Zof connection."
    ),
}

Post = Callable[[str, bytes], Awaitable[tuple[int, object, float | None]]]
# Revokes an installation token at GitHub; returns the HTTP status.
Revoke = Callable[[str], Awaitable[int]]
_GITHUB_API: Final = "https://api.github.com"


async def github_revoke(token: str) -> int:
    """``DELETE /installation/token``: GitHub's own way for a token to end itself."""
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        response = await client.delete(
            f"{_GITHUB_API}/installation/token",
            headers={
                "authorization": f"Bearer {token}",
                "accept": "application/vnd.github+json",
                "x-github-api-version": "2022-11-28",
            },
        )
    return response.status_code


class GitTokenUnavailable(Exception):
    """No token for this repo; ``code`` is safe to show, the cause is never quoted."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GitToken:
    token: str = field(repr=False)
    expires_at: float


class GitTokenSource(Protocol):
    async def token(self, repository: str) -> GitToken: ...


@runtime_checkable
class GitWriteTokens(Protocol):
    """A token that may push to one repo, asked for only when the server opens a Land window.

    *reason* names the Land and ref (``<land id>#<ref>``) for the source's audit.
    """

    async def write_token(self, repository: str, *, reason: str) -> GitToken: ...


class ControlPlaneGitTokens:
    """One-repo tokens from the Control Plane broker, cached because the route is rate limited."""

    def __init__(
        self,
        post: Post,
        workspace_id: int,
        *,
        access: GitAccess = "read",
        clock: Callable[[], float] = time.monotonic,
        revoke_call: Revoke = github_revoke,
    ) -> None:
        self._post = post
        self._revoke_call = revoke_call
        self._workspace_id = workspace_id
        self._access = access
        self._clock = clock
        self._cache: dict[str, GitToken] = {}
        self._not_connected: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def token(self, repository: str) -> GitToken:
        key = repository.lower()
        if REPOSITORY.fullmatch(repository) is None:
            raise GitTokenUnavailable("repository_invalid")
        # One mint per repo at a time: git opens several requests at once on a clone.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached is not None and cached.expires_at - _REFRESH_MARGIN_S > self._clock():
                return cached
            code, until = self._not_connected.get(key, ("", 0.0))
            if code and self._clock() < until:
                raise GitTokenUnavailable(code)
            try:
                minted = await self._mint(repository)
            except GitTokenUnavailable as exc:
                if exc.code in _NOT_CONNECTED_CODES:
                    self._not_connected[key] = (exc.code, self._clock() + _NOT_CONNECTED_S)
                raise
            self._cache[key] = minted
            return minted

    async def write_token(self, repository: str, *, reason: str) -> GitToken:
        """A Zof Fix token for one Land's push; never cached, each Land asks for its own."""
        if REPOSITORY.fullmatch(repository) is None:
            raise GitTokenUnavailable("repository_invalid")
        if _REASON_RE.fullmatch(reason) is None:
            raise GitTokenUnavailable("unavailable")
        body = json.dumps(
            {
                "repository": repository,
                "access": "write",
                "reason": {"kind": "land", "ref": reason},
            },
            separators=(",", ":"),
        ).encode()
        path = f"/internal/neutral/workspaces/{self._workspace_id}/git-tokens"
        started = self._clock()
        try:
            status, payload, _retry_after = await self._post(path, body)
        except Exception:  # noqa: BLE001 - a transport fault is a refusal, never a crash
            raise GitTokenUnavailable("unavailable") from None
        if status != 201:
            code = payload.get("code") if isinstance(payload, dict) else None
            raise GitTokenUnavailable(code if code in _WRITE_CODES else "unavailable")
        if not isinstance(payload, dict) or payload.get("access") != "write":
            # A read token here would only fail at the push; refuse before opening a window.
            raise GitTokenUnavailable("unavailable")
        return _parse_minted(payload, repository, started)

    async def revoke(self, token: str) -> None:
        """End a write token when its window closes, so it never lives out its hour."""
        status = await self._revoke_call(token)
        if status != 204:
            raise GitTokenUnavailable("revoke_failed")

    async def _mint(self, repository: str) -> GitToken:
        body = json.dumps(
            {"repository": repository, "access": self._access}, separators=(",", ":")
        ).encode()
        path = f"/internal/neutral/workspaces/{self._workspace_id}/git-tokens"
        started = self._clock()
        try:
            status, payload, _retry_after = await self._post(path, body)
        except Exception:  # noqa: BLE001 - a transport fault is a refusal, never a crash
            raise GitTokenUnavailable("unavailable") from None
        if status != 201:
            code = payload.get("code") if isinstance(payload, dict) else None
            if code in _NOT_CONNECTED_CODES and status != 404:
                code = None
            raise GitTokenUnavailable(code if code in _KNOWN_CODES else "unavailable")
        return _parse_minted(payload, repository, started)


class LateGitTokens:
    """A source found when git first needs one, so a box can start before Zof is connected.

    *resolve* raises :class:`GitTokenUnavailable` while there is none. Read only: it has no
    write token, so no push window opens for it.
    """

    def __init__(self, resolve: Callable[[], Awaitable[GitTokenSource]]) -> None:
        self._resolve = resolve
        self._found: GitTokenSource | None = None

    async def token(self, repository: str) -> GitToken:
        if self._found is None:
            self._found = await self._resolve()
        return await self._found.token(repository)


def _parse_minted(payload: object, repository: str, started: float) -> GitToken:
    if not isinstance(payload, dict):
        raise GitTokenUnavailable("unavailable")
    token, expires_in = payload.get("token"), payload.get("expires_in")
    answered = payload.get("repository")
    if (
        payload.get("schema_version") != 1
        or payload.get("git_username") != GIT_USERNAME
        or not isinstance(answered, str)
        or answered.lower() != repository.lower()
        or not isinstance(token, str)
        or _TOKEN_RE.fullmatch(token) is None
        or type(expires_in) is not int
        or not 0 < expires_in <= _MAX_LIFETIME_S
    ):
        # A token for another repo, or one that lives too long, is never used.
        raise GitTokenUnavailable("unavailable")
    # Counted from before the call, so network time only shortens the cached life.
    return GitToken(token=token, expires_at=started + expires_in)


class OwnerGitTokens:
    """Self-hosted servers: the session owner's own GitHub connection, used only host-side.

    *resolve* answers ``None`` only when nothing is linked, and raises when a link can't be used.
    """

    def __init__(
        self,
        resolve: Callable[[], Mapping[str, object] | None],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._resolve = resolve
        self._clock = clock

    async def token(self, repository: str) -> GitToken:
        if REPOSITORY.fullmatch(repository) is None:
            raise GitTokenUnavailable("repository_invalid")
        try:
            payload = await asyncio.to_thread(self._resolve)
        except Exception:  # noqa: BLE001 - the resolver may quote what it read
            raise GitTokenUnavailable("unavailable") from None
        if payload is None:
            raise GitTokenUnavailable("github_not_connected")
        token = payload.get("token")
        if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
            raise GitTokenUnavailable("unavailable")
        # Resolved per request, so a short cache life keeps a revoked connection from lingering.
        return GitToken(token=token, expires_at=self._clock() + 60)

    async def write_token(self, repository: str, *, reason: str) -> GitToken:  # noqa: ARG002 - the protocol's name
        """The owner's own connection pushes, as a local host's git would."""
        return await self.token(repository)


def read_only_git(method: str, path: str, query: str) -> bool:
    """Clone and fetch only: no ``git-receive-pack``, so a box cannot push with the token."""
    if "receive-pack" in path or "receive-pack" in query:
        return False
    if method == "GET":
        return True
    return method == "POST" and path == "git-upload-pack"


def repository_upstream(
    name: str,
    repository: str,
    source: GitTokenSource,
    *,
    origin: str = "https://github.com",
    write: bool = False,
    gate: RequestGate | None = None,
) -> Upstream:
    """A proxy upstream for one repo: paths outside ``<owner>/<name>.git`` have no route.

    Read-only unless *write* is set on purpose, whatever the token itself could do; *gate*
    may still admit a push the server allowed, such as one Land's.
    """
    if REPOSITORY.fullmatch(repository) is None:
        raise ValueError("repository must be owner/name")

    async def secret() -> str | Unsigned:
        try:
            return (await source.token(repository)).token
        except GitTokenUnavailable as exc:
            if exc.code in _UNSIGNED:
                return Unsigned(_UNSIGNED[exc.code])
            if exc.code in _REFUSED:
                raise CredentialRefused(_REFUSED[exc.code]) from None
            raise

    return Upstream(
        name=name,
        base_url=f"{origin.rstrip('/')}/{repository}.git",
        auth="basic",
        secret=secret,
        username=GIT_USERNAME,
        permits=None if write else read_only_git,
        gate=None if write else gate,
    )


__all__ = [
    "ControlPlaneGitTokens",
    "GitAccess",
    "GitToken",
    "GitTokenSource",
    "GitTokenUnavailable",
    "GitWriteTokens",
    "LateGitTokens",
    "OwnerGitTokens",
    "github_revoke",
    "read_only_git",
    "repository_upstream",
]
