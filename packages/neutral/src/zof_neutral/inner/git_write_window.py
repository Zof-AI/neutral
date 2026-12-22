"""A one-push write window on a box's read-only git route, opened by the server for one Land."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from zof_neutral.inner.git_push_inspect import PushUnreadable, secret_paths
from zof_neutral.inner.git_token_sources import GitTokenUnavailable
from zof_neutral.inner.local_credential_proxy import Admission
from zof_neutral.model_relay.redact import RedactingFilter

if TYPE_CHECKING:
    from zof_neutral.inner.git_token_sources import GitWriteTokens

_logger = logging.getLogger(__name__)
_logger.addFilter(RedactingFilter())

ZERO_SHA: Final = "0" * 40
WINDOW_TTL_S: Final = 120.0
_SHA: Final = re.compile(r"[0-9a-f]{40}\Z")
_ROOM: Final = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_REF: Final = re.compile(r"refs/heads/[A-Za-z0-9._/-]{1,240}\Z")
# A command list longer than this is not one Land push.
_MAX_COMMANDS_BYTES: Final = 4096
_REFUSED_CAPS: Final = frozenset({"push-options", "push-cert"})
# A Land push is one combined commit; a bigger body is refused rather than buffered.
MAX_PUSH_BYTES: Final = 100 * 1024 * 1024

# (body, upstream repo URL, token) -> secret-looking paths the push adds; raises when unreadable.
Inspect = Callable[[bytes, str, str], Awaitable[list[str]]]


async def _inspect(body: bytes, remote: str, token: str) -> list[str]:
    return await secret_paths(body, remote=remote, token=token)


def land_ref(room: str) -> str:
    """The one ref a Land pushes: the room's combined branch, which Zof checks."""
    if _ROOM.fullmatch(room) is None or ".." in room or room.startswith("-"):
        raise ValueError("invalid room id")
    return f"refs/heads/neutral/{room}/combined"


@dataclass(frozen=True)
class RefUpdate:
    old: str
    new: str
    ref: str


def receive_pack_commands(head: bytes) -> tuple[list[RefUpdate], frozenset[str]] | None:
    """The ref updates and capabilities at the start of a receive-pack body; ``None`` if unclear.

    Only plain commands are read: shallow lines, push certificates or a list with no flush
    within the limit are refused rather than guessed at.
    """
    commands: list[RefUpdate] = []
    caps: frozenset[str] = frozenset()
    at = 0
    while at + 4 <= min(len(head), _MAX_COMMANDS_BYTES):
        size_hex = head[at : at + 4]
        try:
            size = int(size_hex, 16)
        except ValueError:
            return None
        if size == 0:
            return (commands, caps) if commands else None
        if size < 5 or at + size > len(head):
            return None
        line = head[at + 4 : at + size].rstrip(b"\n")
        at += size
        text, nul, capability_text = line.partition(b"\0")
        if bool(nul) != (not commands):
            return None  # capabilities ride on the first command and only there
        parts = text.decode("ascii", "replace").split(" ")
        if len(parts) != 3 or not (_SHA.fullmatch(parts[0]) and _SHA.fullmatch(parts[1])):
            return None
        commands.append(RefUpdate(*parts))
        if nul:
            caps = frozenset(capability_text.decode("ascii", "replace").split())
    return None


@dataclass
class _Window:
    land_id: str
    ref: str
    olds: frozenset[str]
    new: str
    expires_at: float
    token: str = field(repr=False)
    used: bool = False
    revoked: bool = False
    # A push body is being read for this window; only one at a time.
    reading: bool = False


class GitWriteGate:
    """The write side of one repo's proxy route; closed unless the server opened it for a Land.

    The write token is fetched on the server when the window opens and dropped when it closes.
    """

    def __init__(
        self,
        repository: str,
        tokens: GitWriteTokens,
        *,
        sandbox_id: str = "",
        origin: str = "https://github.com",
        clock: Callable[[], float] = time.monotonic,
        inspect: Inspect = _inspect,
        max_push_bytes: int = MAX_PUSH_BYTES,
    ) -> None:
        self.repository = repository
        self.sandbox_id = sandbox_id
        self._remote = f"{origin.rstrip('/')}/{repository}.git"
        self._tokens = tokens
        self._clock = clock
        self._inspect = inspect
        self._max_push_bytes = max_push_bytes
        self._lock = threading.Lock()
        self._window: _Window | None = None
        self._revokes: set[asyncio.Task[None]] = set()

    async def open(
        self, land_id: str, ref: str, lease: str | None, new: str, *, ttl: float = WINDOW_TTL_S
    ) -> None:
        """Allow one push of *ref* from *lease* (or a new branch) to exactly *new*, for *ttl* s.

        *new* is the commit the runner reported and checked for secrets, so content an agent
        pushes in the window is refused.

        :raises GitTokenUnavailable: ``push_window_busy`` while another Land's window is open,
            or the token source's refusal, such as ``fix_app_not_installed``.
        """
        if _REF.fullmatch(ref) is None or ".." in ref or "//" in ref:
            raise ValueError("invalid ref")
        if lease is not None and _SHA.fullmatch(lease) is None:
            raise ValueError("invalid lease")
        if _SHA.fullmatch(new) is None or new == ZERO_SHA:
            raise ValueError("invalid commit")
        with self._lock:
            if self._live() is not None:
                self._audit("refused", land_id, ref, "push_window_busy")
                raise GitTokenUnavailable("push_window_busy")
        try:
            minted = await self._tokens.write_token(self.repository, reason=f"{land_id}#{ref}")
        except GitTokenUnavailable as exc:
            self._audit("refused", land_id, ref, exc.code)
            raise
        except Exception:  # noqa: BLE001 - a source fault never opens a window
            self._audit("refused", land_id, ref, "unavailable")
            raise GitTokenUnavailable("unavailable") from None
        # The lease's branch may have been deleted since, so a create is always allowed too.
        olds = frozenset({ZERO_SHA, lease} if lease else {ZERO_SHA})
        with self._lock:
            if self._live() is not None:
                self._audit("refused", land_id, ref, "push_window_busy")
                raise GitTokenUnavailable("push_window_busy")
            # Short on our side whatever the token's own life: it never outlives the token.
            expires_at = min(self._clock() + ttl, minted.expires_at)
            self._window = _Window(land_id, ref, olds, new, expires_at, minted.token)
        self._audit("opened", land_id, ref, f"commit={new} ttl={int(ttl)}s")

    def close(self, land_id: str) -> None:
        with self._lock:
            window = self._window
            if window is None or window.land_id != land_id:
                return
            self._window = None
        self._audit("closed", land_id, window.ref)
        self._revoke(window)

    def is_open(self, land_id: str) -> bool:
        with self._lock:
            window = self._live()
            return window is not None and window.land_id == land_id

    def _live(self) -> _Window | None:
        window = self._window
        if window is not None and self._clock() >= window.expires_at:
            self._window = None
            self._audit("expired", window.land_id, window.ref)
            self._revoke(window)
            return None
        return window

    def _revoke(self, window: _Window) -> None:
        """Revoke the window's token in the background; a failure is logged, never waited on."""
        revoke = getattr(self._tokens, "revoke", None)
        if revoke is None or window.revoked:
            return
        window.revoked = True

        async def run() -> None:
            try:
                await revoke(window.token)
            except Exception:  # noqa: BLE001 - the token still expires on its own
                self._audit("revoke_failed", window.land_id, window.ref)
            else:
                self._audit("revoked", window.land_id, window.ref)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            threading.Thread(target=asyncio.run, args=(run(),), daemon=True).start()
            return
        task = loop.create_task(run())
        self._revokes.add(task)
        task.add_done_callback(self._revokes.discard)

    def _is_push(self, method: str, path: str, query: str) -> bool:
        return method == "POST" and path == "git-receive-pack" and not query

    def head_limit(self, method: str, path: str, query: str) -> int:
        """Read a push body only for a live, unused window, and one body at a time."""
        if not self._is_push(method, path, query):
            return 0
        with self._lock:
            window = self._live()
            if window is None or window.used or window.reading:
                return 0
            window.reading = True
        # The whole push, plus one byte to tell a body that is too big.
        return self._max_push_bytes + 1

    def release_head(self, method: str, path: str, query: str) -> None:
        """Free the window's one read when its body never reached :meth:`admit`."""
        if not self._is_push(method, path, query):
            return
        with self._lock:
            window = self._live()
            if window is not None:
                window.reading = False

    async def admit(
        self, method: str, path: str, query: str, headers: Mapping[str, str], head: bytes
    ) -> Admission | None:
        """Admit the push advertisement, git's empty probe, or the window's one push."""
        with self._lock:
            window = self._live()
            if window is None:
                return None
            if window.used:
                self._audit("refused", window.land_id, window.ref, "already_used")
                return None
            if method == "GET" and path == "info/refs" and query == "service=git-receive-pack":
                return Admission(window.token)
            if not self._is_push(method, path, query) or not head or not window.reading:
                # No body was read for it: no window then, or another push holds the read.
                return None
            window.reading = False
            if head == b"0000":
                return Admission(window.token)
            why = (
                "too_large"
                if len(head) > self._max_push_bytes
                else self._refusal(window, headers, head)
            )
            if why is not None:
                self._audit("refused", window.land_id, window.ref, why)
                return None
            # One push: used up before it is read or forwarded, whatever happens next.
            window.used = True
        land_id, ref = window.land_id, window.ref
        # Read here, not in the box: a box that lies about its commit still can't push a secret.
        try:
            found = await self._inspect(head, self._remote, window.token)
        except PushUnreadable as exc:
            # Its messages name the step, never a URL or token.
            self._audit("refused", land_id, ref, f"unreadable_pack ({exc})")
            return None
        except Exception:  # noqa: BLE001 - any other fault refuses the push too
            self._audit("refused", land_id, ref, "unreadable_pack")
            return None
        if found:
            self._audit("refused", land_id, ref, f"secrets={len(found)}")
            return None

        def finish(status: int) -> None:
            self._audit("used", land_id, ref, f"status={status}")

        return Admission(window.token, finish)

    @staticmethod
    def _refusal(window: _Window, headers: Mapping[str, str], head: bytes) -> str | None:
        if headers.get("content-encoding", "identity").lower() != "identity":
            return "encoded_body"
        parsed = receive_pack_commands(head)
        if parsed is None:
            return "unreadable_commands"
        commands, caps = parsed
        if caps & _REFUSED_CAPS:
            return "push_options"
        if len(commands) != 1:
            return "several_refs"
        (command,) = commands
        if command.ref != window.ref:
            return "other_ref"
        if command.old not in window.olds:
            return "other_lease"
        if command.new == ZERO_SHA:
            return "delete"
        if command.new != window.new:
            return "other_commit"
        return None

    def _audit(self, event: str, land_id: str, ref: str, detail: str = "") -> None:
        _logger.info(
            "push window %s land=%s sandbox=%s repo=%s ref=%s %s",
            event,
            land_id,
            self.sandbox_id or "-",
            self.repository,
            ref,
            detail,
        )


__all__ = [
    "MAX_PUSH_BYTES",
    "WINDOW_TTL_S",
    "ZERO_SHA",
    "GitWriteGate",
    "Inspect",
    "RefUpdate",
    "land_ref",
    "receive_pack_commands",
]
