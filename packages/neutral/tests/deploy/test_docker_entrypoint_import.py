"""Guard: importing the OSS Docker entrypoint has no side effects.

The Docker image runs ``python /app/entrypoint.py`` (see
``deploy/docker/Dockerfile``), so all of the boot work — config load,
Alembic migrations, store construction, ``create_app`` — lives behind
``main()`` and must not fire at import time. This test enforces that:
the module must import cleanly with ``DATABASE_URL`` unset and without
ever touching the database (``sqlalchemy.create_engine`` is wired to
blow up if called during import).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn
from unittest.mock import MagicMock

import pytest
from click import ClickException
from fastapi import FastAPI
from pydantic import ValidationError

from tests._helpers.providers import isolate_provider_resolution
from zof_neutral.server.zof_status import ZofStatus, workspace_status
from zof_neutral.stores.artifact_store.local import LocalArtifactStore
from zof_neutral.stores.artifact_store.s3 import S3ArtifactStore

_ENTRYPOINT_MODULE = "deploy.docker.entrypoint"
_BOOT_MODULES = (
    "fastapi",
    "zof_neutral.db.utils",
    "zof_neutral.runtime",
    "zof_neutral.server.app",
    "zof_neutral.server.server_config",
    "zof_neutral.stores.agent_store.sqlalchemy_store",
    "zof_neutral.stores.artifact_store.local",
    "uvicorn",
)


@pytest.fixture
def _fresh_entrypoint_import(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Force a from-scratch import of the entrypoint, DB-unset.

    Drops any cached copy of the module, clears ``DATABASE_URL`` so the
    import can't lean on an ambient one, and trip-wires
    ``sqlalchemy.create_engine`` so any import-time DB access fails the
    test loudly rather than silently connecting.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delitem(sys.modules, _ENTRYPOINT_MODULE, raising=False)
    for module_name in _BOOT_MODULES:
        monkeypatch.delitem(sys.modules, module_name, raising=False)

    import sqlalchemy

    create_engine_calls: list[str] = []

    def _no_engine_at_import(*args: object, **kwargs: object) -> NoReturn:
        create_engine_calls.append(repr((args, kwargs)))
        raise AssertionError(
            "sqlalchemy.create_engine() must not be called while importing "
            f"{_ENTRYPOINT_MODULE} — DB work belongs in main()/build_app()."
        )

    monkeypatch.setattr(sqlalchemy, "create_engine", _no_engine_at_import)
    return create_engine_calls


def test_entrypoint_imports_without_side_effects(
    _fresh_entrypoint_import: list[str],
) -> None:
    # Importing must not raise (the old module-level code raised
    # RuntimeError here because DATABASE_URL was unset) and must not
    # have created an engine (the monkeypatched create_engine would
    # have raised AssertionError).
    module = importlib.import_module(_ENTRYPOINT_MODULE)

    # The boot entry points exist and the module is inert until called.
    assert callable(module.main)
    assert callable(module.build_app)
    assert callable(module.run_migrations)
    # No app was built at import time.
    assert not hasattr(module, "app")
    assert _fresh_entrypoint_import == []
    # Config, migrations, runtime/store wiring, and create_app all stay behind
    # build_app()/main() rather than being imported or executed at module import.
    for module_name in _BOOT_MODULES:
        assert module_name not in sys.modules


def test_run_migrations_uses_central_schema_initializer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.docker.entrypoint import run_migrations
    from zof_neutral.db import utils

    engine = MagicMock()
    create_engine = MagicMock(return_value=engine)
    initialize = MagicMock()
    monkeypatch.setattr(utils, "_create_engine", create_engine)
    monkeypatch.setattr(utils, "_initialize_or_verify_schema", initialize)

    run_migrations("cockroachdb://root@db/zof-neutral")

    normalized = "cockroachdb+psycopg://root@db/zof-neutral"
    create_engine.assert_called_once_with(normalized)
    initialize.assert_called_once_with(engine, normalized)
    engine.dispose.assert_called_once_with()


def test_run_migrations_preserves_sqlite_startup(tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    from deploy.docker.entrypoint import run_migrations
    from zof_neutral.db.utils import _get_current_db_revision, _get_head_db_revision

    database_url = f"sqlite:///{tmp_path / 'entrypoint.db'}"
    run_migrations(database_url)

    engine = create_engine(database_url)
    try:
        assert _get_current_db_revision(engine) == _get_head_db_revision(database_url)
    finally:
        engine.dispose()


# ── artifact-store resolution + selection ────────────────────────────────
# ZOF_NEUTRAL_ARTIFACT_URI=s3://… selects the remote S3ArtifactStore (durable on an
# ephemeral/multi-replica deploy); anything else falls back to local. The URI is
# validated up front (must be s3://), mirroring how DATABASE_URL picks the DB.


@pytest.fixture
def _entrypoint_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Minimal env for ``_resolve_config``: a DB URL and a tmp artifact dir,
    auth disabled so it doesn't mint accounts secrets, and no ambient
    artifact-store URI (each test sets it as needed)."""
    isolate_provider_resolution(monkeypatch, tmp_path / "providers")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("{}\n")
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG", str(config_file))
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/zof-neutral")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_ENABLED", "0")
    monkeypatch.delenv("ZOF_NEUTRAL_ARTIFACT_URI", raising=False)
    monkeypatch.delenv("ZOF_NEUTRAL_MCP_REGISTRY", raising=False)


def test_resolve_config_captures_s3_artifact_uri(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.docker.entrypoint import _resolve_config

    monkeypatch.setenv("ZOF_NEUTRAL_ARTIFACT_URI", "s3://my-bucket/artifacts")
    assert _resolve_config().artifact_store_uri == "s3://my-bucket/artifacts"


def test_resolve_config_defaults_to_no_remote_store(_entrypoint_env: None) -> None:
    from deploy.docker.entrypoint import _resolve_config

    assert _resolve_config().artifact_store_uri is None


def test_a_named_config_that_cannot_be_read_stops_startup(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A mounted path that doesn't match ZOF_NEUTRAL_CONFIG must not start without ``sandbox:``."""
    from deploy.docker.entrypoint import _resolve_config
    from zof_neutral.server.server_config import ServerConfigError

    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG", str(tmp_path / "elsewhere" / "config.yaml"))
    with pytest.raises(ServerConfigError, match="won't start"):
        _resolve_config()


def test_resolve_config_rejects_non_s3_artifact_uri(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deploy.docker.entrypoint import _resolve_config

    monkeypatch.setenv("ZOF_NEUTRAL_ARTIFACT_URI", "gs://my-bucket")
    with pytest.raises(RuntimeError, match="s3://"):
        _resolve_config()


@pytest.mark.parametrize(
    ("artifact_store_uri", "expected_type"),
    [
        ("s3://my-bucket/artifacts", S3ArtifactStore),
        (None, LocalArtifactStore),
    ],
)
def test_select_artifact_store(
    tmp_path: Path, artifact_store_uri: str | None, expected_type: type
) -> None:
    from deploy.docker.entrypoint import _ResolvedConfig, _select_artifact_store

    resolved = _ResolvedConfig(
        cfg={},
        database_url="postgresql://u:p@localhost/zof-neutral",
        artifact_dir=tmp_path,
        artifact_store_uri=artifact_store_uri,
        host="0.0.0.0",
        port=8000,
    )
    assert isinstance(_select_artifact_store(resolved), expected_type)


# ── config wiring parity with `zof-neutral server` ───────────────────────────
# build_app on a migrated SQLite DB must honour the same config keys the CLI
# passes to create_app / RuntimeCaps, rather than silently dropping them.


def _build_app_from_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_yaml: str
) -> FastAPI:
    from deploy.docker.entrypoint import _resolve_config, build_app, run_migrations

    (tmp_path / "config.yaml").write_text(config_yaml)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'entrypoint.db'}")
    resolved = _resolve_config()
    run_migrations(resolved.database_url)
    return build_app(resolved).app


def test_build_app_passes_configured_policy_and_debug_router_modules(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zof_neutral.runtime import get_caps
    from zof_neutral.server import app as server_app

    create_app_kwargs: dict[str, object] = {}
    real_create_app = server_app.create_app

    def _recording_create_app(**kwargs: object) -> FastAPI:
        create_app_kwargs.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(server_app, "create_app", _recording_create_app)

    app = _build_app_from_config(
        monkeypatch,
        tmp_path,
        "native_hook_allow_cache_seconds: 45\n"
        "policy_modules: [acme.policies]\n"
        "debug_router_modules: [tests._helpers.runner_lifecycle_controls]\n",
    )

    # policy_modules feed load_registry in the lifespan, so assert the handoff.
    assert create_app_kwargs["policy_modules"] == ["acme.policies"]
    cache_seconds = get_caps().native_hook_allow_cache_seconds
    assert cache_seconds is not None and cache_seconds() == 45.0
    assert "/__runner_lifecycle/state/{runner_id}" in {route.path for route in app.routes}


def test_build_app_wires_both_routing_backends(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zof_neutral.runtime import get_caps
    from zof_neutral.server.smart_routing import ExternalRoutingClient, LLMRoutingClient

    # Stub the policy-LLM plumbing so the built-in judge needs no credential.
    monkeypatch.setattr(
        "zof_neutral.runtime.policies.builder._resolve_server_llm_connection",
        lambda server_llm: None,
    )
    monkeypatch.setattr(
        "zof_neutral.runtime.policies.builder._build_policy_llm_client",
        lambda server_llm, connection: MagicMock(),
    )

    _build_app_from_config(
        monkeypatch,
        tmp_path,
        "llm: {model: test-judge}\n"
        "routing:\n"
        "  provider: external\n"
        "  base_url: https://router.example.test/ai-gateway/routing/v1\n"
        "  router_name: task_v1\n"
        "  model_prefix: [databricks-, system.ai.]\n",
    )

    caps = get_caps()
    assert caps.routing_backends is not None
    assert isinstance(caps.routing_backends.external, ExternalRoutingClient)
    assert isinstance(caps.routing_backends.local, LLMRoutingClient)
    assert caps.routing_client is caps.routing_backends.external
    assert caps.routing_settings.model_prefixes == ("databricks-", "system.ai.")
    assert caps.native_hook_allow_cache_seconds is None


@pytest.mark.parametrize(
    ("cfg", "expected_timeout"),
    [
        ({"execution_timeout": 86_400}, 86_400),
        ({}, 7_200),
    ],
)
def test_resolve_execution_timeout(cfg: dict[str, int], expected_timeout: int) -> None:
    from deploy.docker.entrypoint import _resolve_execution_timeout

    assert _resolve_execution_timeout(cfg) == expected_timeout


# ── credential store ──────────────────────────────────────────────────────

_CIPHER = "ZOF_NEUTRAL_CREDENTIAL_CIPHER"
_KEY_FILE = "ZOF_NEUTRAL_CREDENTIAL_LOCAL_KEY_FILE"
_ANCHOR = "ZOF_NEUTRAL_ADMIN_CREDENTIALS_PATH"


@pytest.fixture
def _zof_env(_entrypoint_env: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Zof's addresses are set, and nothing else about credentials is."""
    from zof_neutral.server import zof_instance_credential

    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.com")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://control.example.com")
    for name in (
        _CIPHER,
        _ANCHOR,
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_NEUTRAL_CREDENTIAL_KMS_KEY_ID",
        "ZOF_NEUTRAL_CREDENTIAL_VAULT_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    # Set and removed again, so the value the entrypoint fills in is undone too.
    monkeypatch.setenv(_KEY_FILE, "")
    yield
    zof_instance_credential.configure(None)


def _zof_status() -> ZofStatus:
    return asyncio.run(workspace_status())


def test_the_tests_page_can_connect_with_a_local_credential_key(
    _zof_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_file = tmp_path / "keys" / "credential-key"
    monkeypatch.setenv(_CIPHER, "local")
    monkeypatch.setenv(_KEY_FILE, str(key_file))
    app = _build_app_from_config(monkeypatch, tmp_path, "{}\n")
    status = _zof_status()
    assert (status.state, status.reason) == ("not_connected", "instance_not_connected")
    assert key_file.is_file()
    assert app.state.claude_keys is not None


def test_the_tests_page_names_the_missing_key_without_a_cipher(
    _zof_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _build_app_from_config(monkeypatch, tmp_path, "{}\n")
    status = _zof_status()
    assert (status.state, status.reason) == ("not_connected", "credential_store_not_configured")
    assert app.state.claude_keys is None


@pytest.mark.parametrize("anchored", [True, False])
def test_the_local_key_and_a_stored_credential_survive_a_restart(
    _zof_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, anchored: bool
) -> None:
    from zof_neutral.server import zof_instance_credential as instance

    monkeypatch.setenv(_CIPHER, "local")
    if anchored:
        monkeypatch.setenv(_ANCHOR, str(tmp_path / "data" / "admin-credentials"))
    _build_app_from_config(monkeypatch, tmp_path, "{}\n")
    key_file = tmp_path / ("data" if anchored else "artifacts") / "credential-key"
    assert key_file.is_file()
    credential = "zni_" + "a" * 43
    asyncio.run(instance.save_instance_credential(credential))

    # A new container: this process's state and the filled-in setting are gone.
    instance.configure(None)
    monkeypatch.setenv(_KEY_FILE, "")
    assert not instance.has_instance_credential()
    _build_app_from_config(monkeypatch, tmp_path, "{}\n")
    assert asyncio.run(instance.control_plane_bearer()) == credential


def test_a_local_key_is_refused_where_a_restart_would_lose_it(
    _zof_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(_CIPHER, "local")
    monkeypatch.setenv("ZOF_NEUTRAL_ARTIFACT_URI", "s3://bucket/artifacts")
    with pytest.raises(RuntimeError, match=_KEY_FILE):
        _build_app_from_config(monkeypatch, tmp_path, "{}\n")
    assert not list(tmp_path.rglob("credential-key"))


# ── stores `zof-neutral server` has ───────────────────────────────────────


def test_build_app_serves_the_inbox_preferences_and_spaces(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(_ANCHOR, str(tmp_path / "data" / "admin-credentials"))
    monkeypatch.setenv("ZOF_NEUTRAL_FEATURES", "spaces")
    app = _build_app_from_config(
        monkeypatch, tmp_path, "shared_preferences_authority_id: example\n"
    )
    paths = {getattr(route, "path", "") for route in app.routes}
    for prefix in ("/v1/inbox", "/v1/preferences/shared", "/v1/spaces", "/v1/proactive"):
        assert any(path.startswith(prefix) for path in paths), prefix
    assert (tmp_path / "data" / "spaces").is_dir()


def test_a_spaces_folder_is_read_from_the_config(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_FEATURES", "spaces")
    _build_app_from_config(monkeypatch, tmp_path, "space_location: shared-spaces\n")
    assert (tmp_path / "shared-spaces").is_dir()


def test_build_app_reads_the_memory_backend_from_the_config(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ClickException, match="Unknown memory backend"):
        _build_app_from_config(monkeypatch, tmp_path, "memory: {backend: other}\n")


# ── MCP registry wiring ───────────────────────────────────────────────────
# ZOF_NEUTRAL_MCP_REGISTRY must mount the managed-MCP routes in the container,
# exactly as it does under `zof-neutral server`.


@pytest.mark.parametrize("catalog_kind", ["public", "invalid", "missing_cipher"])
def test_build_app_mounts_mcp_registry_from_env(
    _entrypoint_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalog_kind: str
) -> None:
    from zof_neutral.server import mcp_registry

    monkeypatch.setattr(mcp_registry, "build_secret_cipher", lambda: None)
    auth = "bearer" if catalog_kind == "missing_cipher" else "none"
    registry_file = tmp_path / "mcp-registry.yaml"
    registry_file.write_text(
        "services:\n"
        "  - id: tracker\n"
        "    title: Tracker\n"
        "    url: https://mcp.example.test/mcp\n"
        f"    auth: {auth}\n"
        "    tools: [read_ticket]\n"
    )
    if catalog_kind == "invalid":
        registry_file.write_text("unexpected: true\n")
    monkeypatch.setenv("ZOF_NEUTRAL_MCP_REGISTRY", str(registry_file))

    if catalog_kind == "invalid":
        with pytest.raises(ValidationError) as error:
            _build_app_from_config(monkeypatch, tmp_path, "{}\n")
        assert any(
            entry["loc"] == ("unexpected",) and entry["type"] == "extra_forbidden"
            for entry in error.value.errors()
        )
        return
    if catalog_kind == "missing_cipher":
        with pytest.raises(
            ValueError, match="MCP account connections require the existing KMS or Vault cipher"
        ):
            _build_app_from_config(monkeypatch, tmp_path, "{}\n")
        return

    app = _build_app_from_config(monkeypatch, tmp_path, "{}\n")

    assert list(app.state.mcp_registry.services) == ["tracker"]
    assert "/v1/mcp-registry/services" in {route.path for route in app.routes}
