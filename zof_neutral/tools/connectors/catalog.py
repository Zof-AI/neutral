"""The registry's view of operator YAML services plus the current workspace's connectors."""

from __future__ import annotations

import logging

from pydantic import ValidationError

from zof_neutral.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.server.mcp_registry import McpRegistryConfig, McpService
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.tools.connectors.types import Connector, ConnectorTool, RuleRow, SignIn

_logger = logging.getLogger(__name__)

# OAuth connectors stay hidden until per-user OAuth discovery lands; hidden means unusable.
_AUTH: dict[SignIn, str] = {
    SignIn.NONE: "none",
    SignIn.BEARER: "bearer",
    SignIn.API_KEY: "api_key",
    SignIn.GITHUB: "github",
}


class ConnectorIdError(ValueError):
    """A workspace connector id the registry cannot serve or that would shadow another."""


class ConnectorCatalog:
    """Operator services always win; a workspace connector never shadows one."""

    def __init__(self, store: ConnectorStore | None, operator: McpRegistryConfig | None) -> None:
        self._store = store
        self.operator: dict[str, McpService] = (
            {s.id: s for s in operator.services} if operator else {}
        )

    @property
    def has_store(self) -> bool:
        return self._store is not None

    def is_operator(self, service_id: str) -> bool:
        return service_id in self.operator

    def services(self) -> dict[str, McpService]:
        if self._store is None:
            return self.operator
        merged = dict(self.operator)
        for connector, tools in self._store.enabled_mcp():
            service = self._as_service(connector, tools)
            if service is not None:
                merged[service.id] = service
        return merged

    def service(self, service_id: str) -> McpService | None:
        if service_id in self.operator:
            return self.operator[service_id]
        if self._store is None:
            return None
        for connector, tools in self._store.enabled_mcp(service_id):
            return self._as_service(connector, tools)
        return None

    def check_new_id(self, connector_id: str) -> None:
        if connector_id == FACTORY_MCP_SERVICE or connector_id in self.operator:
            raise ConnectorIdError(f"connector id {connector_id!r} is already taken")
        try:
            McpService(id=connector_id, title="-", url="https://example.com", tools=["-"])
        except ValidationError:
            raise ConnectorIdError(
                "connector ids are 1-40 lowercase letters, digits, '-' or '_', "
                "start with a letter and contain no '__'"
            ) from None

    def create(
        self, connector: Connector, tools: list[ConnectorTool], rules: list[RuleRow], *, actor: str
    ) -> Connector:
        if self._store is None:
            raise ConnectorIdError("workspace connectors need the credential cipher")
        self.check_new_id(connector.id)
        return self._store.create(connector, tools, rules, actor=actor)

    def _as_service(self, connector: Connector, tools: list[str]) -> McpService | None:
        if connector.id in self.operator or connector.id == FACTORY_MCP_SERVICE:
            _logger.warning("Connector %s is hidden by an operator service id", connector.id)
            return None
        auth = _AUTH.get(connector.sign_in)
        if auth is None or not tools:
            return None
        try:
            return McpService.model_validate(
                {
                    "id": connector.id,
                    "title": connector.title,
                    "url": connector.url,
                    "auth": auth,
                    "tools": tools,
                    "connector_source": connector.source,
                }
            )
        except ValidationError:
            _logger.warning("Connector %s has an invalid id or URL and is hidden", connector.id)
            return None
