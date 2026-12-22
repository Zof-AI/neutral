"""WebSocket endpoint exposing an agent's live terminals to the browser.

This module hosts the resource-addressed terminal-attach route:

- ``WS /sessions/{session_id}/resources/terminals/{terminal_id}/attach``
  - open a bidirectional bridge between a browser xterm.js client
  and the runner-side tmux session named by ``terminal_id``.

Runner-aware execution
----------------------

Terminal state lives in whichever process owns the
:class:`TerminalRegistry` that ``sys_terminal_launch`` mutated:

- **In-process runner**: the server passes
  :func:`zof_neutral.runtime.get_terminal_registry` into
  :func:`zof_neutral.runner.create_runner_app`, so the registry is
  shared. The server resolves the terminal id locally and bridges
  tmux control mode in-process.
- **Out-of-process runner** over the WebSocket tunnel: the runner
  owns the tmux socket. The server proxies WebSocket frames over
  the tunnel via a multiplexed WS channel
  (``zof_neutral/server/_runner_ws_tunnel.py``), and the runner's
  resource-addressed WS route bridges tmux control mode.

The proxy uses a factory configured via
:func:`zof_neutral.runtime.set_runner_ws_factory` in the server
lifespan. When the factory is unset, the server route falls back
to resolving the terminal in the local registry.

Wire protocol on the WebSocket
------------------------------

- **Server → client**: terminal output is forwarded as *binary* WebSocket
  frames. xterm.js's ``term.write()`` accepts ``Uint8Array`` directly and runs
  it through its ANSI parser, so colors, cursor motion, alternate screen, and
  mouse modes work transparently. A text ``clipboard-write`` JSON frame may
  follow a tmux copy-mode selection.
- **Client → server**:
    - **Text frames** are JSON control messages such as
      ``{"type": "resize", "cols": N, "rows": M}``. Unknown shapes are
      ignored for forward compatibility.
    - **Binary frames** are raw input bytes forwarded to tmux. xterm.js's
      ``onData`` callback emits these for keystrokes, pasted text, and mouse
      reports.

Read-only mode
--------------

When the URL has ``?read_only=true``, binary input frames are dropped
silently at the server *and* the runner. The tmux control-mode client is not
attached with ``-r``: tmux >= 3.7 would then reject the harness's own
``send-keys`` whenever the viewer is the most recently active client.

Write attach is owner-only
--------------------------

A terminal is a single shared PTY driving one process that runs as the
session owner. Raw keystroke bytes carry no per-user identity, so input
typed by anyone other than the owner would be acted on — and, for the
agent's TUI, persisted into conversation history — as if the owner typed
it. To keep that attribution honest, an *interactive* (write) attach
requires ``LEVEL_OWNER``; non-owners can only attach read-only and drive
the agent through the chat composer, which carries the real sender's
identity. This holds uniformly for the agent's own terminal and for
user-launched shells, since both attach through this route.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Final

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, WebSocketException
from starlette import status

from zof_neutral.errors import ZofNeutralError
from zof_neutral.runtime import (
    get_runner_ws_factory,
    get_terminal_registry,
)
from zof_neutral.server._runner_ws_tunnel import (
    RunnerRuntimeSupportWSError,
    RunnerUnavailableWSError,
    WrongReplicaWSError,
)
from zof_neutral.server.auth import LEVEL_OWNER, LEVEL_READ, AuthProvider
from zof_neutral.server.routes._auth_helpers import keep_access, require_access
from zof_neutral.stores import ConversationStore
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.telemetry.debug_logging import debug_event, set_current_user_id
from zof_neutral.terminals.control_bridge import bridge_tmux_control_to_websocket
from zof_neutral.terminals.ws_common import (
    WS_CLOSE_INTERNAL_ERROR,
    WS_CLOSE_TERMINAL_DETACHED,
    WS_CLOSE_TERMINAL_NOT_FOUND,
    WS_CLOSE_WRONG_REPLICA,
)

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation

_logger = logging.getLogger(__name__)
# How often an open write attach re-reads its session, so a hand-off stops its typing.
_ROOM_RECHECK_SECONDS = 1.0
# How long a refused attach waits for the client to be ready to show why.
_FIRST_FRAME_WAIT_S = 2.0

_WS_CLOSE_TERMINAL_NOT_FOUND: Final[int] = WS_CLOSE_TERMINAL_NOT_FOUND
_WS_CLOSE_INTERNAL_ERROR: Final[int] = WS_CLOSE_INTERNAL_ERROR
_WS_CLOSE_WRONG_REPLICA: Final[int] = WS_CLOSE_WRONG_REPLICA
_WS_CLOSE_TRY_AGAIN_LATER: Final[int] = 1013
# Poll interval while an await_launch attach waits for a waking runner's tunnel.
_RUNNER_WS_RETRY_S: Final[float] = 0.1


def create_terminal_attach_router(
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
) -> APIRouter:
    """
    Build the router exposing the terminal-attach WebSocket route.

    Wired into the FastAPI app under the ``/v1`` prefix in
    :func:`zof_neutral.server.app.create_app`. The list/CRUD endpoints
    for terminals live on the sessions router under
    ``/v1/sessions/{id}/resources/terminals``; this module only owns
    the WebSocket bridge.

    :param auth_provider: Optional provider used to authenticate the
        WebSocket handshake. When ``None`` and permissions are disabled,
        attach behaves as before for single-user/local deployments.
    :param permission_store: Optional session permission store. When
        provided, a read-only attach requires read access and an
        interactive (write) attach requires owner access — only the
        session owner may type into the shared PTY.
    :param conversation_store: Conversation store used by permission checks.
    :returns: An :class:`APIRouter` carrying the attach route.
    """
    router = APIRouter()

    @router.websocket("/sessions/{session_id}/resources/terminals/{terminal_id}/attach")
    async def attach_terminal_by_resource_id(
        websocket: WebSocket,
        session_id: str,
        terminal_id: str,
        read_only: bool = Query(default=False),
        await_launch: bool = Query(default=False),
    ) -> None:
        """
        Attach to a terminal by resource id via WebSocket.

        Proxies to the runner's resource-addressed WS endpoint when a
        runner tunnel factory is installed, or falls back to resolving
        the terminal id locally and bridging in-process.

        :param websocket: The accepted FastAPI :class:`WebSocket`.
        :param session_id: Session/conversation identifier.
        :param terminal_id: Opaque terminal resource id,
            e.g. ``"terminal_bash_s1"``.
        :param read_only: Prevent terminal input when ``True``.
        :param await_launch: Wait briefly for a terminal whose create request
            is still in flight instead of closing as not found.
        """
        user_id = await _authorize_terminal_attach(
            websocket,
            session_id=session_id,
            read_only=read_only,
            auth_provider=auth_provider,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        typing_gate = None
        keystrokes = None
        if not read_only:
            refused = await _room_typing_closed(websocket, session_id, conversation_store)
            if refused is not None:
                await _end_closed_attach(websocket, refused)
                return
            view_only, keystrokes = await _room_input(websocket, session_id, conversation_store)
            if view_only:
                # The runner drops typing on a read-only attach too; this keeps it off the tunnel.
                read_only, keystrokes = True, _no_keys
            else:
                typing_gate = _room_typing_gate(websocket, session_id, conversation_store)
        # WebSockets bypass the HTTP middleware that attributes debug-log rows
        # to the request's user; this handler task is per-connection.
        set_current_user_id(user_id)
        attach_started_at = time.monotonic()
        await websocket.accept()
        _logger.info(
            "terminal attach connected for session %s terminal %s",
            session_id,
            terminal_id,
            extra=debug_event(
                "attach_terminal_by_resource_id",
                session_id=session_id,
                phase="connected",
                terminal_id=terminal_id,
                read_only=read_only,
            ),
        )

        idle = getattr(websocket.app.state, "idle_sandboxes", None)
        conv = (
            await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if idle is not None and conversation_store is not None
            else None
        )
        # An open terminal keeps the session's sandbox from being stopped as idle.
        async with idle.using(conv) if conv is not None else contextlib.nullcontext():
            await _attach(
                websocket,
                session_id,
                terminal_id,
                read_only=read_only,
                await_launch=await_launch,
                typing_gate=typing_gate,
                keystrokes=keystrokes,
                attach_started_at=attach_started_at,
            )

    async def _attach(
        websocket: WebSocket,
        session_id: str,
        terminal_id: str,
        *,
        read_only: bool,
        await_launch: bool,
        typing_gate: Callable[[], Awaitable[str | None]] | None,
        keystrokes: Callable[[bytes], bytes] | None,
        attach_started_at: float,
    ) -> None:
        """Bridge an accepted, authorized attach to its terminal until either side ends."""
        from zof_neutral.stores.entities.session_resources import (
            resolve_terminal_entry_by_resource_id,
            wait_for_terminal_entry_by_resource_id,
        )

        ws_factory = get_runner_ws_factory()
        if ws_factory is not None:
            from urllib.parse import urlencode

            query = {"read_only": "true" if read_only else "false"}
            if await_launch:
                query["await_launch"] = "true"
            qs = urlencode(query)
            runner_path = (
                f"/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach?{qs}"
            )
            try:
                runner_cm = (
                    await _wait_for_runner_ws(ws_factory, runner_path)
                    if await_launch
                    else await asyncio.to_thread(ws_factory, runner_path)
                )
            except WrongReplicaWSError:
                # Wrong-replica routing miss: the runner tunnel is bound but not
                # on this replica (the key routed here, but the host homed its
                # tunnel elsewhere). Signal 4400 so the client re-dials WITHOUT
                # the key and reaches the replica that holds the tunnel — the WS
                # analogue of the fetch path's keyless re-address on a 400.
                await websocket.close(
                    code=_WS_CLOSE_WRONG_REPLICA,
                    reason="host on another replica; retry without slice key",
                )
                return
            except RunnerUnavailableWSError:
                # The bound runner's tunnel is not connected yet; a transient
                # session state, so ask the client to re-dial with backoff.
                await websocket.close(
                    code=_WS_CLOSE_TRY_AGAIN_LATER,
                    reason="session runner is not connected",
                )
                return
            except RunnerRuntimeSupportWSError as exc:
                await websocket.close(
                    code=_WS_CLOSE_INTERNAL_ERROR,
                    reason=f"{exc.code}: upgrade host/runner or restore the session agent bundle",
                )
                return
            except Exception:  # noqa: BLE001
                await websocket.close(
                    code=_WS_CLOSE_INTERNAL_ERROR,
                    reason="runner attach factory failed",
                )
                return
            try:
                from zof_neutral.runtime import telemetry

                with telemetry.span(
                    "terminal.attach",
                    attributes={
                        "session.id": session_id,
                        "terminal.id": terminal_id,
                        "terminal.read_only": read_only,
                        "terminal.mode": "runner-proxy",
                    },
                ):
                    async with runner_cm as runner_ws:
                        await _shuttle_ws_frames(
                            websocket,
                            runner_ws,
                            on_first_output=lambda: _log_attach_first_output(
                                session_id, terminal_id, attach_started_at
                            ),
                            may_type=typing_gate,
                            keystrokes=keystrokes,
                        )
            except _RunnerWSClosed as closed:
                code = (
                    closed.code
                    if closed.code and closed.code >= 1000
                    else _WS_CLOSE_INTERNAL_ERROR
                )
                with contextlib.suppress(RuntimeError):
                    await websocket.close(
                        code=code,
                        reason=closed.reason or "",
                    )
            except Exception:  # noqa: BLE001
                with contextlib.suppress(RuntimeError):
                    await websocket.close(
                        code=_WS_CLOSE_INTERNAL_ERROR,
                        reason="runner attach proxy failed",
                    )
            return

        try:
            terminal_registry = get_terminal_registry()
        except RuntimeError:
            await websocket.close(
                code=_WS_CLOSE_TERMINAL_NOT_FOUND,
                reason="terminal registry not available",
            )
            return

        entry = resolve_terminal_entry_by_resource_id(
            session_id,
            terminal_id,
            terminal_registry,
        )
        if entry is None and await_launch:
            entry = await wait_for_terminal_entry_by_resource_id(
                session_id,
                terminal_id,
                terminal_registry,
            )
        if entry is None or not entry.instance.running or not await entry.instance.is_alive():
            await websocket.close(
                code=_WS_CLOSE_TERMINAL_NOT_FOUND,
                reason="terminal resource not found or not running",
            )
            return

        from zof_neutral.runtime import telemetry

        with telemetry.span(
            "terminal.attach",
            attributes={
                "session.id": session_id,
                "terminal.id": terminal_id,
                "terminal.read_only": read_only,
                "terminal.mode": "in-process",
            },
        ):
            await bridge_tmux_control_to_websocket(
                websocket,
                socket_path=str(entry.instance.socket_path),
                tmux_target=entry.instance.tmux_target,
                read_only=read_only,
                keystrokes=keystrokes,
            )

    return router


async def _authorize_terminal_attach(
    websocket: WebSocket,
    *,
    session_id: str,
    read_only: bool,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> str | None:
    """
    Authorize a terminal-attach WebSocket before accepting it, and for as long as it stays open.

    Interactive attaches write bytes to the shared PTY, which runs as the
    session owner and (for the agent's TUI) persists input into history
    under the owner's identity. Raw keystrokes carry no per-user
    attribution, so an interactive attach requires ``LEVEL_OWNER`` — only
    the owner can drive the terminal. Read-only attaches still expose
    terminal output, so read access is the minimum; non-owners attach
    read-only and send input through the chat composer (which carries the
    real sender's identity). When permissions are disabled
    (``permission_store is None``), preserve the existing
    single-user/dev behavior.

    :param websocket: The incoming FastAPI :class:`WebSocket`, used to
        resolve the caller's identity via *auth_provider*.
    :param session_id: Session/conversation identifier the attach
        targets, e.g. ``"conv_abc123"``.
    :param read_only: ``True`` for a view-only attach (requires
        ``LEVEL_READ``); ``False`` for an interactive write attach
        (requires ``LEVEL_OWNER``).
    :param auth_provider: Provider used to resolve the caller's user id
        from the WebSocket handshake. Required when *permission_store*
        is set.
    :param permission_store: Session permission store. ``None`` disables
        all checks (single-user/dev mode).
    :param conversation_store: Conversation store consulted by the
        access check. Required when *permission_store* is set.
    :returns: The caller's user id, or ``None`` when it cannot be resolved
        (only possible with permissions disabled).
    :raises WebSocketException: With ``WS_1008_POLICY_VIOLATION`` when
        auth is misconfigured, the caller is unauthenticated, or the
        caller lacks the required level for the requested mode.
    """
    if permission_store is None:
        return auth_provider.get_user_id(websocket) if auth_provider is not None else None
    if auth_provider is None or conversation_store is None:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="terminal attach authorization is not configured",
        )

    user_id = auth_provider.get_user_id(websocket)
    if user_id is None:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="authentication required",
        )

    required_level = LEVEL_READ if read_only else LEVEL_OWNER
    try:
        await require_access(
            user_id,
            session_id,
            required_level,
            permission_store,
            conversation_store,
        )
    except ZofNeutralError as exc:
        _logger.info(
            "Rejected terminal attach for session %s as user %s: %s",
            session_id,
            user_id,
            exc,
            extra=debug_event(
                "attach_terminal_by_resource_id", session_id=session_id, phase="rejected"
            ),
        )
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="not authorized",
        ) from exc
    keep_access(
        websocket,
        user_id,
        session_id,
        required_level,
        permission_store,
        conversation_store,
        auth_provider=auth_provider,
    )
    return user_id


async def _room_typing_closed(
    websocket: WebSocket, session_id: str, conversation_store: ConversationStore | None
) -> str | None:
    """Why typing is refused, or ``None``.

    Keystrokes land in the room's folder, which only Land changes once agents join.
    With collaboration on, a session whose room state can't be read is refused too.
    """
    from zof_neutral.server.room_direct_writes import collaboration_on

    if not collaboration_on(websocket.app.state):
        return None
    conv = await _read_room_state(websocket.app.state, session_id, conversation_store)
    return _room_typing_refusal(websocket.app.state, conv)


async def _read_room_state(
    app_state: object, session_id: str, conversation_store: ConversationStore | None
) -> Conversation | None:
    """The session as its room is now, or ``None`` when it can't be read."""
    from zof_neutral.server.room_direct_writes import settle_sub_agent

    if conversation_store is None:
        return None
    try:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        return conv and await settle_sub_agent(app_state, conversation_store, conv)
    except Exception:
        _logger.warning("Could not read room state for terminal attach", exc_info=True)
        return None


async def _end_closed_attach(websocket: WebSocket, reason: str) -> None:
    """Show *reason* and close as "detached"; terminal launchers retry every other refusal."""
    await websocket.accept()
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
        await websocket.send_bytes(f"\r\n{reason}\r\n".encode())
        # A launcher sends its size before it starts printing; closed sooner, it shows nothing.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(websocket.receive(), _FIRST_FRAME_WAIT_S)
        await websocket.close(code=WS_CLOSE_TERMINAL_DETACHED, reason=reason)


def _room_typing_refusal(app_state: object, conv: Conversation | None) -> str | None:
    """Why typing into *conv*'s terminal is refused, or ``None``; an unread session is refused."""
    from zof_neutral.server.room_direct_writes import (
        ROOM_TERMINAL_CLOSED,
        room_closed_sentence,
        room_closed_to_direct_writes,
    )

    if conv is None:
        return ROOM_TERMINAL_CLOSED
    if not room_closed_to_direct_writes(app_state, conv.labels):
        return None
    return _fits_close_reason(room_closed_sentence(conv.labels, ROOM_TERMINAL_CLOSED))


def _fits_close_reason(reason: str) -> str:
    """A close reason fits 123 bytes; a longer one falls back to the room's sentence."""
    from zof_neutral.server.room_direct_writes import ROOM_TERMINAL_CLOSED

    return reason if len(reason.encode()) <= 123 else ROOM_TERMINAL_CLOSED


def _room_typing_gate(
    websocket: WebSocket, session_id: str, conversation_store: ConversationStore | None
) -> Callable[[], Awaitable[str | None]] | None:
    """Re-check an open write attach, so a hand-off or rooms turned on since stop its typing.

    Every frame asks this process's hand-off marks, with no I/O; the rooms switch and the label
    are re-read at most every :data:`_ROOM_RECHECK_SECONDS`, for a change made since or elsewhere.
    """
    from zof_neutral.server.feature_flags import Feature, FeatureFlags
    from zof_neutral.server.neutral_room_mode import follows_room_mode
    from zof_neutral.server.neutral_rooms import HANDED_OFF_LABEL
    from zof_neutral.server.room_direct_writes import (
        ROOM_AGENT_TERMINAL_CLOSED,
        handed_off_here,
        handed_off_sentence,
    )

    flags = getattr(websocket.app.state, "feature_flags", None)
    if not isinstance(flags, FeatureFlags) or not flags.enabled(Feature.ROOM_COLLABORATION):
        # The deployment turned rooms off, which no admin can change while this is open.
        return None
    checked = time.monotonic()

    async def refusal() -> str | None:
        nonlocal checked
        successor = handed_off_here(session_id)
        now = time.monotonic()
        if successor is None and now - checked < _ROOM_RECHECK_SECONDS:
            return None
        checked = now
        if successor is not None:
            return _fits_close_reason(handed_off_sentence({HANDED_OFF_LABEL: successor}))
        conv = await _read_room_state(websocket.app.state, session_id, conversation_store)
        closed = _room_typing_refusal(websocket.app.state, conv)
        if closed is None and conv is not None and conversation_store is not None:
            # It joined a room since it opened: its room labels are saved after it starts.
            if await asyncio.to_thread(follows_room_mode, conversation_store, conv):
                return ROOM_AGENT_TERMINAL_CLOSED
        return closed

    return refusal


# The keys that cycle an agent's mode: Shift+Tab as xterm, kitty and modifyOtherKeys send it,
# and Alt+M, Claude Code's other binding for it.
_MODE_CYCLE = re.compile(
    rb"\x1b\[Z|\x1b\[9;2(?::\d+)?u|\x1b\[27;2;9~|\x1b[mM]|\x1b\[(?:109|77);3(?::\d+)?u"
)
# Longer than any sequence above, so one split across frames is still seen whole.
_MODE_CYCLE_TAIL = 16


def without_mode_cycle(data: bytes) -> bytes:
    """*data* without the mode-cycle keys, so typing can't move an agent out of the room's mode."""
    return _MODE_CYCLE.sub(b"", data)


def _no_keys(data: bytes) -> bytes:
    del data
    return b""


class ModeCycleFilter:
    """:func:`without_mode_cycle` across frames: a key split over two frames is dropped too.

    It remembers the last bytes it let through, so the end of a split key is dropped
    without holding back a lone Esc.
    """

    def __init__(self) -> None:
        self._sent = b""

    def __call__(self, data: bytes) -> bytes:
        seen = self._sent + data
        start = len(self._sent)
        kept = bytearray()
        at = start
        for match in _MODE_CYCLE.finditer(seen):
            if match.end() <= start:
                continue
            kept += seen[at : max(at, match.start())]
            at = max(at, match.end())
        kept += seen[at:]
        self._sent = (self._sent + bytes(kept))[-_MODE_CYCLE_TAIL:]
        return bytes(kept)


async def _room_input(
    websocket: WebSocket, session_id: str, conversation_store: ConversationStore | None
) -> tuple[bool, Callable[[bytes], bytes] | None]:
    """Whether typing into *session_id* only views it, and the filter for what is typed.

    A room agent follows its room, so its terminal takes no keys: a prompt, ``!`` command or
    ``/permissions`` typed there would skip the room's approvals. Unsure counts as a room agent.
    """
    from zof_neutral.server.neutral_room_mode import follows_room_mode, in_room

    if conversation_store is None:
        return False, ModeCycleFilter()
    conv = await _read_room_state(websocket.app.state, session_id, conversation_store)
    if conv is None:
        return True, None
    try:
        agent, room = await asyncio.to_thread(
            lambda: (
                follows_room_mode(conversation_store, conv),
                in_room(conversation_store, conv),
            )
        )
    except Exception:  # noqa: BLE001 - unsure keeps the room's mode
        return True, None
    if agent:
        return True, None
    return False, ModeCycleFilter() if room else None


def _log_attach_first_output(session_id: str, terminal_id: str, started_at: float) -> None:
    """Log how long an attach took to deliver its first terminal output."""
    _logger.info(
        "terminal attach delivered first output",
        extra=debug_event(
            "terminal_attach_first_output",
            session_id=session_id,
            terminal_id=terminal_id,
            first_output_ms=round((time.monotonic() - started_at) * 1000),
        ),
    )


async def _wait_for_runner_ws(ws_factory: Callable[[str], Any], runner_path: str) -> Any:
    """Open the runner WS once its tunnel connects, for a shell create in flight.

    The create may be waking the session's runner, so an unavailable tunnel
    is retried until :data:`TERMINAL_LAUNCH_ATTACH_WAIT_S` instead of closing.
    """
    from zof_neutral.stores.entities import session_resources

    loop = asyncio.get_running_loop()
    deadline = loop.time() + session_resources.TERMINAL_LAUNCH_ATTACH_WAIT_S
    while True:
        try:
            return await asyncio.to_thread(ws_factory, runner_path)
        except RunnerUnavailableWSError:
            if loop.time() >= deadline:
                raise
            await asyncio.sleep(_RUNNER_WS_RETRY_S)


class _RunnerWSClosed(Exception):
    """Carries a runner-side close so the browser side mirrors it."""

    def __init__(self, code: int | None, reason: str | None) -> None:
        super().__init__(f"runner WS closed: code={code} reason={reason!r}")
        self.code = code
        self.reason = reason


async def _shuttle_ws_frames(
    browser_ws: WebSocket,
    runner_ws: object,
    on_first_output: Callable[[], None] | None = None,
    may_type: Callable[[], Awaitable[str | None]] | None = None,
    keystrokes: Callable[[bytes], bytes] | None = None,
) -> None:
    """
    Forward frames between *browser_ws* (FastAPI) and *runner_ws*
    (websockets client connection) until either side closes.

    The two libraries use slightly different APIs:

    - FastAPI: ``await ws.receive()`` returns a dict with ``text``
      or ``bytes``. Sends are :meth:`WebSocket.send_text` and
      :meth:`WebSocket.send_bytes`.
    - :mod:`websockets`: ``await ws.recv()`` returns ``str`` or
      ``bytes``; ``await ws.send(data)`` accepts either.

    We translate at the boundary. When either side raises, we
    cancel the other task and let the outer ``finally`` close the
    browser-side WS.

    :param browser_ws: The browser-facing FastAPI WebSocket.
    :param runner_ws: The runner-facing websockets client.
    :param on_first_output: Called once, after the first terminal output
        reaches the browser.
    :param may_type: Before each browser frame, the reason to refuse it; a reason closes
        the attach with it.
    :param keystrokes: Rewrites each typed frame before it reaches the terminal.
    """
    from websockets.exceptions import ConnectionClosed

    async def _browser_to_runner() -> None:
        try:
            while True:
                msg = await browser_ws.receive()
                msg_type = msg.get("type")
                if msg_type == "websocket.disconnect":
                    return
                text = msg.get("text")
                data = msg.get("bytes")
                if may_type is not None and (refused := await may_type()) is not None:
                    raise _RunnerWSClosed(WS_CLOSE_TERMINAL_DETACHED, refused)
                if text is not None:
                    await runner_ws.send(text)  # type: ignore[attr-defined]
                elif data is not None:
                    if keystrokes is not None:
                        data = keystrokes(data)
                        if not data:
                            continue
                    await runner_ws.send(data)  # type: ignore[attr-defined]
        except WebSocketDisconnect:
            return
        except ConnectionClosed:
            return

    async def _runner_to_browser() -> None:
        first_output_callback = on_first_output
        try:
            while True:
                msg = await runner_ws.recv()  # type: ignore[attr-defined]
                if isinstance(msg, bytes | bytearray | memoryview):
                    data = bytes(msg)
                    await browser_ws.send_bytes(data)
                    # Binary frames carry pane output; text frames are control
                    # JSON (e.g. tmux replies sent before any output).
                    if data and first_output_callback is not None:
                        first_output_callback()
                        first_output_callback = None
                else:
                    await browser_ws.send_text(msg)
        except ConnectionClosed as cc:
            # Surface the runner-side close code so the browser
            # mirrors it (4404 for missing terminal, etc.). Use
            # ``rcvd`` rather than the deprecated ``code`` / ``reason``
            # attributes so we read what the peer actually sent
            # (``sent`` would be the close we transmitted).
            rcvd = cc.rcvd
            code = rcvd.code if rcvd is not None else None
            reason = rcvd.reason if rcvd is not None else None
            raise _RunnerWSClosed(code, reason) from cc

    b2r = asyncio.create_task(_browser_to_runner())
    r2b = asyncio.create_task(_runner_to_browser())

    runner_closed: _RunnerWSClosed | None = None
    try:
        done, pending = await asyncio.wait(
            {b2r, r2b},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in done:
            exc = task.exception()
            if isinstance(exc, _RunnerWSClosed):
                runner_closed = exc
            elif exc is not None:
                _logger.warning("terminal-attach proxy: task crashed: %r", exc)
    finally:
        # Cancelled when the viewer's access ends, which skips the cleanup above.
        b2r.cancel()
        r2b.cancel()
        if runner_closed is not None:
            raise runner_closed
