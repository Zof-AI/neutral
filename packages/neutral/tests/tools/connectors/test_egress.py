import ipaddress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from zof_neutral.server import mcp_registry
from zof_neutral.server.mcp_registry import (
    McpRegistry,
    McpRegistryConfig,
    McpService,
    McpUpstreamError,
    OAuthConfig,
    build_mcp_registry_from_env,
)
from zof_neutral.tools.connectors.egress import (
    EgressBoundary,
    EgressConfigError,
    check_destination,
    guarded_transport,
    load_egress_boundary,
)
from zof_neutral.tools.connectors.types import ConnectorSource
from zof_neutral.util.ssrf import address_is_internal, host_is_internal

PUBLIC = EgressBoundary(mode="public")
OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"


def ips(*values: str) -> list[Any]:
    return [ipaddress.ip_address(v) for v in values]


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, record: dict[str, Any]) -> None:
        self._record = record
        self._chunks = [OK]

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._record.setdefault("written", []).append(buffer)

    async def aclose(self) -> None:
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self._record["sni"] = server_hostname
        return self

    def get_extra_info(self, info: str) -> Any:
        return None


class FakeBackend(httpcore.AsyncNetworkBackend):
    """Records every socket the guard asks for instead of opening one."""

    def __init__(self) -> None:
        self.connects: list[str] = []
        self.record: dict[str, Any] = {}

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append(host)
        return FakeStream(self.record)

    async def sleep(self, seconds: float) -> None:
        return None


class SequenceResolver:
    def __init__(self, *answers: list[Any] | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[str] = []

    async def __call__(self, host: str, port: int) -> list[Any]:
        self.calls.append(host)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def fetch(transport: httpx.AsyncBaseTransport, url: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        return await client.get(url)


@pytest.mark.parametrize(
    "address",
    ["169.254.169.254", "10.0.0.5", "127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe"],
)
def test_public_refuses_metadata_private_loopback(address: str) -> None:
    assert address_is_internal(ipaddress.ip_address(address))
    assert check_destination(PUBLIC, "mcp.example.com", ips(address)) is not None
    assert check_destination(PUBLIC, "mcp.example.com", ips("93.184.216.34")) is None
    # One bad answer among good ones still refuses: the connect may pick any of them.
    assert check_destination(PUBLIC, "mcp.example.com", ips("93.184.216.34", address))


def test_host_is_internal_still_works() -> None:
    assert host_is_internal("10.0.0.5")
    assert not host_is_internal("93.184.216.34")


def test_allowlist_admits_listed_cidr_only() -> None:
    boundary = EgressBoundary(
        mode="allowlist", allow=["10.20.0.0/16", "mcp.example.com", "*.tools.example.com"]
    )
    assert check_destination(boundary, "internal.example.com", ips("10.20.3.4")) is None
    assert check_destination(boundary, "internal.example.com", ips("10.21.3.4")) is not None
    assert check_destination(boundary, "mcp.example.com", ips("93.184.216.34")) is None
    assert check_destination(boundary, "a.tools.example.com", ips("93.184.216.34")) is None
    assert check_destination(boundary, "tools.example.com", ips("93.184.216.34")) is not None
    assert check_destination(boundary, "other.example.com", ips("93.184.216.34")) is not None
    # A listed name that resolves to a private address is not admitted by the name alone.
    assert check_destination(boundary, "mcp.example.com", ips("10.0.0.5")) is not None
    # Metadata endpoints stay closed even when a CIDR covers them.
    wide = EgressBoundary(mode="allowlist", allow=["169.254.0.0/16"])
    assert check_destination(wide, "metadata.example.com", ips("169.254.169.254")) is not None


def test_proxy_refuses_metadata_and_loopback_by_name() -> None:
    boundary = EgressBoundary(mode="proxy", proxy_url="http://proxy.example.com:3128")
    assert check_destination(boundary, "mcp.example.com", []) is None
    for host in ("localhost", "api.localhost", "metadata.google.internal", "127.0.0.1"):
        assert check_destination(boundary, host, []) is not None
    assert check_destination(boundary, "169.254.169.254", ips("169.254.169.254")) is not None


def test_boundary_validation() -> None:
    with pytest.raises(ValueError):
        EgressBoundary(mode="proxy")
    with pytest.raises(ValueError):
        EgressBoundary(mode="allowlist", allow=[])
    with pytest.raises(ValueError):
        EgressBoundary(mode="allowlist", allow=["not a host!"])


def test_load_egress_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", raising=False)
    assert load_egress_boundary().mode == "public"
    monkeypatch.setenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", "public")
    assert load_egress_boundary().mode == "public"
    path = tmp_path / "egress.yaml"
    path.write_text("mode: allowlist\nallow: ['10.0.0.0/8']\n")
    monkeypatch.setenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", str(path))
    assert load_egress_boundary().allow == ["10.0.0.0/8"]
    for bad in ("mode: wide-open\n", "- a list\n", "mode: allowlist\nallow: []\n"):
        path.write_text(bad)
        with pytest.raises(EgressConfigError):
            load_egress_boundary()
    monkeypatch.setenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", str(tmp_path / "missing.yaml"))
    with pytest.raises(EgressConfigError):
        load_egress_boundary()


def test_invalid_egress_fails_registry_startup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_CONNECTOR_EGRESS", str(tmp_path / "missing.yaml"))
    monkeypatch.delenv("ZOF_NEUTRAL_MCP_REGISTRY", raising=False)
    with pytest.raises(EgressConfigError):
        build_mcp_registry_from_env("sqlite://")


@pytest.mark.asyncio
async def test_unresolvable_host_refused() -> None:
    assert check_destination(PUBLIC, "nowhere.example.com", []) is not None
    backend = FakeBackend()
    transport = guarded_transport(
        PUBLIC, resolver=SequenceResolver(OSError("no such host")), network_backend=backend
    )
    with pytest.raises(httpx.ConnectError):
        await fetch(transport, "https://nowhere.example.com/mcp")
    assert backend.connects == []
    assert transport.refusal is not None


@pytest.mark.asyncio
async def test_guard_connects_to_checked_address_and_keeps_name_for_tls() -> None:
    backend = FakeBackend()
    transport = guarded_transport(
        PUBLIC, resolver=SequenceResolver(ips("93.184.216.34")), network_backend=backend
    )
    response = await fetch(transport, "https://mcp.example.com/mcp")
    assert response.status_code == 200
    assert backend.connects == ["93.184.216.34"]
    assert backend.record["sni"] == "mcp.example.com"
    assert b"Host: mcp.example.com" in b"".join(backend.record["written"])
    assert transport.refusal is None


@pytest.mark.asyncio
async def test_ip_literal_is_checked_without_resolution() -> None:
    backend = FakeBackend()
    resolver = SequenceResolver(ips("93.184.216.34"))
    transport = guarded_transport(PUBLIC, resolver=resolver, network_backend=backend)
    with pytest.raises(httpx.ConnectError):
        await fetch(transport, "http://169.254.169.254/latest/meta-data")
    assert resolver.calls == [] and backend.connects == []


@pytest.mark.asyncio
async def test_proxy_mode_refuses_metadata_before_the_proxy_sees_it() -> None:
    backend = FakeBackend()
    boundary = EgressBoundary(mode="proxy", proxy_url="http://proxy.example.com:3128")
    transport = guarded_transport(boundary, network_backend=backend)
    with pytest.raises(httpx.ConnectError):
        await fetch(transport, "http://metadata.google.internal/computeMetadata/v1/")
    assert backend.connects == []
    response = await fetch(transport, "http://mcp.example.com/mcp")
    assert response.status_code == 200
    assert backend.connects == ["proxy.example.com"]


def custom_service(**over: Any) -> McpService:
    base: dict[str, Any] = {
        "id": "notes",
        "title": "Notes",
        "url": "https://notes.example.com/mcp",
        "auth": "none",
        "tools": ["search"],
        "connector_source": ConnectorSource.CUSTOM,
    }
    return McpService(**{**base, **over})


@pytest.mark.asyncio
async def test_connect_refuses_rebound_internal_address(caplog) -> None:
    resolver = SequenceResolver(ips("93.184.216.34"), ips("10.0.0.5"))
    backend = FakeBackend()
    # The probe-time connect sees a public answer and goes through.
    probe = guarded_transport(PUBLIC, resolver=resolver, network_backend=backend)
    assert (await fetch(probe, "https://notes.example.com/mcp")).status_code == 200
    assert backend.connects == ["93.184.216.34"]

    registry = McpRegistry(McpRegistryConfig(services=[]), None)
    registry.aservice = AsyncMock(return_value=custom_service())  # type: ignore[method-assign]
    registry._egress_resolver = resolver
    registry._egress_backend = backend
    with pytest.raises(McpUpstreamError) as failure:
        await registry.execute("notes", "user@example.com", SimpleNamespace(), tool="search")
    assert failure.value.kind == "egress"
    assert "Destination is outside this server's allowed network." in str(failure.value)
    assert "10.0.0.5" not in backend.connects
    assert backend.connects == ["93.184.216.34"]
    assert "10.0.0.5" not in caplog.text


def test_refusal_message_names_host_not_address_internals() -> None:
    reason = check_destination(PUBLIC, "notes.example.com", ips("10.0.0.5"))
    assert reason is not None
    assert "notes.example.com" in reason
    assert "10.0.0.5" not in reason and "private" not in reason.lower()


@pytest.mark.asyncio
async def test_operator_services_are_not_guarded(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    client_type = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        seen.append(kwargs)
        return client_type(transport=httpx.MockTransport(lambda r: httpx.Response(500)), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    operator_service = McpService(
        id="demo",
        title="Demo",
        url="http://127.0.0.1:9/mcp",
        auth="none",
        tools=["t"],
        allow_http=True,
    )
    registry = McpRegistry(McpRegistryConfig(services=[operator_service]), None)
    with pytest.raises(McpUpstreamError) as failure:
        await registry.execute("demo", "user@example.com", SimpleNamespace(), tool="t")
    assert failure.value.kind != "egress"
    assert "transport" not in seen[0]


@pytest.mark.asyncio
async def test_connector_token_exchange_is_guarded() -> None:
    backend = FakeBackend()
    registry = McpRegistry(McpRegistryConfig(services=[]), None)
    registry._egress_resolver = SequenceResolver(ips("169.254.169.254"))
    registry._egress_backend = backend
    service = custom_service(
        auth="oauth",
        oauth=OAuthConfig(
            authorize_url="https://auth.example.com/authorize",
            token_url="https://auth.example.com/token",
            client_id="example-client",
        ),
    )
    with pytest.raises(McpUpstreamError) as failure:
        await registry.exchange(service, {"grant_type": "refresh_token", "refresh_token": "r"})
    assert failure.value.kind == "egress"
    assert backend.connects == []


@pytest.mark.asyncio
async def test_operator_source_field_alone_does_not_skip_the_guard() -> None:
    # A service that claims operator but is not in the operator YAML is still guarded.
    backend = FakeBackend()
    registry = McpRegistry(McpRegistryConfig(services=[]), None)
    claimed = custom_service(connector_source=ConnectorSource.OPERATOR)
    registry.aservice = AsyncMock(return_value=claimed)  # type: ignore[method-assign]
    registry._egress_resolver = SequenceResolver(ips("10.0.0.5"))
    registry._egress_backend = backend
    with pytest.raises(McpUpstreamError) as failure:
        await registry.execute("notes", "user@example.com", SimpleNamespace(), tool="search")
    assert failure.value.kind == "egress"
    assert backend.connects == []


@pytest.mark.asyncio
async def test_missing_httpx_pool_fails_closed(monkeypatch) -> None:
    original = httpx.AsyncHTTPTransport.__init__

    def renamed(self, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self._renamed_pool = self.__dict__.pop("_pool")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", renamed)
    backend = FakeBackend()
    transport = guarded_transport(
        PUBLIC, resolver=SequenceResolver(ips("93.184.216.34")), network_backend=backend
    )
    with pytest.raises(httpx.ConnectError):
        await fetch(transport, "https://mcp.example.com/mcp")
    assert transport.refusal is not None
    assert backend.connects == []


@pytest.mark.asyncio
async def test_exchange_uses_the_operator_tls_context(monkeypatch) -> None:
    seen: list[Any] = []
    client_type = httpx.AsyncClient
    context = object()

    def client(**kwargs: Any) -> httpx.AsyncClient:
        seen.append(kwargs.get("verify"))
        kwargs.pop("verify", None)
        return client_type(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"access_token": "t", "token_type": "bearer"})
            ),
            **kwargs,
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(mcp_registry, "_tls_context", AsyncMock(return_value=context))
    service = McpService(
        id="tracker",
        title="Tracker",
        url="https://mcp.example.com/mcp",
        auth="oauth",
        tools=["t"],
        oauth=OAuthConfig(
            authorize_url="https://auth.example.com/authorize",
            token_url="https://auth.example.com/token",
            client_id="example-client",
        ),
    )
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET", "s" * 32)
    config = McpRegistryConfig(public_url="https://neutral.example.com", services=[service])
    registry = McpRegistry(config, SimpleNamespace())  # type: ignore[arg-type]
    await registry.exchange(service, {"grant_type": "refresh_token", "refresh_token": "r"})
    assert seen == [context]


def test_proxy_url_refuses_credentials() -> None:
    with pytest.raises(ValueError):
        EgressBoundary(mode="proxy", proxy_url="http://user:pw@proxy.example.com:3128")
