"""The registry's view of operator YAML services plus the current workspace's connectors."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import HttpUrl, ValidationError

from zof_neutral.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.server.mcp_registry import McpRegistryConfig, McpService
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.tools.connectors.egress import EgressBoundary, plain_http_allowed
from zof_neutral.tools.connectors.templates import ConnectorTemplate, load_templates
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
)

_logger = logging.getLogger(__name__)

# OAuth connectors discover their endpoints at sign-in, so they carry no static ``oauth`` block.
_AUTH: dict[SignIn, str] = {
    SignIn.NONE: "none",
    SignIn.BEARER: "bearer",
    SignIn.API_KEY: "api_key",
    SignIn.OAUTH: "oauth",
}


class ConnectorIdError(ValueError):
    """A workspace connector id the registry cannot serve or that would shadow another."""


class ConnectorCatalog:
    """Operator services always win; a workspace connector never shadows one."""

    def __init__(
        self,
        store: ConnectorStore | None,
        operator: McpRegistryConfig | None,
        *,
        templates: dict[str, ConnectorTemplate] | None = None,
        boundary: EgressBoundary | None = None,
    ) -> None:
        self._store = store
        # Plain HTTP only where the operator's boundary admits it (see plain_http_allowed).
        self._boundary = boundary or EgressBoundary(mode="public")
        self._templates = load_templates() if templates is None else templates
        self.operator: dict[str, McpService] = (
            {s.id: s for s in operator.services} if operator else {}
        )

    @property
    def has_store(self) -> bool:
        return self._store is not None

    @property
    def store(self) -> ConnectorStore | None:
        return self._store

    @property
    def templates(self) -> dict[str, ConnectorTemplate]:
        return self._templates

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

    def service(self, service_id: str, *, listing: bool = False) -> McpService | None:
        """A callable service; *listing* also serves a connector whose tools are not listed yet."""
        if service_id in self.operator:
            return self.operator[service_id]
        if self._store is None:
            return None
        for connector, tools in self._store.enabled_mcp(service_id):
            return self._as_service(connector, tools, listing=listing)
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
        self,
        connector: Connector,
        tools: list[ConnectorTool],
        rules: list[RuleRow],
        *,
        actor: str,
        purge_credentials: Sequence[str] = (),
    ) -> Connector:
        if self._store is None:
            raise ConnectorIdError("workspace connectors need the credential cipher")
        self.check_new_id(connector.id)
        return self._store.create(
            connector, tools, rules, actor=actor, purge_credentials=purge_credentials
        )

    def _as_service(
        self, connector: Connector, tools: list[str], *, listing: bool = False
    ) -> McpService | None:
        if connector.id in self.operator or connector.id == FACTORY_MCP_SERVICE:
            _logger.warning("Connector %s is hidden by an operator service id", connector.id)
            return None
        if connector.source is ConnectorSource.OPERATOR:
            # Operator trust comes only from the YAML; a stored row claiming it is hidden.
            _logger.warning("Connector %s is hidden: stored rows cannot be operator", connector.id)
            return None
        auth = self._auth(connector)
        if auth is None or (not tools and not listing):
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
                    "shared_account": connector.shared_account,
                    "template_id": connector.template_id,
                    "allow_http": plain_http_allowed(self._boundary, connector.url),
                }
            )
        except ValidationError:
            _logger.warning("Connector %s has an invalid id or URL and is hidden", connector.id)
            return None

    def _auth(self, connector: Connector) -> str | None:
        if connector.sign_in is not SignIn.GITHUB:
            return _AUTH.get(connector.sign_in)
        # The built-in GitHub token goes only to the packaged entry's reviewed server URL.
        template = self._templates.get(connector.template_id or "")
        if (
            connector.source is ConnectorSource.TEMPLATE
            and template is not None
            and template.sign_in is SignIn.GITHUB
            and _same_url(str(template.url), connector.url)
        ):
            return "github"
        _logger.warning("Connector %s is hidden: GitHub sign-in needs its template", connector.id)
        return None


def _same_url(template_url: str, url: str) -> bool:
    try:
        return str(HttpUrl(url)) == template_url
    except ValidationError:
        return False
