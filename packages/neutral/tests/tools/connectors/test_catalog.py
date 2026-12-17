import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import yaml
from mcp.types import Tool
from pydantic import ValidationError

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import workspace_scope
from zof_neutral.db.utils import get_or_create_engine
from zof_neutral.server import mcp_registry
from zof_neutral.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.stores.connector_store import ConnectorStore
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.stores.mcp_selection import FACTORY_MCP_SERVICE
from zof_neutral.tools.connectors.catalog import ConnectorCatalog, ConnectorIdError
from zof_neutral.tools.connectors.templates import ConnectorTemplate
from zof_neutral.tools.connectors.types import (
    Connector,
    ConnectorKind,
    ConnectorSource,
    ConnectorTool,
    SignIn,
)

SECRET_KEY = "example-api-key-value-1234"


def operator(**over: Any) -> McpRegistryConfig:
    tracker = {
        "id": "tracker",
        "title": "Tracker",
        "url": "https://mcp.example.com/mcp",
        "auth": "none",
        "tools": ["read_ticket"],
        **over,
    }
    return McpRegistryConfig(services=[McpService.model_validate(tracker)])


def connector(connector_id: str = "notes", **over: Any) -> Connector:
    base: dict[str, Any] = {
        "id": connector_id,
        "workspace_id": 0,
        "kind": ConnectorKind.MCP,
        "title": "Notes",
        "url": "https://notes.example.com/mcp",
        "sign_in": SignIn.NONE,
        "source": ConnectorSource.CUSTOM,
        "template_id": None,
        "template_version": None,
        "shared_account": False,
        "egress_host": "notes.example.com",
        "created_by": "user@example.com",
        "created_at": 100,
        "tools_refreshed_at": 100,
        "last_ok_at": None,
        "last_error_kind": None,
        "disabled": False,
    }
    return Connector(**{**base, **over})


def tools(connector_id: str = "notes", *names: str, removed: tuple[str, ...] = ()) -> list[Any]:
    return [
        ConnectorTool(connector_id, name, None, "a" * 64, 100, True, name in removed)
        for name in (names or ("search",))
    ]


@pytest.fixture()
def store(db_uri: str) -> ConnectorStore:
    return ConnectorStore(db_uri)


def add(store: ConnectorStore, c: Connector, listed: list[Any] | None = None) -> None:
    store.create(c, tools(c.id) if listed is None else listed, [], actor="user@example.com")


def test_today_example_registry_yaml_still_loads(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET", "s" * 32)
    example = request.config.rootpath / "examples" / "mcp-registry" / "registry.yaml"
    config = McpRegistryConfig.model_validate(yaml.safe_load(example.read_text()))
    registry = McpRegistry(config, CredentialStore(db_uri, _FakeCipher()))
    tracker = registry.services["tracker"]
    assert list(registry.services) == ["tracker"]
    assert tracker.auth == "oauth" and tracker.tools == ["whoami", "read_ticket"]
    assert tracker.connector_source is ConnectorSource.OPERATOR
    assert tracker.api_key_header == "Authorization"
    assert registry.service("tracker", "user@example.com") is tracker


def test_operator_yaml_cannot_claim_a_workspace_source() -> None:
    with pytest.raises(ValidationError, match="operator"):
        operator(connector_source="custom")


def test_operator_and_db_connectors_merge(store: ConnectorStore) -> None:
    catalog = ConnectorCatalog(store, operator())
    with workspace_scope(1):
        add(store, connector("notes", workspace_id=1))
        assert set(catalog.services()) == {"tracker", "notes"}
        notes = catalog.services()["notes"]
        assert notes.connector_source is ConnectorSource.CUSTOM
        assert notes.tools == ["search"]
        assert catalog.is_operator("tracker") and not catalog.is_operator("notes")
    with workspace_scope(2):
        assert set(catalog.services()) == {"tracker"}
        assert catalog.service("notes") is None


def test_registry_lookup_is_workspace_scoped(store: ConnectorStore, db_uri: str) -> None:
    registry = McpRegistry(operator(), CredentialStore(db_uri, _FakeCipher()), connectors=store)
    with workspace_scope(1):
        add(store, connector("notes", workspace_id=1))
        assert registry.service("notes", "user@example.com").title == "Notes"
    with workspace_scope(2):
        assert set(registry.services) == {"tracker"}
        with pytest.raises(ConnectionError, match="unavailable"):
            registry.service("notes", "user@example.com")


def test_db_connector_id_cannot_shadow_operator_or_reserved(store: ConnectorStore) -> None:
    catalog = ConnectorCatalog(store, operator())
    for taken in ("tracker", FACTORY_MCP_SERVICE):
        with pytest.raises(ConnectorIdError):
            catalog.create(connector(taken), tools(taken), [], actor="user@example.com")
    assert store.list() == []
    # A clash that appears later (an operator adds the id) is resolved for the operator.
    add(store, connector("shadow"))
    shadowed = ConnectorCatalog(store, operator(id="shadow", title="Operator"))
    assert shadowed.services()["shadow"].connector_source is ConnectorSource.OPERATOR
    assert shadowed.service("shadow").title == "Operator"  # type: ignore[union-attr]


@pytest.mark.parametrize("bad_id", ["Notes", "a__b", "x" * 41])
def test_create_refuses_an_id_the_registry_cannot_address(
    store: ConnectorStore, bad_id: str
) -> None:
    with pytest.raises(ConnectorIdError):
        ConnectorCatalog(store, None).create(
            connector(bad_id), tools(bad_id), [], actor="user@example.com"
        )


def test_hidden_connectors_fail_closed(store: ConnectorStore) -> None:
    add(store, connector("off", disabled=True))
    add(store, connector("warehouse", kind=ConnectorKind.DATABASE))
    add(store, connector("empty"), [])
    add(store, connector("gone"), tools("gone", "search", removed=("search",)))
    add(store, connector("plain", url="http://notes.example.com/mcp"))
    add(store, connector("partial"), tools("partial", "search", "purge", removed=("purge",)))
    catalog = ConnectorCatalog(store, None)
    assert set(catalog.services()) == {"partial"}
    assert catalog.services()["partial"].tools == ["search"]
    for hidden in ("off", "warehouse", "empty", "gone", "plain"):
        assert catalog.service(hidden) is None


def test_db_row_claiming_operator_source_is_hidden(store: ConnectorStore) -> None:
    # Only the YAML may be operator; a stored row saying so would otherwise skip the egress guard.
    add(store, connector("claims", source=ConnectorSource.OPERATOR))
    catalog = ConnectorCatalog(store, None)
    assert "claims" not in catalog.services()
    assert catalog.service("claims") is None


def test_oauth_connector_discovers_its_endpoints_at_sign_in(store: ConnectorStore) -> None:
    add(store, connector("notes", sign_in=SignIn.OAUTH))
    service = ConnectorCatalog(store, None).service("notes")
    assert service is not None and service.auth == "oauth" and service.oauth is None


def test_operator_oauth_service_still_needs_its_endpoints() -> None:
    with pytest.raises(ValidationError):
        McpService(
            id="crm", title="CRM", url="https://crm.example.com/mcp", auth="oauth", tools=["x"]
        )


@pytest.mark.parametrize(
    ("sign_in", "auth"),
    [
        (SignIn.NONE, "none"),
        (SignIn.BEARER, "bearer"),
        (SignIn.API_KEY, "api_key"),
    ],
)
def test_sign_in_maps_to_registry_auth(store: ConnectorStore, sign_in: SignIn, auth: str) -> None:
    entry = connector(
        "notes", sign_in=sign_in, source=ConnectorSource.TEMPLATE, template_id="notes-app"
    )
    add(store, entry)
    service = ConnectorCatalog(store, None).service("notes")
    assert service is not None and service.auth == auth
    assert service.connector_source is ConnectorSource.TEMPLATE
    assert service.template_id == "notes-app"


def github_template(url: str = "https://code.example.com/mcp") -> dict[str, ConnectorTemplate]:
    entry = ConnectorTemplate.model_validate(
        {
            "id": "code",
            "version": "1.0.0",
            "title": "Code",
            "description": "Read repositories.",
            "vendor": "Example Inc.",
            "official_server_docs": "https://docs.example.com/mcp",
            "url": url,
            "sign_in": "github",
            "tools": {"search": "read"},
            "egress_host": "code.example.com",
        }
    )
    return {entry.id: entry}


def test_github_sign_in_maps_only_for_its_packaged_template(store: ConnectorStore) -> None:
    template = {
        "source": ConnectorSource.TEMPLATE,
        "template_id": "code",
        "sign_in": SignIn.GITHUB,
    }
    add(store, connector("code", url="https://code.example.com/mcp", **template))
    service = ConnectorCatalog(store, None, templates=github_template()).service("code")
    assert service is not None and service.auth == "github"


SAME = "https://code.example.com/mcp"


@pytest.mark.parametrize(
    ("source", "template_id", "url", "templates"),
    [
        # A custom URL must never receive a member's built-in GitHub token.
        (ConnectorSource.CUSTOM, "code", SAME, github_template()),
        (ConnectorSource.TEMPLATE, "code", "https://elsewhere.example.com/mcp", github_template()),
        (ConnectorSource.TEMPLATE, None, SAME, github_template()),
        (ConnectorSource.TEMPLATE, "code", SAME, {}),
    ],
)
def test_github_sign_in_is_hidden_unless_it_matches_a_template(
    store: ConnectorStore,
    source: ConnectorSource,
    template_id: str | None,
    url: str,
    templates: dict[str, ConnectorTemplate],
) -> None:
    add(
        store,
        connector("code", url=url, sign_in=SignIn.GITHUB, source=source, template_id=template_id),
    )
    catalog = ConnectorCatalog(store, None, templates=templates)
    assert catalog.service("code") is None
    assert catalog.services() == {}


@pytest.mark.parametrize("column", ["kind", "sign_in", "source"])
def test_unknown_stored_code_skips_only_that_connector(
    store: ConnectorStore, db_uri: str, column: str, caplog: pytest.LogCaptureFixture
) -> None:
    add(store, connector("good"))
    add(store, connector("bad"))
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(sa.text(f"UPDATE connectors SET {column} = 99 WHERE id = 'bad'"))
    catalog = ConnectorCatalog(store, operator())
    with caplog.at_level(logging.WARNING):
        assert set(catalog.services()) == {"tracker", "good"}
        assert catalog.service("bad") is None
    assert "bad" in caplog.text


def test_build_from_env_without_yaml_needs_a_cipher(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_MCP_REGISTRY", raising=False)
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    assert mcp_registry.build_mcp_registry_from_env(db_uri) is None
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", _FakeCipher)
    registry = mcp_registry.build_mcp_registry_from_env(db_uri)
    assert registry is not None and registry.services == {}
    add(ConnectorStore(db_uri), connector("notes"))
    assert list(registry.services) == ["notes"]


def test_build_from_env_with_yaml_and_no_cipher_serves_only_yaml(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(yaml.safe_dump(operator().model_dump(mode="json")))
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_REGISTRY", str(path))
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    add(ConnectorStore(db_uri), connector("notes"))
    registry = mcp_registry.build_mcp_registry_from_env(db_uri)
    assert registry is not None and list(registry.services) == ["tracker"]


class _FakeSession:
    def __init__(self, read: Any, write: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def initialize(self) -> None:
        return None

    async def list_tools(self, cursor: str | None = None) -> Any:
        return SimpleNamespace(
            tools=[Tool(name="search", inputSchema={"type": "object"})], nextCursor=None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, "X-Api-Key"])
async def test_registry_api_key_header_sent(
    store: ConnectorStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    header: str | None,
) -> None:
    credentials = CredentialStore(db_uri, _FakeCipher())
    if header is None:
        add(store, connector("notes", sign_in=SignIn.API_KEY))
        registry = McpRegistry(McpRegistryConfig(services=[]), credentials, connectors=store)
    else:
        config = operator(id="notes", auth="api_key", api_key_header=header, tools=["search"])
        registry = McpRegistry(config, credentials, connectors=store)
    credentials.upsert(
        "user@example.com", "mcp:notes", secret={"access_token": SECRET_KEY}, metadata={}
    )
    seen: list[httpx.Headers] = []

    @asynccontextmanager
    async def fake_transport(url: str, *, http_client: httpx.AsyncClient):  # type: ignore[no-untyped-def]  # test double
        seen.append(http_client.headers)
        yield (None, None, None)

    monkeypatch.setattr(mcp_registry, "streamable_http_client", fake_transport)
    monkeypatch.setattr(mcp_registry, "ClientSession", _FakeSession)
    with caplog.at_level(logging.DEBUG):
        listed = await registry.execute("notes", "user@example.com", SimpleNamespace())
        assert [t.name for t in listed] == ["search"]
        assert seen[0][header or "Authorization"] == SECRET_KEY
        assert "bearer" not in seen[0].get("Authorization", "").lower()

        monkeypatch.setattr(mcp_registry, "ClientSession", _BrokenSession)
        with pytest.raises(mcp_registry.McpUpstreamError) as caught:
            await registry.execute("notes", "user@example.com", SimpleNamespace())
    assert SECRET_KEY not in caplog.text + str(caught.value)


class _BrokenSession(_FakeSession):
    async def initialize(self) -> None:
        raise httpx.ConnectError(f"refused with {SECRET_KEY}")


@pytest.mark.asyncio
async def test_api_key_without_a_stored_key_is_refused(store: ConnectorStore, db_uri: str) -> None:
    add(store, connector("notes", sign_in=SignIn.API_KEY))
    registry = McpRegistry(
        McpRegistryConfig(services=[]), CredentialStore(db_uri, _FakeCipher()), connectors=store
    )
    service = registry.service("notes", "user@example.com")
    assert registry.connected(service, "user@example.com", SimpleNamespace()) is False
    with pytest.raises(ConnectionError, match="Connect"):
        await registry.execute("notes", "user@example.com", SimpleNamespace())


def test_db_connectors_need_the_credential_cipher(store: ConnectorStore) -> None:
    with pytest.raises(ValueError, match="cipher"):
        McpRegistry(McpRegistryConfig(services=[]), None, connectors=store)
