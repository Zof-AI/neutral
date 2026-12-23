"""OSS Docker entrypoint for the Zof Neutral server.

Mirrors ``deploy/databricks/src/app.py`` (the Databricks Apps entrypoint) but
configured for a plain Postgres database and a local-filesystem
artifact store. Intended to run inside the image built by
``deploy/docker/Dockerfile``.

Execution mode: external runners only. The server accepts runner
WebSocket connections at ``/v1/runner/tunnel`` and never spawns
harness subprocesses on its own. Users run ``zof-neutral run … --server
<url>`` on their own machine; that runner dials in.

Importing this module has **no side effects**: configuration loading,
DB migrations, store construction, and app building all live inside
``build_app()`` / ``run_migrations()`` / ``main()``. Nothing connects
to a database, reads config, or builds the app until ``main()`` runs —
which the ``if __name__ == "__main__":`` block (i.e. the Docker
``CMD ["python", "/app/entrypoint.py"]``) invokes. This keeps the
module importable for testing / tooling without a live database.

Configuration is via environment variables:

  DATABASE_URL          Required. SQLAlchemy URL. Both PaaS-style URLs
                        (``postgresql://<user>:<password>@host:5432/db``,
                        ``postgres://...``) and the explicit psycopg3
                        form (``postgresql+psycopg://...``) are accepted;
                        the prefix is normalized automatically.
  ARTIFACT_DIR          Directory for the local artifact store.
                        Defaults to ``/data/artifacts`` (the volume
                        mount point used by docker-compose).
  HOST, PORT            Bind address. Default ``0.0.0.0:8000``.
"""

from __future__ import annotations

import logging
import os
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from zof_neutral.telemetry.process_logging import configure_container_logging

if TYPE_CHECKING:
    from fastapi import FastAPI

    from zof_neutral.server.managed_hosts import ManagedSandboxDeployment
    from zof_neutral.stores.artifact_store import ArtifactStore
    from zof_neutral.stores.space_store import SpaceStore

configure_container_logging()
logger = logging.getLogger("zof-neutral-docker")

# Defaults live as module-level constants — the Dockerfile and
# docker-compose.yaml both also set these, so the values here just
# document the contract for anyone running entrypoint.py outside the
# image. Source: deploy/docker/Dockerfile (ENV block) and
# deploy/docker/docker-compose.yaml.
_DEFAULT_HOST = "0.0.0.0"
# Pinned to 8000 by design (container/platform convention) — deliberately
# decoupled from the CLI's local-server default (6767 in host/local_server.py).
_DEFAULT_PORT = "8000"
_DEFAULT_ARTIFACT_DIR = "/data/artifacts"


@dataclass(frozen=True)
class _ResolvedConfig:
    """Configuration resolved before migrations and app construction."""

    cfg: dict[str, Any]
    database_url: str
    artifact_dir: Path
    # When set (an ``s3://bucket[/prefix]`` URI), the artifact store is remote
    # (S3/R2) and ``artifact_dir`` is only a local scratch dir (cookie secret,
    # on-disk cache). ``None`` -> the local filesystem store at ``artifact_dir``.
    artifact_store_uri: str | None
    host: str
    port: int


@dataclass(frozen=True)
class _BuiltApp:
    """The FastAPI app plus resolved bind settings.

    ``_resolve_config`` handles config loading, database URL normalization,
    artifact directory setup, auth defaults, and HOST/PORT resolution before
    migrations run. ``main()`` then runs migrations explicitly and calls
    ``build_app`` to construct the app from that resolved config. Returning
    HOST/PORT with the app keeps the handoff to ``uvicorn.run`` explicit
    without requiring a second config-resolution pass.
    """

    app: FastAPI
    host: str
    port: int


def run_migrations(database_url: str) -> None:
    """Initialize or upgrade the schema at ``database_url``.

    The SQLAlchemy stores refuse to start on a stale schema, so this
    runs before any store boots. The central initializer preserves the
    normal Alembic path for existing backends and uses the safe fresh-schema
    bootstrap for CockroachDB.
    """
    from zof_neutral.db.utils import (
        _create_engine,
        _initialize_or_verify_schema,
        normalize_database_url,
    )

    database_url = normalize_database_url(database_url)
    migration_engine = _create_engine(database_url)
    try:
        _initialize_or_verify_schema(migration_engine, database_url)
    finally:
        migration_engine.dispose()


def _resolve_config() -> _ResolvedConfig:
    """Load config and resolve startup settings before migrations run."""

    from zof_neutral.db.utils import normalize_database_url
    from zof_neutral.server.paas_env import detect_base_url, resolve_bind_host
    from zof_neutral.server.server_config import load_server_config

    # ── Configuration ────────────────────────────────────────
    # Non-secret settings come from a YAML config file (default
    # <data_dir>/config.yaml, e.g. /data/config.yaml on the volume, or
    # ZOF_NEUTRAL_CONFIG) — the same experience a laptop gets from
    # `zof-neutral server -c`. Secrets stay in the environment:
    # DATABASE_URL (carries the password) and the cookie / OIDC secrets.
    cfg = load_server_config(strict=True)

    # DATABASE_URL is env-first (compose/PaaS inject it; it's a secret),
    # with `database_uri:` in the config as a fallback for self-managed DBs.
    database_url = os.environ.get("DATABASE_URL") or cfg.get("database_uri")
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is required (env), or set `database_uri:` in the server config. "
            "Accepted forms: "
            "'postgresql+psycopg://user:pw@host:5432/zof-neutral' (explicit psycopg3), "
            "or the 'postgres://' / 'postgresql://' URLs emitted by Railway, Render, etc."
        )
    # Normalize PaaS-style URLs (postgres:// or postgresql://) to the
    # psycopg3 dialect specifier that SQLAlchemy requires.
    database_url = normalize_database_url(database_url)

    # App settings are config-first, env fallback, then the built-in default.
    artifact_dir = Path(
        cfg.get("artifact_location") or os.environ.get("ARTIFACT_DIR") or _DEFAULT_ARTIFACT_DIR
    )
    # resolve_bind_host strips the bracketed IPv6 form some platforms inject
    # ("[::]") and coerces Railway's IPv6 wildcard to IPv4 (its edge is v4-only).
    host = resolve_bind_host(
        cfg.get("host") or os.environ.get("HOST"), os.environ, default=_DEFAULT_HOST
    )
    port = int(cfg.get("port") or os.environ.get("PORT") or _DEFAULT_PORT)
    artifact_dir.mkdir(parents=True, exist_ok=True)

    # Optional remote artifact store (S3 / Cloudflare R2 / MinIO / …). When set,
    # the artifact STORE is remote and durable; artifact_dir stays local for the
    # cookie secret and on-disk cache. Mirrors how DATABASE_URL selects the DB.
    artifact_store_uri = cfg.get("artifact_store_uri") or os.environ.get(
        "ZOF_NEUTRAL_ARTIFACT_URI"
    )
    if artifact_store_uri and not artifact_store_uri.startswith("s3://"):
        raise RuntimeError(
            "ZOF_NEUTRAL_ARTIFACT_URI (or `artifact_store_uri:` in config) must be an "
            f"'s3://bucket[/prefix]' URI, got: {artifact_store_uri!r}"
        )

    logger.info(
        "Config: HOST=%s PORT=%d DB=%s ARTIFACTS=%s",
        host,
        port,
        database_url.split("@", 1)[-1] if "@" in database_url else database_url,
        artifact_store_uri or artifact_dir,
    )

    # Containerized / remote deploys default to authenticated auth.
    # The framework-wide default (a bare local `zof-neutral server`) is
    # single-user header mode with no login, but a Docker / HF / PaaS
    # instance is typically network-exposed, so we opt it into the
    # multi-user login flow here — accounts by default, or OIDC if the
    # operator supplied ZOF_NEUTRAL_OIDC_* config. An operator can still
    # force header/oidc/accounts via ZOF_NEUTRAL_AUTH_PROVIDER, or turn
    # auth off with ZOF_NEUTRAL_AUTH_ENABLED=0.
    os.environ.setdefault("ZOF_NEUTRAL_AUTH_ENABLED", "1")

    # Kill-switch ergonomics: ZOF_NEUTRAL_AUTH_ENABLED=0 means "no login,
    # single-user local container" (the documented local-dev posture).
    # Header mode now fails closed on a missing X-Forwarded-Email,
    # so without this marker a no-auth container would
    # 401 every request — nothing injects the header. Only the implicit
    # kill-switch path gets the marker: an EXPLICIT
    # ZOF_NEUTRAL_AUTH_PROVIDER=header deploy declared a header-injecting
    # proxy and must stay strict.
    from zof_neutral.server.auth import (
        env_var_is_truthy,
        resolve_auth_source,
        warn_if_single_user_exposed,
    )

    # Compose passes ZOF_NEUTRAL_AUTH_PROVIDER as "" when unset
    # ("${VAR:-}"): empty and missing both mean "not explicitly pinned".
    _raw_auth_provider = os.environ.get("ZOF_NEUTRAL_AUTH_PROVIDER")
    _auth_provider_explicit = bool(_raw_auth_provider and _raw_auth_provider.strip())
    if not _auth_provider_explicit and not env_var_is_truthy("ZOF_NEUTRAL_AUTH_ENABLED"):
        os.environ.setdefault("ZOF_NEUTRAL_LOCAL_SINGLE_USER", "1")

    # Accounts mode ergonomics: when the operator hasn't set them, supply the
    # two required vars (cookie secret + base URL) so a 1-click / `docker
    # compose up` deploy works with zero config. Gate on the *resolved*
    # selection so an explicit header/oidc deploy (or AUTH_ENABLED=0)
    # doesn't mint accounts secrets it never reads.
    if resolve_auth_source() == "accounts":
        from zof_neutral.server.accounts_secret import load_or_generate_cookie_secret

        # Empty-check, not setdefault: compose passes these as empty strings
        # ("${VAR:-}"), which setdefault would leave in place — defeating the default.
        if not os.environ.get("ZOF_NEUTRAL_ACCOUNTS_COOKIE_SECRET"):
            os.environ["ZOF_NEUTRAL_ACCOUNTS_COOKIE_SECRET"] = load_or_generate_cookie_secret(
                artifact_dir
            )
        if not os.environ.get("ZOF_NEUTRAL_ACCOUNTS_BASE_URL"):
            # Auto-detect the public URL from the PaaS env (Render / Railway /
            # Fly / HF Spaces) so a 1-click deploy needs zero manual config;
            # falls back to the bind address for local / Docker / EC2.
            os.environ["ZOF_NEUTRAL_ACCOUNTS_BASE_URL"] = detect_base_url(
                os.environ, host=host, port=port
            )

    # Logged, not printed: container stderr is buried in a platform log viewer.
    _exposure = warn_if_single_user_exposed(host)
    if _exposure:
        logger.warning("%s", _exposure)

    return _ResolvedConfig(
        cfg=cfg,
        database_url=database_url,
        artifact_dir=artifact_dir,
        artifact_store_uri=artifact_store_uri,
        host=host,
        port=port,
    )


def _select_artifact_store(resolved_config: _ResolvedConfig) -> ArtifactStore:
    """
    Pick the artifact store implementation from the resolved config.

    An ``s3://bucket[/prefix]`` ``artifact_store_uri`` selects the remote,
    durable :class:`~zof_neutral.stores.artifact_store.s3.S3ArtifactStore` (AWS S3,
    Cloudflare R2, MinIO, …), which survives an ephemeral or multi-replica
    deploy. Otherwise the local-filesystem store at ``artifact_dir`` is used.
    Mirrors how ``DATABASE_URL`` selects the database backend.

    :param resolved_config: The resolved startup configuration.
    :returns: The selected
        :class:`~zof_neutral.stores.artifact_store.ArtifactStore`.
    """
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore

    if resolved_config.artifact_store_uri:
        from zof_neutral.stores.artifact_store.s3 import S3ArtifactStore

        return S3ArtifactStore(resolved_config.artifact_store_uri)
    return LocalArtifactStore(str(resolved_config.artifact_dir))


def _persistent_data_dir(resolved_config: _ResolvedConfig) -> Path | None:
    """The folder that outlives this container, or ``None`` when no local one is known to.

    With a remote artifact store ``artifact_dir`` is only scratch space, so nothing that must
    survive a restart may go there.
    """
    if os.environ.get("ZOF_NEUTRAL_ADMIN_CREDENTIALS_PATH", "").strip():
        from zof_neutral.server.admin_list import resolve_data_dir

        return resolve_data_dir()
    return None if resolved_config.artifact_store_uri else resolved_config.artifact_dir


def _default_local_key_file(host: str, data_dir: Path | None) -> None:
    """Give the ``local`` credential cipher a key file that a restart keeps."""
    from zof_neutral.stores.credential_store.local_cipher import (
        CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR,
        apply_local_cipher_default,
    )
    from zof_neutral.stores.credential_store.secret_cipher import CREDENTIAL_CIPHER_ENV_VAR

    if data_dir is not None:
        apply_local_cipher_default(host, data_dir)
        return
    selected = os.environ.get(CREDENTIAL_CIPHER_ENV_VAR, "").strip().lower()
    if selected == "local" and not os.environ.get(CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR, "").strip():
        raise RuntimeError(
            f"{CREDENTIAL_CIPHER_ENV_VAR}=local needs {CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR}: this "
            "server keeps its artifacts in S3, so it has no local folder known to survive a "
            "restart. Set it to a path on a persistent volume."
        )


def _space_store(cfg: dict[str, Any], data_dir: Path | None) -> SpaceStore | None:
    """Spaces on this server's volume, or ``None`` with nowhere lasting to keep them."""
    from zof_neutral.cli import _space_location
    from zof_neutral.server.feature_flags import Feature, resolve_feature_flags
    from zof_neutral.server.server_config import resolve_config_path
    from zof_neutral.stores.space_store.local import LocalSpaceStore

    location = cfg.get("space_location") or (str(data_dir / "spaces") if data_dir else None)
    enabled = resolve_feature_flags().enabled(Feature.SPACES)
    if location is None:
        if enabled:
            logger.error("Spaces are off: set space_location to a folder on a persistent volume.")
        return None
    config_path = resolve_config_path()
    resolved = _space_location(
        {**cfg, "space_location": location}, str(config_path) if config_path else None
    )
    return LocalSpaceStore(resolved, maintain=enabled)


def _resolve_execution_timeout(cfg: dict[str, Any]) -> int:
    """Return the configured execution limit or the RuntimeCaps default."""
    return int(cfg.get("execution_timeout") or 7200)


def log_capabilities(
    sandbox_config: ManagedSandboxDeployment | None,
    github_config: object | None,
    github_store: object | None,
) -> None:
    """
    Log the same flags ``/v1/info`` exposes, so a missing ``sandbox:``
    block or GitHub App env shows up in pod logs without curling.

    Reads ``sandbox_config.default.provider``, not ``.provider``:
    :class:`ManagedSandboxDeployment` wraps one config PER PROVIDER and has
    no ``provider`` of its own, so the bare attribute raises
    ``AttributeError`` and kills the server at boot. Split out of
    :func:`build_app` so the expression is reachable from a test without
    standing up a database.

    :param sandbox_config: The resolved sandbox deployment, or ``None``.
    :param github_config: The GitHub App config, or ``None``.
    :param github_store: The GitHub connection store, or ``None``.
    """
    managed = sandbox_config is not None and sandbox_config.managed_launch_supported
    logger.info(
        "Capabilities: managed_sandboxes=%s provider=%s github_app=%s",
        managed,
        sandbox_config.default.provider if managed and sandbox_config else None,
        github_config is not None and github_store is not None,
    )


def build_app(resolved_config: _ResolvedConfig | None = None) -> _BuiltApp:
    """Resolve config if needed, wire the stores, and build the app.

    This function intentionally does not run migrations; ``main()`` runs
    them explicitly after config resolution and before store construction.
    """
    from zof_neutral.server.app import create_app
    from zof_neutral.server.server_config import config_str_list

    if resolved_config is None:
        resolved_config = _resolve_config()

    cfg = resolved_config.cfg
    database_url = resolved_config.database_url
    artifact_dir = resolved_config.artifact_dir

    # ── Stores ───────────────────────────────────────────────

    from zof_neutral.runtime import init as init_runtime
    from zof_neutral.runtime import telemetry
    from zof_neutral.runtime.agent_cache import AgentCache
    from zof_neutral.runtime.caps import RuntimeCaps
    from zof_neutral.server.managed_hosts import parse_sandbox_config
    from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from zof_neutral.stores.comment_store.sqlalchemy_store import (
        SqlAlchemyCommentStore,
    )
    from zof_neutral.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.host_store import HostStore
    from zof_neutral.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
    from zof_neutral.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )
    from zof_neutral.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
    from zof_neutral.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore
    from zof_neutral.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
    from zof_neutral.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from zof_neutral.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    telemetry.init()

    agent_store = SqlAlchemyAgentStore(database_url)
    file_store = SqlAlchemyFileStore(database_url)
    conversation_store = SqlAlchemyConversationStore(database_url)
    comment_store = SqlAlchemyCommentStore(database_url)
    permission_store = SqlAlchemyPermissionStore(database_url)
    host_store = HostStore(database_url)
    policy_store = SqlAlchemyPolicyStore(database_url)
    scheduled_task_store = SqlAlchemyScheduledTaskStore(database_url)
    project_store = SqlAlchemyProjectStore(database_url)
    inbox_item_store = SqlAlchemyInboxItemStore(database_url)
    proactive_agent_settings_store = ProactiveAgentSettingsStore(database_url)
    # Fail startup loud on a malformed `sandbox:` section (an operator
    # typo should not surface as a runtime 502 on the first managed
    # session); the startup catch-all below logs it.
    sandbox_config = parse_sandbox_config(cfg.get("sandbox"))
    artifact_store = _select_artifact_store(resolved_config)

    agent_cache = AgentCache(
        artifact_store=artifact_store,
        cache_dir=artifact_dir / ".cache",
    )

    from zof_neutral.spec import parse_default_policies, parse_server_llm

    server_llm = parse_server_llm(cfg.get("llm"))

    # Same routing wiring as `zof-neutral server`: the external router and the
    # built-in judge are built as a pair, not as alternatives.
    from zof_neutral.cli import (
        _build_routing_backends,
        _create_memory_store,
        _parse_native_hook_allow_cache_seconds,
        _shared_preferences_authority,
        parse_routing_settings,
    )

    memory_store = _create_memory_store(None, database_url, cfg.get("memory"))
    authority_id = _shared_preferences_authority(cfg)
    preference_store = (
        SqlAlchemyPreferenceStore(database_url, authority_id=authority_id)
        if authority_id is not None
        else None
    )

    routing_settings = parse_routing_settings(cfg.get("routing"))
    routing_backends = _build_routing_backends(cfg, server_llm, routing_settings)

    caps = RuntimeCaps(
        execution_timeout=_resolve_execution_timeout(cfg),
        default_policies=parse_default_policies(cfg.get("policies")),
        llm=server_llm,
        routing_client=routing_backends.any(),
        routing_backends=routing_backends,
        routing_settings=routing_settings,
        native_hook_allow_cache_seconds=_parse_native_hook_allow_cache_seconds(
            cfg.get("native_hook_allow_cache_seconds")
        ),
    )

    init_runtime(
        agent_cache=agent_cache,
        caps=caps,
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        comment_store=comment_store,
        policy_store=policy_store,
    )

    # Build the auth provider from the live env (header/oidc/accounts).
    # Accounts mode also needs an AccountStore explicitly wired — the
    # entrypoint constructs it here rather than letting create_app do
    # so internally, so this same code path can opt out by passing
    # None for non-accounts deploys (matching the structural
    # contract used on the hosted product).
    from zof_neutral.server.auth import UnifiedAuthProvider as _UAP
    from zof_neutral.server.auth import create_server_auth_provider

    auth_provider = create_server_auth_provider()
    account_store = None
    if isinstance(auth_provider, _UAP) and auth_provider._source == "accounts":
        from zof_neutral.server.accounts_store import SqlAlchemyAccountStore

        account_store = SqlAlchemyAccountStore(database_url)

    # GitHub App: same env-driven wiring as `zof-neutral server`
    # (zof_neutral/cli.py). Without these kwargs the Docker image silently
    # leaves Connect GitHub disabled even when the ZOF_NEUTRAL_GITHUB_APP_*
    # env vars are set.
    from zof_neutral.server.github_app import GitHubAppConfig

    data_dir = _persistent_data_dir(resolved_config)
    # Before anything below reads the cipher.
    _default_local_key_file(resolved_config.host, data_dir)

    github_config = GitHubAppConfig.from_env()
    github_store = None
    if github_config is not None:
        from zof_neutral.stores.credential_store import build_secret_cipher

        cipher = build_secret_cipher()
        if cipher is None:
            logger.error(
                "GitHub App is configured but disabled: set ZOF_NEUTRAL_CREDENTIAL_ENC_KEY "
                "(the credential store's encryption key) to enable it."
            )
        else:
            from zof_neutral.connections.github import GithubConnectionStore

            github_store = GithubConnectionStore(database_url, cipher)

    from zof_neutral.server.databricks_app import DatabricksConfig

    databricks_config = DatabricksConfig.from_env()
    databricks_store = None
    if databricks_config is not None:
        from zof_neutral.stores.credential_store import build_secret_cipher

        dbx_cipher = build_secret_cipher()
        if dbx_cipher is None:
            logger.error(
                "Databricks Connect is configured but disabled: set the credential "
                "store's KMS key (ZOF_NEUTRAL_CREDENTIAL_KMS_KEY_ID) to enable it."
            )
        else:
            from zof_neutral.connections.databricks import DatabricksConnectionStore

            databricks_store = DatabricksConnectionStore(database_url, dbx_cipher)

    from zof_neutral.server import zof_instance_credential
    from zof_neutral.server.claude_key import build_claude_key_store
    from zof_neutral.server.mcp_registry import build_mcp_registry_from_env
    from zof_neutral.server.zof_console_connection import build_zof_console_connection

    mcp_registry = build_mcp_registry_from_env(database_url)
    zof_instance_credential.configure(
        zof_instance_credential.build_instance_credential_store(database_url)
    )

    app = create_app(
        host_session_recovery=True,
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        comment_store=comment_store,
        permission_store=permission_store,
        policy_store=policy_store,
        host_store=host_store,
        scheduled_task_store=scheduled_task_store,
        project_store=project_store,
        memory_store=memory_store,
        inbox_item_store=inbox_item_store,
        proactive_agent_settings_store=proactive_agent_settings_store,
        preference_store=preference_store,
        space_store=_space_store(cfg, data_dir),
        claude_key_store=build_claude_key_store(database_url),
        auth_provider=auth_provider,
        account_store=account_store,
        policy_modules=cfg.get("policy_modules"),
        debug_router_modules=config_str_list(cfg.get("debug_router_modules")),
        # Non-secret auth settings from the config file (admins are the
        # canonical, declarative roster; allowed_domains gates OIDC). Both
        # union with their runtime-editable files under <data_dir>.
        admins=config_str_list(cfg.get("admins")),
        allowed_domains=config_str_list(cfg.get("allowed_domains")),
        sandbox_config=sandbox_config,
        server_config=cfg,
        github_config=github_config,
        github_store=github_store,
        mcp_registry=mcp_registry,
        zof_console_connection=build_zof_console_connection(database_url),
        databricks_config=databricks_config,
        databricks_store=databricks_store,
    )

    log_capabilities(sandbox_config, github_config, github_store)

    return _BuiltApp(app=app, host=resolved_config.host, port=resolved_config.port)


def main() -> None:
    """Boot the server: build the app and hand it to uvicorn.

    Wraps the whole boot in the startup catch-all so any failure
    (config, migrations, store wiring) lands in the container logs and
    the process holds open briefly for log capture before exiting
    non-zero — the orchestrator then restarts us.
    """
    try:
        # Move the Control Plane bearers out of os.environ before anything can start a child
        # process that would inherit them.
        from zof_neutral.server import zof_instance_credential

        zof_instance_credential.take_env_credentials()

        resolved_config = _resolve_config()

        # ── Migrations ───────────────────────────────────────────
        # Alembic upgrade runs before the stores boot — the SQLAlchemy
        # stores refuse to start on a stale schema.
        run_migrations(resolved_config.database_url)
        # Migrating replaces the log handlers, and with them the redaction.
        configure_container_logging()

        resolved = build_app(resolved_config)

        import uvicorn

        from zof_neutral.cli import _server_uvicorn_log_config
        from zof_neutral.server.graceful_shutdown import SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S, serve
        from zof_neutral.util.tunnel_limits import uvicorn_tunnel_kwargs

        logger.info("Starting zof-neutral server on %s:%d", resolved.host, resolved.port)
        config = uvicorn.Config(
            resolved.app,
            host=resolved.host,
            port=resolved.port,
            # Its access line leaves out a callback's one-time code and state.
            log_config=_server_uvicorn_log_config(),
            # This image serves external runners only, so every session rides a
            # tunnel: without the keepalive budget uvicorn's 20 s default closes
            # a busy-but-healthy one with 1011 after a client-path stall.
            **uvicorn_tunnel_kwargs(),
            # Bound the graceful wait and drain SSE streams so a held session
            # stream can't keep the container alive until the orchestrator
            # SIGKILLs it. Matches `zof-neutral server`.
            timeout_graceful_shutdown=SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S,
        )
        serve(config)
    except Exception:  # noqa: BLE001 — startup catch-all so failures land in logs
        logger.error("FATAL: zof-neutral server failed to start:\n%s", traceback.format_exc())
        # Keep the process alive briefly so the container log capture has time
        # to flush before the orchestrator restarts us.
        import time  # deferred — keeps module inert

        time.sleep(30)
        sys.exit(1)


if __name__ == "__main__":
    main()
