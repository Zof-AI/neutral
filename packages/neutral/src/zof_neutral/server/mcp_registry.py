"""Administrator-configured MCP services using the shared per-user credential store."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import functools
import hashlib
import logging
import math
import os
import secrets
import ssl
import time
from builtins import ExceptionGroup
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit
from weakref import WeakValueDictionary

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, model_validator

from zof_neutral.server.routes.connections_base import ConnectionError, ConnectStart
from zof_neutral.stores.credential_store.secret_cipher import (
    SecretTooLargeError,
    build_secret_cipher,
)
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.stores.entities import ProviderConnection
from zof_neutral.tools.connectors.egress import (
    EgressBoundary,
    GuardedTransport,
    guarded_transport,
    load_egress_boundary,
)
from zof_neutral.tools.connectors.types import ConnectorSource

if TYPE_CHECKING:
    import httpcore

    from zof_neutral.stores.connector_store import ConnectorStore
    from zof_neutral.tools.connectors.egress import Resolver
    from zof_neutral.tools.connectors.oauth_discovery import Upstream

_logger = logging.getLogger(__name__)


@functools.cache
def _bundled_tls_context() -> ssl.SSLContext:
    """The bundled CA store changes only with the package, so one context serves every client."""
    return httpx.create_ssl_context()


async def _tls_context() -> ssl.SSLContext:
    """A verifying context; an operator CA override is reread per client, off the event loop."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return await asyncio.to_thread(httpx.create_ssl_context)
    return _bundled_tls_context()


_EGRESS_REFUSED = "Destination is outside this server's allowed network."


class McpUpstreamError(ConnectionError):
    """Credential-safe diagnosis of an upstream request failure."""

    def __init__(self, message: str, *, kind: str, status_code: int | None = None) -> None:
        super().__init__(message + " The operation was not retried.")
        self.kind = kind
        self.status_code = status_code


def _upstream_error(exc: Exception) -> McpUpstreamError:
    # MCP's task groups wrap HTTP failures, sometimes alongside closed-stream errors.
    errors = [exc]
    for error in errors:
        if isinstance(error, ExceptionGroup):
            errors.extend(error.exceptions)
    for error in errors:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            detail = {
                401: "MCP service rejected the credential (HTTP 401). Reconnect the account.",
                403: (
                    "MCP service denied access (HTTP 403). Check the account's scopes, app "
                    "permissions, and organization access; reconnect if the grant changes."
                ),
                429: "MCP service rate limit reached (HTTP 429). Wait before trying again.",
            }.get(
                status,
                f"MCP service returned HTTP {status}. "
                "Check service configuration and availability.",
            )
            return McpUpstreamError(detail, kind="http", status_code=status)
    if any(isinstance(error, (TimeoutError, httpx.TimeoutException)) for error in errors):
        return McpUpstreamError("MCP request timed out; completion is unknown.", kind="timeout")
    if any(isinstance(error, httpx.RequestError) for error in errors):
        return McpUpstreamError(
            "MCP transport failed; completion is unknown. Check service connectivity.",
            kind="transport",
        )
    return McpUpstreamError(
        "MCP request failed. Ask the server operator to check diagnostics.", kind="unexpected"
    )


class OAuthConfig(BaseModel):
    """Explicit OAuth configuration for an approved MCP resource."""

    model_config = ConfigDict(extra="forbid")
    authorize_url: str
    token_url: str
    client_id: str
    client_secret_env: str | None = None
    scopes: list[str] = Field(default_factory=list)
    resource: str | None = None


class McpService(BaseModel):
    """A catalog entry. The operator sets the boundary; workspace admins pick destinations in it.

    ``tools`` is the operator allowlist for YAML entries and every current tool for a connector.
    """

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str
    description: str = ""
    url: str
    auth: Literal["none", "bearer", "api_key", "oauth", "github", "databricks"] = "bearer"
    oauth: OAuthConfig | None = None
    allowed_users: list[str] | None = None
    tools: list[str]
    allow_http: bool = False
    timeout: int = Field(default=60, ge=1, le=300)
    connector_source: ConnectorSource = ConnectorSource.OPERATOR
    api_key_header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9-]{1,64}$")
    #: Every member uses the workspace's one stored key (workspace connectors only).
    shared_account: bool = False
    #: The packaged template a workspace connector came from, so clients can show its logo.
    template_id: str | None = None

    @model_validator(mode="after")
    def validate_service(self) -> McpService:
        if "__" in self.id:
            raise ValueError("MCP service ids cannot contain the tool namespace separator '__'")
        if not self.tools and self.connector_source is ConnectorSource.OPERATOR:
            # Only a workspace connector's listing view may be empty, until its first refresh.
            raise ValueError("MCP services must list at least one tool")
        if self.oauth is not None and self.auth != "oauth":
            raise ValueError("oauth configuration is required only for auth=oauth")
        if (
            self.auth == "oauth"
            and self.oauth is None
            and self.connector_source is ConnectorSource.OPERATOR
        ):
            # Only workspace connectors discover their endpoints; operator YAML states them.
            raise ValueError("oauth configuration is required for auth=oauth")
        urls = [self.url]
        if self.oauth:
            urls += [self.oauth.authorize_url, self.oauth.token_url]
        for url in urls:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ({"http", "https"} if self.allow_http else {"https"})
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError(
                    "MCP/OAuth URLs require HTTPS (allow_http is for local development)"
                )
        return self

    def permits(self, user_id: str) -> bool:
        return self.allowed_users is None or user_id in self.allowed_users


class McpRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_url: str | None = None
    services: list[McpService]

    @model_validator(mode="after")
    def validate_catalog(self) -> McpRegistryConfig:
        if len({s.id for s in self.services}) != len(self.services):
            raise ValueError("MCP service ids must be unique")
        from zof_neutral.stores.mcp_selection import FACTORY_MCP_SERVICE

        if any(s.id == FACTORY_MCP_SERVICE for s in self.services):
            raise ValueError(f"MCP service id {FACTORY_MCP_SERVICE!r} is reserved")
        if any(s.connector_source is not ConnectorSource.OPERATOR for s in self.services):
            raise ValueError("registry YAML services are always operator services")
        if any(s.shared_account for s in self.services):
            raise ValueError("shared accounts are set per workspace connector, not in YAML")
        if any(s.template_id for s in self.services):
            raise ValueError("template_id is set per workspace connector, not in YAML")
        if any(s.oauth for s in self.services) and not self.public_url:
            raise ValueError("public_url is required for OAuth callbacks")
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
            ):
                raise ValueError("public_url must be an HTTPS base URL (HTTP only on localhost)")
        return self

    @classmethod
    def from_env(cls) -> McpRegistryConfig | None:
        path = os.environ.get("ZOF_NEUTRAL_MCP_REGISTRY")
        return cls.model_validate(yaml.safe_load(Path(path).read_text())) if path else None


# A disconnect waits at most this long for the provider before deleting its own copy.
_REVOKE_TIMEOUT_S = 5.0

# Non-secret sign-in facts kept on a connector grant so it can be refreshed without discovery.
_SIGN_IN_METADATA = (
    "token_url",
    "revocation_url",
    "client_slot",
    "client_id",
    "auth_method",
    "resource",
    "issuer",
)

# The shared key's provider cannot collide with a personal ``mcp:<id>``: ids have no '#'.
SHARED_ACCOUNT_USER = "workspace"


def url_query_provider(service_id: str) -> str:
    """Where a custom URL's query (often a vendor key) is kept, encrypted, out of the row."""
    return f"mcp:{service_id}#url-query"


def credential_providers(service_id: str) -> tuple[str, ...]:
    """Every credential a connector id can own; cleared when it is created or disabled."""
    return (
        f"mcp:{service_id}",
        f"mcp:{service_id}#shared",
        url_query_provider(service_id),
        f"mcp-pending:{service_id}",
        custom_client_provider(service_id),
    )


def custom_client_provider(service_id: str) -> str:
    """A custom server's OAuth client is the workspace's own, keyed by the never-reused id."""
    return f"mcp-client:custom:{service_id}"


def credential_key(service: McpService, user_id: str) -> tuple[str, str]:
    """The credential-store (user, provider) a call to *service* by *user_id* reads."""
    if service.shared_account:
        return SHARED_ACCOUNT_USER, f"mcp:{service.id}#shared"
    return user_id, f"mcp:{service.id}"


class McpConnectionStore:
    """Typed facade sharing the existing encrypted connections table."""

    def __init__(self, store: CredentialStore, service_id: str) -> None:
        self._store = store
        self.provider = f"mcp:{service_id}"

    def get(self, user_id: str, *, with_tokens: bool = False) -> ProviderConnection | None:
        return self._store.get(user_id, self.provider, with_secret=with_tokens)

    def delete(self, user_id: str) -> bool:
        return self._store.delete(user_id, self.provider)


class McpRegistry:
    """Resolve credentials and execute approved catalog tools on the server."""

    def __init__(
        self,
        config: McpRegistryConfig,
        store: CredentialStore | None,
        *,
        connectors: ConnectorStore | None = None,
        egress: EgressBoundary | None = None,
    ) -> None:
        from zof_neutral.tools.connectors.catalog import ConnectorCatalog

        self.local_connector_base: str | None = None
        self.config = config
        self.egress = egress or EgressBoundary(mode="public")
        # Seams for tests; production resolves with the system resolver and real sockets.
        self._egress_resolver: Resolver | None = None
        self._egress_backend: httpcore.AsyncNetworkBackend | None = None
        self.catalog = ConnectorCatalog(connectors, config, boundary=self.egress)
        self.store = store
        self._locks: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        needs_store = connectors is not None or any(
            s.auth in {"oauth", "bearer", "api_key"} for s in config.services
        )
        if needs_store and store is None:
            raise ValueError("MCP account connections require the existing KMS or Vault cipher")
        self.state_secret = os.environ.get("ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET", "")
        if any(s.oauth for s in config.services) and len(self.state_secret) < 32:
            raise ValueError(
                "Set ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET to at least 32 random characters"
            )

    @property
    def services(self) -> dict[str, McpService]:
        """Operator services, then this workspace's connectors (a database read when enabled)."""
        return self.catalog.services()

    @property
    def operator_services(self) -> dict[str, McpService]:
        return self.catalog.operator

    def service(self, service_id: str, user_id: str) -> McpService:
        service = self.catalog.service(service_id)
        if service is None or not service.permits(user_id):
            raise ConnectionError("MCP service is unavailable for this user")
        return service

    def listing_service(self, service_id: str, user_id: str) -> McpService:
        """Like ``service``, but a connector with no tools yet can still be listed."""
        service = self.catalog.service(service_id, listing=True)
        if service is None or not service.permits(user_id):
            raise ConnectionError("MCP service is unavailable for this user")
        return service

    async def alisting_service(self, service_id: str, user_id: str) -> McpService:
        if service_id in self.catalog.operator or not self.catalog.has_store:
            return self.listing_service(service_id, user_id)
        return await asyncio.to_thread(self.listing_service, service_id, user_id)

    async def aservice(self, service_id: str, user_id: str) -> McpService:
        """``service`` for async callers: a workspace connector lookup runs off the event loop."""
        if service_id in self.catalog.operator or not self.catalog.has_store:
            return self.service(service_id, user_id)
        return await asyncio.to_thread(self.service, service_id, user_id)

    def connected(self, service: McpService, user_id: str, app_state: Any) -> bool:
        """Whether *user_id* has the account *service* needs; blocking store read."""
        if service.auth in {"github", "databricks"}:
            store = getattr(app_state, f"{service.auth}_store", None)
            return store is not None and store.get(user_id) is not None
        if service.auth in {"oauth", "bearer", "api_key"}:
            return (
                self.store is not None
                and self.store.get(*credential_key(service, user_id)) is not None
            )
        return service.auth == "none"

    async def token(self, service: McpService, user_id: str, app_state: Any) -> str | None:
        if service.auth == "none":
            return None
        if service.auth in {"github", "databricks"}:
            from zof_neutral.server.connections_registry import connection_providers

            provider = next(p for p in connection_providers() if p.name == service.auth)
            store = getattr(app_state, f"{provider.name}_store", None)
            client = getattr(app_state, f"{provider.name}_client", None)
            if store is None or provider.credential_resolver is None:
                raise ConnectionError(f"Connect {provider.name} in Sandbox Integrations")
            payload = await provider.credential_resolver(user_id, store=store, client=client)
            if not payload or not isinstance(payload.get("token"), str):
                raise ConnectionError(f"Reconnect {provider.name} in Sandbox Integrations")
            return payload["token"]
        from zof_neutral.db.db_models import current_workspace_id

        assert self.store is not None
        owner, provider = credential_key(service, user_id)
        key = (current_workspace_id(), owner, provider)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            conn = await asyncio.to_thread(self.store.get, owner, provider, with_secret=True)
            if conn is None or not conn.secret or not conn.secret.get("access_token"):
                if service.shared_account:
                    raise ConnectionError("Ask an admin to set this connector's shared key")
                raise ConnectionError("Connect this MCP account in Settings > MCP")
            expiry = conn.metadata.get("expires_at")
            if (
                service.auth == "oauth"
                and expiry is not None
                and float(expiry) <= time.time() + 30
            ):
                refresh = conn.secret.get("refresh_token")
                if not refresh:
                    raise ConnectionError("Reconnect this MCP account in Settings > MCP")
                grant = {"grant_type": "refresh_token", "refresh_token": refresh}
                if service.oauth:
                    tokens = await self.exchange(service, grant)
                    metadata: dict[str, Any] = {}
                else:
                    tokens, metadata = await self._refresh_discovered(conn.metadata, grant)
                if tokens.get("refresh_token") is None:
                    tokens["refresh_token"] = refresh
                try:
                    updated = await asyncio.to_thread(
                        self.store.update_secret,
                        owner,
                        provider,
                        secret=tokens,
                        metadata={**metadata, **self.metadata(tokens)},
                    )
                except SecretTooLargeError as exc:
                    raise ConnectionError(str(exc)) from None
                if not updated:
                    raise ConnectionError("MCP account disconnected")
                return str(tokens["access_token"])
            return str(conn.secret["access_token"])

    def connector_url(self, service: McpService) -> str:
        """The URL to call: a workspace connector's stored query is re-attached only here."""
        if self.catalog.operator.get(service.id) == service or self.store is None:
            return service.url
        stored = self.store.get(
            SHARED_ACCOUNT_USER, url_query_provider(service.id), with_secret=True
        )
        query = (stored.secret or {}).get("query") if stored is not None else None
        return f"{service.url}?{query}" if isinstance(query, str) and query else service.url

    async def _refresh_discovered(
        self, stored: dict[str, Any], grant: dict[str, str]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Refresh a connector grant with the token endpoint and client saved at sign-in."""
        from zof_neutral.tools.connectors.oauth_discovery import (
            OAuthFlowError,
            load_client,
            token_request,
        )

        reconnect = ConnectionError("Reconnect this MCP account in Settings > MCP")
        slot = stored.get("client_slot")
        token_url = stored.get("token_url")
        if (
            not isinstance(slot, list)
            or len(slot) != 2
            or not isinstance(slot[0], int)
            or not isinstance(slot[1], str)
            or not isinstance(token_url, str)
        ):
            raise reconnect
        assert self.store is not None
        from zof_neutral.db.db_models import current_workspace_id

        client = await asyncio.to_thread(
            functools.partial(
                load_client, self.store, (slot[0], slot[1]), workspace_id=current_workspace_id()
            )
        )
        if client is None or client.client_id != stored.get("client_id"):
            raise reconnect
        method = stored.get("auth_method")
        if method in ("client_secret_post", "client_secret_basic", "none"):
            client = dataclasses.replace(client, auth_method=method)
        resource = stored.get("resource")
        if isinstance(resource, str):
            grant = {**grant, "resource": resource}
        try:
            tokens = await token_request(
                token_url, client, grant, self.upstream(await _tls_context())
            )
        except OAuthFlowError as exc:
            if exc.reason == "egress_refused":
                raise McpUpstreamError(_EGRESS_REFUSED, kind="egress") from None
            if exc.retryable:
                raise ConnectionError(
                    "MCP authorization could not reach the provider; try again"
                ) from None
            raise reconnect from None
        kept = {k: stored[k] for k in _SIGN_IN_METADATA if k in stored}
        return tokens, kept

    async def revoke(self, service: McpService, user_id: str) -> bool:
        """Ask the provider to revoke *user_id*'s grant; ``False`` when it cannot or did not."""
        from zof_neutral.db.db_models import current_workspace_id
        from zof_neutral.tools.connectors.oauth_discovery import load_client, revoke_tokens

        if self.store is None or service.auth != "oauth" or service.oauth is not None:
            return False
        conn = await asyncio.to_thread(
            self.store.get, user_id, f"mcp:{service.id}", with_secret=True
        )
        if conn is None or not conn.secret:
            return False
        url = conn.metadata.get("revocation_url")
        slot = conn.metadata.get("client_slot")
        if not isinstance(url, str) or not isinstance(slot, list) or len(slot) != 2:
            return False
        client = await asyncio.to_thread(
            functools.partial(
                load_client, self.store, (slot[0], slot[1]), workspace_id=current_workspace_id()
            )
        )
        if client is None or client.client_id != conn.metadata.get("client_id"):
            return False
        method = conn.metadata.get("auth_method")
        if method in ("client_secret_post", "client_secret_basic", "none"):
            client = dataclasses.replace(client, auth_method=method)
        try:
            async with asyncio.timeout(_REVOKE_TIMEOUT_S):
                return await revoke_tokens(
                    url, client, conn.secret, self.upstream(await _tls_context())
                )
        except TimeoutError:
            return False

    def upstream(self, verify: ssl.SSLContext | bool = True) -> Upstream:
        """Sign-in requests for workspace connectors always pass the egress boundary."""
        from zof_neutral.tools.connectors.oauth_discovery import Upstream

        return Upstream(
            self.egress,
            resolver=self._egress_resolver,
            network_backend=self._egress_backend,
            verify=verify,
        )

    def set_local_connector_base(self, host: str, port: int, prefix: str) -> None:
        """Only a known loopback listener can supply a default. Never trust request headers."""
        self.local_connector_base = None
        if host in {"127.0.0.1", "localhost"} and 0 < port <= 65535:
            path = prefix.strip().strip("/")
            self.local_connector_base = f"http://{host}:{port}/" + path

    def connector_redirect_uri(self) -> str | None:
        """The one callback for every connector sign-in, or ``None`` when it cannot be built.

        ``public_url`` from the registry YAML wins, else the server's
        ``ZOF_NEUTRAL_ACCOUNTS_BASE_URL``; plain HTTP is accepted only on localhost.
        """
        base = (
            self.config.public_url
            or os.environ.get("ZOF_NEUTRAL_ACCOUNTS_BASE_URL")
            or self.local_connector_base
            or ""
        )
        parsed = urlsplit(base.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
        ):
            return None
        return f"{base.strip().rstrip('/')}/v1/connectors/oauth/callback"

    def _transport(
        self, service: McpService, verify: ssl.SSLContext | bool = True
    ) -> GuardedTransport | None:
        """Only services loaded from the operator YAML skip the boundary, judged by provenance."""
        if self.catalog.operator.get(service.id) == service:
            return None
        return guarded_transport(
            self.egress,
            resolver=self._egress_resolver,
            network_backend=self._egress_backend,
            verify=verify,
        )

    @staticmethod
    def metadata(tokens: dict[str, Any]) -> dict[str, Any]:
        expiry = tokens.get("expires_in")
        if expiry is None:
            return {"expires_at": None}
        try:
            seconds = float(expiry)
            if isinstance(expiry, bool) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ConnectionError("MCP provider returned an invalid token expiry") from None
        return {"expires_at": time.time() + seconds}

    async def exchange(self, service: McpService, data: dict[str, Any]) -> dict[str, Any]:
        oauth = service.oauth
        assert oauth is not None
        data = {**data, "client_id": oauth.client_id}
        if oauth.client_secret_env:
            secret = os.environ.get(oauth.client_secret_env)
            if not secret:
                raise ConnectionError("MCP OAuth client secret is not configured")
            data["client_secret"] = secret
        if oauth.resource:
            data["resource"] = oauth.resource
        tls = await _tls_context()
        transport = self._transport(service, tls)
        options: dict[str, Any] = {} if transport is None else {"transport": transport}
        try:
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=20, verify=tls, **options
            ) as client:
                response = await client.post(
                    oauth.token_url, data=data, headers={"Accept": "application/json"}
                )
        except httpx.RequestError:
            if transport is not None and transport.refusal is not None:
                _logger.warning("Registry MCP token exchange refused service=%s", service.id)
                raise McpUpstreamError(_EGRESS_REFUSED, kind="egress") from None
            raise ConnectionError(
                "MCP authorization could not reach the provider; try again"
            ) from None
        if response.status_code != 200:
            raise ConnectionError("MCP authorization failed; reconnect the account")
        try:
            tokens = response.json()
        except ValueError:
            raise ConnectionError("MCP provider returned an invalid token response") from None
        if not isinstance(tokens, dict):
            raise ConnectionError("MCP provider returned an invalid token response")
        access_token = tokens.get("access_token")
        token_type = tokens.get("token_type", "Bearer")
        refresh_token = tokens.get("refresh_token")
        if (
            not isinstance(access_token, str)
            or not access_token
            or any(c.isspace() for c in access_token)
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or (
                refresh_token is not None
                and (not isinstance(refresh_token, str) or not refresh_token)
            )
        ):
            raise ConnectionError("MCP provider did not return a valid bearer grant")
        self.metadata(tokens)
        return tokens

    async def execute(
        self,
        service_id: str,
        user_id: str,
        app_state: Any,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        all_tools: bool = False,
    ) -> Any:
        """Call *tool*, or list tools: the catalog's own, or every tool when *all_tools*."""
        listing = tool is None and all_tools
        service = await (
            self.alisting_service(service_id, user_id)
            if listing
            else self.aservice(service_id, user_id)
        )
        if tool is not None and tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        token = await self.token(service, user_id, app_state)
        url = await asyncio.to_thread(self.connector_url, service)
        if not token:
            headers = {}
        elif service.auth == "api_key":
            headers = {service.api_key_header: token}
        else:
            headers = {"Authorization": f"Bearer {token}"}
        transport: GuardedTransport | None = None
        try:
            async with asyncio.timeout(service.timeout):
                tls = await _tls_context()
                transport = self._transport(service, tls)
                options: dict[str, Any] = {} if transport is None else {"transport": transport}
                async with (
                    httpx.AsyncClient(
                        headers=headers,
                        follow_redirects=False,
                        timeout=service.timeout,
                        verify=tls,
                        **options,
                    ) as client,
                    streamable_http_client(url, http_client=client) as (
                        read,
                        write,
                        _,
                    ),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    if tool is not None:
                        return await session.call_tool(tool, arguments or {})
                    tools = []
                    cursor = None
                    for _ in range(100):
                        result = await session.list_tools(cursor=cursor)
                        tools.extend(
                            t for t in result.tools if all_tools or t.name in service.tools
                        )
                        cursor = result.nextCursor
                        if not cursor:
                            return tools
                    raise ConnectionError("MCP tool catalog exceeded the pagination limit")
        except Exception as exc:
            # The MCP client may swallow the connect error, so the transport's record decides.
            if transport is not None and transport.refusal is not None:
                failure = McpUpstreamError(_EGRESS_REFUSED, kind="egress")
            elif isinstance(exc, ConnectionError):
                raise
            else:
                failure = _upstream_error(exc)
            _logger.warning(
                "Registry MCP request failed service=%s tool=%s failure=%s http_status=%s",
                service.id,
                tool or "tools/list",
                failure.kind,
                failure.status_code,
            )
            raise failure from None


def build_mcp_registry_from_env(db_uri: str) -> McpRegistry | None:
    """Build the operator YAML catalog plus workspace connectors, or ``None`` with neither.

    Workspace connectors need the credential cipher; invalid catalogs raise at startup.
    """
    egress = load_egress_boundary()
    config = McpRegistryConfig.from_env()
    cipher = build_secret_cipher()
    if cipher is None:
        return None if config is None else McpRegistry(config, None, egress=egress)
    from zof_neutral.stores.connector_store import ConnectorStore

    return McpRegistry(
        config or McpRegistryConfig(services=[]),
        CredentialStore(db_uri, cipher),
        connectors=ConnectorStore(db_uri),
        egress=egress,
    )


class McpOAuthHooks:
    """Reuse the existing user-bound OAuth connect/callback/disconnect routes."""

    def __init__(self, registry: McpRegistry, service: McpService) -> None:
        assert registry.store is not None
        self.registry = registry
        self.service = service
        self.provider = f"mcp-{service.id}"
        self.store = McpConnectionStore(registry.store, service.id)

    def signing_key(self) -> str:
        return self.registry.state_secret

    def status_fields(self, connection: ProviderConnection | None) -> dict[str, Any]:  # noqa: ARG002
        return {}

    def begin(self, request: Any, build_state: Any) -> ConnectStart:
        oauth = self.service.oauth
        assert oauth is not None
        from zof_neutral.server.auth import RESERVED_USER_LOCAL
        from zof_neutral.server.routes._auth_helpers import require_user

        user_id = require_user(request, request.app.state.mcp_registry_auth) or RESERVED_USER_LOCAL
        self.registry.service(self.service.id, user_id)
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        assert self.registry.store is not None
        try:
            self.registry.store.upsert(
                user_id,
                f"mcp-pending:{self.service.id}",
                secret={"verifier": verifier, "nonce": nonce},
                metadata={},
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        params = {
            "client_id": oauth.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri(),
            "scope": " ".join(oauth.scopes),
            "state": build_state({"nonce": nonce, "service": self.service.id}),
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode(),
            "code_challenge_method": "S256",
        }
        if oauth.resource:
            params["resource"] = oauth.resource
        separator = "&" if "?" in oauth.authorize_url else "?"
        return ConnectStart(authorize_url=oauth.authorize_url + separator + urlencode(params))

    def redirect_uri(self) -> str:
        base = str(self.registry.config.public_url).rstrip("/")
        return f"{base}/v1/connections/{self.provider}/callback"

    async def complete(self, user_id: str, code: str, claims: dict[str, Any]) -> None:
        self.registry.service(self.service.id, user_id)
        store = self.registry.store
        assert store is not None
        pending = await asyncio.to_thread(
            store.get, user_id, f"mcp-pending:{self.service.id}", with_secret=True
        )
        if (
            not pending
            or not pending.secret
            or claims.get("service") != self.service.id
            or not secrets.compare_digest(
                str(pending.secret.get("nonce", "")), str(claims.get("nonce", ""))
            )
        ):
            raise ConnectionError("MCP authorization expired; try connecting again")
        await asyncio.to_thread(store.delete, user_id, f"mcp-pending:{self.service.id}")
        tokens = await self.registry.exchange(
            self.service,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri(),
                "code_verifier": pending.secret["verifier"],
            },
        )
        try:
            await asyncio.to_thread(
                store.upsert,
                user_id,
                f"mcp:{self.service.id}",
                secret=tokens,
                metadata=self.registry.metadata(tokens),
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
