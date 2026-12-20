"""The runner's part of a room taking over a session: nobody types into its terminals by hand."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from zof_neutral.native import policy_allow_cache
from zof_neutral.native.native_coding_agents import native_coding_agent_for_terminal_name
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF, ROOMS_ON_HEADER
from zof_neutral.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from zof_neutral.stores.entities.session_resources import terminal_resource_id
from zof_neutral.terminals.typing_closure import (
    close_terminal_typing,
    disconnect_writers,
    press_in_closed_terminal,
    reopen_terminal_typing,
)

if TYPE_CHECKING:
    from zof_neutral.runner.resource_registry import SessionResourceRegistry
    from zof_neutral.terminals.registry import TerminalListEntry

_logger = logging.getLogger(__name__)

# Longer than a join may take between closing and saving its agent (see ``RoomService.add``).
_CHECK_AFTER_S = 60.0
_MAX_RETRY_S = 60.0
_ASKED_AT_ONCE = 8
_BETWEEN_KEYS_S = 0.5
# A room's own labels and its agents' ("neutral.room", "neutral.room.*", "neutral.agent.*").
_ROOM_LABELS = ("neutral.room", "neutral.agent.")
DIRECT_TYPING_REFUSED = "This session is in a room. Reload to type through the room's checks."
# Detaching every writer at once is lossy on older tmux (3.4), so sweep again soon.
_SWEEP_EVERY_S = 1.0


class RoomTyping:
    """Closes a session to typing when its room asks, and reopens it when the room is done.

    The server asks for both. A request or its answer can be lost, so after closing, and when the
    server is reachable again, the runner also asks whether typing is still closed.
    """

    def __init__(self, resources: SessionResourceRegistry, server_client: httpx.AsyncClient):
        self._resources = resources
        self._server = server_client
        self._locks: dict[str, asyncio.Lock] = {}
        self._checks: dict[str, asyncio.Task[None]] = {}
        self._sweeps: dict[str, asyncio.Task[None]] = {}
        self._closed_at: dict[str, float] = {}
        # Sessions here with a room's labels: typing into them must pass the server's checks.
        self._room_sessions: set[str] = set()
        # The folder of a session's prompt hook, by its agent's terminal name.
        self.hook_dir: Callable[[str, str], Awaitable[Path | None]] | None = None

    def _lock(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def _entries(self, session_id: str) -> list[TerminalListEntry]:
        terminals = self._resources.terminal_registry
        return [] if terminals is None else terminals.list_for_conversation(session_id)

    def _is_own(self, session_id: str, entry: TerminalListEntry) -> bool:
        """Whether *entry* is the terminal the session's agent runs in."""
        terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
        return self._resources.terminal_resource_role(session_id, terminal_id) is not None or (
            entry.session_key == "main"
            and native_coding_agent_for_terminal_name(entry.terminal_name) is not None
        )

    async def close(self, session_id: str, room: str | None = None) -> dict[str, Any]:
        """End typing into *session_id*; ``closed`` only when nothing typed can reach it.

        The agent's own terminal stays for viewers. Every other shell runs in the folder the
        room now owns, so it is closed, and none starts until the session reopens. *room* is
        where to write instead, for a sub-agent of the room's agent.
        """
        terminals = self._resources.terminal_registry
        if terminals is None:
            return {"closed": True, "terminals": []}
        async with self._lock(session_id):
            terminals.set_typing_closed(session_id, True, room=room)
            self._closed_at[session_id] = time.monotonic()
            self._check_later(session_id)
            self._sweep_later(session_id)
            closed: list[str] = []
            done = True
            for entry in self._entries(session_id):
                if self._is_own(session_id, entry):
                    await self._forget_allowed_prompts(session_id, entry.terminal_name)
                    done = await self._close_own(entry, session_id) and done
                    continue
                terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
                await self._resources.close_terminal(session_id, terminal_id)
                # A close that timed out leaves the shell running, so it is asked, not assumed.
                if await entry.instance.is_alive():
                    done = False
                else:
                    closed.append(terminal_id)
            return {"closed": done, "terminals": closed}

    async def _close_own(self, entry: TerminalListEntry, session_id: str) -> bool:
        terminals = self._resources.terminal_registry
        room = session_id if terminals is None else terminals.typing_room(session_id)
        return await close_terminal_typing(entry.instance, room)

    async def _forget_allowed_prompts(self, session_id: str, terminal_name: str) -> None:
        """Have the agent's prompt hook ask the server about its next prompt, whatever it heard."""
        bridge_dir = await self.hook_dir(session_id, terminal_name) if self.hook_dir else None
        if bridge_dir is not None and bridge_dir.is_dir():
            await asyncio.to_thread(policy_allow_cache.invalidate, bridge_dir)

    async def starting(self, session_id: str, labels: Mapping[str, str]) -> None:
        """Close a room that already had agents before this runner's terminals open.

        What an earlier runner closed went with it. Only a session with a room's labels is asked
        about, and the server decides: an older one, or one with rooms off, leaves it open.
        """
        # Here, as it loads much of the server and most runners never close typing.
        from zof_neutral.server.neutral_rooms import AGENT_LABEL_PREFIX, ROOM_SUB_AGENT_LABEL

        if any(label.startswith(_ROOM_LABELS) for label in labels):
            self._room_sessions.add(session_id)
        terminals = self._resources.terminal_registry
        if (
            terminals is None
            or terminals.typing_closed(session_id)
            or not any(
                label.startswith((AGENT_LABEL_PREFIX, ROOM_SUB_AGENT_LABEL)) for label in labels
            )
        ):
            return
        closed, _ = await self._asked(session_id, unsaid=False)
        if closed is not False:
            await self.close(session_id, labels.get(ROOM_SUB_AGENT_LABEL))

    def direct_typing_refusal(self, session_id: str) -> str | None:
        """Why the loopback listener takes no typing into *session_id*, or ``None``.

        Only the server's relay knows a room's rules, so a runner that hosts a room's session
        sends all typing through it; its other sessions are that session's sub-agents.
        """
        del session_id
        return DIRECT_TYPING_REFUSED if self._room_sessions else None

    async def reopen(self, session_id: str) -> None:
        """Let people type into *session_id* again; the shells closed meanwhile stay closed."""
        async with self._lock(session_id):
            if not await self._reopen(session_id):
                self._check_later(session_id)

    async def _reopen(self, session_id: str) -> bool:
        """Whether every terminal took input again; if not, the session stays closed."""
        terminals = self._resources.terminal_registry
        if terminals is None or not terminals.typing_closed(session_id):
            return True
        if not await self._open_terminals(session_id):
            return False
        terminals.set_typing_closed(session_id, False)
        self._closed_at.pop(session_id, None)
        self._stop_sweep(session_id)
        # Again, for an agent's terminal that started meanwhile and was closed as it did.
        if not await self._open_terminals(session_id):
            terminals.set_typing_closed(session_id, True)
            return False
        return True

    async def _open_terminals(self, session_id: str) -> bool:
        return all(
            [await reopen_terminal_typing(entry.instance) for entry in self._entries(session_id)]
        )

    def _check_later(self, session_id: str) -> None:
        """Start asking the server about *session_id*, replacing an earlier question."""
        earlier = self._checks.pop(session_id, None)
        if earlier is not None and earlier is not asyncio.current_task():
            earlier.cancel()
        task = asyncio.create_task(self._check(session_id), name=f"room-typing-{session_id}")
        self._checks[session_id] = task
        task.add_done_callback(
            lambda done: (
                self._checks.pop(session_id, None)
                if self._checks.get(session_id) is done
                else None
            )
        )

    def _sweep_later(self, session_id: str) -> None:
        """Start turning away late attachers, replacing an earlier sweep."""
        earlier = self._sweeps.pop(session_id, None)
        if earlier is not None and earlier is not asyncio.current_task():
            earlier.cancel()
        task = asyncio.create_task(self._sweep(session_id), name=f"room-typing-sweep-{session_id}")
        self._sweeps[session_id] = task
        task.add_done_callback(
            lambda done: (
                self._sweeps.pop(session_id, None)
                if self._sweeps.get(session_id) is done
                else None
            )
        )

    def _stop_sweep(self, session_id: str) -> None:
        task = self._sweeps.pop(session_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _sweep(self, session_id: str) -> None:
        """Disconnect writers who attached after the close, until the session reopens."""
        terminals = self._resources.terminal_registry
        while terminals is not None and terminals.typing_closed(session_id):
            await asyncio.sleep(_SWEEP_EVERY_S)
            async with self._lock(session_id):
                if not terminals.typing_closed(session_id):
                    return
                room = terminals.typing_room(session_id) or session_id
                for entry in self._entries(session_id):
                    if self._is_own(session_id, entry):
                        with contextlib.suppress(Exception):
                            await disconnect_writers(entry.instance, room)

    async def _check(self, session_id: str) -> None:
        """Ask until the server says; while it can't, the session stays closed."""
        await asyncio.sleep(_CHECK_AFTER_S)
        wait = 1.0
        while not await self.settle(session_id):
            await asyncio.sleep(wait)
            wait = min(wait * 2, _MAX_RETRY_S)

    async def settle(self, session_id: str) -> bool:
        """Open or close *session_id* as the server says; whether that is settled now.

        Never soon after it closed, as its agent may still be joining: its own check asks later.
        """
        terminals = self._resources.terminal_registry
        async with self._lock(session_id):
            if time.monotonic() - self._closed_at.get(session_id, -math.inf) < _CHECK_AFTER_S:
                return False
            shut = terminals is not None and terminals.typing_closed(session_id)
            # A server too old to say leaves an open chat open, so it isn't asked again.
            closed, room = await self._asked(session_id, unsaid=None if shut else False)
            if closed is False:
                return await self._reopen(session_id)
            if closed is None or terminals is None or shut:
                return closed is not None
        # Rooms were off when its agents joined, or were switched off and on again since.
        return bool((await self.close(session_id, room))["closed"])

    async def _asked(
        self, session_id: str, *, unsaid: bool | None = None
    ) -> tuple[bool | None, str | None]:
        """Whether the server keeps this session closed to typing, and where to write instead.

        ``None`` when it can't say; *unsaid* is the answer of a server too old to have one.
        """
        from zof_neutral.server.neutral_rooms import ROOM_SUB_AGENT_LABEL

        try:
            resp = await self._server.get(
                f"/v1/sessions/{quote(session_id, safe='')}/labels", timeout=5.0
            )
            if resp.status_code == 404:
                return False, None
            if resp.status_code != 200:
                return None, None
            body = resp.json()
            closed = body.get("typing_closed", unsaid)
            room = body.get("labels", {}).get(ROOM_SUB_AGENT_LABEL)
            return closed if isinstance(closed, bool) else None, room
        except Exception:
            _logger.debug("could not ask about room %s", session_id, exc_info=True)
            return None, None

    async def server_is_back(self) -> None:
        """Ask again about every session with terminals, as its room may have changed meanwhile."""
        terminals = self._resources.terminal_registry
        if terminals is None:
            return
        at_once = asyncio.Semaphore(_ASKED_AT_ONCE)

        async def ask(session_id: str) -> None:
            settled = False
            async with at_once:
                try:
                    settled = await self.settle(session_id)
                except Exception:
                    # The rest of the reconnect's work must still run.
                    _logger.warning("could not settle typing in %s", session_id, exc_info=True)
            if not settled and session_id not in self._checks:
                self._check_later(session_id)

        sessions = {*terminals.typing_closed_sessions(), *terminals.active_conversation_ids()}
        await asyncio.gather(*(ask(session_id) for session_id in sorted(sessions)))

    async def press(self, session_id: str, keys: Sequence[str]) -> None:
        """Press this runner's own *keys* in *session_id*'s agent, if typing there is closed."""
        terminals = self._resources.terminal_registry
        if terminals is None:
            return
        async with self._lock(session_id):
            if not terminals.typing_closed(session_id):
                return
            for entry in self._entries(session_id):
                if not self._is_own(session_id, entry):
                    continue
                for pressed, key in enumerate(keys):
                    if pressed:
                        # An agent that needs two presses ignores the second if it comes at once.
                        await asyncio.sleep(_BETWEEN_KEYS_S)
                    await press_in_closed_terminal(entry.instance, key)


def register_room_typing_routes(
    app: FastAPI, typing: RoomTyping | None, *, features: FeatureFlags | None = None
) -> None:
    """Serve closing and reopening typing for a session on this runner."""
    # Registered while off too: a 404 would read as an older runner.
    local = (features or resolve_feature_flags()).enabled(Feature.ROOM_COLLABORATION)

    @app.post("/v1/sessions/{session_id}/neutral/close_typing")
    async def neutral_close_typing(session_id: str, request: Request) -> JSONResponse:
        # The server decides whether rooms are on, as for the other room steps.
        if request.headers.get(ROOMS_ON_HEADER) != "on" and not local:
            return JSONResponse(
                status_code=409, content={"error": "room_git", "detail": COLLABORATION_OFF}
            )
        if typing is None:
            return JSONResponse({"closed": True, "terminals": []})
        try:
            body = await request.json()
            room = body.get("room") if isinstance(body, dict) else None
            return JSONResponse(
                await typing.close(session_id, room if isinstance(room, str) else None)
            )
        except Exception:
            _logger.warning("could not close typing in session %s", session_id, exc_info=True)
            return JSONResponse({"closed": False, "terminals": []})

    @app.post("/v1/sessions/{session_id}/neutral/reopen_typing")
    async def neutral_reopen_typing(session_id: str) -> JSONResponse:
        if typing is not None:
            await typing.reopen(session_id)
        return JSONResponse({"reopened": True})
