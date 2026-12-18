"""Keep checking access on connections that outlive their first check.

A route that streams to a person calls :func:`keep_checking` once, with the same check it ran
to open the connection. :class:`LiveAccessMiddleware` then re-runs it before passing anything
on, at most once every :data:`RECHECK_SECONDS`, and ends the connection when it fails. The
check reads the database, so a change made through another server counts too; a change made
through this one (:func:`access_changed`) is checked at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Final

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.errors import ErrorCode, ZofNeutralError

_logger = logging.getLogger(__name__)

# Nothing is sent on an answer older than this.
RECHECK_SECONDS: Final = 1.0
# A quiet connection has nothing to withhold; this only ends it after another server's change.
IDLE_RECHECK_SECONDS: Final = 15.0

NO_ACCESS: Final = "You no longer have access to this chat."
LOWERED: Final = "Your access to this chat changed."
SIGNED_OUT: Final = "You're signed out. Sign in again to continue."
UNREADABLE: Final = "Access can't be checked right now. Try again in a moment."

_WS_POLICY_VIOLATION: Final = 1008
_WS_TRY_AGAIN_LATER: Final = 1013

_SCOPE_KEY = "zof_neutral.live_access"

type _Key = tuple[int, str, str]

# custom-lint: disable-next=workspace-scoped-cache -- every key starts with its workspace
_connections: dict[_Key, set[_Connection]] = {}
_connections_lock = threading.Lock()


def access_changed(*, user_id: str | None = None, session_id: str | None = None) -> None:
    """Have this server's open connections of a person or a session check again now.

    Thread-safe. A missed call only delays the stop until the next timed check.
    """
    workspace = current_workspace_id()
    names = (("user", user_id), ("session", session_id))
    with _connections_lock:
        affected = {
            connection
            for kind, name in names
            if name is not None
            for connection in _connections.get((workspace, kind, name), ())
        }
        # Counted before this returns, so nothing sent after the change rides an old answer.
        for connection in affected:
            connection.changes += 1
    for connection in affected:
        connection.wake()


def keep_checking(
    connection: HTTPConnection,
    check: Callable[[], None],
    *,
    user_id: str | None,
    session_id: str | None = None,
) -> None:
    """Re-run *check* for as long as *connection* stays open.

    :param check: Blocking; raises :class:`ZofNeutralError` once access is gone. Any other
        error means the answer can't be read, which stops the connection too.
    :param user_id: Whose connection it is, for :func:`access_changed`.
    :param session_id: The chat it shows, for the same.
    """
    live = connection.scope.get(_SCOPE_KEY)
    if not isinstance(live, _Connection):
        _logger.error("live access checks are off: LiveAccessMiddleware is not installed")
        return
    workspace = current_workspace_id()
    names = (("user", user_id), ("session", session_id))
    live.start(check, [(workspace, kind, name) for kind, name in names if name is not None])


class _Connection:
    """One open HTTP response or WebSocket, checked once a route calls :func:`keep_checking`."""

    def __init__(self, ending: asyncio.Timeout) -> None:
        self.lost: ZofNeutralError | None = None
        self._ending = ending
        self._loop = asyncio.get_running_loop()
        self._check: Callable[[], None] | None = None
        self._context: contextvars.Context | None = None
        self._keys: list[_Key] = []
        self._one_at_a_time = asyncio.Lock()
        self._checked_at = float("-inf")
        self.changes = 0
        self._checked_changes = 0
        self._woken = asyncio.Event()
        self._watcher: asyncio.Task[None] | None = None

    def start(self, check: Callable[[], None], keys: list[_Key]) -> None:
        # A route that narrows its first check replaces it.
        self.stop()
        self._checked_at = float("-inf")
        self._check = check
        # The route's context names the person, workspace and sharing policy the check reads.
        self._context = contextvars.copy_context()
        self._keys = keys
        with _connections_lock:
            for key in keys:
                _connections.setdefault(key, set()).add(self)
        self._watcher = asyncio.create_task(self._watch(), name="live-access-watch")

    def stop(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
        with _connections_lock:
            for key in self._keys:
                held = _connections.get(key)
                if held is not None:
                    held.discard(self)
                    if not held:
                        del _connections[key]

    def wake(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._woken.set)
        except RuntimeError:
            _logger.debug("live connection's event loop already closed")

    async def hold(self) -> None:
        """Return while access stands; once it is gone, wait for the connection to be ended."""
        if self._check is None or self._fresh():
            return
        await self._recheck()
        if self.lost is not None:
            await asyncio.Event().wait()

    def _fresh(self) -> bool:
        return (
            self.lost is None
            and self._checked_changes == self.changes
            and time.monotonic() - self._checked_at < RECHECK_SECONDS
        )

    async def _recheck(self, *, idle: bool = False) -> None:
        check, context = self._check, self._context
        assert check is not None and context is not None
        async with self._one_at_a_time:
            while self.lost is None and not self._fresh():
                changes, started = self.changes, time.monotonic()
                try:
                    await self._loop.run_in_executor(None, context.run, check)
                except ZofNeutralError as error:
                    self._end(error)
                except Exception:
                    _logger.warning("could not re-check a live connection", exc_info=True)
                    if not idle:
                        self._end(ZofNeutralError(UNREADABLE, code=ErrorCode.STORAGE_UNAVAILABLE))
                    return
                else:
                    self._checked_at, self._checked_changes = started, changes
                    if changes == self.changes:
                        return

    def _end(self, error: ZofNeutralError) -> None:
        self.lost = error
        # The route may have returned while this was being read; then there is nothing to end.
        with contextlib.suppress(RuntimeError):
            self._ending.reschedule(self._loop.time())

    async def _watch(self) -> None:
        while self.lost is None:
            try:
                async with asyncio.timeout(IDLE_RECHECK_SECONDS):
                    await self._woken.wait()
            except TimeoutError:
                pass
            self._woken.clear()
            await self._recheck(idle=True)


class LiveAccessMiddleware:
    """End a connection when the access :func:`keep_checking` watches for it is gone."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        started = finished = event_stream = False
        live: _Connection | None = None

        async def guarded_send(message: Message) -> None:
            nonlocal started, finished, event_stream
            assert live is not None
            kind = message["type"]
            if kind in ("websocket.send", "http.response.start", "http.response.body"):
                await live.hold()
            if live.lost is not None:
                return
            if kind == "http.response.start":
                started = True
                event_stream = any(
                    name.lower() == b"content-type" and value.startswith(b"text/event-stream")
                    for name, value in message.get("headers", ())
                )
            elif kind == "http.response.body":
                finished = not message.get("more_body", False)
            elif kind == "websocket.close":
                finished = True
            await send(message)

        async def guarded_receive() -> Message:
            assert live is not None
            message = await receive()
            if message["type"] == "websocket.receive":
                await live.hold()
            elif message["type"] == "websocket.disconnect":
                nonlocal finished
                finished = True
            return message

        try:
            async with asyncio.timeout(None) as ending:
                live = _Connection(ending)
                scope[_SCOPE_KEY] = live
                await self._app(scope, guarded_receive, guarded_send)
        except Exception:
            if live is None or live.lost is None:
                raise
        finally:
            if live is not None:
                live.stop()
        if live.lost is None or finished:
            return
        if scope["type"] == "websocket":
            code, reason = _close_frame(live.lost)
            await send({"type": "websocket.close", "code": code, "reason": reason})
        elif not started:
            await _refuse(send, live.lost)
        elif event_stream:
            # No ``[DONE]``: the page reconnects and the refusal there tells it why.
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        # Any other body stays unfinished, so a cut download never looks complete.


def _close_frame(error: ZofNeutralError) -> tuple[int, str]:
    if error.code == ErrorCode.NOT_FOUND:
        return _WS_POLICY_VIOLATION, NO_ACCESS
    if error.code == ErrorCode.FORBIDDEN:
        return _WS_POLICY_VIOLATION, LOWERED
    # Redialing finds out: a tab that just changed its own password holds a new sign-in.
    reason = SIGNED_OUT if error.code == ErrorCode.UNAUTHORIZED else UNREADABLE
    return _WS_TRY_AGAIN_LATER, reason


async def _refuse(send: Send, error: ZofNeutralError) -> None:
    body = json.dumps({"error": {"code": str(error.code), "message": str(error)}}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(body))]
    await send({"type": "http.response.start", "status": error.http_status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})
