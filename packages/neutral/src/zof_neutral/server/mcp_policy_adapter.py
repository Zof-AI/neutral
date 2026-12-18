"""Apply Zof Neutral session authorization and policies around any MCP backend."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, Response

from zof_neutral.errors import ZofNeutralError
from zof_neutral.server.auth import LEVEL_EDIT, AuthProvider
from zof_neutral.server.mcp_gateway import gateway_backend
from zof_neutral.server.mcp_identity import mcp_policy_actor, runner_authorized
from zof_neutral.server.mcp_registry import McpRegistry, McpService
from zof_neutral.server.mcp_validation import validate_rpc_header, validate_tool_call
from zof_neutral.server.permissions import session_owner_id
from zof_neutral.server.registry_gateway import (
    connector_tool_policy,
    execute_registry_tool,
    registry_user,
)
from zof_neutral.server.routes._auth_helpers import require_access, require_user
from zof_neutral.server.routes._sessions.helpers import (
    _build_actor,
    _load_agent_spec_for_session,
    _mcp_error_response,
    _mcp_ok_response,
)
from zof_neutral.server.routes._sessions.orchestration import _handle_mcp_tools_call
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.spec.types import MCPServerConfig
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.entities import Conversation
from zof_neutral.stores.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.tools.connectors.policy import PolicyDecision
from zof_neutral.tools.connectors.types import ToolRule

_logger = logging.getLogger(__name__)


async def connector_decision(
    request: Request,
    service: McpService,
    tool: str,
    user_id: str,
    *,
    untrusted_in_turn: bool,
    for_outside_agent: bool,
) -> PolicyDecision:
    """The workspace allow/ask/block answer for one tool call; never ALLOW on a failed read."""
    registry: McpRegistry | None = getattr(request.app.state, "mcp_registry", None)
    if registry is None:
        return PolicyDecision(ToolRule.BLOCK, "MCP gateway is not configured")
    policy = await connector_tool_policy(
        registry,
        service,
        user_id,
        now=int(time.time()),
        untrusted_in_turn=untrusted_in_turn,
        for_outside_agent=for_outside_agent,
    )
    return policy(tool)


async def registry_connector_decision(
    request: Request,
    service_id: str,
    tool: str,
    credential_user: str | None,
    *,
    untrusted_in_turn: bool,
) -> PolicyDecision:
    """``connector_decision`` for a runner-proxied call that names its service by id."""
    registry: McpRegistry | None = getattr(request.app.state, "mcp_registry", None)
    if registry is None:
        return PolicyDecision(ToolRule.BLOCK, "MCP gateway is not configured")
    try:
        user = registry_user({"run_as": credential_user} if credential_user else None)
        service = await registry.aservice(service_id, user)
    except ConnectionError as exc:
        return PolicyDecision(ToolRule.BLOCK, str(exc))
    except Exception:  # noqa: BLE001 — a failed lookup blocks the call
        _logger.warning("Connector lookup failed for service %s", service_id)
        return PolicyDecision(ToolRule.BLOCK, "Connector policy could not be read")
    return await connector_decision(
        request,
        service,
        tool,
        user,
        untrusted_in_turn=untrusted_in_turn,
        for_outside_agent=False,
    )


@dataclass(frozen=True)
class McpPolicyContext:
    conversation: Conversation
    config: MCPServerConfig
    #: Registry service for remote execution; ``None`` for server-run Factory tools.
    service: McpService | None
    credential_user: str
    policy_actor: dict[str, str] | None
    #: Return this refusal without running the tool or its policies.
    tool_error: str | None = None
    forwarded_cap: bool = False


class McpPolicyAdapter:
    """Keep session state and approval handling outside the execution backend."""

    def __init__(
        self,
        conversation_store: ConversationStore,
        agent_store: AgentStore,
        auth_provider: AuthProvider | None,
        permission_store: PermissionStore | None,
    ) -> None:
        self.conversation_store = conversation_store
        self.agent_store = agent_store
        self.auth_provider = auth_provider
        self.permission_store = permission_store

    async def preflight(
        self, request: Request, service_id: str, *, bound_runner_only: bool = False
    ) -> Response | None:
        """Check Factory's gate, deferring target reads when a bound runner is required."""
        if service_id != FACTORY_MCP_SERVICE:
            return None
        factory = getattr(request.app.state, "factory", None)
        if factory is None:
            return None
        require_user(request, self.auth_provider)
        tool_error = await factory.preflight_tool_request(request, gate_only=bound_runner_only)
        if tool_error is None and not bound_runner_only:
            return None
        try:
            body = await request.json()
        except ValueError:
            return _mcp_error_response(None, -32700, "Parse error: invalid JSON")
        error = validate_rpc_header(body)
        if error is not None:
            return error
        rpc_id = body.get("id")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _mcp_error_response(rpc_id, -32602, "Expected object params")
        if bound_runner_only and body.get("method") != "tools/call":
            return None
        error = validate_tool_call(params, rpc_id)
        if error is not None:
            return error
        if bound_runner_only:
            from zof_neutral.factory.tools import parse_tool_arguments

            try:
                parse_tool_arguments(params["name"], params.get("arguments", {}))
            except ZofNeutralError as exc:
                tool_error = exc.message
        if tool_error is None:
            return None
        return _mcp_ok_response(
            rpc_id,
            {"content": [{"type": "text", "text": tool_error}], "isError": True},
        )

    async def authorize(
        self,
        request: Request,
        session_id: str,
        service_id: str,
        *,
        bound_runner_only: bool = False,
    ) -> McpPolicyContext:
        caller = require_user(request, self.auth_provider)
        await require_access(
            caller, session_id, LEVEL_EDIT, self.permission_store, self.conversation_store
        )
        conv = await asyncio.to_thread(self.conversation_store.get_conversation, session_id)
        if conv is None or conv.archived:
            raise HTTPException(404, "MCP session is unavailable")
        if service_id == FACTORY_MCP_SERVICE:
            return await self._authorize_factory(
                request, conv, caller, bound_runner_only=bound_runner_only
            )
        spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, self.agent_store)
        config = (
            next(
                (
                    c
                    for c in spec.mcp_servers
                    if c.transport == "registry" and c.name == service_id
                ),
                None,
            )
            if spec
            else None
        )
        if config is None:
            raise HTTPException(403, "MCP service is not selected for this session")
        registry: McpRegistry | None = getattr(request.app.state, "mcp_registry", None)
        if registry is None:
            raise HTTPException(404, "MCP gateway is not configured")
        try:
            user = registry_user(_build_actor(caller))
            service = await registry.aservice(service_id, user)
        except ConnectionError as exc:
            raise HTTPException(403, str(exc)) from None
        return McpPolicyContext(
            conv, config, service, user, mcp_policy_actor(request, conv, caller)
        )

    async def _authorize_factory(
        self,
        request: Request,
        conv: Conversation,
        caller: str | None,
        *,
        bound_runner_only: bool = False,
    ) -> McpPolicyContext:
        """Only the session's runner may reach Factory tools, and only while its gate is open.

        Every request asks the gate again, so turning Factory off for the session's
        owner or project takes effect without a reconnect.
        """
        factory = getattr(request.app.state, "factory", None)
        if factory is None or not factory.has_tool_providers():
            raise HTTPException(404, "MCP service is unavailable")
        if not runner_authorized(request, conv, bound_only=bound_runner_only):
            raise HTTPException(403, "Factory tools require the session's runner")
        actor = mcp_policy_actor(request, conv, caller)
        tool_error = await factory.preflight_tool_request(request, conv, actor)
        forwarded_cap = False
        if tool_error is None:
            owner = await asyncio.to_thread(
                session_owner_id, self.conversation_store, self.permission_store, conv
            )
            if not await asyncio.to_thread(factory.session_active, conv, owner):
                raise HTTPException(403, "Factory isn't on for this session")
            from zof_neutral.errors import ZofNeutralError
            from zof_neutral.factory.notifications import LEVEL_CAP_ACTOR_KEY
            from zof_neutral.server.factory_turn_cap import effective_level_cap, enabled
            from zof_neutral.session_level_cap import FORWARDED_INPUT_CAP_LABEL

            if enabled(request.app, owner):
                try:
                    cap = effective_level_cap(conv.labels, forwarded=True, actor=actor)
                    if cap is not None:
                        actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: str(cap)}
                    forwarded_cap = bool(conv.labels.get(FORWARDED_INPUT_CAP_LABEL))
                except ZofNeutralError as exc:
                    tool_error = exc.message

        return McpPolicyContext(
            conv,
            MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry"),
            None,
            registry_user(_build_actor(caller)),
            actor,
            tool_error,
            forwarded_cap,
        )

    async def list_tools(
        self, request: Request, context: McpPolicyContext
    ) -> list[dict[str, Any]]:
        if context.service is None:
            return request.app.state.factory.tool_schemas()
        registry = request.app.state.mcp_registry
        policy = await connector_tool_policy(
            registry,
            context.service,
            context.credential_user,
            now=int(time.time()),
            untrusted_in_turn=False,
            for_outside_agent=False,
        )
        backend = gateway_backend(registry, request.app.state)
        tools = await backend.list_tools(context.service, context.credential_user)
        return [
            t.model_dump(by_alias=True, exclude_none=True)
            for t in tools
            if t.name in context.service.tools
            and (context.config.tools is None or t.name in context.config.tools)
            and policy(t.name).rule is not ToolRule.BLOCK
        ]

    async def call_tool(
        self,
        request: Request,
        context: McpPolicyContext,
        rpc_id: int | str | None,
        params: dict[str, Any],
    ) -> Response:
        if context.tool_error is not None:
            return _mcp_ok_response(
                rpc_id,
                {
                    "content": [{"type": "text", "text": context.tool_error}],
                    "isError": True,
                },
            )
        name = f"{context.config.name}__{params['name']}"

        async def execute(arguments: dict[str, Any]) -> dict[str, Any]:
            if context.service is None:
                result = await request.app.state.factory.call_tool(
                    context.conversation,
                    params["name"],
                    arguments,
                    context.policy_actor,
                    request=request,
                )
                if context.forwarded_cap and result.get("isError"):
                    from zof_neutral.server.factory_turn_cap import REMEDY

                    output = result.get("result", {}).get("output")
                    if isinstance(output, str):
                        result["result"]["output"] = f"{output}. {REMEDY}"
                return result
            return await execute_registry_tool(
                request,
                context.conversation,
                context.config,
                name,
                arguments,
                context.credential_user,
            )

        return await _handle_mcp_tools_call(
            rpc_id,
            context.conversation.id,
            {**params, "name": name},
            self.conversation_store,
            self.agent_store,
            None,
            actor=context.policy_actor,
            credential_user=context.credential_user,
            request=request,
            execute_tool=execute,
            connector_policy=None
            if context.service is None
            else lambda untrusted: registry_connector_decision(
                request,
                context.config.name,
                params["name"],
                context.credential_user,
                untrusted_in_turn=untrusted,
            ),
        )
