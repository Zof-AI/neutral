"""Operator network boundary for workspace connectors, checked on the resolved address."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from zof_neutral.util.ssrf import address_forms, address_is_internal

EGRESS_ENV = "ZOF_NEUTRAL_CONNECTOR_EGRESS"

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type Resolver = Callable[[str, int], Awaitable[list[IPAddress]]]

_HOST_RE = re.compile(
    r"^(\*\.)?[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)
# Cloud instance metadata and platform endpoints: never a connector, whatever a CIDR admits.
_METADATA = frozenset(
    ipaddress.ip_address(a)
    for a in (
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "168.63.129.16",
        "fd00:ec2::254",
    )
)
_METADATA_NAMES = frozenset({"metadata", "metadata.google.internal", "metadata.azure.internal"})


class EgressConfigError(ValueError):
    """The operator boundary setting is unreadable or invalid; the server must not start."""


class EgressRefused(httpcore.ConnectError):
    """A connect the boundary refused; httpx surfaces it as a plain ``ConnectError``."""


class EgressBoundary(BaseModel):
    """Where workspace connectors may connect. Operator-wide, never per workspace."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    mode: Literal["public", "allowlist", "proxy"]
    allow: list[str] = Field(default_factory=list)
    proxy_url: str | None = None

    @field_validator("allow")
    @classmethod
    def _valid_entries(cls, entries: list[str]) -> list[str]:
        normalized = []
        for entry in entries:
            value = entry.strip().lower().rstrip(".")
            if "/" in value:
                try:
                    ipaddress.ip_network(value, strict=False)
                except ValueError:
                    raise ValueError(f"allow entry {entry!r} is not a valid CIDR") from None
            elif not _HOST_RE.match(value):
                raise ValueError(f"allow entry {entry!r} must be a host name, *.suffix or CIDR")
            normalized.append(value)
        return normalized

    @model_validator(mode="after")
    def _valid_mode(self) -> EgressBoundary:
        if self.mode == "allowlist" and not self.allow:
            raise ValueError("allowlist mode needs at least one allow entry")
        if self.mode == "proxy":
            parsed = urlsplit(self.proxy_url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("proxy mode needs an http(s) proxy_url")
            if parsed.username or parsed.password:
                raise ValueError("proxy_url takes no credentials")
        elif self.proxy_url is not None:
            raise ValueError("proxy_url is only used in proxy mode")
        return self


def load_egress_boundary() -> EgressBoundary:
    """Unset or ``public`` means public internet only; anything else is a boundary YAML file."""
    value = os.environ.get(EGRESS_ENV, "").strip()
    if value in {"", "public"}:
        return EgressBoundary(mode="public")
    try:
        data = yaml.safe_load(Path(value).read_text())
    except (OSError, yaml.YAMLError):
        raise EgressConfigError(
            f"{EGRESS_ENV} must be 'public' or the path of a readable YAML boundary file"
        ) from None
    if not isinstance(data, dict):
        raise EgressConfigError(f"{EGRESS_ENV} file must hold a mapping with a 'mode' key")
    try:
        return EgressBoundary.model_validate(data)
    except ValidationError as exc:
        # Inputs are left out: a proxy URL may carry credentials.
        detail = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        )
        raise EgressConfigError(f"{EGRESS_ENV} file is invalid: {detail}") from None


def _literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _is_metadata(addr: IPAddress) -> bool:
    return any(form in _METADATA for form in address_forms(addr))


def _name_matches(host: str, entries: Iterable[str]) -> bool:
    for entry in entries:
        if "/" in entry:
            continue
        if entry.startswith("*.") and host.endswith(entry[1:]) and host != entry[2:]:
            return True
        if host == entry:
            return True
    return False


def _in_cidrs(addr: IPAddress, entries: Iterable[str]) -> bool:
    networks = [ipaddress.ip_network(e, strict=False) for e in entries if "/" in e]
    return any(
        form in net
        for form in address_forms(addr)
        for net in networks
        if form.version == net.version
    )


def plain_http_allowed(boundary: EgressBoundary, url: str) -> bool:
    """Plain HTTP only to this machine or an allowlisted CIDR, never via a host-name entry."""
    if boundary.mode != "allowlist":
        return False
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host == "localhost":
        return True
    literal = _literal(host)
    if literal is None:
        return False
    return any(form.is_loopback for form in address_forms(literal)) or _in_cidrs(
        literal, boundary.allow
    )


def check_destination(
    boundary: EgressBoundary, host: str, addresses: list[IPAddress]
) -> str | None:
    """A refusal naming the host only, or ``None`` when every address is allowed."""
    name = host.strip("[]").lower().rstrip(".")
    refused = f"Destination {name} is outside this server's allowed network."
    if boundary.mode == "proxy":
        literal = _literal(name)
        if name in _METADATA_NAMES or name == "localhost" or name.endswith(".localhost"):
            return refused
        if literal is not None and any(
            f.is_loopback or f.is_link_local or f.is_unspecified or _is_metadata(f)
            for f in address_forms(literal)
        ):
            return refused
        if boundary.allow and not (
            _name_matches(name, boundary.allow)
            or (literal is not None and _in_cidrs(literal, boundary.allow))
        ):
            return refused
        return None
    if not addresses:
        return f"Destination {name} could not be resolved."
    for addr in addresses:
        if _is_metadata(addr):
            return refused
        if boundary.mode == "public":
            if address_is_internal(addr):
                return refused
        elif not _in_cidrs(addr, boundary.allow) and not (
            _name_matches(name, boundary.allow) and not address_is_internal(addr)
        ):
            return refused
    return None


async def system_resolver(host: str, port: int) -> list[IPAddress]:
    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [ipaddress.ip_address(info[4][0]) for info in infos]


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolves once per connect, checks every answer, then dials a checked address only."""

    def __init__(
        self,
        boundary: EgressBoundary,
        resolver: Resolver,
        inner: httpcore.AsyncNetworkBackend,
        refusals: list[str],
    ) -> None:
        self._boundary = boundary
        self._resolver = resolver
        self._inner = inner
        self._refusals = refusals

    def _refuse(self, reason: str) -> EgressRefused:
        self._refusals.append(reason)
        return EgressRefused(reason)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        literal = _literal(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                with anyio.fail_after(timeout):
                    addresses = await self._resolver(host, port)
            except (OSError, TimeoutError, ValueError):
                addresses = []
        unique = list(dict.fromkeys(addresses))
        reason = check_destination(self._boundary, host, unique)
        if reason is not None:
            raise self._refuse(reason)
        last: Exception | None = None
        for addr in unique:
            try:
                return await self._inner.connect_tcp(
                    str(addr), port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise self._refuse("Connectors cannot use local sockets.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """Every new connection passes the boundary; environment proxies are ignored."""

    def __init__(
        self,
        boundary: EgressBoundary,
        *,
        resolver: Resolver | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        context = (
            verify
            if isinstance(verify, ssl.SSLContext)
            else httpx.create_ssl_context(verify=verify, trust_env=False)
        )
        super().__init__(verify=context, trust_env=False)
        self._boundary = boundary
        self._refusals: list[str] = []
        # The guard replaces httpx's private pool; if httpx stops having one, refuse everything.
        self._pool_replaced = hasattr(self, "_pool")
        # httpcore types AnyIOBackend as a stub union for when anyio is absent; it never is here.
        inner = network_backend or cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())
        limits: dict[str, Any] = {
            "ssl_context": context,
            "max_connections": 100,
            "max_keepalive_connections": 20,
            "keepalive_expiry": 5.0,
        }
        if boundary.mode == "proxy":
            assert boundary.proxy_url is not None
            self._pool = httpcore.AsyncHTTPProxy(
                proxy_url=boundary.proxy_url, network_backend=inner, **limits
            )
        else:
            backend = _GuardedBackend(boundary, resolver or system_resolver, inner, self._refusals)
            self._pool = httpcore.AsyncConnectionPool(network_backend=backend, **limits)

    @property
    def refusal(self) -> str | None:
        return self._refusals[-1] if self._refusals else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not self._pool_replaced:
            reason = "The connector network guard is unavailable on this server."
            self._refusals.append(reason)
            raise httpx.ConnectError(reason, request=request)
        if self._boundary.mode == "proxy":
            # The proxy resolves the name, so the name is all there is to judge here.
            reason = check_destination(self._boundary, request.url.host, [])
            if reason is not None:
                self._refusals.append(reason)
                raise httpx.ConnectError(reason, request=request)
        return await super().handle_async_request(request)


def guarded_transport(
    boundary: EgressBoundary,
    *,
    resolver: Resolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    verify: ssl.SSLContext | bool = True,
) -> GuardedTransport:
    return GuardedTransport(
        boundary, resolver=resolver, network_backend=network_backend, verify=verify
    )
