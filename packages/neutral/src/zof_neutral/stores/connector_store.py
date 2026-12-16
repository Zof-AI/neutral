"""Workspace-scoped store for the connector catalog, with an audit event on every write."""

from __future__ import annotations

import builtins
import json
import logging
from collections.abc import Callable, Sequence
from typing import Any, Literal, cast

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from zof_neutral.db.db_models import (
    SqlConnection,
    SqlConnector,
    SqlConnectorEvent,
    SqlConnectorRule,
    SqlConnectorTool,
    current_workspace_id,
)
from zof_neutral.db.enum_codecs import (
    decode_connector_kind,
    decode_connector_sign_in,
    decode_connector_source,
    decode_connector_tool_risk,
    encode_connector_kind,
    encode_connector_sign_in,
    encode_connector_source,
    encode_connector_tool_risk,
)
from zof_neutral.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
    schema_options,
)
from zof_neutral.tools.connectors.policy import rule_would_loosen
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRisk,
)

_logger = logging.getLogger(__name__)

# Another writer took the same row id; the loser retries with a fresh one.
_ID_RETRIES = 3

#: Written when a member stores their own account; refresh lists tools as the latest one.
MEMBER_CONNECTED = "connector.member_connected"
_MEMBER_CANDIDATES = 20

# (tools, rule resets, event summary) for a re-list, or None to leave the connector alone.
type RefreshPlanner = Callable[
    [Connector, builtins.list[ConnectorTool]],
    tuple[builtins.list[ConnectorTool], builtins.list[RuleRow], dict[str, Any]] | None,
]


class ConnectorExistsError(Exception):
    """A connector with this id already exists in the workspace."""


class ConnectorNotFoundError(Exception):
    """No connector with this id in the current workspace."""


class RuleWouldLoosenError(Exception):
    """A rule saved as stricter-only is looser than the stored one, or that one is unreadable."""


def _to_connector(row: SqlConnector) -> Connector:
    return Connector(
        id=row.id,
        workspace_id=row.workspace_id,
        kind=ConnectorKind(decode_connector_kind(row.kind)),
        title=row.title,
        url=row.url,
        sign_in=SignIn(decode_connector_sign_in(row.sign_in)),
        source=ConnectorSource(decode_connector_source(row.source)),
        template_id=row.template_id,
        template_version=row.template_version,
        shared_account=row.shared_account,
        egress_host=row.egress_host,
        created_by=row.created_by,
        created_at=row.created_at,
        tools_refreshed_at=row.tools_refreshed_at,
        last_ok_at=row.last_ok_at,
        last_error_kind=row.last_error_kind,
        disabled=row.disabled,
    )


def _to_tool(row: SqlConnectorTool) -> ConnectorTool:
    return ConnectorTool(
        connector_id=row.connector_id,
        name=row.name,
        risk=None if row.risk is None else ToolRisk(decode_connector_tool_risk(row.risk)),
        schema_sha256=row.schema_sha256,
        first_seen_at=row.first_seen_at,
        needs_review=row.needs_review,
        removed=row.removed,
        title=row.title,
    )


def _to_rule(row: SqlConnectorRule) -> RuleRow:
    return RuleRow(
        connector_id=row.connector_id,
        tool=row.tool,
        scope=cast("Literal['workspace', 'user']", row.scope),
        user_id=row.user_id,
        rule=row.rule,
        set_by=row.set_by,
        set_at=row.set_at,
    )


def _tool_row(tool: ConnectorTool) -> SqlConnectorTool:
    return SqlConnectorTool(
        connector_id=tool.connector_id,
        name=tool.name,
        risk=None if tool.risk is None else encode_connector_tool_risk(tool.risk.value),
        schema_sha256=tool.schema_sha256,
        first_seen_at=tool.first_seen_at,
        needs_review=tool.needs_review,
        removed=tool.removed,
        title=tool.title,
    )


def _rule_row(row: RuleRow, row_id: int) -> SqlConnectorRule:
    return SqlConnectorRule(
        id=row_id,
        connector_id=row.connector_id,
        tool=row.tool,
        scope=row.scope,
        user_id=row.user_id,
        rule=row.rule,
        set_by=row.set_by,
        set_at=row.set_at,
    )


def _next_id(session: Session, column: Any) -> int:
    """The next per-workspace row id, for tables whose newest row must sort last."""
    top = session.execute(
        select(func.max(column)).where(column.class_.workspace_id == current_workspace_id())
    ).scalar()
    return (top or 0) + 1


class ConnectorStore:
    """SQLAlchemy-backed catalog of a workspace's connectors, tools, rules and events."""

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        prefix = "zof_neutral.connector_store"
        self._session = make_named_managed_session_maker(self._engine, query_name_prefix=prefix)
        self._write_session = make_named_managed_session_maker(
            self._engine, query_name_prefix=prefix, immediate=True
        )

    def _write(self, name: str, callback: Any) -> Any:
        for _ in range(_ID_RETRIES - 1):
            try:
                return run_write_transaction(self._write_session, name, callback)
            except IntegrityError:
                continue
        return run_write_transaction(self._write_session, name, callback)

    def _row(self, session: Session, connector_id: str, *, lock: bool = False) -> SqlConnector:
        row = session.get(
            SqlConnector, (current_workspace_id(), connector_id), with_for_update=lock or None
        )
        if row is None:
            raise ConnectorNotFoundError(connector_id)
        return row

    def _event(
        self,
        session: Session,
        connector_id: str,
        kind: str,
        actor: str,
        detail: dict[str, Any],
    ) -> None:
        session.add(
            SqlConnectorEvent(
                id=_next_id(session, SqlConnectorEvent.id),
                connector_id=connector_id,
                kind=kind,
                actor=actor,
                detail_json=json.dumps(detail, sort_keys=True),
                created_at=now_epoch(),
            )
        )
        session.flush()

    def get(self, connector_id: str) -> Connector | None:
        with self._session("select_connector") as session:
            row = session.get(SqlConnector, (current_workspace_id(), connector_id))
            return None if row is None else _to_connector(row)

    def list(self) -> builtins.list[Connector]:
        stmt = (
            select(SqlConnector)
            .where(SqlConnector.workspace_id == current_workspace_id())
            .order_by(SqlConnector.id)
        )
        with self._session("list_connectors") as session:
            return [_to_connector(row) for row in session.execute(stmt).scalars()]

    def list_readable(self) -> tuple[builtins.list[Connector], builtins.list[str]]:
        """Enabled connectors, plus the ids of rows this build cannot decode."""
        stmt = (
            select(SqlConnector)
            .where(
                SqlConnector.workspace_id == current_workspace_id(),
                SqlConnector.disabled.is_(False),
            )
            .order_by(SqlConnector.id)
        )
        found: builtins.list[Connector] = []
        unreadable: builtins.list[str] = []
        with self._session("list_readable_connectors") as session:
            for row in session.execute(stmt).scalars():
                try:
                    found.append(_to_connector(row))
                except ValueError:
                    unreadable.append(row.id)
        return found, unreadable

    def catalog_rows(
        self, user_id: str | None
    ) -> tuple[
        dict[str, builtins.list[ConnectorTool]], dict[str, builtins.list[RuleRow]], set[str]
    ]:
        """All tools and newest rules in two queries; an undecodable tool marks its connector."""
        workspace = current_workspace_id()
        tools: dict[str, builtins.list[ConnectorTool]] = {}
        unreadable: set[str] = set()
        tools_stmt = (
            select(SqlConnectorTool)
            .where(SqlConnectorTool.workspace_id == workspace)
            .order_by(SqlConnectorTool.connector_id, SqlConnectorTool.name)
        )
        rules_stmt = (
            select(SqlConnectorRule)
            .where(SqlConnectorRule.workspace_id == workspace)
            .order_by(SqlConnectorRule.set_at, SqlConnectorRule.id)
        )
        latest: dict[tuple[str, str, str, str | None], RuleRow] = {}
        with self._session("list_connector_catalog_rows") as session:
            for row in session.execute(tools_stmt).scalars():
                try:
                    tools.setdefault(row.connector_id, []).append(_to_tool(row))
                except ValueError:
                    unreadable.add(row.connector_id)
            for stored in session.execute(rules_stmt).scalars():
                if stored.scope == "user" and stored.user_id != user_id:
                    continue
                key = (stored.connector_id, stored.tool, stored.scope, stored.user_id)
                latest[key] = _to_rule(stored)
        rules: dict[str, builtins.list[RuleRow]] = {}
        for key in sorted(latest, key=lambda k: (k[0], k[1], k[2], k[3] or "")):
            rules.setdefault(key[0], []).append(latest[key])
        return tools, rules, unreadable

    def enabled_mcp(
        self, connector_id: str | None = None
    ) -> builtins.list[tuple[Connector, builtins.list[str]]]:
        """Enabled MCP connectors with their current tool names, in two queries.

        A row with a stored code this build does not know is skipped, so one bad row
        hides only its own connector rather than the whole workspace catalog.
        """
        workspace = current_workspace_id()
        rows_stmt = select(SqlConnector).where(
            SqlConnector.workspace_id == workspace, SqlConnector.disabled.is_(False)
        )
        tools_stmt = select(SqlConnectorTool.connector_id, SqlConnectorTool.name).where(
            SqlConnectorTool.workspace_id == workspace, SqlConnectorTool.removed.is_(False)
        )
        if connector_id is not None:
            rows_stmt = rows_stmt.where(SqlConnector.id == connector_id)
            tools_stmt = tools_stmt.where(SqlConnectorTool.connector_id == connector_id)
        with self._session("list_enabled_mcp_connectors") as session:
            rows = list(session.execute(rows_stmt.order_by(SqlConnector.id)).scalars())
            if not rows:
                return []
            names: dict[str, builtins.list[str]] = {}
            for owner, name in session.execute(tools_stmt.order_by(SqlConnectorTool.name)):
                names.setdefault(owner, []).append(name)
            found = []
            for row in rows:
                try:
                    connector = _to_connector(row)
                except ValueError as exc:
                    _logger.warning("Skipping connector %s: %s", row.id, exc)
                    continue
                if connector.kind is ConnectorKind.MCP:
                    found.append((connector, names.get(row.id, [])))
            return found

    def tools(self, connector_id: str) -> builtins.list[ConnectorTool]:
        with self._session("list_connector_tools") as session:
            return self._tools_in(session, connector_id)

    def create(
        self,
        c: Connector,
        tools: builtins.list[ConnectorTool],
        rules: builtins.list[RuleRow],
        *,
        actor: str,
        purge_credentials: Sequence[str] = (),
    ) -> Connector:
        """Create the connector; *purge_credentials* providers are cleared only if this wins."""

        def work(session: Session) -> Connector:
            if session.get(SqlConnector, (current_workspace_id(), c.id)) is not None:
                raise ConnectorExistsError(c.id)
            if purge_credentials:
                # Same transaction as the insert: a losing create rolls its purge back.
                session.execute(
                    sql_delete(SqlConnection).where(
                        SqlConnection.workspace_id == current_workspace_id(),
                        SqlConnection.provider.in_(list(purge_credentials)),
                    )
                )
            session.add(
                SqlConnector(
                    id=c.id,
                    kind=encode_connector_kind(c.kind.value),
                    title=c.title,
                    url=c.url,
                    sign_in=encode_connector_sign_in(c.sign_in.value),
                    source=encode_connector_source(c.source.value),
                    template_id=c.template_id,
                    template_version=c.template_version,
                    shared_account=c.shared_account,
                    egress_host=c.egress_host,
                    created_by=c.created_by,
                    created_at=c.created_at,
                    tools_refreshed_at=c.tools_refreshed_at,
                    last_ok_at=c.last_ok_at,
                    last_error_kind=c.last_error_kind,
                    disabled=c.disabled,
                )
            )
            session.add_all(_tool_row(t) for t in tools)
            session.flush()
            next_id = _next_id(session, SqlConnectorRule.id)
            session.add_all(_rule_row(r, next_id + i) for i, r in enumerate(rules))
            self._event(
                session,
                c.id,
                "connector.created",
                actor,
                {"source": c.source.value, "tools": len(tools), "rules": len(rules)},
            )
            return c

        created: Connector = self._write("create_connector", work)
        return created

    def _apply_tools(
        self, session: Session, connector_id: str, tools: builtins.list[ConnectorTool]
    ) -> builtins.list[str]:
        """Upsert *tools* and mark every other current tool removed; returns the removed names."""
        existing = {
            row.name: row
            for row in session.execute(
                select(SqlConnectorTool).where(
                    SqlConnectorTool.workspace_id == current_workspace_id(),
                    SqlConnectorTool.connector_id == connector_id,
                )
            ).scalars()
        }
        listed = {t.name for t in tools}
        for tool in tools:
            new = _tool_row(tool)
            row = existing.get(tool.name)
            if row is None:
                session.add(new)
                continue
            row.risk = new.risk
            row.schema_sha256 = new.schema_sha256
            row.needs_review = new.needs_review
            row.removed = new.removed
            row.title = new.title
        gone = sorted(name for name in existing if name not in listed)
        for name in gone:
            existing[name].removed = True
        return gone

    def replace_tools(
        self, connector_id: str, tools: builtins.list[ConnectorTool], *, actor: str
    ) -> None:
        """Upsert the listed tools and mark any tool no longer listed as removed."""

        def work(session: Session) -> None:
            self._row(session, connector_id)
            gone = self._apply_tools(session, connector_id, tools)
            self._event(
                session,
                connector_id,
                "connector.tools_replaced",
                actor,
                {"listed": len(tools), "removed": gone},
            )

        self._write("replace_connector_tools", work)

    def apply_refresh(
        self,
        connector_id: str,
        planner: RefreshPlanner,
        *,
        at: int,
        actor: str,
        seen_refreshed_at: int | None,
    ) -> dict[str, Any] | None:
        """Plan and write a re-list under a row lock; skip it if anyone refreshed since *seen*.

        Replicas may list the same connector at once; only the first write lands.
        """

        def work(session: Session) -> dict[str, Any] | None:
            row = session.get(
                SqlConnector, (current_workspace_id(), connector_id), with_for_update=True
            )
            if row is None or row.disabled or row.tools_refreshed_at != seen_refreshed_at:
                return None
            planned = planner(_to_connector(row), self._tools_in(session, connector_id))
            if planned is None:
                return None
            tools, resets, summary = planned
            self._apply_tools(session, connector_id, tools)
            next_id = _next_id(session, SqlConnectorRule.id)
            session.add_all(_rule_row(r, next_id + i) for i, r in enumerate(resets))
            row.tools_refreshed_at = at
            row.last_ok_at = at
            row.last_error_kind = None
            self._event(session, connector_id, "connector.tools_refreshed", actor, summary)
            return summary

        result: dict[str, Any] | None = self._write("apply_connector_refresh", work)
        return result

    def _tools_in(self, session: Session, connector_id: str) -> builtins.list[ConnectorTool]:
        stmt = (
            select(SqlConnectorTool)
            .where(
                SqlConnectorTool.workspace_id == current_workspace_id(),
                SqlConnectorTool.connector_id == connector_id,
            )
            .order_by(SqlConnectorTool.name)
        )
        return [_to_tool(row) for row in session.execute(stmt).scalars()]

    def workspace_ids(self) -> builtins.list[int]:
        """Every workspace with an enabled connector; the one read that spans workspaces."""
        stmt = (
            select(SqlConnector.workspace_id)
            .where(SqlConnector.disabled.is_(False))
            .distinct()
            .order_by(SqlConnector.workspace_id)
        )
        with self._session("list_connector_workspaces") as session:
            return [int(w) for w in session.execute(stmt).scalars()]

    def record_member_connected(self, connector_id: str, user_id: str) -> None:
        def work(session: Session) -> None:
            self._row(session, connector_id)
            self._event(session, connector_id, MEMBER_CONNECTED, user_id, {})

        self._write("record_connector_member", work)

    def connected_members(self, connector_id: str) -> builtins.list[str]:
        """Members who stored their own account, most recent first, each once."""
        stmt = (
            select(SqlConnectorEvent.actor)
            .where(
                SqlConnectorEvent.workspace_id == current_workspace_id(),
                SqlConnectorEvent.connector_id == connector_id,
                SqlConnectorEvent.kind == MEMBER_CONNECTED,
            )
            .order_by(SqlConnectorEvent.id.desc())
            .limit(_MEMBER_CANDIDATES * 5)
        )
        with self._session("list_connector_members") as session:
            members = list(dict.fromkeys(session.execute(stmt).scalars()))
        return members[:_MEMBER_CANDIDATES]

    def set_shared_account(self, connector_id: str, enabled: bool, *, actor: str) -> None:
        def work(session: Session) -> None:
            row = self._row(session, connector_id)
            row.shared_account = enabled
            self._event(
                session, connector_id, "connector.shared_account", actor, {"enabled": enabled}
            )

        self._write("set_connector_shared_account", work)

    def set_rule(self, row: RuleRow) -> None:
        self.set_rules([row])

    def set_rules(self, rows: builtins.list[RuleRow], *, only_stricter: bool = False) -> None:
        """Save several rules of one connector together: all of them, or none.

        :param only_stricter: Refuse unless every rule is at least as strict as the stored one.
            Such a write isn't a person's review, so a tool waiting for one keeps waiting.
        :raises RuleWouldLoosenError: When *only_stricter* and a rule is looser, or the stored
            one is missing or unreadable.
        """
        if not rows or len({r.connector_id for r in rows}) != 1:
            raise ValueError("rules are saved for one connector at a time")
        for row in rows:
            if (row.scope == "user") != (row.user_id is not None) or row.scope not in (
                "workspace",
                "user",
            ):
                raise ValueError(
                    "a user rule needs a user id and a workspace rule must not have one"
                )

        def work(session: Session) -> None:
            # Locked so a rule someone else is saving can't change between check and write.
            self._row(session, rows[0].connector_id, lock=True)
            if only_stricter:
                stored = self._latest_rules(session, rows[0].connector_id)
                for row in rows:
                    current = stored.get((row.tool, row.scope, row.user_id)) or stored.get(
                        (row.tool, "workspace", None)
                    )
                    if current is None or rule_would_loosen(current.rule, row.rule):
                        raise RuleWouldLoosenError(row.tool)
            next_id = _next_id(session, SqlConnectorRule.id)
            for offset, row in enumerate(rows):
                self._add_rule(session, row, next_id + offset, reviewed=not only_stricter)

        self._write("set_connector_rule", work)

    def _add_rule(
        self, session: Session, row: RuleRow, row_id: int, *, reviewed: bool = True
    ) -> None:
        session.add(_rule_row(row, row_id))
        if row.scope == "workspace" and reviewed:
            # An admin's rule is the review a new or changed tool was waiting for.
            session.execute(
                sql_update(SqlConnectorTool)
                .where(
                    SqlConnectorTool.workspace_id == current_workspace_id(),
                    SqlConnectorTool.connector_id == row.connector_id,
                    SqlConnectorTool.name == row.tool,
                )
                .values(needs_review=False)
            )
        self._event(
            session,
            row.connector_id,
            "connector.rule_set",
            row.set_by,
            {"tool": row.tool, "scope": row.scope, "user_id": row.user_id, "rule": row.rule},
        )

    def rules(self, connector_id: str, user_id: str | None) -> builtins.list[RuleRow]:
        """The newest rule per tool at workspace scope and, when given, for this user."""
        with self._session("list_connector_rules") as session:
            latest = self._latest_rules(session, connector_id)
        return [
            latest[key]
            for key in sorted(latest, key=lambda k: (k[0], k[1], k[2] or ""))
            if key[1] != "user" or key[2] == user_id
        ]

    def _latest_rules(
        self, session: Session, connector_id: str
    ) -> dict[tuple[str, str, str | None], RuleRow]:
        stmt = (
            select(SqlConnectorRule)
            .where(
                SqlConnectorRule.workspace_id == current_workspace_id(),
                SqlConnectorRule.connector_id == connector_id,
            )
            .order_by(SqlConnectorRule.set_at, SqlConnectorRule.id)
        )
        latest: dict[tuple[str, str, str | None], RuleRow] = {}
        for stored in session.execute(stmt).scalars():
            latest[(stored.tool, stored.scope, stored.user_id)] = _to_rule(stored)
        return latest

    def record_health(
        self, connector_id: str, *, ok: bool, error_kind: str | None, at: int
    ) -> None:
        def work(session: Session) -> None:
            row = self._row(session, connector_id)
            if ok:
                row.last_ok_at = at
                row.last_error_kind = None
            else:
                row.last_error_kind = error_kind or "unknown"
            self._event(
                session,
                connector_id,
                "connector.health",
                "system",
                {"ok": ok, "error_kind": None if ok else (error_kind or "unknown"), "at": at},
            )

        self._write("record_connector_health", work)

    def event_writer(
        self, connector_id: str, kind: str, *, actor: str, detail: dict[str, Any]
    ) -> Callable[[Session], None]:
        """An audit event to add inside another store's transaction on this database."""

        def write(session: Session) -> None:
            self._row(session, connector_id)
            self._event(session, connector_id, kind, actor, detail)

        return write

    def disable(self, connector_id: str, *, actor: str) -> None:
        def work(session: Session) -> None:
            self._row(session, connector_id)
            session.execute(
                sql_update(SqlConnector)
                .where(
                    SqlConnector.workspace_id == current_workspace_id(),
                    SqlConnector.id == connector_id,
                )
                .values(disabled=True)
            )
            self._event(session, connector_id, "connector.disabled", actor, {})

        self._write("disable_connector", work)

    def events(self, connector_id: str, limit: int) -> builtins.list[dict[str, Any]]:
        """The latest *limit* events for a connector, oldest first."""
        stmt = (
            select(SqlConnectorEvent)
            .where(
                SqlConnectorEvent.workspace_id == current_workspace_id(),
                SqlConnectorEvent.connector_id == connector_id,
            )
            .order_by(SqlConnectorEvent.id.desc())
            .limit(max(limit, 0))
        )
        with self._session("list_connector_events") as session:
            rows = list(session.execute(stmt).scalars())
            return [
                {
                    "id": r.id,
                    "connector_id": r.connector_id,
                    "kind": r.kind,
                    "actor": r.actor,
                    "detail": json.loads(r.detail_json),
                    "created_at": r.created_at,
                }
                for r in reversed(rows)
            ]
