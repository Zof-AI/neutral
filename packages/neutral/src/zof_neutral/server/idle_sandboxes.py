"""Stop idle managed sandboxes, keeping their files, so a new one can take their slot.

Only providers whose sandboxes restart on their own files (``pauses_only_on_stop``) are
touched. Anything unreadable counts as in use. While a sandbox stops, messages and terminals
for its sessions wait, then wake it again through the normal path.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any

import cachetools

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.db.utils import now_epoch
from zof_neutral.db.workspace_cache import WorkspaceScopedCache
from zof_neutral.stores.host_store import Host, HostStore, ManagedSandboxScanCursor, host_is_live

if TYPE_CHECKING:
    from zof_neutral.onboarding.sandboxes.base import SandboxHostLauncher
    from zof_neutral.stores.conversation_store import ConversationStore, SessionActivity
    from zof_neutral.stores.entities import Conversation

_logger = logging.getLogger(__name__)

_SCAN_PAGE = 200
# A host with more sessions than this counts as in use rather than being read in full.
_MAX_SESSIONS = 200
_RUNNER_READ_TIMEOUT_S = 5.0
# A message just handed to a runner shows as a running turn a moment later.
_SETTLE_S = 10
# Whoever brought a runner online or closed a terminal gets this long to use the sandbox.
_HANDOVER_S = 60
# Neutral's own agent screen, which like a native agent's waits for messages.
_REPL_TERMINAL_NAME = "tui"


class IdleSandboxes:
    """Finds and stops the sandboxes nobody is using on this server."""

    def __init__(
        self, app_state: Any, conversations: ConversationStore, host_store: HostStore
    ) -> None:
        self._state = app_state
        self._conversations = conversations
        self._hosts = host_store
        # Host and session ids of each sandbox being stopped now.
        self._stopping: WorkspaceScopedCache[str, asyncio.Event] = WorkspaceScopedCache()
        # Session id -> open terminals and runner wakes.
        self._in_use: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
        # Sessions whose use ended within the last _HANDOVER_S.
        self._just_used: WorkspaceScopedCache[str, bool] = WorkspaceScopedCache(
            lambda: cachetools.TTLCache(maxsize=4096, ttl=_HANDOVER_S)
        )

    # ── what holds a sandbox ────────────────────────────

    async def wait_until_stopped(self, conv: Conversation) -> bool:
        """Wait out a stop of *conv*'s sandbox, so new work wakes it instead of being cut off.

        Returns whether it waited: then *conv* may be out of date.
        """
        ids = {
            conv.id,
            conv.host_id,
            conv.parent_conversation_id,
            conv.root_conversation_id,
            conv.side_chat_parent_id,
        } - {None, ""}
        waited = False
        while stopping := next((e for i in ids if (e := self._stopping.get(i))), None):
            waited = True
            await stopping.wait()
        return waited

    @asynccontextmanager
    async def using(self, conv: Conversation) -> AsyncIterator[bool]:
        """Keep *conv*'s sandbox running for this block; yields whether it waited out a stop."""
        # Counted and checked with no await between, so a stop sees one or the other.
        waited = await self.wait_until_stopped(conv)
        self._in_use[conv.id] = self._in_use.get(conv.id, 0) + 1
        try:
            yield waited
        finally:
            self._just_used[conv.id] = True
            left = self._in_use.get(conv.id, 1) - 1
            if left > 0:
                self._in_use[conv.id] = left
            else:
                self._in_use.pop(conv.id, None)

    @contextmanager
    def _hold(self, host_id: str, sessions: list[str]) -> Iterator[None]:
        done = asyncio.Event()
        held = [host_id, *sessions]
        for key in held:
            self._stopping[key] = done
        try:
            yield
        finally:
            for key in held:
                self._stopping.pop(key, None)
            done.set()

    # ── stopping ────────────────────────────────────────

    async def release_one(self, provider: str, keep_host_id: str) -> bool:
        """Stop *provider*'s longest-idle sandbox; whether one was stopped."""
        idle: list[tuple[int, int, Host]] = []
        cursor: ManagedSandboxScanCursor | None = None
        while True:
            page = await asyncio.to_thread(
                self._hosts.list_current_managed_sandbox_hosts_page,
                after=cursor,
                limit=_SCAN_PAGE,
            )
            for workspace_id, host in page:
                if (
                    host.sandbox_provider != provider
                    or host.host_id == keep_host_id
                    or host.deleted_at is not None
                ):
                    continue
                with workspace_scope(workspace_id):
                    if await self._stoppable(host) is None:
                        continue
                    since = await self._idle_since(host, await self._sessions(host.host_id))
                if since is not None:
                    idle.append((since, workspace_id, host))
            if len(page) < _SCAN_PAGE:
                break
            workspace_id, last = page[-1]
            assert last.sandbox_id is not None
            cursor = (last.sandbox_id, workspace_id, last.host_id)
        for _since, workspace_id, host in sorted(idle, key=lambda row: row[:2]):
            with workspace_scope(workspace_id):
                if await self.stop_if_idle(host):
                    return True
        return False

    async def stop_if_idle(self, host: Host, *, archived_session: str | None = None) -> bool:
        """Stop *host*'s sandbox unless it is in use; whether it was stopped.

        *archived_session* was just archived and torn down: then every session on the host
        must be archived too, and that one's own last status is not held against it.
        """
        from zof_neutral.server.managed_hosts import _resume_locks

        waking = _resume_locks.setdefault(host.host_id, asyncio.Lock())
        if waking.locked() or self._stopping.get(host.host_id) is not None:
            return False
        async with waking:
            launcher = await self._stoppable(host)
            sessions = await self._sessions(host.host_id)
            if launcher is None or not sessions:
                return False
            with self._hold(host.host_id, sessions):
                # Read again now that new work waits: it may have arrived since the listing.
                if await self._sessions(host.host_id) != sessions:
                    return False
                if await self._idle_since(host, sessions, archived_session) is None:
                    return False
                return await self._stop(host, sessions, launcher)

    async def _stoppable(self, host: Host) -> SandboxHostLauncher | None:
        """The launcher that can stop *host*'s sandbox, when it runs and would keep its files."""
        from zof_neutral.server.managed_hosts import _launcher_for_teardown

        try:
            launcher = _launcher_for_teardown(host, self._state.sandbox_config)
            if launcher is None or host.sandbox_id is None:
                return None
            capabilities = launcher.capabilities
            if not (
                capabilities.resume_stopped and getattr(capabilities, "pauses_only_on_stop", False)
            ):
                return None
            running = await asyncio.to_thread(launcher.is_running, host.sandbox_id)
        except Exception:
            _logger.warning("Could not read the sandbox of host %s", host.host_id, exc_info=True)
            return None
        return launcher if running is True else None

    async def _stop(self, host: Host, sessions: list[str], launcher: SandboxHostLauncher) -> bool:
        from zof_neutral.server.managed_hosts import is_move_claim
        from zof_neutral.server.routes._sessions.orchestration import (
            _stop_host_runner_intentionally,
        )

        current = await asyncio.to_thread(self._hosts.get_host, host.host_id)
        if current is None or current.sandbox_id != host.sandbox_id or host.sandbox_id is None:
            return False
        registry = getattr(self._state, "host_registry", None)
        try:
            activity = await asyncio.to_thread(self._conversations.get_session_activity, sessions)
            runners = {
                row.runner_id: session_id
                for session_id, row in activity.items()
                if row.runner_id and not is_move_claim(row.runner_id)
            }
            if registry is not None and registry.get(host.host_id) is not None:
                # Told first, so their sessions end quietly instead of as a lost connection.
                for runner_id, session_id in runners.items():
                    await _stop_host_runner_intentionally(
                        session_id,
                        host.host_id,
                        runner_id,
                        registry,
                        self._conversations,
                        host_session_recoverer=getattr(
                            self._state, "host_session_recoverer", None
                        ),
                    )
            await asyncio.to_thread(launcher.stop, host.sandbox_id)
        except Exception:
            _logger.warning(
                "Could not stop the idle sandbox of host %s", host.host_id, exc_info=True
            )
            return False
        if registry is not None and registry.deregister(host.host_id):
            await asyncio.to_thread(self._hosts.set_offline, host.host_id)
        _logger.info(
            "Stopped idle managed sandbox %s of host %s; its files are kept",
            host.sandbox_id,
            host.host_id,
        )
        return True

    # ── is it idle ──────────────────────────────────────

    async def _sessions(self, host_id: str) -> list[str]:
        """The host's sessions with their sub-agents and side chats; empty when unknown."""
        store = self._conversations
        try:
            found = await asyncio.to_thread(
                store.list_host_conversation_ids, host_id, limit=_MAX_SESSIONS + 1
            )
            seen = set(found)
            queue = list(found)
            while queue and len(seen) <= _MAX_SESSIONS:
                session_id = queue.pop()
                children = await asyncio.to_thread(
                    store.list_child_conversation_ids_page, session_id, limit=_MAX_SESSIONS + 1
                )
                side_chats = await asyncio.to_thread(
                    store.list_side_chat_ids, session_id, limit=_MAX_SESSIONS + 1
                )
                new = {child for child, _created in children} | set(side_chats)
                queue.extend(new - seen)
                seen |= new
        except Exception:
            _logger.warning("Could not list the sessions of host %s", host_id, exc_info=True)
            return []
        return sorted(seen) if len(seen) <= _MAX_SESSIONS else []

    async def _idle_since(
        self, host: Host, sessions: list[str], archived_session: str | None = None
    ) -> int | None:
        """When the sandbox was last used, or ``None`` while anything uses it."""
        if not sessions:
            return None
        try:
            activity = await asyncio.to_thread(self._conversations.get_session_activity, sessions)
            if set(activity) != set(sessions):
                return None
            if archived_session is not None and not await self._all_archived(host, activity):
                return None
            if await asyncio.to_thread(self._conversations.sessions_with_pending_inputs, sessions):
                return None
            others = [s for s in sessions if s != archived_session]
            for session_id in others:
                conv = await asyncio.to_thread(
                    self._conversations.get_conversation, session_id, label_keys=()
                )
                if (
                    conv is None
                    or conv.background_work_running
                    or activity[session_id].pending_elicitation_count
                ):
                    return None
            if not await self._runners_idle(host, {s: activity[s].runner_id for s in others}):
                return None
            # Read again: a turn may have started during the reads above.
            activity = await asyncio.to_thread(self._conversations.get_session_activity, sessions)
        except Exception:
            _logger.warning("Could not check whether host %s is idle", host.host_id, exc_info=True)
            return None
        # No await from here on, so work arriving now sees the stop and waits for it.
        if any(self._working(s, activity.get(s), s == archived_session) for s in sessions):
            return None
        since = max(row.updated_at for row in activity.values())
        settled = archived_session is not None or since <= now_epoch() - _SETTLE_S
        return since if settled else None

    async def _all_archived(self, host: Host, activity: dict[str, SessionActivity]) -> bool:
        bound = await asyncio.to_thread(
            self._conversations.list_host_conversation_ids, host.host_id, limit=_MAX_SESSIONS + 1
        )
        return all(s in activity and activity[s].archived is True for s in bound)

    def _working(self, session_id: str, row: SessionActivity | None, archived: bool) -> bool:
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache
        from zof_neutral.server.routes._sessions.orchestration import _session_is_starting

        tracker = getattr(self._state, "managed_launches", None)
        launch = tracker.get(session_id) if tracker is not None else None
        return (
            row is None
            or bool(self._in_use.get(session_id))
            or _session_is_starting(session_id)
            or (launch is not None and not launch.settled.is_set())
            or (
                not archived
                and (
                    session_id in self._just_used
                    or _session_status_from_cache(session_id, row.live_status) == "running"
                )
            )
        )

    async def _runners_idle(self, host: Host, runners: dict[str, str | None]) -> bool:
        """Whether no terminal is open in the sandbox and no call to its host is under way."""
        from zof_neutral.server.managed_hosts import is_move_claim
        from zof_neutral.server.routes._sessions.helpers import (
            _get_runner_client,
            _query_host_runner_status,
        )

        registry = getattr(self._state, "host_registry", None)
        connection = registry.get(host.host_id) if registry is not None else None
        if connection is None:
            # Connected to another server process, which alone knows what runs there.
            return not host_is_live(host)
        pending = (value for name, value in vars(connection).items() if name.startswith("pending"))
        if any(pending):
            return False
        router = getattr(self._state, "runner_router", None)
        for session_id, runner_id in runners.items():
            if not runner_id:
                continue
            if is_move_claim(runner_id):
                return False
            client = await _get_runner_client(session_id, router, for_control=True)
            if client is None:
                # Not connected: gone, or still starting or reconnecting.
                status = await _query_host_runner_status(connection, registry, runner_id)
                if status not in ("dead", "unknown"):
                    return False
                continue
            response = await asyncio.wait_for(
                client.get(
                    f"/v1/sessions/{session_id}/resources/terminals", params={"limit": "1000"}
                ),
                timeout=_RUNNER_READ_TIMEOUT_S,
            )
            if response.status_code == 404:
                continue
            response.raise_for_status()
            if any(_is_open_shell(item) for item in response.json().get("data") or ()):
                return False
        return True


def _is_open_shell(terminal: dict[str, Any]) -> bool:
    """Whether a running terminal is anything but the agent's own, which waits for messages."""
    from zof_neutral.native.native_coding_agents import native_coding_agent_for_terminal_name

    metadata = terminal.get("metadata") or {}
    name = metadata.get("terminal_name")
    own = metadata.get("session_key") == "main" and (
        name == _REPL_TERMINAL_NAME or native_coding_agent_for_terminal_name(name) is not None
    )
    return bool(metadata.get("running", True)) and not own
