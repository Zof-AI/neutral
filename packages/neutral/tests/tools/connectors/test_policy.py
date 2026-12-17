import json
from dataclasses import replace
from pathlib import Path

import pytest

from zof_neutral.spec.types import PolicyAction
from zof_neutral.tools.connectors.policy import (
    TOOL_LIST_MAX_AGE_S,
    PolicyInput,
    default_rule,
    resolve_tool_policy,
    to_policy_action,
)
from zof_neutral.tools.connectors.types import ConnectorSource, ToolRisk, ToolRule

NOW = 1_800_000_000
GOLDEN = Path(__file__).parent / "golden"


def make_input(**over: object) -> PolicyInput:
    base = PolicyInput(
        connector_id="c1",
        tool="search",
        source=ConnectorSource.TEMPLATE,
        known_tool=True,
        risk=ToolRisk.READ,
        workspace_rule="allow",
        user_rule=None,
        tools_refreshed_at=NOW - 60,
        now=NOW,
        untrusted_in_turn=False,
        for_outside_agent=False,
    )
    return replace(base, **over)  # type: ignore[arg-type]  # test helper takes loose kwargs


def test_defaults_match_design() -> None:
    assert default_rule(ConnectorSource.TEMPLATE, ToolRisk.READ) == ToolRule.ALLOW
    assert default_rule(ConnectorSource.CUSTOM, ToolRisk.READ) == ToolRule.ASK
    assert default_rule(ConnectorSource.TEMPLATE, ToolRisk.WRITE) == ToolRule.BLOCK
    assert default_rule(ConnectorSource.CUSTOM, ToolRisk.DESTRUCTIVE) == ToolRule.BLOCK
    assert default_rule(ConnectorSource.TEMPLATE, None) == ToolRule.ASK
    assert default_rule(ConnectorSource.OPERATOR, None) == ToolRule.ASK
    assert default_rule(ConnectorSource.OPERATOR, ToolRisk.READ) == ToolRule.ASK


def test_allow_when_everything_is_in_order() -> None:
    d = resolve_tool_policy(make_input())
    assert d.rule == ToolRule.ALLOW
    assert d.reason


def test_missing_rule_blocks() -> None:
    d = resolve_tool_policy(make_input(workspace_rule=None))
    assert d.rule == ToolRule.BLOCK
    assert d.reason == "No rule for this tool"


@pytest.mark.parametrize("raw", ["Allow ", "", "yes", "ALLOW", " allow"])
def test_unreadable_rule_blocks(raw: str) -> None:
    d = resolve_tool_policy(make_input(workspace_rule=raw))
    assert (d.rule, d.reason) == (ToolRule.BLOCK, "Rule is unreadable")


def test_unreadable_user_rule_blocks() -> None:
    d = resolve_tool_policy(make_input(user_rule="nope"))
    assert d.rule == ToolRule.BLOCK


def test_unknown_tool_blocks() -> None:
    d = resolve_tool_policy(make_input(known_tool=False))
    assert (d.rule, d.reason) == (ToolRule.BLOCK, "Tool is not in the catalog; refresh tools")


def test_stale_list_blocks() -> None:
    stale = resolve_tool_policy(make_input(tools_refreshed_at=NOW - TOOL_LIST_MAX_AGE_S - 1))
    assert (stale.rule, stale.reason) == (ToolRule.BLOCK, "Tool list is stale; refresh tools")
    edge = resolve_tool_policy(make_input(tools_refreshed_at=NOW - TOOL_LIST_MAX_AGE_S))
    assert edge.rule == ToolRule.ALLOW


def test_never_refreshed_blocks() -> None:
    d = resolve_tool_policy(make_input(tools_refreshed_at=None))
    assert d.rule == ToolRule.BLOCK


def test_future_refresh_time_blocks() -> None:
    d = resolve_tool_policy(make_input(tools_refreshed_at=NOW + 1))
    assert d.rule == ToolRule.BLOCK


def test_user_rule_only_tightens() -> None:
    def rule(ws: str, user: str) -> ToolRule:
        return resolve_tool_policy(make_input(workspace_rule=ws, user_rule=user)).rule

    assert rule("ask", "allow") == ToolRule.ASK
    assert rule("allow", "block") == ToolRule.BLOCK
    assert rule("allow", "ask") == ToolRule.ASK
    assert rule("block", "allow") == ToolRule.BLOCK


def test_untrusted_escalates_write_and_unknown_risk() -> None:
    for risk in (ToolRisk.WRITE, ToolRisk.DESTRUCTIVE, None):
        d = resolve_tool_policy(make_input(risk=risk, untrusted_in_turn=True))
        assert (d.rule, d.reason) == (ToolRule.ASK, "Untrusted content earlier in this turn")
    assert resolve_tool_policy(make_input(untrusted_in_turn=True)).rule == ToolRule.ALLOW


def test_untrusted_does_not_loosen_block() -> None:
    d = resolve_tool_policy(
        make_input(risk=ToolRisk.WRITE, workspace_rule="block", untrusted_in_turn=True)
    )
    assert d.rule == ToolRule.BLOCK


def test_outside_agent_never_gets_ask() -> None:
    d = resolve_tool_policy(make_input(workspace_rule="ask", for_outside_agent=True))
    assert (d.rule, d.reason) == (
        ToolRule.BLOCK,
        "Needs approval; not available to outside agents yet",
    )
    d2 = resolve_tool_policy(
        make_input(risk=ToolRisk.WRITE, untrusted_in_turn=True, for_outside_agent=True)
    )
    assert d2.rule == ToolRule.BLOCK
    assert resolve_tool_policy(make_input(for_outside_agent=True)).rule == ToolRule.ALLOW


def test_to_policy_action() -> None:
    assert to_policy_action(ToolRule.ALLOW) == PolicyAction.ALLOW
    assert to_policy_action(ToolRule.ASK) == PolicyAction.ASK
    assert to_policy_action(ToolRule.BLOCK) == PolicyAction.DENY


def _golden_files() -> list[Path]:
    return sorted(GOLDEN.glob("*.json"))


def test_golden_has_enough_cases() -> None:
    assert len(_golden_files()) >= 20


@pytest.mark.parametrize("path", _golden_files(), ids=lambda p: p.stem)
def test_golden_cases(path: Path) -> None:
    case = json.loads(path.read_text())
    raw = dict(case["input"])
    raw["source"] = ConnectorSource(raw["source"])
    raw["risk"] = ToolRisk(raw["risk"]) if raw["risk"] is not None else None
    d = resolve_tool_policy(PolicyInput(**raw))
    assert {"rule": d.rule.value, "reason": d.reason} == case["expected"]
