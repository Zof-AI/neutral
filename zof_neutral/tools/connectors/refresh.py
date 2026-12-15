"""Connector tool lists: pure planning of a re-list, and the loop that keeps them fresh."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from mcp.types import Tool

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server.mcp_registry import SHARED_ACCOUNT_USER, McpUpstreamError
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.tools.connectors.policy import default_rule
from zof_neutral.tools.connectors.probe import (
    legacy_tool_schema_sha256,
    tool_risk,
    tool_schema_sha256,
)
from zof_neutral.tools.connectors.templates import ConnectorTemplate
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRisk,
)

if TYPE_CHECKING:
    from zof_neutral.server.mcp_registry import McpRegistry
    from zof_neutral.stores.connector_store import ConnectorStore, RefreshPlanner

_logger = logging.getLogger(__name__)

# Template tools are stored before any live listing; their first real schema is not a change.
UNLISTED_SCHEMA = "0" * 64
MAX_TOOLS = 500
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


@dataclass(frozen=True)
class RefreshPlan:
    tools: list[ConnectorTool]
    resets: list[RuleRow]
    new: list[str]
    changed: list[str]
    removed: list[str]


def _defaults(
    connector: Connector, template: ConnectorTemplate | None, tool: Tool
) -> tuple[ToolRisk, ConnectorSource]:
    # Only tools a reviewed entry file names keep template trust; others are judged as custom.
    if template is not None and tool.name in template.tools:
        return template.tools[tool.name], connector.source
    return tool_risk(tool.annotations), ConnectorSource.CUSTOM


def shown_text(value: str | None) -> str | None:
    """Upstream text cut to one short plain line, since a server may send anything."""
    if value is None:
        return None
    line = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127).strip()[:80]
    return line or None


def shown_title(tool: Tool) -> str | None:
    return shown_text(tool.title or (tool.annotations.title if tool.annotations else None))


def plan_refresh(
    connector: Connector,
    existing: list[ConnectorTool],
    listed: list[Tool],
    template: ConnectorTemplate | None,
    *,
    now: int,
    actor: str,
    review_new: bool = True,
) -> RefreshPlan:
    """New and changed tools get their default rule and wait for review; gone tools are hidden."""
    current = {t.name: t for t in existing if not t.removed}
    seen: dict[str, Tool] = {}
    for tool in listed:
        if _TOOL_NAME.match(tool.name) and tool.name not in seen and len(seen) < MAX_TOOLS:
            seen[tool.name] = tool
    tools: list[ConnectorTool] = []
    resets: list[RuleRow] = []
    new: list[str] = []
    changed: list[str] = []
    for name in sorted(seen):
        tool = seen[name]
        digest = tool_schema_sha256(tool)
        old = current.get(name)
        unchanged = (digest, legacy_tool_schema_sha256(tool), UNLISTED_SCHEMA)
        if old is not None and old.schema_sha256 in unchanged:
            tools.append(
                ConnectorTool(
                    connector.id,
                    name,
                    old.risk,
                    digest,
                    old.first_seen_at,
                    old.needs_review,
                    False,
                    shown_title(tool),
                )
            )
            continue
        risk, source = _defaults(connector, template, tool)
        (new if old is None else changed).append(name)
        first_seen = now if old is None else old.first_seen_at
        tools.append(
            ConnectorTool(
                connector.id, name, risk, digest, first_seen, review_new, False, shown_title(tool)
            )
        )
        rule = default_rule(source, risk).value
        resets.append(RuleRow(connector.id, name, "workspace", None, rule, actor, now))
    removed = sorted(set(current) - set(seen))
    return RefreshPlan(tools, resets, new, changed, removed)


REFRESH_ACTOR = "system"
REFRESH_EVERY_S = 6 * 3600
NO_ACCOUNT = "no_account"
UNAVAILABLE = "connector_unavailable"


class ConnectorUnavailable(Exception):
    """The catalog will not serve this connector (hidden id, unknown sign-in), so nothing lists."""


class RefreshBackend(Protocol):
    """The egress-guarded registry seen from the refresh: who has an account, and a listing."""

    @property
    def templates(self) -> Mapping[str, ConnectorTemplate]: ...

    def has_account(self, connector: Connector, user_id: str) -> bool: ...

    async def list_all_tools(self, connector: Connector, user_id: str) -> list[Tool]: ...


class RegistryRefreshBackend:
    """Lists through ``McpRegistry.execute``, so egress, credentials and token refresh apply."""

    def __init__(self, registry: McpRegistry, app_state: Any) -> None:
        self._registry = registry
        self._app_state = app_state

    @property
    def templates(self) -> Mapping[str, ConnectorTemplate]:
        return self._registry.catalog.templates

    def has_account(self, connector: Connector, user_id: str) -> bool:
        service = self._registry.catalog.service(connector.id, listing=True)
        if service is None:
            raise ConnectorUnavailable(connector.id)
        return self._registry.connected(service, user_id, self._app_state)

    async def list_all_tools(self, connector: Connector, user_id: str) -> list[Tool]:
        listed = await self._registry.execute(
            connector.id, user_id, self._app_state, all_tools=True
        )
        return list(listed)


def failure_kind(exc: BaseException) -> str:
    """A fixed code for the admin's health view; never text from the upstream."""
    if isinstance(exc, ConnectorUnavailable):
        return UNAVAILABLE
    if isinstance(exc, McpUpstreamError):
        if exc.kind == "egress":
            return "egress_refused"
        if exc.kind == "timeout":
            return "upstream_timeout"
        if exc.status_code in (401, 403):
            return "upstream_auth_failed"
        return "upstream_unavailable"
    if isinstance(exc, ConnectionError):
        return "not_connected"
    return "upstream_unavailable"


def backoff_s(failures: int, *, base_s: int, cap_s: int) -> int:
    """Doubles per consecutive failure from *base_s*, never past *cap_s*."""
    if failures <= 1:
        return min(base_s, cap_s)
    return min(cap_s, base_s * 2 ** min(failures - 1, 32))


@dataclass(frozen=True)
class RefreshReport:
    refreshed: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    #: Every enabled connector seen, due or not; backoff for anything else is dropped.
    present: set[str] = field(default_factory=set)


def _due(connector: Connector, now: int, every_s: int) -> bool:
    refreshed = connector.tools_refreshed_at
    return refreshed is None or refreshed > now or now - refreshed >= every_s


def _account(store: ConnectorStore, backend: RefreshBackend, connector: Connector) -> str | None:
    """The shared account when on, else the latest member who connected, else the creator."""
    if connector.shared_account:
        return SHARED_ACCOUNT_USER if backend.has_account(connector, SHARED_ACCOUNT_USER) else None
    if connector.sign_in is SignIn.NONE:
        return connector.created_by
    candidates = [*store.connected_members(connector.id), connector.created_by]
    for user_id in dict.fromkeys(candidates):
        if backend.has_account(connector, user_id):
            return user_id
    return None


async def _record_failure(
    store: ConnectorStore, connector: Connector, kind: str, now: int
) -> None:
    _logger.warning("Connector %s tool refresh failed: %s", connector.id, kind)
    try:
        await asyncio.to_thread(
            store.record_health, connector.id, ok=False, error_kind=kind, at=now
        )
    except Exception as exc:  # the next run records it again
        _logger.warning(
            "Connector %s health could not be recorded: %s", connector.id, type(exc).__name__
        )


def _planner(listed: list[Tool], template: ConnectorTemplate | None, now: int) -> RefreshPlanner:
    """Plans against the rows read under the store's lock, so a racing write is seen."""

    def plan(
        current: Connector, existing: list[ConnectorTool]
    ) -> tuple[list[ConnectorTool], list[RuleRow], dict[str, Any]]:
        planned = plan_refresh(current, existing, listed, template, now=now, actor=REFRESH_ACTOR)
        summary = {
            "listed": len(planned.tools),
            "new": planned.new,
            "changed": planned.changed,
            "removed": planned.removed,
        }
        return planned.tools, planned.resets, summary

    return plan


async def refresh_due(
    store: ConnectorStore,
    backend: RefreshBackend,
    *,
    now: int,
    every_s: int = REFRESH_EVERY_S,
    skip: Collection[str] = (),
) -> RefreshReport:
    """Re-list every due connector in the current workspace; a failure keeps the old list."""
    connectors, _ = await asyncio.to_thread(store.list_readable)
    report = RefreshReport()
    for connector in connectors:
        report.present.add(connector.id)
        if (
            connector.kind is not ConnectorKind.MCP
            or connector.source is ConnectorSource.OPERATOR
            or connector.id in skip
            or not _due(connector, now, every_s)
        ):
            continue
        listed: list[Tool] = []
        try:
            user_id = await asyncio.to_thread(_account, store, backend, connector)
            if user_id is None:
                kind: str | None = NO_ACCOUNT
            else:
                listed = await backend.list_all_tools(connector, user_id)
                kind = None
        except Exception as exc:  # every failure becomes a health code
            kind = failure_kind(exc)
        if kind is not None:
            report.failed[connector.id] = kind
            # Rechecked every tick until someone connects; only the change is worth an event.
            if not (kind == NO_ACCOUNT and connector.last_error_kind == NO_ACCOUNT):
                await _record_failure(store, connector, kind, now)
            continue
        template = (
            backend.templates.get(connector.template_id or "")
            if connector.source is ConnectorSource.TEMPLATE
            else None
        )

        try:
            await asyncio.to_thread(
                store.apply_refresh,
                connector.id,
                _planner(listed, template, now),
                at=now,
                actor=REFRESH_ACTOR,
                seen_refreshed_at=connector.tools_refreshed_at,
            )
        except Exception as exc:  # the old list stays; retried with backoff
            _logger.warning(
                "Connector %s tool refresh could not be saved: %s",
                connector.id,
                type(exc).__name__,
            )
            report.failed[connector.id] = "store_unavailable"
            continue
        report.refreshed.append(connector.id)
    return report


class RefreshLoop:
    """In-server worker: every tick, refresh each workspace's due connectors under its scope.

    Backoff lives in memory; a restart only means one earlier retry.
    """

    def __init__(
        self,
        store: ConnectorStore,
        backend: RefreshBackend,
        *,
        every_s: int = REFRESH_EVERY_S,
        tick_s: float = 300.0,
        base_backoff_s: int = 60,
        max_backoff_s: int = REFRESH_EVERY_S,
        clock: Callable[[], float] = time.time,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._store = store
        self._backend = backend
        self._every_s = every_s
        self._tick_s = tick_s
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s
        self._clock = clock
        self._jitter = jitter
        # (workspace, connector) -> (consecutive failures, not before)
        self._backoff: dict[tuple[int, str], tuple[int, float]] = {}
        self._task: asyncio.Task[None] | None = None

    async def run_once(self) -> None:
        try:
            workspaces = await asyncio.to_thread(self._store.workspace_ids)
        except Exception as exc:  # retried next tick
            _logger.warning("Connector refresh could not list workspaces: %s", type(exc).__name__)
            return
        listed = set(workspaces)
        for key in [k for k in self._backoff if k[0] not in listed]:
            del self._backoff[key]
        for workspace in workspaces:
            now = self._clock()
            waiting = {
                cid
                for (ws, cid), (_, until) in self._backoff.items()
                if ws == workspace and until > now
            }
            try:
                with workspace_scope(workspace):
                    report = await refresh_due(
                        self._store,
                        self._backend,
                        now=int(now),
                        every_s=self._every_s,
                        skip=waiting,
                    )
            except Exception as exc:  # one workspace never stops the others
                _logger.warning(
                    "Connector refresh failed for workspace %s: %s", workspace, type(exc).__name__
                )
                continue
            for key in [k for k in self._backoff if k[0] == workspace]:
                if key[1] not in report.present:
                    del self._backoff[key]
            for connector_id in report.refreshed:
                self._backoff.pop((workspace, connector_id), None)
            for connector_id, kind in report.failed.items():
                if kind == NO_ACCOUNT:
                    # No upstream call was made, so nothing to back off from.
                    continue
                key = (workspace, connector_id)
                failures = self._backoff.get(key, (0, 0.0))[0] + 1
                wait = backoff_s(failures, base_s=self._base_backoff_s, cap_s=self._max_backoff_s)
                self._backoff[key] = (failures, now + wait * (1 + 0.2 * self._jitter()))

    def waiting(self) -> set[tuple[int, str]]:
        """(workspace, connector) pairs that currently carry a backoff."""
        return set(self._backoff)

    def start(self) -> None:
        async def run() -> None:
            # Replicas start together; a random first wait spreads their ticks apart.
            await asyncio.sleep(self._tick_s * self._jitter())
            while True:
                try:
                    await self.run_once()
                except Exception as exc:  # the loop must outlive any one run
                    _logger.warning("Connector refresh run failed: %s", type(exc).__name__)
                await asyncio.sleep(self._tick_s * (0.9 + 0.2 * self._jitter()))

        self._task = asyncio.create_task(run(), name="connector-tool-refresh")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
