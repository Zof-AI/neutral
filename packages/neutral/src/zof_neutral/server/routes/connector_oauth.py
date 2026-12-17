"""Per-user OAuth sign-in for workspace connectors, with one fixed callback per deployment."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from fastapi import APIRouter, Request
from pydantic import Field, field_validator
from starlette.responses import RedirectResponse

from zof_neutral.db.account_authority import account_generation
from zof_neutral.db.db_models import current_workspace_id, workspace_scope
from zof_neutral.server.auth import AuthProvider
from zof_neutral.server.mcp_registry import (
    SHARED_ACCOUNT_USER,
    McpRegistry,
    _tls_context,
    custom_client_provider,
)
from zof_neutral.server.routes.connections_base import _DEFAULT_RETURN_TO, sanitize_return_to
from zof_neutral.server.routes.connectors import (
    RETRY_AFTER_S,
    ConnectorApiError,
    PermissionChecker,
    _Body,
    _handled,
    _json_object,
    _validate,
    caller,
    require_admin,
    require_browser,
)
from zof_neutral.server.ws_origin import (
    origin_allowed,
    origin_hostname_is_loopback,
    parse_allowed_origins,
)
from zof_neutral.stores.connector_store import MEMBER_CONNECTED
from zof_neutral.tools.connectors.app_setup import check_app
from zof_neutral.tools.connectors.oauth_discovery import (
    ClientSlots,
    OAuthClient,
    OAuthFlowError,
    client_for,
    discover,
    load_client,
    mark_client_needed,
    store_admin_client,
    token_request,
)
from zof_neutral.tools.connectors.types import Connector, ConnectorSource, SignIn

_logger = logging.getLogger(__name__)

STATE_AUDIENCE = "zof-neutral-connector-oauth"
_STATE_TTL_S = 600
_STATE_ALG = "HS256"
_MIN_STATE_SECRET = 32
_NOT_CONFIGURED = (
    "Sign-in is not set up on this server. The operator must set "
    "ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET (32+ characters) and the server's public URL."
)
_FLOW_ANSWERS: dict[str, tuple[int, str]] = {
    "egress_refused": (400, "egress_refused"),
    "discovery_unreachable": (503, "oauth_discovery_unreachable"),
    "token_unreachable": (503, "oauth_discovery_unreachable"),
    "discovery_invalid": (409, "oauth_discovery_failed"),
    "registration_failed": (409, "oauth_registration_failed"),
    "oauth_client_required": (409, "oauth_client_required"),
    "token_rejected": (409, "oauth_token_rejected"),
    "client_id_rejected": (400, "client_id_rejected"),
    "client_secret_rejected": (400, "client_secret_rejected"),
    "client_rejected": (400, "client_rejected"),
}


class ConnectBody(_Body):
    shared: bool = Field(default=False, strict=True)
    return_to: str | None = Field(default=None, max_length=2048)


class OAuthClientBody(_Body):
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str | None = Field(default=None, min_length=1, max_length=4096, repr=False)

    @field_validator("client_id", "client_secret")
    @classmethod
    def _no_whitespace(cls, value: str | None) -> str | None:
        if value is not None and any(c.isspace() for c in value):
            raise ValueError("client ids and secrets must not contain whitespace")
        return value


class CheckClientBody(OAuthClientBody):
    """Exactly one of the two: the app may be checked before its connector is added."""

    template_id: str | None = Field(default=None, min_length=1, max_length=64)
    connector_id: str | None = Field(default=None, min_length=1, max_length=64)


def template_client_provider(template_id: str) -> str:
    return f"mcp-client:{template_id}"


def client_slots(connector: Connector) -> ClientSlots:
    """An admin's client serves only its workspace; a template's registration is shared."""
    workspace_id = current_workspace_id()
    if connector.source is ConnectorSource.TEMPLATE and connector.template_id:
        # Apart from the entered slot, so workspace 0's own client is never shared.
        registered = (0, f"mcp-client-registered:{connector.template_id}")
        return ClientSlots(
            entered=(workspace_id, template_client_provider(connector.template_id)),
            registered=registered,
        )
    provider = custom_client_provider(connector.id)
    return ClientSlots(entered=(workspace_id, provider), registered=(workspace_id, provider))


def _flow_error(exc: OAuthFlowError) -> ConnectorApiError:
    status, reason = _FLOW_ANSWERS.get(exc.reason, (409, "oauth_discovery_failed"))
    return ConnectorApiError(
        status, reason, exc.message, retry_after=RETRY_AFTER_S if status == 503 else None
    )


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _is_bare_origin(value: str) -> bool:
    parts = urlsplit(value)
    return (
        parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and not (parts.path or parts.query or parts.fragment or parts.username)
    )


def create_connector_oauth_router(
    registry: McpRegistry,
    auth_provider: AuthProvider | None,
    permission_store: PermissionChecker | None,
) -> APIRouter:
    store = registry.catalog.store
    credentials = registry.store
    if store is None or credentials is None:
        raise ValueError("connector sign-in needs the connector and credential stores")
    router = APIRouter()

    def configured() -> tuple[str, str]:
        redirect_uri = registry.connector_redirect_uri()
        secret = registry.state_secret
        if redirect_uri is None or len(secret) < _MIN_STATE_SECRET:
            raise ConnectorApiError(503, "oauth_not_configured", _NOT_CONFIGURED)
        return redirect_uri, secret

    def oauth_connector(connector_id: str) -> Connector:
        try:
            connector = store.get(connector_id)
        except ValueError:
            raise ConnectorApiError(
                409, "connector_unreadable", "This connector cannot be read by this server."
            ) from None
        if connector is None or connector.disabled:
            raise ConnectorApiError(404, "connector_not_found", "No such connector.")
        if registry.catalog.sign_in(connector) is not SignIn.OAUTH:
            raise ConnectorApiError(
                400, "oauth_not_applicable", "This connector does not sign in with OAuth."
            )
        return connector

    def web_origin(request: Request) -> str | None:
        """The page that started a sign-in, when this server trusts it as its own web app."""
        origin = request.headers.get("origin", "")
        if not _is_bare_origin(origin):
            return None
        allowed = parse_allowed_origins()
        # With an explicit allowlist, origin_allowed passes only the listed origins.
        if allowed and origin_allowed(origin, local_mode=False, extra_allowed=allowed):
            return origin
        callback = urlsplit(registry.connector_redirect_uri() or "")
        if origin == f"{callback.scheme}://{callback.netloc}":
            return origin
        # A source checkout's web dev server: both ends on this machine, on different ports.
        if callback.hostname and origin_hostname_is_loopback(origin):
            if origin_hostname_is_loopback(f"{callback.scheme}://{callback.netloc}"):
                return origin
        return None

    @router.post("/connectors/{connector_id}/connect")
    @_handled
    async def connect(request: Request, connector_id: str) -> Any:
        user_id = caller(request, auth_provider)
        raw = await request.body()
        body = _validate(ConnectBody, await _json_object(request) if raw.strip() else {})
        if body.shared:
            await require_admin(request, auth_provider, permission_store)
        require_browser(request, auth_provider, "connect an account to a connector")
        redirect_uri, secret = configured()
        connector = await asyncio.to_thread(oauth_connector, connector_id)
        upstream = registry.upstream(await _tls_context())
        slots = client_slots(connector)
        try:
            info = await discover(connector.url, upstream)
            client = await client_for(
                slots, info, redirect_uri, credentials=credentials, upstream=upstream
            )
        except OAuthFlowError as exc:
            _logger.warning("Connector %s sign-in could not start: %s", connector_id, exc.reason)
            if exc.reason == "oauth_client_required":
                await asyncio.to_thread(mark_client_needed, credentials, slots.entered)
            raise _flow_error(exc) from None
        template = registry.catalog.templates.get(connector.template_id or "")
        scopes = (
            template.oauth_scopes
            if template is not None and connector.source is ConnectorSource.TEMPLATE
            else []
        )
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        pending = {
            "verifier": verifier,
            "nonce": nonce,
            "url": connector.url,
            "token_url": info.token_url,
            "revocation_url": info.revocation_url,
            "issuer": info.issuer,
            "resource": info.resource,
            "client_slot": list(client.slot or slots.registered),
            "client_id": client.client_id,
            "auth_method": client.auth_method,
            "shared": body.shared,
        }
        workspace_id = current_workspace_id()

        def save_pending() -> str | None:
            credentials.upsert(user_id, f"mcp-pending:{connector_id}", secret=pending, metadata={})
            return account_generation(user_id)

        generation = await asyncio.to_thread(save_pending)
        state = jwt.encode(
            {
                "aud": STATE_AUDIENCE,
                "sub": user_id,
                "ws": workspace_id,
                "cid": connector_id,
                "nonce": nonce,
                "shared": body.shared,
                "return_to": sanitize_return_to(body.return_to),
                "web": web_origin(request),
                "account_generation": generation,
                "exp": int(time.time()) + _STATE_TTL_S,
            },
            secret,
            algorithm=_STATE_ALG,
        )
        params = {
            "client_id": client.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "resource": info.resource,
        }
        if scopes:
            params["scope"] = " ".join(scopes)
        separator = "&" if "?" in info.authorize_url else "?"
        return {"authorize_url": info.authorize_url + separator + urlencode(params)}

    @router.get("/connectors/oauth/callback")
    async def callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        base_path = getattr(request.app.state, "base_path", "")
        default_return = f"{base_path}{_DEFAULT_RETURN_TO}"

        def land(return_to: str, connector_id: str | None, reason: str | None) -> RedirectResponse:
            marker: dict[str, str] = {}
            if connector_id is not None:
                marker["connector"] = connector_id
            marker["connector_oauth"] = "connected" if reason is None else "error"
            if reason is not None:
                marker["reason"] = reason
            separator = "&" if "?" in return_to else "?"
            return RedirectResponse(f"{return_to}{separator}{urlencode(marker)}", status_code=302)

        secret = registry.state_secret
        if len(secret) < _MIN_STATE_SECRET:
            return land(default_return, None, "oauth_not_configured")
        if not state:
            return land(default_return, None, "invalid_state")
        try:
            claims = jwt.decode(state, secret, algorithms=[_STATE_ALG], audience=STATE_AUDIENCE)
            workspace_id = claims["ws"]
            connector_id = claims["cid"]
            owner = claims["sub"]
            # ``bool`` is an ``int`` subclass; a state must name a real workspace id.
            if type(workspace_id) is not int or not isinstance(connector_id, str):
                raise ValueError
        except (jwt.PyJWTError, KeyError, ValueError):
            _logger.warning("Connector sign-in callback with an invalid state")
            return land(default_return, None, "invalid_state")
        return_to = sanitize_return_to(claims.get("return_to"))
        if return_to == _DEFAULT_RETURN_TO:
            return_to = default_return
        web = claims.get("web")
        if isinstance(web, str) and _is_bare_origin(web):
            # Signed into the state at connect time from a trusted Origin, so not an open redirect.
            return_to = f"{web}{return_to}"
        try:
            user_id = caller(request, auth_provider)
        except ConnectorApiError:
            return land(return_to, connector_id, "unauthenticated")
        if current_workspace_id() != workspace_id:
            # The caller was authenticated in the workspace this request is bound to, which is
            # the membership check: a sign-in finishes only where it was started.
            _logger.warning("Connector %s sign-in callback from another workspace", connector_id)
            return land(return_to, connector_id, "wrong_workspace")
        with workspace_scope(workspace_id):
            generation = await asyncio.to_thread(account_generation, user_id)
            if owner != user_id or claims.get("account_generation") != generation:
                _logger.warning("Connector %s sign-in callback for another user", connector_id)
                return land(return_to, connector_id, "wrong_user")
            try:
                if error or not code:
                    await asyncio.to_thread(
                        credentials.delete, user_id, f"mcp-pending:{connector_id}"
                    )
                    return land(return_to, connector_id, "sign_in_cancelled")
                await complete(request, user_id, connector_id, code, claims)
            except ConnectorApiError as exc:
                return land(return_to, connector_id, exc.reason)
            except OAuthFlowError as exc:
                _logger.warning("Connector %s sign-in failed: %s", connector_id, exc.reason)
                return land(return_to, connector_id, _flow_error(exc).reason)
            except Exception as exc:  # noqa: BLE001 — a redirect with a reason, never a 500
                _logger.warning(
                    "Connector %s sign-in failed: %s", connector_id, type(exc).__name__
                )
                return land(return_to, connector_id, "store_unavailable")
        return land(return_to, connector_id, None)

    async def complete(
        request: Request, user_id: str, connector_id: str, code: str, claims: dict[str, Any]
    ) -> None:
        redirect_uri, _ = configured()
        pending_provider = f"mcp-pending:{connector_id}"

        def take_pending() -> dict[str, Any]:
            connector = oauth_connector(connector_id)
            row = credentials.get(user_id, pending_provider, with_secret=True)
            expired = ConnectorApiError(409, "sign_in_expired", "Sign-in expired; connect again.")
            if row is None or not row.secret:
                raise expired
            # One use only: the pending row goes before any upstream call.
            credentials.delete(user_id, pending_provider)
            pending = row.secret
            if (
                not secrets.compare_digest(
                    str(pending.get("nonce", "")), str(claims.get("nonce", ""))
                )
                or pending.get("url") != connector.url
                or bool(pending.get("shared")) != bool(claims.get("shared"))
            ):
                raise expired
            return pending

        pending = await asyncio.to_thread(take_pending)
        shared = bool(pending.get("shared"))
        if shared:
            await require_admin(request, auth_provider, permission_store)
        slot = pending.get("client_slot")
        if not isinstance(slot, list) or len(slot) != 2:
            raise ConnectorApiError(409, "sign_in_expired", "Sign-in expired; connect again.")
        stored_client = await asyncio.to_thread(
            functools.partial(
                load_client, credentials, (slot[0], slot[1]), workspace_id=current_workspace_id()
            )
        )
        if stored_client is None or stored_client.client_id != pending.get("client_id"):
            raise ConnectorApiError(409, "sign_in_expired", "Sign-in expired; connect again.")
        client = OAuthClient(
            stored_client.client_id, stored_client.client_secret, str(pending["auth_method"])
        )
        tokens = await token_request(
            str(pending["token_url"]),
            client,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": str(pending["verifier"]),
                "resource": str(pending["resource"]),
            },
            registry.upstream(await _tls_context()),
        )
        metadata = {
            **registry.metadata(tokens),
            "token_url": pending["token_url"],
            "revocation_url": pending.get("revocation_url"),
            "client_slot": slot,
            "client_id": client.client_id,
            "auth_method": client.auth_method,
            "resource": pending["resource"],
            "issuer": pending["issuer"],
        }

        def save() -> None:
            if shared:
                credentials.upsert(
                    SHARED_ACCOUNT_USER,
                    f"mcp:{connector_id}#shared",
                    secret=tokens,
                    metadata=metadata,
                    also=store.event_writer(
                        connector_id,
                        "connector.shared_account_signed_in",
                        actor=user_id,
                        detail={},
                    ),
                )
            else:
                credentials.upsert(
                    user_id,
                    f"mcp:{connector_id}",
                    secret=tokens,
                    metadata=metadata,
                    also=store.event_writer(
                        connector_id, MEMBER_CONNECTED, actor=user_id, detail={}
                    ),
                )

        await asyncio.to_thread(save)

    @router.post("/connectors/oauth-client/check")
    @_handled
    async def check_oauth_client(request: Request) -> Any:
        """Asks the provider whether it knows this app; saves nothing and echoes nothing."""
        await require_admin(request, auth_provider, permission_store)
        body = _validate(CheckClientBody, await _json_object(request))
        if (body.template_id is None) == (body.connector_id is None):
            raise ConnectorApiError(
                400, "invalid_request", "Name one connector or one ready-made app."
            )
        url: str | None = None
        template_id = body.template_id
        if body.connector_id is not None:
            connector = await asyncio.to_thread(oauth_connector, body.connector_id)
            url = connector.url
            if connector.source is ConnectorSource.TEMPLATE:
                template_id = connector.template_id
        template = registry.catalog.templates.get(template_id or "")
        if body.template_id is not None and template is None:
            raise ConnectorApiError(404, "template_not_found", "No such ready-made connector.")
        upstream = registry.upstream(await _tls_context())
        setup = template.setup if template is not None else None
        try:
            info = None
            if setup is None:
                info = await discover(url or str(template.url if template else ""), upstream)
            accepted = await check_app(
                setup,
                info,
                body.client_id,
                body.client_secret,
                registry.connector_redirect_uri(),
                upstream,
            )
        except OAuthFlowError as exc:
            _logger.warning("App check failed: %s", exc.reason)
            raise _flow_error(exc) from None
        return {"accepted": accepted}

    @router.put("/connectors/{connector_id}/oauth-client")
    @_handled
    async def set_oauth_client(request: Request, connector_id: str) -> Any:
        admin = await require_admin(request, auth_provider, permission_store)
        require_browser(request, auth_provider, "set a connector's sign-in app")
        body = _validate(OAuthClientBody, await _json_object(request))

        def write() -> None:
            connector = oauth_connector(connector_id)
            store_admin_client(
                credentials,
                client_slots(connector).entered,
                body.client_id,
                body.client_secret,
                also=store.event_writer(
                    connector_id,
                    "connector.oauth_client_set",
                    actor=admin,
                    detail={"secret_set": body.client_secret is not None},
                ),
            )

        await asyncio.to_thread(write)
        return {"connector_id": connector_id, "oauth_client": "set"}

    return router
