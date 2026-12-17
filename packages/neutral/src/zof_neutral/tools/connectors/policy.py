"""Pure allow/ask/block resolver for connector tools; every input, including time, is injected."""

from __future__ import annotations

from dataclasses import dataclass

from zof_neutral.spec.types import PolicyAction
from zof_neutral.tools.connectors.types import ConnectorSource, ToolRisk, ToolRule

TOOL_LIST_MAX_AGE_S = 72 * 3600

_STRICTNESS = {ToolRule.ALLOW: 0, ToolRule.ASK: 1, ToolRule.BLOCK: 2}


@dataclass(frozen=True)
class PolicyInput:
    connector_id: str
    tool: str
    source: ConnectorSource
    known_tool: bool
    risk: ToolRisk | None
    workspace_rule: str | None
    user_rule: str | None
    tools_refreshed_at: int | None
    now: int
    untrusted_in_turn: bool
    for_outside_agent: bool


@dataclass(frozen=True)
class PolicyDecision:
    rule: ToolRule
    reason: str


def default_rule(source: ConnectorSource, risk: ToolRisk | None) -> ToolRule:
    if risk in (ToolRisk.WRITE, ToolRisk.DESTRUCTIVE):
        return ToolRule.BLOCK
    if source == ConnectorSource.TEMPLATE and risk == ToolRisk.READ:
        return ToolRule.ALLOW
    return ToolRule.ASK


def _parse_rule(raw: str) -> ToolRule | None:
    # Exact match only: "Allow " or "yes" must not be guessed into a rule.
    try:
        return ToolRule(raw)
    except ValueError:
        return None


def rule_would_loosen(current: str, new: str) -> bool:
    """Whether *new* allows more than *current*; a rule that can't be read counts as looser."""
    before, after = _parse_rule(current), _parse_rule(new)
    return before is None or after is None or _STRICTNESS[after] < _STRICTNESS[before]


def _block(reason: str) -> PolicyDecision:
    return PolicyDecision(ToolRule.BLOCK, reason)


def resolve_tool_policy(inp: PolicyInput) -> PolicyDecision:
    if not inp.known_tool:
        return _block("Tool is not in the catalog; refresh tools")
    refreshed = inp.tools_refreshed_at
    if refreshed is None or refreshed > inp.now or inp.now - refreshed > TOOL_LIST_MAX_AGE_S:
        return _block("Tool list is stale; refresh tools")
    if inp.workspace_rule is None:
        return _block("No rule for this tool")
    result = _parse_rule(inp.workspace_rule)
    if result is None:
        return _block("Rule is unreadable")
    reason = f"Workspace rule: {result.value}"

    if inp.user_rule is not None:
        user = _parse_rule(inp.user_rule)
        if user is None:
            return _block("Your rule is unreadable")
        if _STRICTNESS[user] > _STRICTNESS[result]:
            result, reason = user, f"Your rule: {user.value}"

    if inp.untrusted_in_turn and result == ToolRule.ALLOW and inp.risk != ToolRisk.READ:
        result, reason = ToolRule.ASK, "Untrusted content earlier in this turn"

    if inp.for_outside_agent and result == ToolRule.ASK:
        return _block("Needs approval; not available to outside agents yet")
    return PolicyDecision(result, reason)


def to_policy_action(rule: ToolRule) -> PolicyAction:
    if rule == ToolRule.ALLOW:
        return PolicyAction.ALLOW
    if rule == ToolRule.ASK:
        return PolicyAction.ASK
    return PolicyAction.DENY
