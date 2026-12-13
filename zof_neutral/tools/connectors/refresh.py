"""Pure planning of a connector's tool list after a fresh listing from its server."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mcp.types import Tool

from zof_neutral.tools.connectors.policy import default_rule
from zof_neutral.tools.connectors.probe import tool_risk, tool_schema_sha256
from zof_neutral.tools.connectors.templates import ConnectorTemplate
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    ToolRisk,
)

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
        if old is not None and old.schema_sha256 in (digest, UNLISTED_SCHEMA):
            tools.append(
                ConnectorTool(
                    connector.id,
                    name,
                    old.risk,
                    digest,
                    old.first_seen_at,
                    old.needs_review,
                    False,
                )
            )
            continue
        risk, source = _defaults(connector, template, tool)
        (new if old is None else changed).append(name)
        first_seen = now if old is None else old.first_seen_at
        tools.append(
            ConnectorTool(connector.id, name, risk, digest, first_seen, review_new, False)
        )
        rule = default_rule(source, risk).value
        resets.append(RuleRow(connector.id, name, "workspace", None, rule, actor, now))
    removed = sorted(set(current) - set(seen))
    return RefreshPlan(tools, resets, new, changed, removed)
