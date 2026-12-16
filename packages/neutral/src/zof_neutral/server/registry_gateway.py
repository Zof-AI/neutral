"""Catalog execution behind the existing session MCP authorization and policy path."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import Request

from zof_neutral.server.auth import RESERVED_USER_LOCAL, local_single_user_enabled
from zof_neutral.server.mcp_gateway import gateway_backend
from zof_neutral.server.mcp_registry import McpRegistry, McpService, McpUpstreamError
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.spec.types import AgentSpec, MCPServerConfig
from zof_neutral.stores.entities import Conversation
from zof_neutral.tools.connectors.catalog import ConnectorCatalog
from zof_neutral.tools.connectors.policy import PolicyDecision, PolicyInput, resolve_tool_policy
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    ToolRule,
)

_logger = logging.getLogger(__name__)


def registry_user(actor: dict[str, str] | None) -> str:
    user_id = (actor or {}).get("run_as")
    if user_id:
        return user_id
    if local_single_user_enabled():
        return RESERVED_USER_LOCAL
    raise ConnectionError("An authenticated user is required for registry MCP services")


type ToolPolicy = Callable[[str], PolicyDecision]

_ConnectorRows = tuple[Connector, list[ConnectorTool], list[RuleRow]]


def _connector_rows(catalog: ConnectorCatalog, connector_id: str, user_id: str) -> _ConnectorRows:
    store = catalog.store
    if store is None:
        raise LookupError("no connector store")
    connector = store.get(connector_id)
    if connector is None:
        raise LookupError("connector not found")
    return connector, store.tools(connector_id), store.rules(connector_id, user_id)


def _blocked(reason: str) -> ToolPolicy:
    return lambda _tool: PolicyDecision(ToolRule.BLOCK, reason)


async def connector_tool_policy(
    registry: McpRegistry,
    service: McpService,
    user_id: str,
    *,
    now: int,
    untrusted_in_turn: bool,
    for_outside_agent: bool,
) -> ToolPolicy:
    """Read one service's rules once, then decide each of its tools with the pure resolver."""
    catalog = registry.catalog
    operator = catalog.operator.get(service.id)
    # Provenance comes from the loaded YAML, never from a field a stored row could set.
    if operator is not None and operator == service:
        listed = frozenset(operator.tools)

        def operator_policy(tool: str) -> PolicyDecision:
            if tool not in listed:
                # The operator allowlist's own wording, unchanged for YAML services.
                return PolicyDecision(ToolRule.BLOCK, "Tool is not allowed by the MCP registry")
            return resolve_tool_policy(
                PolicyInput(
                    connector_id=service.id,
                    tool=tool,
                    source=ConnectorSource.OPERATOR,
                    known_tool=True,
                    risk=None,
                    workspace_rule="allow",
                    user_rule=None,
                    tools_refreshed_at=now,
                    now=now,
                    untrusted_in_turn=untrusted_in_turn,
                    for_outside_agent=for_outside_agent,
                )
            )

        return operator_policy
    try:
        connector, tools, rules = await asyncio.to_thread(
            _connector_rows, catalog, service.id, user_id
        )
    except Exception:  # noqa: BLE001 — any read failure must block, not allow
        _logger.warning("Connector policy read failed for service %s", service.id)
        return _blocked("Connector policy could not be read")
    if (
        connector.disabled
        or connector.kind is not ConnectorKind.MCP
        or connector.source is ConnectorSource.OPERATOR
    ):
        return _blocked("Connector is unavailable")
    risks = {t.name: t.risk for t in tools if not t.removed}
    workspace_rules = {r.tool: r.rule for r in rules if r.scope == "workspace"}
    user_rules = {r.tool: r.rule for r in rules if r.scope == "user" and r.user_id == user_id}

    def connector_policy(tool: str) -> PolicyDecision:
        return resolve_tool_policy(
            PolicyInput(
                connector_id=connector.id,
                tool=tool,
                source=connector.source,
                known_tool=tool in risks,
                risk=risks.get(tool),
                workspace_rule=workspace_rules.get(tool),
                user_rule=user_rules.get(tool),
                tools_refreshed_at=connector.tools_refreshed_at,
                now=now,
                untrusted_in_turn=untrusted_in_turn,
                for_outside_agent=for_outside_agent,
            )
        )

    return connector_policy


async def registry_tools(
    registry: McpRegistry,
    request: Request,
    spec: AgentSpec,
    user_id: str | None,
) -> list[dict[str, Any]]:
    tools = []
    user = registry_user({"run_as": user_id} if user_id else None)
    for config in spec.mcp_servers:
        if config.transport != "registry":
            continue
        try:
            service = await registry.aservice(config.name, user)
            # Listing hides only blocked tools; the untrusted flag makes allow ask, never block.
            policy = await connector_tool_policy(
                registry,
                service,
                user,
                now=int(time.time()),
                untrusted_in_turn=False,
                for_outside_agent=False,
            )
            definitions = await gateway_backend(registry, request.app.state).list_tools(
                service, user
            )
            for tool in definitions:
                if (
                    tool.name in service.tools
                    and (config.tools is None or tool.name in config.tools)
                    and policy(tool.name).rule is not ToolRule.BLOCK
                ):
                    tools.append(
                        {
                            **tool.model_dump(by_alias=True, exclude_none=True),
                            "name": f"{config.name}__{tool.name}",
                        }
                    )
        except ConnectionError:
            continue
        except Exception:  # noqa: BLE001 — SDK errors may contain upstream credentials
            _logger.warning("Registry MCP discovery failed for service %s", config.name)
    return tools


async def execute_registry_tool(
    request: Request | None,
    conv: Conversation,
    config: MCPServerConfig,
    name: str,
    arguments: dict[str, Any],
    credential_user: str | None,
) -> dict[str, Any]:
    try:
        registry = getattr(request.app.state, "mcp_registry", None) if request else None
        if registry is None or request is None or conv.archived:
            raise ConnectionError("Registry MCP is unavailable for this session")
        tool = name[len(config.name) + 2 :]
        if config.tools is not None and tool not in config.tools:
            raise ConnectionError("Tool is not enabled for this session")
        user = registry_user({"run_as": credential_user} if credential_user else None)
        service = await registry.aservice(config.name, user)
        if tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        result = await gateway_backend(registry, request.app.state).call_tool(
            service, user, tool, arguments
        )
        output = "\n".join(
            getattr(block, "text", None) or block.model_dump_json() for block in result.content
        )
        _logger.info(
            "Registry MCP call service=%s tool=%s session=%s error=%s",
            config.name,
            tool,
            conv.id,
            result.isError,
        )
        return {"result": {"output": output}, "isError": result.isError}
    except McpUpstreamError as exc:
        _logger.warning(
            "Registry MCP call failed service=%s tool=%s session=%s failure=%s http_status=%s",
            config.name,
            name,
            conv.id,
            exc.kind,
            exc.status_code,
        )
        return {"error": {"code": -32000, "message": str(exc)}}
    except ConnectionError as exc:
        return {"error": {"code": -32000, "message": str(exc)}}
    except Exception:  # noqa: BLE001 — do not expose upstream exception details
        _logger.warning("Registry MCP call failed service=%s session=%s", config.name, conv.id)
        return {
            "error": {
                "code": -32000,
                "message": (
                    "MCP request failed. Check the connection in Settings > MCP; "
                    "the operation was not retried."
                ),
            }
        }
