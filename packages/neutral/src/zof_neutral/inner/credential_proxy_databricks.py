"""Databricks CLI profiles as one plug-in of the generic credential proxy."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.inner.credential_proxy import (
    SYNTHETIC_CREDENTIAL_PREFIX,
    CredentialProxyRuntime,
    CredentialRewriteRule,
    MaterializedFile,
)
from zof_neutral.inner.datamodel import CredentialProxySpec, DatabricksProxySpec

# Default seconds between re-authentications for a Databricks profile. The
# OAuth token lives ~1h and the SDK refreshes it in-memory near expiry, so a
# short throttle keeps per-request overhead negligible while still picking up
# a refreshed token well before it expires.
_DATABRICKS_REFRESH_INTERVAL_SECONDS = 60.0


class DatabricksProfileTokenProvider:
    """Refreshing bearer-token source for one ``~/.databrickscfg`` profile.

    Resolves a Databricks workspace profile via the ``databricks`` SDK in
    the (trusted) parent. The workspace URL / host are read once from the
    profile at construction; the bearer token is minted lazily on first
    use and re-minted via ``Config.authenticate()`` at most once per
    :attr:`_refresh_interval` so a long agent session survives OAuth
    access-token expiry (the SDK caches in-memory and only re-shells the
    CLI near expiry). Thread-safe: the egress proxy resolves from its own
    event-loop thread.

    The real token never leaves the parent — only a synthetic placeholder
    is written into the sandbox ``.databrickscfg``.
    """

    def __init__(
        self,
        profile: str,
        *,
        refresh_interval: float = _DATABRICKS_REFRESH_INTERVAL_SECONDS,
        config_factory: Callable[[str], object] | None = None,
        authenticate: Callable[[object], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Build a provider for *profile*, resolving its workspace host now.

        :param profile: The ``~/.databrickscfg`` profile (section) name.
        :param refresh_interval: Minimum seconds between re-authentications.
        :param config_factory: Test seam returning an object exposing a
            ``host`` attribute for *profile* (defaults to the SDK ``Config``).
        :param authenticate: Test seam minting a bearer from the config
            object (defaults to ``Config.authenticate()`` unpacking).
        :param clock: Monotonic clock, injectable for tests.
        :raises ZofNeutralError: If the SDK is unavailable or the profile has
            no ``host``.
        """
        self.profile = profile
        self._refresh_interval = refresh_interval
        self._authenticate = authenticate or _databricks_authenticate
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._next_refresh = 0.0

        factory = config_factory or _databricks_config
        self._config = factory(profile)
        host = getattr(self._config, "host", None)
        if not host or not str(host).strip():
            raise ZofNeutralError(
                f"Databricks profile {profile!r} has no 'host'; add it to "
                "~/.databrickscfg (e.g. `databricks auth login --profile "
                f"{profile}`).",
                code=ErrorCode.INVALID_INPUT,
            )
        self.workspace_url = str(host).strip().rstrip("/")
        hostname = urlsplit(self.workspace_url).hostname
        if not hostname:
            raise ZofNeutralError(
                f"Databricks profile {profile!r} host {self.workspace_url!r} is not a valid URL.",
                code=ErrorCode.INVALID_INPUT,
            )
        self.hostname = hostname.lower()
        # Unified hosts front many workspaces under one hostname; the profile's
        # recorded workspace id is the selector their APIs route by.
        self.workspace_id = str(getattr(self._config, "workspace_id", "") or "").strip() or None

    def resolve(self) -> str:
        """
        Return the current bearer token, re-minting past the throttle window.

        :returns: A live workspace bearer token.
        :raises ZofNeutralError: If authentication fails.
        """
        with self._lock:
            now = self._clock()
            if self._token is not None and now < self._next_refresh:
                return self._token
            token = self._authenticate(self._config)
            if not token:
                raise ZofNeutralError(
                    f"Databricks profile {self.profile!r} produced an empty token.",
                    code=ErrorCode.INVALID_INPUT,
                )
            self._token = token
            self._next_refresh = now + self._refresh_interval
            return token


def _databricks_config(profile: str) -> object:
    """
    Build a ``databricks.sdk.config.Config`` for *profile* (SDK required).

    :param profile: The ``~/.databrickscfg`` profile name.
    :returns: A configured SDK ``Config`` instance.
    :raises ZofNeutralError: If the ``databricks`` extra is not installed or
        the profile cannot be loaded.
    """
    try:
        from databricks.sdk.config import Config
    except ImportError as exc:
        raise ZofNeutralError(
            "os_env.sandbox.credential_proxy type 'databricks_cli' requires the "
            "Databricks SDK. Install the 'databricks' extra (e.g. "
            "`pip install zof-neutral[databricks]`).",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    try:
        return Config(profile=profile)
    except Exception as exc:
        raise ZofNeutralError(
            f"Failed to load Databricks profile {profile!r}: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _databricks_authenticate(config: object) -> str:
    """
    Mint a fresh bearer from an SDK ``Config`` via ``authenticate()``.

    :param config: An SDK ``Config`` instance.
    :returns: The bearer token (``Authorization`` value minus ``Bearer ``).
    :raises ZofNeutralError: If authentication fails or returns a non-Bearer
        scheme.
    """
    try:
        headers = config.authenticate()  # type: ignore[attr-defined]
    except Exception as exc:
        raise ZofNeutralError(
            f"Databricks authentication failed: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    auth = (headers or {}).get("Authorization", "")
    if not isinstance(auth, str) or not auth.startswith("Bearer "):
        raise ZofNeutralError(
            "Databricks authentication returned a non-Bearer scheme; only "
            "Bearer tokens (PAT / OAuth) are supported by the credential proxy.",
            code=ErrorCode.INVALID_INPUT,
        )
    return auth.removeprefix("Bearer ").strip()


def _prepare_databricks_runtime(
    spec: DatabricksProxySpec,
    runtime: CredentialProxyRuntime,
    *,
    provider_factory: Callable[[str], DatabricksProfileTokenProvider] | None = None,
) -> None:
    """
    Resolve Databricks profiles into rewrite rules + a placeholder cfg.

    For each profile the parent resolves the workspace host, mints one
    ``oa_cred_*`` placeholder, and adds a refreshing bearer rewrite rule
    bound to that host. A ``.databrickscfg`` naming every profile with its
    placeholder token is materialized into the sandbox. Reaching the
    workspace still requires the operator to list its host in
    ``egress_rules`` — the same as every other credential-proxy type.

    :param spec: The parsed Databricks proxy policy.
    :param runtime: The runtime being assembled (mutated in place).
    :param provider_factory: Test seam building a provider per profile.
    :raises ZofNeutralError: If a profile can't be resolved or two profiles
        resolve to the same workspace host (they'd collide in the proxy's
        host-keyed rewrite table).
    """
    factory = provider_factory or DatabricksProfileTokenProvider
    sections: list[str] = []
    seen_hosts: dict[str, str] = {}
    for binding in spec.profiles:
        provider = factory(binding.profile)
        host = provider.hostname
        if host in seen_hosts:
            raise ZofNeutralError(
                f"Databricks profiles {seen_hosts[host]!r} and "
                f"{binding.profile!r} both resolve to workspace host {host!r}; "
                "the credential proxy binds one credential per host. Proxy only "
                "one profile per workspace.",
                code=ErrorCode.INVALID_INPUT,
            )
        seen_hosts[host] = binding.profile
        synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}{secrets.token_urlsafe(24)}"
        runtime.rewrites.append(
            CredentialRewriteRule(
                host=host,
                scheme="bearer",
                secret_provider=provider.resolve,
                synthetic=synthetic,
            )
        )
        sections.append(
            f"[{binding.profile}]\nhost = {provider.workspace_url}\ntoken = {synthetic}\n"
        )
    runtime.sandbox_files.append(
        MaterializedFile(
            name="databrickscfg",
            content="\n".join(sections),
            mode=0o600,
            env_var=spec.config_env,
        )
    )
    if spec.default is not None:
        runtime.helper_env_updates["DATABRICKS_CONFIG_PROFILE"] = spec.default


class DatabricksCliPlugin:
    """Adds the ``databricks_cli`` bindings when the spec names profiles."""

    def prepare(self, spec: CredentialProxySpec, runtime: CredentialProxyRuntime) -> None:
        if spec.databricks is not None:
            _prepare_databricks_runtime(spec.databricks, runtime)


__all__ = ["DatabricksCliPlugin", "DatabricksProfileTokenProvider"]
