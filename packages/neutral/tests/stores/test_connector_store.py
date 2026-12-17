"""Tests for :class:`ConnectorStore` against a migrated database."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import sqlalchemy as sa

from zof_neutral.db.db_models import SqlConnectorRule, workspace_scope
from zof_neutral.db.utils import get_or_create_engine
from zof_neutral.stores.connector_store import (
    ConnectorExistsError,
    ConnectorNotFoundError,
    ConnectorStore,
)
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRisk,
)


@pytest.fixture()
def store(db_uri: str) -> ConnectorStore:
    return ConnectorStore(db_uri)


def _connector(connector_id: str = "tracker", workspace_id: int = 0) -> Connector:
    return Connector(
        id=connector_id,
        workspace_id=workspace_id,
        kind=ConnectorKind.MCP,
        title="Issue tracker",
        url="https://mcp.example.com/sse",
        sign_in=SignIn.OAUTH,
        source=ConnectorSource.TEMPLATE,
        template_id="tracker",
        template_version="1",
        shared_account=False,
        egress_host="mcp.example.com",
        created_by="user@example.com",
        created_at=100,
        tools_refreshed_at=None,
        last_ok_at=None,
        last_error_kind=None,
        disabled=False,
    )


def _tools(connector_id: str = "tracker") -> list[ConnectorTool]:
    return [
        ConnectorTool(connector_id, "list_issues", ToolRisk.READ, "a" * 64, 100, False, False),
        ConnectorTool(connector_id, "create_issue", None, "b" * 64, 100, True, False),
    ]


def _rule(tool: str, rule: str, set_at: int, *, user_id: str | None = None) -> RuleRow:
    return RuleRow(
        "tracker",
        tool,
        "user" if user_id else "workspace",
        user_id,
        rule,
        "user@example.com",
        set_at,
    )


def _rules() -> list[RuleRow]:
    return [_rule("list_issues", "allow", 100), _rule("create_issue", "ask", 100)]


def test_create_and_get_round_trip(store: ConnectorStore) -> None:
    created = store.create(_connector(), _tools(), _rules(), actor="user@example.com")

    assert created == _connector()
    assert store.get("tracker") == _connector()
    assert store.list() == [_connector()]
    assert {r.tool: r.rule for r in store.rules("tracker", None)} == {
        "list_issues": "allow",
        "create_issue": "ask",
    }


def test_duplicate_id_is_refused_with_a_named_error(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")

    with pytest.raises(ConnectorExistsError):
        store.create(_connector(), _tools(), _rules(), actor="a")


def test_lookup_is_workspace_scoped(store: ConnectorStore) -> None:
    with workspace_scope(1):
        store.create(_connector(workspace_id=1), _tools(), _rules(), actor="a")
        assert store.get("tracker") is not None

    with workspace_scope(2):
        assert store.get("tracker") is None
        assert store.list() == []
        assert store.rules("tracker", None) == []
        assert store.events("tracker", 10) == []
        with pytest.raises(ConnectorNotFoundError):
            store.set_rule(_rule("list_issues", "block", 200))
        with pytest.raises(ConnectorNotFoundError):
            store.disable("tracker", actor="a")
        with pytest.raises(ConnectorNotFoundError):
            store.record_health("tracker", ok=True, error_kind=None, at=5)


def test_every_write_appends_an_event(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")
    store.set_rule(_rule("create_issue", "block", 200))
    store.replace_tools("tracker", _tools()[:1], actor="a")
    store.disable("tracker", actor="a")

    events = store.events("tracker", 10)
    assert [e["kind"] for e in events] == [
        "connector.created",
        "connector.rule_set",
        "connector.tools_replaced",
        "connector.disabled",
    ]
    for event in events:
        text = json.dumps(event).lower()
        assert not any(word in text for word in ("token", "secret", "password"))


def test_health_writes_an_event_and_updates_the_row(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")

    store.record_health("tracker", ok=False, error_kind="timeout", at=300)
    failed = store.get("tracker")
    assert failed is not None
    assert (failed.last_error_kind, failed.last_ok_at) == ("timeout", None)

    store.record_health("tracker", ok=True, error_kind=None, at=400)
    healthy = store.get("tracker")
    assert healthy is not None
    assert (healthy.last_error_kind, healthy.last_ok_at) == (None, 400)
    assert [e["kind"] for e in store.events("tracker", 10)][-2:] == ["connector.health"] * 2


def test_rules_latest_wins_and_history_kept(store: ConnectorStore, db_uri: str) -> None:
    store.create(_connector(), _tools(), [], actor="a")
    store.set_rule(_rule("create_issue", "ask", 100))
    store.set_rule(_rule("create_issue", "block", 100))

    assert [r.rule for r in store.rules("tracker", None)] == ["block"]
    with get_or_create_engine(db_uri).connect() as conn:
        count = conn.execute(sa.select(sa.func.count()).select_from(SqlConnectorRule)).scalar()
    assert count == 2


def test_user_rules_apply_only_to_that_user(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")
    store.set_rule(_rule("create_issue", "allow", 200, user_id="alice@example.com"))

    mine = {(r.scope, r.tool): r.rule for r in store.rules("tracker", "alice@example.com")}
    assert mine[("user", "create_issue")] == "allow"
    assert mine[("workspace", "create_issue")] == "ask"
    others = store.rules("tracker", "bob@example.com")
    assert all(r.scope == "workspace" for r in others)


def test_unreadable_rule_value_is_kept_for_the_resolver(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), [], actor="a")
    store.set_rule(_rule("create_issue", "garbage", 100))

    assert [r.rule for r in store.rules("tracker", None)] == ["garbage"]


def test_user_scope_without_a_user_is_refused(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), [], actor="a")

    with pytest.raises(ValueError):
        store.set_rule(replace(_rule("create_issue", "allow", 1), scope="user", user_id=None))


def test_replace_tools_marks_missing_tools_removed(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")

    store.replace_tools(
        "tracker",
        [ConnectorTool("tracker", "list_issues", ToolRisk.READ, "c" * 64, 100, True, False)],
        actor="a",
    )

    tools = {t.name: t for t in store.tools("tracker")}
    assert tools["list_issues"].schema_sha256 == "c" * 64
    assert tools["create_issue"].removed is True


def test_disable_marks_the_connector(store: ConnectorStore) -> None:
    store.create(_connector(), _tools(), _rules(), actor="a")

    store.disable("tracker", actor="a")

    disabled = store.get("tracker")
    assert disabled is not None
    assert disabled.disabled is True
