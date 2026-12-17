"""OAuth discovery (RFC 9728, RFC 8414), client registration (RFC 7591) and token requests."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import ssl
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus, urlsplit
from weakref import WeakValueDictionary

import httpx

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server.auth import RESERVED_USER_LOCAL
from zof_neutral.stores.credential_store.secret_cipher import SecretTooLargeError
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialChanged
from zof_neutral.tools.connectors.egress import EgressBoundary, guarded_transport

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpcore
    from sqlalchemy.orm import Session

    from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
    from zof_neutral.tools.connectors.egress import Resolver

_logger = logging.getLogger(__name__)

TIMEOUT_S = 15.0
CLIENT_NAME = "Zof Neutral"
_MAX_BODY = 64 * 1024
_AUTH_METHODS = ("client_secret_post", "client_secret_basic", "none")

# Fixed texts only: nothing an upstream server sends reaches a caller or a log.
_MESSAGES = {
    "discovery_invalid": "The server's sign-in settings could not be used.",
    "discovery_unreachable": "The server's sign-in settings could not be reached. Try again.",
    "egress_refused": "Destination is outside this server's allowed network.",
    "registration_failed": "The server refused to register this app for sign-in.",
    "oauth_client_required": "Your admin needs to set up this app first.",
    "client_id_rejected": "The provider does not know this Client ID. Copy it again.",
    "client_secret_rejected": "The client secret is not right. Copy it again, or make a new one.",
    "client_rejected": "The Client ID or client secret is not right. Copy both again.",
    "token_rejected": "The sign-in was not accepted. Connect again.",
    "token_unreachable": "The sign-in server could not be reached. Try again.",
}


class OAuthFlowError(Exception):
    """A handled sign-in failure carrying a reason code and a fixed, credential-safe message."""

    def __init__(self, reason: str, *, retryable: bool = False) -> None:
        super().__init__(_MESSAGES[reason])
        self.reason = reason
        self.message = _MESSAGES[reason]
        self.retryable = retryable


@dataclass(frozen=True)
class Upstream:
    """How sign-in requests reach the network: always inside the operator's egress boundary."""

    boundary: EgressBoundary
    resolver: Resolver | None = None
    network_backend: httpcore.AsyncNetworkBackend | None = None
    verify: ssl.SSLContext | bool = True


@dataclass(frozen=True)
class AuthServerInfo:
    issuer: str
    authorize_url: str
    token_url: str
    registration_url: str | None
    scopes_supported: list[str]
    resource: str
    token_auth_methods: tuple[str, ...]
    #: RFC 7009 endpoint, kept only when it is HTTPS; ``None`` means disconnect cannot revoke.
    revocation_url: str | None = None


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_secret: str | None = field(repr=False)
    auth_method: str
    #: Where the client is stored; the grant keeps it so a refresh finds the same client.
    slot: tuple[int, str] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ClientSlots:
    """Credential-store ``(workspace_id, provider)`` of the admin-entered and registered client."""

    entered: tuple[int, str]
    registered: tuple[int, str]


def _https(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
    )


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlsplit(url)
    return parsed.scheme, (parsed.hostname or "").lower(), parsed.port


def _well_known(url: str, suffix: str) -> list[str]:
    """Path-aware well-known URLs first (RFC 8414 section 3.1), then the origin's own."""
    parsed = urlsplit(url)
    base = f"{parsed.scheme}://{parsed.netloc}/.well-known/{suffix}"
    path = parsed.path if parsed.path not in ("", "/") else ""
    return [base + path, base] if path else [base]


def _same_issuer(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


class _Client:
    """One guarded client per flow step; the transport's refusal record decides egress errors."""

    def __init__(self, upstream: Upstream) -> None:
        self.transport = guarded_transport(
            upstream.boundary,
            resolver=upstream.resolver,
            network_backend=upstream.network_backend,
            verify=upstream.verify,
        )
        self.client = httpx.AsyncClient(
            transport=self.transport, follow_redirects=False, timeout=TIMEOUT_S
        )

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.client.aclose()

    async def send(self, request: httpx.Request, unreachable: str) -> tuple[int, Any]:
        """Status and parsed JSON body (``None`` when absent, oversized or not JSON)."""
        try:
            async with asyncio.timeout(TIMEOUT_S):
                response = await self.client.send(request, stream=True)
                try:
                    body = b""
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > _MAX_BODY:
                            return response.status_code, None
                finally:
                    await response.aclose()
        except (httpx.HTTPError, TimeoutError):
            if getattr(self.transport, "refusal", None) is not None:
                raise OAuthFlowError("egress_refused") from None
            raise OAuthFlowError(unreachable, retryable=True) from None
        try:
            return response.status_code, json.loads(body)
        except ValueError:
            return response.status_code, None


async def _get_metadata(client: _Client, candidates: list[str]) -> dict[str, Any] | None:
    for url in candidates:
        request = client.client.build_request("GET", url, headers={"Accept": "application/json"})
        status, body = await client.send(request, "discovery_unreachable")
        if status == 404:
            continue
        if status != 200 or not isinstance(body, dict):
            # Redirects and other answers are refused, never followed.
            raise OAuthFlowError("discovery_invalid")
        return body
    return None


async def discover(resource_url: str, upstream: Upstream) -> AuthServerInfo:
    """Protected-resource metadata, then the authorization server's metadata; HTTPS only."""
    if not _https(resource_url):
        raise OAuthFlowError("discovery_invalid")
    async with _Client(upstream) as client:
        resource_meta = await _get_metadata(
            client, _well_known(resource_url, "oauth-protected-resource")
        )
        if resource_meta is None:
            # Servers without RFC 9728 metadata act as their own authorization server.
            parsed = urlsplit(resource_url)
            issuer, resource = f"{parsed.scheme}://{parsed.netloc}", resource_url
        else:
            resource = resource_meta.get("resource", resource_url)
            servers = resource_meta.get("authorization_servers")
            if (
                not _https(resource)
                or _origin(resource) != _origin(resource_url)
                or not isinstance(servers, list)
                or not servers
                or not _https(servers[0])
            ):
                raise OAuthFlowError("discovery_invalid")
            issuer = servers[0]
        server_meta = await _get_metadata(
            client,
            [
                *_well_known(issuer, "oauth-authorization-server"),
                *_well_known(issuer, "openid-configuration"),
            ],
        )
    if server_meta is None:
        raise OAuthFlowError("discovery_invalid")
    return _server_info(server_meta, issuer, resource)


def _server_info(meta: dict[str, Any], issuer: str, resource: str) -> AuthServerInfo:
    authorize = meta.get("authorization_endpoint")
    token = meta.get("token_endpoint")
    registration = meta.get("registration_endpoint")
    revocation = meta.get("revocation_endpoint")
    challenge = meta.get("code_challenge_methods_supported")
    scopes = meta.get("scopes_supported", [])
    methods = meta.get("token_endpoint_auth_methods_supported", [])
    if (
        not isinstance(meta.get("issuer"), str)
        or not _same_issuer(meta["issuer"], issuer)
        or not _https(authorize)
        or not _https(token)
        or (registration is not None and not _https(registration))
        # PKCE S256 must be advertised; a server that does not say so is refused.
        or not isinstance(challenge, list)
        or "S256" not in challenge
        or not isinstance(scopes, list)
        or not isinstance(methods, list)
    ):
        raise OAuthFlowError("discovery_invalid")
    assert isinstance(authorize, str) and isinstance(token, str)
    return AuthServerInfo(
        issuer=meta["issuer"],
        authorize_url=authorize,
        token_url=token,
        registration_url=registration,
        scopes_supported=[s for s in scopes if isinstance(s, str)],
        resource=resource,
        token_auth_methods=tuple(m for m in methods if isinstance(m, str)),
        revocation_url=revocation if _https(revocation) else None,
    )


def auth_method_for(info: AuthServerInfo, has_secret: bool) -> str:
    """The token endpoint auth to use; RFC 8414's default is ``client_secret_basic``."""
    if not has_secret:
        return "none"
    supported = info.token_auth_methods or ("client_secret_basic",)
    for method in ("client_secret_post", "client_secret_basic"):
        if method in supported:
            return method
    return "none"


def _read_slot(
    credentials: CredentialStore, slot: tuple[int, str]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    workspace_id, provider = slot
    with workspace_scope(workspace_id):
        row = credentials.get(RESERVED_USER_LOCAL, provider, with_secret=True)
    if row is None or not row.secret or not isinstance(row.secret.get("client_id"), str):
        return None
    return row.secret, row.metadata


def _write_slot(
    credentials: CredentialStore,
    slot: tuple[int, str],
    secret: dict[str, Any],
    metadata: dict[str, Any],
    also: Callable[[Session], None] | None = None,
) -> None:
    workspace_id, provider = slot
    with workspace_scope(workspace_id):
        credentials.upsert(
            RESERVED_USER_LOCAL, provider, secret=secret, metadata=metadata, also=also
        )


def load_client(
    credentials: CredentialStore, slot: tuple[int, str], *, workspace_id: int | None = None
) -> OAuthClient | None:
    """A stored client as saved; ``None`` when the row is gone or unreadable.

    Given *workspace_id*, another workspace's slot serves only a registered client, never its
    admin's own app.
    """
    found = _read_slot(credentials, slot)
    if found is None:
        return None
    secret, metadata = found
    if (
        workspace_id is not None
        and slot[0] != workspace_id
        and metadata.get("source") != ("registered")
    ):
        return None
    method = metadata.get("auth_method")
    client_secret = secret.get("client_secret")
    if not isinstance(client_secret, str) or not client_secret:
        client_secret = None
    if method not in _AUTH_METHODS:
        method = "client_secret_post" if client_secret else "none"
    return OAuthClient(secret["client_id"], client_secret, method, slot)


def store_admin_client(
    credentials: CredentialStore,
    slot: tuple[int, str],
    client_id: str,
    client_secret: str | None,
    *,
    also: Callable[[Session], None] | None = None,
) -> None:
    """Save an admin-entered client; ``also`` writes its audit event in the same transaction."""
    secret = {"client_id": client_id}
    if client_secret:
        secret["client_secret"] = client_secret
    _write_slot(credentials, slot, secret, {"source": "admin"}, also)


def mark_client_needed(credentials: CredentialStore, slot: tuple[int, str]) -> None:
    """Remember that an admin must enter an app; never replaces a client already there."""
    workspace_id, provider = slot
    with workspace_scope(workspace_id):
        if credentials.get(RESERVED_USER_LOCAL, provider) is not None:
            return
        try:
            credentials.upsert(
                RESERVED_USER_LOCAL,
                provider,
                secret={},
                metadata={"source": "needed"},
                expected=None,
            )
        except CredentialChanged:
            return


# One registration at a time per slot in this process; a lost race only orphans a spare client.
_registration_locks: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


async def client_for(
    slots: ClientSlots,
    info: AuthServerInfo,
    redirect_uri: str,
    *,
    credentials: CredentialStore,
    upstream: Upstream,
) -> OAuthClient:
    """An admin-entered client first, then one registration per deployment and template."""
    entered = await asyncio.to_thread(_read_slot, credentials, slots.entered)
    if entered is not None and entered[1].get("source") == "admin":
        secret = entered[0].get("client_secret")
        secret = secret if isinstance(secret, str) and secret else None
        return OAuthClient(
            entered[0]["client_id"], secret, auth_method_for(info, bool(secret)), slots.entered
        )
    lock = _registration_locks.setdefault(slots.registered, asyncio.Lock())
    async with lock:
        found = await asyncio.to_thread(_read_slot, credentials, slots.registered)
        if found is not None:
            _, metadata = found
            if (
                metadata.get("source") == "registered"
                and _same_issuer(str(metadata.get("issuer", "")), info.issuer)
                and metadata.get("redirect_uri") == redirect_uri
            ):
                client = await asyncio.to_thread(load_client, credentials, slots.registered)
                if client is not None:
                    return client
        if info.registration_url is None:
            raise OAuthFlowError("oauth_client_required")
        client = await _register(info, redirect_uri, upstream)
        stored_secret = {"client_id": client.client_id}
        if client.client_secret:
            stored_secret["client_secret"] = client.client_secret
        try:
            await asyncio.to_thread(
                _write_slot,
                credentials,
                slots.registered,
                stored_secret,
                {
                    "source": "registered",
                    "issuer": info.issuer,
                    "redirect_uri": redirect_uri,
                    "auth_method": client.auth_method,
                },
            )
        except SecretTooLargeError:
            raise OAuthFlowError("registration_failed") from None
        _logger.info("Registered an OAuth client issuer=%s", urlsplit(info.issuer).hostname)
        return OAuthClient(
            client.client_id, client.client_secret, client.auth_method, slots.registered
        )


async def _register(info: AuthServerInfo, redirect_uri: str, upstream: Upstream) -> OAuthClient:
    assert info.registration_url is not None
    wanted = auth_method_for(info, True)
    async with _Client(upstream) as client:
        request = client.client.build_request(
            "POST",
            info.registration_url,
            json={
                "client_name": CLIENT_NAME,
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": wanted,
            },
            headers={"Accept": "application/json"},
        )
        status, body = await client.send(request, "discovery_unreachable")
    if status not in (200, 201) or not isinstance(body, dict):
        _logger.warning("OAuth client registration refused http_status=%s", status)
        raise OAuthFlowError("registration_failed")
    client_id = body.get("client_id")
    secret = body.get("client_secret")
    if not isinstance(client_id, str) or not client_id or any(c.isspace() for c in client_id):
        raise OAuthFlowError("registration_failed")
    secret = secret if isinstance(secret, str) and secret else None
    method = body.get("token_endpoint_auth_method", wanted)
    if method not in _AUTH_METHODS or (method != "none" and secret is None):
        method = "none" if secret is None else wanted
    return OAuthClient(client_id, secret, method)


def client_form(
    client: OAuthClient, data: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The form and headers that carry *client* the way its token endpoint takes it."""
    form = dict(data)
    headers = {"Accept": "application/json"}
    if client.auth_method == "client_secret_basic" and client.client_secret:
        # RFC 6749 section 2.3.1: id and secret are form-encoded inside Basic auth.
        pair = f"{quote_plus(client.client_id)}:{quote_plus(client.client_secret)}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = client.client_id
        if client.auth_method == "client_secret_post" and client.client_secret:
            form["client_secret"] = client.client_secret
    return form, headers


async def post_form(
    url: str, form: dict[str, str], headers: dict[str, str], upstream: Upstream
) -> tuple[int, Any]:
    """One form POST inside the egress boundary; status and JSON body, never logged."""
    if not _https(url):
        raise OAuthFlowError("discovery_invalid")
    async with _Client(upstream) as http:
        request = http.client.build_request("POST", url, data=form, headers=headers)
        return await http.send(request, "token_unreachable")


async def token_request(
    token_url: str, client: OAuthClient, data: dict[str, str], upstream: Upstream
) -> dict[str, Any]:
    """Exchange a code or refresh token; only a well-formed bearer grant comes back."""
    if not _https(token_url):
        raise OAuthFlowError("token_rejected")
    form, headers = client_form(client, data)
    status, tokens = await post_form(token_url, form, headers, upstream)
    if status != 200 or not isinstance(tokens, dict):
        _logger.warning("OAuth token request refused http_status=%s", status)
        raise OAuthFlowError("token_rejected")
    access = tokens.get("access_token")
    token_type = tokens.get("token_type", "Bearer")
    refresh = tokens.get("refresh_token")
    expiry = tokens.get("expires_in")
    if (
        not isinstance(access, str)
        or not access
        or any(c.isspace() for c in access)
        or not isinstance(token_type, str)
        or token_type.lower() != "bearer"
        or (refresh is not None and (not isinstance(refresh, str) or not refresh))
        or not _valid_expiry(expiry)
    ):
        raise OAuthFlowError("token_rejected")
    return tokens


async def revoke_tokens(
    revocation_url: str, client: OAuthClient, tokens: dict[str, Any], upstream: Upstream
) -> bool:
    """RFC 7009: revoke the refresh token (which ends its access tokens), else the access token.

    Best effort: any failure returns ``False`` so the caller still deletes its own copy.
    """
    for hint in ("refresh_token", "access_token"):
        token = tokens.get(hint)
        if not isinstance(token, str) or not token:
            continue
        form, headers = client_form(client, {"token": token, "token_type_hint": hint})
        try:
            status, _ = await post_form(revocation_url, form, headers, upstream)
        except OAuthFlowError:
            return False
        if status != 200:
            _logger.info("OAuth token revocation refused http_status=%s", status)
        return status == 200
    return False


def _valid_expiry(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(seconds) and seconds >= 0
