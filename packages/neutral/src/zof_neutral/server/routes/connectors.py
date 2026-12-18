"""Workspace connector catalog API: admins add, rule and refresh connectors; members tighten."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator

from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider, effective_admin
from zof_neutral.server.mcp_registry import (
    SHARED_ACCOUNT_USER,
    McpRegistry,
    _tls_context,
    credential_providers,
    url_query_provider,
)
from zof_neutral.server.routes._browser_session import (
    BROWSER_REQUIRED,
    INTEGRATIONS_PAGE,
    browser_refusal,
    needs_browser_session,
)
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.stores.connector_store import (
    ConnectorExistsError,
    ConnectorNotFoundError,
    RuleWouldLoosenError,
)
from zof_neutral.stores.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.tools.connectors.app_setup import setup_view
from zof_neutral.tools.connectors.catalog import ConnectorIdError
from zof_neutral.tools.connectors.egress import plain_http_allowed
from zof_neutral.tools.connectors.oauth_discovery import discover, mark_client_needed
from zof_neutral.tools.connectors.policy import (
    TOOL_LIST_MAX_AGE_S,
    PolicyInput,
    default_rule,
    resolve_tool_policy,
)
from zof_neutral.tools.connectors.probe import ProbeResult, probe
from zof_neutral.tools.connectors.refresh import (
    UNLISTED_SCHEMA,
    failure_kind,
    plan_refresh,
    shown_text,
)
from zof_neutral.tools.connectors.templates import ConnectorTemplate
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    RuleRow,
    SignIn,
    ToolRule,
)

_logger = logging.getLogger(__name__)

RETRY_AFTER_S = 30
_STORE_RETRY_AFTER_S = 5
_SETUP_LOOKUP_S = 10
_STRICTNESS = {ToolRule.ALLOW: 0, ToolRule.ASK: 1, ToolRule.BLOCK: 2}
SHARED_ACCOUNT_WARNING = (
    "Every member now acts as this one account: their calls run with its access, "
    "and the server sees them all as the same user."
)
_UNREADABLE = (
    "This connector was saved in a format this server cannot read, so it stays blocked. "
    "Disable it, or update the server."
)
_PROBE_ANSWERS: dict[str, tuple[int, str]] = {
    "egress_refused": (400, "Destination is outside this server's allowed network."),
    "https_required": (400, "Connector URLs must use HTTPS."),
    "invalid_url": (400, "The connector URL is not valid."),
    "not_mcp": (400, "The URL did not answer as an MCP server. Check the address."),
    "key_rejected": (400, "The server rejected the key. Check it and try again."),
    "probe_timeout": (503, "The server did not answer in time. Try again shortly."),
    "unreachable": (503, "The server could not be reached. Try again shortly."),
}


# ``probe``'s signature; a seam so route tests need no live server.
type Prober = Callable[..., Awaitable[ProbeResult]]


class PermissionChecker(Protocol):
    def is_admin(self, user_id: str) -> bool: ...


class ConnectorApiError(Exception):
    """A handled refusal; becomes ``{"reason", "message"}`` with its status."""

    def __init__(
        self, status: int, reason: str, message: str, *, retry_after: int | None = None
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.message = message
        self.retry_after = retry_after

    def response(self) -> JSONResponse:
        headers = {} if self.retry_after is None else {"Retry-After": str(self.retry_after)}
        return JSONResponse(
            {"reason": self.reason, "message": self.message},
            status_code=self.status,
            headers=headers,
        )


def _handled[**P](
    handler: Callable[P, Awaitable[Any]],
) -> Callable[P, Awaitable[Any]]:
    """Every failure leaves as a reason code; a store failure is retryable, never a 500."""

    @functools.wraps(handler)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            return await handler(*args, **kwargs)
        except ConnectorApiError as exc:
            return exc.response()
        except ConnectorNotFoundError:
            return ConnectorApiError(404, "connector_not_found", "No such connector.").response()
        except Exception as exc:  # noqa: BLE001 — never a 500; the write rolled back
            _logger.warning("Connector API %s failed: %s", handler.__name__, type(exc).__name__)
            return ConnectorApiError(
                503,
                "store_unavailable",
                "The change could not be saved. Check the connector and try again shortly.",
                retry_after=_STORE_RETRY_AFTER_S,
            ).response()

    return wrapper


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Key(_Body):
    key: str | None = Field(default=None, min_length=1, max_length=16000, repr=False)

    @field_validator("key")
    @classmethod
    def _no_whitespace(cls, value: str | None) -> str | None:
        if value is not None and any(c.isspace() for c in value):
            raise ValueError("keys must not contain whitespace")
        return value


class CreateFromTemplate(_Body):
    reuse_existing: bool = False
    template_id: str = Field(min_length=1, max_length=64)
    id: str | None = Field(default=None, max_length=64)


class CreateCustom(_Key):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=80)
    id: str | None = Field(default=None, max_length=64)
    sign_in: SignIn | None = None

    @field_validator("title")
    @classmethod
    def _plain_title(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("titles are one line of plain text")
        return value


class CheckUrl(_Key):
    url: str = Field(min_length=1, max_length=2048)


class RuleBody(_Body):
    rule: Literal["allow", "ask", "block"]


class RulesBody(_Body):
    rules: dict[str, Literal["allow", "ask", "block"]] = Field(min_length=1, max_length=1000)


class SharedAccountBody(_Key):
    enabled: bool = Field(strict=True)


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        data = json.loads(await request.body())
    except ValueError:
        raise ConnectorApiError(400, "invalid_request", "The body must be JSON.") from None
    if not isinstance(data, dict):
        raise ConnectorApiError(400, "invalid_request", "The body must be a JSON object.")
    return data


async def _parse[M: BaseModel](request: Request, model: type[M]) -> M:
    return _validate(model, await _json_object(request))


def _validate[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # Field names only: the input may hold a key.
        fields = sorted({".".join(map(str, e["loc"])) or "body" for e in exc.errors()})
        raise ConnectorApiError(
            400, "invalid_request", f"Check these fields: {', '.join(fields)}."
        ) from None


def normalise_url(raw: str, *, allow_http: bool = False) -> tuple[str, str]:
    """An HTTPS URL with a host (HTTP too under an allowlist), split into shown URL and query."""
    value = raw.strip()
    invalid = ConnectorApiError(
        400,
        "invalid_url",
        "Use a plain HTTPS address, like https://mcp.example.com/mcp, with no user name, "
        "password or #fragment.",
    )
    if not value or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise invalid
    schemes = ("https", "http") if allow_http else ("https",)
    scheme = next((s for s in schemes if value.lower().startswith(f"{s}://")), None)
    if scheme is None or "#" in value:
        raise invalid
    authority = value[len(scheme) + 3 :].split("/", 1)[0].split("?", 1)[0]
    if "@" in authority or not authority:
        raise invalid
    try:
        url = HttpUrl(value)
    except ValidationError:
        raise invalid from None
    if url.scheme != scheme or not url.host or url.username or url.password or url.fragment:
        raise invalid
    shown = urlsplit(str(url))
    return urlunsplit((shown.scheme, shown.netloc, shown.path, "", "")), shown.query


def _custom_connector(
    connector_id: str, title: str, url: str, result: ProbeResult, admin: str, now: int
) -> Connector:
    return Connector(
        id=connector_id,
        workspace_id=0,
        kind=ConnectorKind.MCP,
        title=title,
        url=url,
        sign_in=result.sign_in,
        source=ConnectorSource.CUSTOM,
        template_id=None,
        template_version=None,
        shared_account=False,
        egress_host=HttpUrl(url).host,
        created_by=admin,
        created_at=now,
        tools_refreshed_at=None if result.tools is None else now,
        last_ok_at=now,
        last_error_kind=None,
        disabled=False,
    )


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32].strip("-")
    if not slug or not slug[0].isalpha():
        slug = f"c-{slug}".strip("-")
    return slug


def _view(
    connector: Connector,
    tools: list[ConnectorTool],
    rules: list[RuleRow],
    user_id: str,
    now: int,
    url_query_set: bool | None = None,
    token_expires_at: int | None = None,
    sign_in: SignIn | None = None,
    needs_setup: bool = False,
    titles: dict[str, str] | None = None,
) -> dict[str, Any]:
    workspace = {r.tool: r.rule for r in rules if r.scope == "workspace"}
    mine = {r.tool: r.rule for r in rules if r.scope == "user" and r.user_id == user_id}
    entries = []
    for tool in sorted((t for t in tools if not t.removed), key=lambda t: t.name):
        decision = resolve_tool_policy(
            PolicyInput(
                connector_id=connector.id,
                tool=tool.name,
                source=connector.source,
                known_tool=True,
                risk=tool.risk,
                workspace_rule=workspace.get(tool.name),
                user_rule=mine.get(tool.name),
                tools_refreshed_at=connector.tools_refreshed_at,
                now=now,
                untrusted_in_turn=False,
                for_outside_agent=False,
            )
        )
        entries.append(
            {
                "name": tool.name,
                "title": (titles or {}).get(tool.name) or tool.title,
                "risk": None if tool.risk is None else tool.risk.value,
                "needs_review": tool.needs_review,
                "workspace_rule": workspace.get(tool.name),
                "my_rule": mine.get(tool.name),
                "effective_rule": decision.rule.value,
                "reason": decision.reason,
            }
        )
    refreshed = connector.tools_refreshed_at
    if connector.last_error_kind is not None:
        status = "error"
    elif connector.last_ok_at is not None:
        status = "ok"
    else:
        status = "unknown"
    return {
        "id": connector.id,
        "title": connector.title,
        "url": connector.url,
        "kind": connector.kind.value,
        "source": connector.source.value,
        "sign_in": (sign_in or connector.sign_in).value,
        # An admin must enter the provider's app before anyone can sign in.
        "needs_setup": needs_setup,
        "template_id": connector.template_id,
        "template_version": connector.template_version,
        "shared_account": connector.shared_account,
        "token_expires_at": token_expires_at,
        "health": {
            "status": status,
            "last_ok_at": connector.last_ok_at,
            "last_error_kind": connector.last_error_kind,
            "tools_refreshed_at": refreshed,
            "tools_stale": refreshed is None
            or refreshed > now
            or now - refreshed > TOOL_LIST_MAX_AGE_S,
        },
        "tools": entries,
        # Admins learn only that a key rides in the URL; members do not see the field.
        **({} if url_query_set is None else {"url_query_set": url_query_set}),
    }


def _expiry(metadata: dict[str, Any]) -> int | None:
    value = metadata.get("expires_at")
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return int(value)


def caller(request: Request, auth_provider: AuthProvider | None) -> str:
    if auth_provider is None:
        return RESERVED_USER_LOCAL
    user_id = auth_provider.get_user_id(request)
    if not user_id:
        raise ConnectorApiError(401, "unauthenticated", "Sign in to use connectors.")
    return user_id


def require_browser(request: Request, auth_provider: AuthProvider | None, action: str) -> None:
    """Refuse a change that could let agents do more, unless a person asked in the browser."""
    refusal = browser_refusal(request, auth_provider, action, INTEGRATIONS_PAGE)
    if refusal is not None:
        raise ConnectorApiError(403, BROWSER_REQUIRED, refusal)


async def require_admin(
    request: Request,
    auth_provider: AuthProvider | None,
    permission_store: PermissionChecker | None,
) -> str:
    user_id = caller(request, auth_provider)
    if permission_store is None:
        return user_id
    is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
    if not effective_admin(is_admin):
        raise ConnectorApiError(
            403, "admin_required", "Only workspace admins can change connectors."
        )
    return user_id


def create_connectors_router(
    registry: McpRegistry,
    auth_provider: AuthProvider | None,
    permission_store: PermissionChecker | None,
    *,
    prober: Prober = probe,
) -> APIRouter:
    catalog = registry.catalog
    store = catalog.store
    credentials = registry.store
    if store is None or credentials is None:
        raise ValueError("the connector API needs the connector and credential stores")
    router = APIRouter()

    from zof_neutral.server.routes.connector_oauth import (
        client_slots,
        create_connector_oauth_router,
        template_client_provider,
    )

    def client_sources() -> dict[str, object]:
        """Who supplied each sign-in app in this workspace, by its credential provider."""
        rows = credentials.list_for_user(RESERVED_USER_LOCAL)
        return {row.provider: row.metadata.get("source") for row in rows}

    def template_needs_setup(template: ConnectorTemplate, sources: dict[str, object]) -> bool:
        return (
            template.setup is not None
            and catalog.template_sign_in(template) is SignIn.OAUTH
            and sources.get(template_client_provider(template.id)) != "admin"
        )

    def needs_setup(connector: Connector, sources: dict[str, object]) -> bool:
        if catalog.sign_in(connector) is not SignIn.OAUTH:
            return False
        source = sources.get(client_slots(connector).entered[1])
        template = (
            catalog.templates.get(connector.template_id or "")
            if connector.source is ConnectorSource.TEMPLATE
            else None
        )
        if template is not None and template_needs_setup(template, sources):
            return True
        return source == "needed"

    def tool_titles(connector: Connector) -> dict[str, str]:
        if connector.source is not ConnectorSource.TEMPLATE:
            return {}
        template = catalog.templates.get(connector.template_id or "")
        return {} if template is None else template.tool_titles

    async def note_missing_client(connector: Connector) -> None:
        """Learn now whether a new server registers apps itself, so its card can say so."""
        if connector.sign_in is not SignIn.OAUTH:
            return
        try:
            async with asyncio.timeout(_SETUP_LOOKUP_S):
                info = await discover(connector.url, registry.upstream(await _tls_context()))
            if info.registration_url is None:
                slot = client_slots(connector).entered
                await asyncio.to_thread(mark_client_needed, credentials, slot)
        except Exception as exc:  # noqa: BLE001 — the connector is saved; Connect finds out later
            _logger.info("Connector %s setup lookup: %s", connector.id, type(exc).__name__)

    def user_of(request: Request) -> str:
        return caller(request, auth_provider)

    async def admin_of(request: Request) -> str:
        return await require_admin(request, auth_provider, permission_store)

    def save_rules(request: Request, rows: list[RuleRow]) -> None:
        """Save rules; a bearer token may only make them stricter."""
        try:
            store.set_rules(rows, only_stricter=needs_browser_session(request, auth_provider))
        except RuleWouldLoosenError:
            require_browser(request, auth_provider, "loosen a tool's rule")
            raise

    def row_exists(connector_id: str) -> bool:
        try:
            return store.get(connector_id) is not None
        except ValueError:
            return True

    def load(connector_id: str) -> Connector:
        try:
            connector = store.get(connector_id)
        except ValueError:
            raise ConnectorApiError(409, "connector_unreadable", _UNREADABLE) from None
        if connector is None or connector.disabled:
            raise ConnectorApiError(404, "connector_not_found", "No such connector.")
        return connector

    def current_tool(connector_id: str, tool: str) -> ConnectorTool:
        for row in store.tools(connector_id):
            if row.name == tool and not row.removed:
                return row
        raise ConnectorApiError(404, "tool_not_found", "This connector has no such tool.")

    def require_tools(connector_id: str, names: Iterable[str]) -> None:
        tools = store.tools(connector_id)
        current = {t.name for t in tools if not t.removed}
        if not current.issuperset(names):
            raise ConnectorApiError(404, "tool_not_found", "This connector has no such tool.")

    def taken(connector_id: str) -> bool:
        return (
            connector_id == FACTORY_MCP_SERVICE
            or catalog.is_operator(connector_id)
            or row_exists(connector_id)
        )

    def resolve_id(requested: str | None, base: str) -> str:
        if requested is not None:
            if requested == FACTORY_MCP_SERVICE or catalog.is_operator(requested):
                raise ConnectorApiError(
                    400, "connector_id_taken", "That id belongs to a server-wide service."
                )
            try:
                catalog.check_new_id(requested)
            except ConnectorIdError as exc:
                raise ConnectorApiError(400, "invalid_connector_id", str(exc)) from None
            if row_exists(requested):
                # Ids are never reused, so old per-user credentials can never bind again.
                raise ConnectorApiError(
                    409, "connector_exists", "That id is in use or was used before."
                )
            return requested
        for n in range(1, 100):
            candidate = base if n == 1 else f"{base[:36]}-{n}"
            if not taken(candidate):
                return candidate
        raise ConnectorApiError(409, "connector_exists", "Choose an id for this connector.")

    def purge_credentials(connector_id: str) -> None:
        for provider in credential_providers(connector_id):
            for conn in credentials.list_all(provider=provider):
                credentials.delete(conn.user_id, provider, account_id=conn.account_id)

    def url_query_set(connector_ids: list[str]) -> dict[str, bool]:
        assert credentials is not None
        held = {
            conn.provider
            for conn in credentials.list_all()
            if conn.user_id == SHARED_ACCOUNT_USER and conn.provider.endswith("#url-query")
        }
        return {cid: url_query_provider(cid) in held for cid in connector_ids}

    def token_expiries(user_id: str) -> dict[str, int | None]:
        """Expiry by provider for the caller's own and the shared connections."""
        assert credentials is not None
        held = [
            *credentials.list_for_user(user_id),
            *credentials.list_for_user(SHARED_ACCOUNT_USER),
        ]
        return {conn.provider: _expiry(conn.metadata) for conn in held if conn.account_id == ""}

    def create(connector: Connector, tools: list[ConnectorTool], rules: list[RuleRow]) -> None:
        # Stray credentials for this id are cleared only by the create that wins the id.
        try:
            catalog.create(
                connector,
                tools,
                rules,
                actor=connector.created_by,
                purge_credentials=credential_providers(connector.id),
            )
        except ConnectorExistsError:
            raise ConnectorApiError(
                409, "connector_exists", "That id is in use or was used before."
            ) from None
        except ConnectorIdError as exc:
            raise ConnectorApiError(400, "invalid_connector_id", str(exc)) from None

    def created_view(connector_id: str, user_id: str) -> JSONResponse:
        connector = load(connector_id)
        view = _view(
            connector,
            store.tools(connector_id),
            store.rules(connector_id, user_id),
            user_id,
            int(time.time()),
            url_query_set([connector_id])[connector_id],
            sign_in=catalog.sign_in(connector),
            needs_setup=needs_setup(connector, client_sources()),
            titles=tool_titles(connector),
        )
        return JSONResponse(view, status_code=201)

    async def probed(
        url: str, query: str, key: str | None, expected: SignIn | None
    ) -> ProbeResult:
        """Probe the way create does; every refusal leaves as the same reason code."""
        result = await prober(
            f"{url}?{query}" if query else url,
            registry.egress,
            key=key,
            resolver=registry._egress_resolver,
            network_backend=registry._egress_backend,
        )
        if result.reason is not None or result.refusal is not None:
            reason = result.reason or "unreachable"
            status, message = _PROBE_ANSWERS.get(reason, (503, _PROBE_ANSWERS["unreachable"][1]))
            if reason == "egress_refused" and result.refusal:
                message = result.refusal
            raise ConnectorApiError(
                status,
                reason if reason in _PROBE_ANSWERS else "unreachable",
                message,
                retry_after=RETRY_AFTER_S if status == 503 else None,
            )
        if result.sign_in is SignIn.GITHUB:
            raise ConnectorApiError(
                400,
                "github_sign_in_reserved",
                "GitHub sign-in is only for the ready-made GitHub connector.",
            )
        if expected is not None and expected is not result.sign_in:
            raise ConnectorApiError(
                400,
                "sign_in_mismatch",
                f"The server asks for {result.sign_in.value} sign-in.",
            )
        if result.sign_in is SignIn.BEARER and result.tools is None:
            raise ConnectorApiError(
                400, "key_required", "This server needs a key. Add one so its tools can be listed."
            )
        return result

    template_lock = asyncio.Lock()

    async def from_template(body: CreateFromTemplate, admin: str) -> JSONResponse:
        # Two tabs can both start sign-in before either catalog reload completes.
        async with template_lock:
            return await add_template(body, admin)

    async def add_template(body: CreateFromTemplate, admin: str) -> JSONResponse:
        template = catalog.templates.get(body.template_id)
        if template is None:
            raise ConnectorApiError(404, "template_not_found", "No such ready-made connector.")
        now = int(time.time())
        if body.reuse_existing and body.id is None:
            existing, _ = await asyncio.to_thread(store.list_readable)
            for row in existing:
                if (
                    row.source is ConnectorSource.TEMPLATE
                    and row.template_id == template.id
                    and row.template_version == template.version
                    and row.title == template.title
                    and row.url == str(template.url)
                    and row.sign_in == template.sign_in
                    and not row.disabled
                    and not row.shared_account
                ):
                    return await asyncio.to_thread(created_view, row.id, admin)
        connector_id = await asyncio.to_thread(resolve_id, body.id, template.id)
        connector = Connector(
            id=connector_id,
            workspace_id=0,
            kind=ConnectorKind.MCP,
            title=template.title,
            url=str(template.url),
            sign_in=template.sign_in,
            source=ConnectorSource.TEMPLATE,
            template_id=template.id,
            template_version=template.version,
            shared_account=False,
            egress_host=template.egress_host,
            created_by=admin,
            created_at=now,
            tools_refreshed_at=now,
            last_ok_at=None,
            last_error_kind=None,
            disabled=False,
        )
        names = sorted(template.tools)
        tools = [
            ConnectorTool(connector_id, n, template.tools[n], UNLISTED_SCHEMA, now, False, False)
            for n in names
        ]
        rules = [
            RuleRow(
                connector_id,
                n,
                "workspace",
                None,
                default_rule(ConnectorSource.TEMPLATE, template.tools[n]).value,
                admin,
                now,
            )
            for n in names
        ]
        await asyncio.to_thread(create, connector, tools, rules)
        return await asyncio.to_thread(created_view, connector_id, admin)

    async def from_url(body: CreateCustom, admin: str) -> JSONResponse:
        if body.sign_in is SignIn.GITHUB:
            raise ConnectorApiError(
                400,
                "github_sign_in_reserved",
                "GitHub sign-in is only for the ready-made GitHub connector.",
            )
        url, query = normalise_url(
            body.url, allow_http=plain_http_allowed(registry.egress, body.url.strip())
        )
        connector_id = await asyncio.to_thread(resolve_id, body.id, _slug(body.title))
        result = await probed(url, query, body.key, body.sign_in)
        now = int(time.time())
        connector = _custom_connector(connector_id, body.title, url, result, admin, now)
        plan = plan_refresh(
            connector, [], result.tools or [], None, now=now, actor=admin, review_new=False
        )

        def write() -> None:
            create(connector, plan.tools, plan.resets)
            try:
                if query:
                    credentials.upsert(
                        SHARED_ACCOUNT_USER,
                        url_query_provider(connector_id),
                        secret={"query": query},
                        metadata={},
                    )
                if body.key is not None and result.sign_in is SignIn.BEARER:
                    # The probe key is the creating admin's own account, not a shared one.
                    credentials.upsert(
                        admin,
                        f"mcp:{connector_id}",
                        secret={"access_token": body.key},
                        metadata={},
                    )
            except Exception as exc:  # noqa: BLE001 — the connector exists; say so plainly
                _logger.warning(
                    "Connector %s key could not be saved: %s", connector_id, type(exc).__name__
                )
                raise ConnectorApiError(
                    503,
                    "connector_key_not_saved",
                    "The connector was added, but its key could not be saved. Delete the "
                    "connector and add it again.",
                    retry_after=RETRY_AFTER_S,
                ) from None

        await asyncio.to_thread(write)
        await note_missing_client(connector)
        return await asyncio.to_thread(created_view, connector_id, admin)

    @router.get("/connectors/templates")
    @_handled
    async def list_templates(request: Request, response: Response) -> Any:
        user_of(request)
        response.headers["Cache-Control"] = "no-store"
        data = []
        sources = await asyncio.to_thread(client_sources)
        redirect_uri = registry.connector_redirect_uri()
        for template in sorted(catalog.templates.values(), key=lambda t: t.id):
            data.append(
                {
                    "id": template.id,
                    "version": template.version,
                    "title": template.title,
                    "description": template.description,
                    "vendor": template.vendor,
                    "docs_url": str(template.official_server_docs),
                    "sign_in": catalog.template_sign_in(template).value,
                    "needs_setup": template_needs_setup(template, sources),
                    "setup": setup_view(template, redirect_uri)
                    if catalog.template_sign_in(template) is SignIn.OAUTH
                    else None,
                    "verified": template.verified,
                    "tools": [
                        {
                            "name": name,
                            "title": template.tool_titles.get(name),
                            "risk": risk.value,
                            "default_rule": default_rule(ConnectorSource.TEMPLATE, risk).value,
                        }
                        for name, risk in sorted(template.tools.items())
                    ],
                }
            )
        return {"data": data}

    @router.post("/connectors", status_code=201)
    @_handled
    async def create_connector(request: Request) -> Any:
        admin = await admin_of(request)
        require_browser(request, auth_provider, "add a connector")
        data = await _json_object(request)
        if "template_id" in data:
            return await from_template(_validate(CreateFromTemplate, data), admin)
        return await from_url(_validate(CreateCustom, data), admin)

    @router.post("/connectors/check")
    @_handled
    async def check_connector(request: Request) -> Any:
        """Runs create's probe and defaults without saving, so the admin sees tools first."""
        admin = await admin_of(request)
        body = await _parse(request, CheckUrl)
        try:
            return await checked(body, admin)
        except (ConnectorApiError, ConnectorNotFoundError):
            raise
        except Exception as exc:  # Nothing is saved, so say the check failed, not the save.
            _logger.warning("Connector check failed: %s", type(exc).__name__)
            raise ConnectorApiError(
                503,
                "check_failed",
                "The server could not be checked. Try again in a moment.",
                retry_after=_STORE_RETRY_AFTER_S,
            ) from exc

    async def checked(body: CheckUrl, admin: str) -> dict[str, Any]:
        url, query = normalise_url(
            body.url, allow_http=plain_http_allowed(registry.egress, body.url.strip())
        )
        result = await probed(url, query, body.key, None)
        now = int(time.time())
        # A placeholder id: the plan only supplies each tool's risk and starting rule.
        connector = _custom_connector("check", "Check", url, result, admin, now)
        listed = result.tools or []
        plan = plan_refresh(connector, [], listed, None, now=now, actor=admin, review_new=False)
        rules = {r.tool: r.rule for r in plan.resets}
        tools = [
            {
                "name": tool.name,
                "title": tool.title,
                "risk": None if tool.risk is None else tool.risk.value,
                "default_rule": rules[tool.name],
            }
            for tool in plan.tools
        ]
        return {
            "url": url,
            "transport": result.transport,
            "sign_in": result.sign_in.value,
            "server_name": shown_text(result.server_name),
            "tools": tools,
            "tool_count": len(tools),
        }

    @router.get("/connectors")
    @_handled
    async def list_connectors(request: Request, response: Response) -> Any:
        user_id = user_of(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            await admin_of(request)
            is_admin = True
        except ConnectorApiError:
            is_admin = False

        def read() -> list[dict[str, Any]]:
            connectors, unreadable = store.list_readable()
            tools, rules, bad_tools = store.catalog_rows(user_id)
            flags = url_query_set([c.id for c in connectors]) if is_admin else {}
            expiries = token_expiries(user_id)
            sources = client_sources()
            now = int(time.time())
            entries: dict[str, dict[str, Any]] = {}
            for connector_id in [*unreadable, *bad_tools]:
                entries[connector_id] = {
                    "id": connector_id,
                    "unreadable": True,
                    "reason": "connector_unreadable",
                    "message": _UNREADABLE,
                }
            for connector in connectors:
                if connector.id not in entries:
                    entries[connector.id] = _view(
                        connector,
                        tools.get(connector.id, []),
                        rules.get(connector.id, []),
                        user_id,
                        now,
                        flags.get(connector.id),
                        expiries.get(
                            f"mcp:{connector.id}#shared"
                            if connector.shared_account
                            else f"mcp:{connector.id}"
                        ),
                        catalog.sign_in(connector),
                        needs_setup(connector, sources),
                        tool_titles(connector),
                    )
            live = {c.id for c in connectors} | set(unreadable)
            return [entries[k] for k in sorted(entries) if k in live]

        return {
            "data": await asyncio.to_thread(read),
            # Where a provider sends people back; an admin enters it in the provider's app.
            "oauth_redirect_uri": registry.connector_redirect_uri(),
        }

    @router.put("/connectors/{connector_id}/tools/{tool}/rule")
    @_handled
    async def set_rule(request: Request, connector_id: str, tool: str) -> Any:
        admin = await admin_of(request)
        body = await _parse(request, RuleBody)

        def write() -> None:
            load(connector_id)
            current_tool(connector_id, tool)
            save_rules(
                request,
                [
                    RuleRow(
                        connector_id, tool, "workspace", None, body.rule, admin, int(time.time())
                    )
                ],
            )

        await asyncio.to_thread(write)
        return {"connector_id": connector_id, "tool": tool, "rule": body.rule}

    @router.put("/connectors/{connector_id}/rules")
    @_handled
    async def set_rules(request: Request, connector_id: str) -> Any:
        """Several workspace rules at once, such as a whole group; saved together or not at all."""
        admin = await admin_of(request)
        body = await _parse(request, RulesBody)

        def write() -> None:
            load(connector_id)
            require_tools(connector_id, body.rules)
            now = int(time.time())
            save_rules(
                request,
                [
                    RuleRow(connector_id, tool, "workspace", None, rule, admin, now)
                    for tool, rule in sorted(body.rules.items())
                ],
            )

        await asyncio.to_thread(write)
        return {"connector_id": connector_id, "rules": body.rules}

    @router.put("/connectors/{connector_id}/tools/{tool}/my-rule")
    @_handled
    async def set_my_rule(request: Request, connector_id: str, tool: str) -> Any:
        user_id = user_of(request)
        body = await _parse(request, RuleBody)

        await asyncio.to_thread(tighten, request, connector_id, user_id, {tool: body.rule})
        return {"connector_id": connector_id, "tool": tool, "my_rule": body.rule}

    def tighten(
        request: Request, connector_id: str, user_id: str, rules: Mapping[str, str]
    ) -> None:
        """Save a member's own rules together; none may be looser than the workspace's."""
        assert store is not None
        load(connector_id)
        require_tools(connector_id, rules)
        workspace = {r.tool: r.rule for r in store.rules(connector_id, None)}
        for tool, rule in rules.items():
            try:
                floor = ToolRule(workspace.get(tool, ToolRule.BLOCK))
            except ValueError:
                floor = ToolRule.BLOCK
            if _STRICTNESS[ToolRule(rule)] < _STRICTNESS[floor]:
                raise ConnectorApiError(
                    400,
                    "rule_would_loosen",
                    f"The workspace rule is {floor.value}; your rule can only be stricter.",
                )
        now = int(time.time())
        save_rules(
            request,
            [
                RuleRow(connector_id, tool, "user", user_id, rule, user_id, now)
                for tool, rule in sorted(rules.items())
            ],
        )

    @router.put("/connectors/{connector_id}/my-rules")
    @_handled
    async def set_my_rules(request: Request, connector_id: str) -> Any:
        """Several of the caller's own rules at once, saved together or not at all."""
        user_id = user_of(request)
        body = await _parse(request, RulesBody)
        await asyncio.to_thread(tighten, request, connector_id, user_id, body.rules)
        return {"connector_id": connector_id, "my_rules": body.rules}

    @router.post("/connectors/{connector_id}/refresh")
    @_handled
    async def refresh(request: Request, connector_id: str) -> Any:
        admin = await admin_of(request)
        require_browser(request, auth_provider, "refresh a connector's tools")
        connector = await asyncio.to_thread(load, connector_id)
        try:
            # The listing view: a signed-in OAuth connector has no tools until this first list.
            await registry.alisting_service(connector_id, admin)
        except ConnectionError:
            raise ConnectorApiError(
                409,
                "connector_unavailable",
                "This connector has no usable tools or needs a sign-in this server cannot do yet.",
            ) from None
        try:
            listed = await registry.execute(connector_id, admin, request.app.state, all_tools=True)
        except Exception as exc:  # noqa: BLE001 — mapped to a fixed, credential-safe answer
            failure = _refresh_failure(exc)
            try:
                await asyncio.to_thread(
                    store.record_health,
                    connector_id,
                    ok=False,
                    error_kind=failure.reason,
                    at=int(time.time()),
                )
            except Exception:  # noqa: BLE001 — health is advisory; the refusal still stands
                _logger.warning("Connector %s health could not be recorded", connector_id)
            raise failure from None
        template = (
            catalog.templates.get(connector.template_id or "")
            if connector.source is ConnectorSource.TEMPLATE
            else None
        )

        now = int(time.time())

        def planner(
            current: Connector, existing: list[ConnectorTool]
        ) -> tuple[list[ConnectorTool], list[RuleRow], dict[str, Any]]:
            plan = plan_refresh(current, existing, list(listed), template, now=now, actor=admin)
            summary = {
                "listed": len(plan.tools),
                "new": plan.new,
                "changed": plan.changed,
                "removed": plan.removed,
            }
            return plan.tools, plan.resets, summary

        # Same compare-and-set as the scheduled refresh: a racing write is never overwritten.
        summary = await asyncio.to_thread(
            store.apply_refresh,
            connector_id,
            planner,
            at=now,
            actor=admin,
            seen_refreshed_at=connector.tools_refreshed_at,
        )
        if summary is None:
            raise ConnectorApiError(
                409,
                "refresh_conflict",
                "The tools were just refreshed or the connector changed. Reload and try again.",
            )
        return summary

    @router.put("/connectors/{connector_id}/shared-account")
    @_handled
    async def shared_account(request: Request, connector_id: str) -> Any:
        admin = await admin_of(request)
        require_browser(request, auth_provider, "change a connector's shared account")
        body = await _parse(request, SharedAccountBody)
        provider = f"mcp:{connector_id}#shared"

        def write() -> dict[str, Any]:
            connector = load(connector_id)
            sign_in = catalog.sign_in(connector)
            if sign_in not in (SignIn.API_KEY, SignIn.BEARER, SignIn.OAUTH):
                raise ConnectorApiError(
                    400,
                    "shared_account_not_applicable",
                    "Only connectors that sign in with a key or OAuth can share one account.",
                )
            oauth = sign_in is SignIn.OAUTH
            if oauth and body.key is not None:
                raise ConnectorApiError(
                    400,
                    "invalid_request",
                    "Sign in as the shared account instead of sending a key.",
                )
            if not body.enabled:
                if body.key is not None:
                    raise ConnectorApiError(
                        400, "invalid_request", "Send a key only when turning sharing on."
                    )
                # Key first: if this fails the flag stays on and the key can never be revived.
                credentials.delete(SHARED_ACCOUNT_USER, provider)
                store.set_shared_account(connector_id, False, actor=admin)
                return {"shared_account": False, "warning": None}
            if body.key is not None:
                credentials.upsert(
                    SHARED_ACCOUNT_USER, provider, secret={"access_token": body.key}, metadata={}
                )
            elif credentials.get(SHARED_ACCOUNT_USER, provider) is None:
                if oauth:
                    raise ConnectorApiError(
                        400,
                        "shared_sign_in_required",
                        "Sign in once as the account members will share, then turn this on.",
                    )
                raise ConnectorApiError(400, "key_required", "Add the key members will share.")
            store.set_shared_account(connector_id, True, actor=admin)
            return {"shared_account": True, "warning": SHARED_ACCOUNT_WARNING}

        return await asyncio.to_thread(write)

    @router.delete("/connectors/{connector_id}")
    @_handled
    async def disable(request: Request, connector_id: str) -> Any:
        admin = await admin_of(request)
        require_browser(request, auth_provider, "disable a connector")

        def write() -> dict[str, Any]:
            try:
                connector = store.get(connector_id)
                already = connector is not None and connector.disabled
                missing = connector is None
            except ValueError:
                already, missing = False, False
            if missing:
                raise ConnectorApiError(404, "connector_not_found", "No such connector.")
            if not already:
                store.disable(connector_id, actor=admin)
            try:
                purge_credentials(connector_id)
            except Exception:  # noqa: BLE001 — the connector is already unusable
                _logger.warning("Connector %s credentials could not be purged", connector_id)
            return {"id": connector_id, "disabled": True}

        return await asyncio.to_thread(write)

    @router.get("/connectors/{connector_id}/events")
    @_handled
    async def events(
        request: Request,
        response: Response,
        connector_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> Any:
        await admin_of(request)
        response.headers["Cache-Control"] = "no-store"

        def read() -> list[dict[str, Any]]:
            if not row_exists(connector_id):
                raise ConnectorApiError(404, "connector_not_found", "No such connector.")
            return store.events(connector_id, limit)

        return {"data": await asyncio.to_thread(read)}

    router.include_router(create_connector_oauth_router(registry, auth_provider, permission_store))
    return router


def _refresh_failure(exc: Exception) -> ConnectorApiError:
    kind = failure_kind(exc)
    if kind == "egress_refused":
        return ConnectorApiError(
            400, "egress_refused", "Destination is outside this server's allowed network."
        )
    if kind == "upstream_timeout":
        return ConnectorApiError(
            503,
            "upstream_timeout",
            "The server did not answer in time. Try again shortly.",
            retry_after=RETRY_AFTER_S,
        )
    if kind == "upstream_auth_failed":
        return ConnectorApiError(
            400,
            "upstream_auth_failed",
            "The server refused your account. Reconnect it and try again.",
        )
    if kind == "not_connected":
        return ConnectorApiError(
            400,
            "not_connected",
            "Connect your account for this connector, or set a shared key, then refresh.",
        )
    return ConnectorApiError(
        503,
        "upstream_unavailable",
        "The server could not list its tools. Try again shortly.",
        retry_after=RETRY_AFTER_S,
    )
