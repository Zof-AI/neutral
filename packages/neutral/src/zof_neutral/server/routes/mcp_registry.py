"""Catalog and per-user account management for server-side MCP services."""

from __future__ import annotations

import asyncio
import logging
import time
from bisect import bisect_right
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.mcp_registry import McpOAuthHooks, McpRegistry, McpUpstreamError
from zof_neutral.server.registry_gateway import connector_tool_policy
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.routes._browser_session import INTEGRATIONS_PAGE, require_browser_session
from zof_neutral.server.routes.connections_base import ConnectionError, create_connection_router
from zof_neutral.stores.connector_store import MEMBER_CONNECTED, ConnectorNotFoundError
from zof_neutral.stores.credential_store.secret_cipher import SecretTooLargeError

_logger = logging.getLogger(__name__)


class ConnectMcpToken(BaseModel):
    token: str = Field(min_length=1, max_length=16000, repr=False)


def create_mcp_registry_router(
    registry: McpRegistry, auth_provider: AuthProvider | None
) -> APIRouter:
    router = APIRouter()

    def user(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    async def service(request: Request, service_id: str):
        try:
            return await registry.aservice(service_id, user(request))
        except ConnectionError as exc:
            raise HTTPException(404, str(exc)) from exc

    def require_person_to_connect(request: Request) -> None:
        require_browser_session(
            request, auth_provider, "connect an account to a connector", INTEGRATIONS_PAGE
        )

    @router.get("/mcp-registry/services")
    async def catalog(
        request: Request,
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
        after: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        user_id = user(request)
        data = []
        services = await asyncio.to_thread(lambda: registry.services)
        ids = sorted(entry.id for entry in services.values() if entry.permits(user_id))
        start = bisect_right(ids, after)
        page = ids[start : start + limit]
        for service_id in page:
            entry = services[service_id]
            connected = await asyncio.to_thread(
                registry.connected, entry, user_id, request.app.state
            )
            policy = await connector_tool_policy(
                registry,
                entry,
                user_id,
                now=int(time.time()),
                untrusted_in_turn=False,
                for_outside_agent=False,
            )
            decisions = {tool: policy(tool) for tool in entry.tools}
            data.append(
                {
                    "id": entry.id,
                    "title": entry.title,
                    "description": entry.description,
                    "auth": entry.auth,
                    "connected": connected,
                    "tools": entry.tools,
                    "connect_provider": f"mcp-{entry.id}" if entry.oauth else entry.auth,
                    "template_id": entry.template_id,
                    "tool_rules": {
                        tool: {"rule": d.rule.value, "reason": d.reason}
                        for tool, d in sorted(decisions.items())
                    },
                }
            )
        return {
            "data": data,
            "next_cursor": page[-1] if start + len(page) < len(ids) else None,
        }

    @router.put("/mcp-registry/services/{service_id}/connection")
    async def connect_token(
        request: Request, service_id: str, body: ConnectMcpToken
    ) -> dict[str, bool]:
        entry = await service(request, service_id)
        require_person_to_connect(request)
        if entry.auth not in {"bearer", "api_key"} or registry.store is None:
            raise HTTPException(400, "This service does not accept a personal token or key")
        if any(c.isspace() for c in body.token):
            raise HTTPException(400, "Tokens and keys must not contain whitespace")
        user_id = user(request)
        connectors = registry.catalog.store
        # A workspace connector remembers who connected, so its scheduled refresh has an account.
        also = (
            None
            if connectors is None or registry.catalog.is_operator(entry.id)
            else connectors.event_writer(entry.id, MEMBER_CONNECTED, actor=user_id, detail={})
        )
        try:
            await asyncio.to_thread(
                registry.store.upsert,
                user_id,
                f"mcp:{entry.id}",
                secret={"access_token": body.token},
                metadata={},
                also=also,
            )
        except SecretTooLargeError as exc:
            raise HTTPException(400, str(exc)) from None
        except ConnectorNotFoundError:
            raise HTTPException(404, "MCP service is unavailable for this user") from None
        return {"connected": True}

    @router.delete("/mcp-registry/services/{service_id}/connection")
    async def disconnect(request: Request, service_id: str) -> dict[str, bool]:
        entry = await service(request, service_id)
        if entry.auth not in {"oauth", "bearer", "api_key"} or registry.store is None:
            raise HTTPException(
                400, "Manage the shared provider connection in Sandbox Integrations"
            )
        user_id = user(request)
        # Revoke first, while the tokens are still readable; the local copy goes either way.
        try:
            revoked = await registry.revoke(entry, user_id)
        except Exception:  # noqa: BLE001 — a provider problem must never keep a grant stored
            _logger.info("Connector %s revocation failed", entry.id)
            revoked = False
        await asyncio.to_thread(registry.store.delete, user_id, f"mcp:{entry.id}")
        await asyncio.to_thread(registry.store.delete, user_id, f"mcp-pending:{entry.id}")
        return {"disconnected": True, "revoked": revoked}

    @router.post("/mcp-registry/services/{service_id}/test")
    async def test_connection(request: Request, service_id: str) -> dict[str, Any]:
        entry = await service(request, service_id)
        try:
            tools = await registry.execute(entry.id, user(request), request.app.state)
        except McpUpstreamError as exc:
            raise HTTPException(502, str(exc)) from None
        except ConnectionError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                502, "MCP connection failed. Check the account and server configuration."
            ) from exc
        return {"tools": [t.name for t in tools]}

    for entry in registry.operator_services.values():
        if entry.oauth:
            router.include_router(
                create_connection_router(
                    McpOAuthHooks(registry, entry),
                    auth_provider=auth_provider,
                    before_connect=require_person_to_connect,
                )
            )
    return router
