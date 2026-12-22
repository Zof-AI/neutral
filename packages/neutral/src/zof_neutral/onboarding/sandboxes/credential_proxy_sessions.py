"""One credential proxy per sandbox, run in the server; the box gets its URL and token only."""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import logging
import re
import socket
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

from zof_neutral.inner.git_token_sources import (
    GitTokenSource,
    GitWriteTokens,
    repository_upstream,
)
from zof_neutral.inner.git_write_window import GitWriteGate
from zof_neutral.inner.local_credential_proxy import (
    LocalCredentialProxy,
    RoutedProxy,
    SharedCredentialProxy,
    Upstream,
    UpstreamAuth,
)
from zof_neutral.onboarding.sandboxes.types import SandboxConfigError

if TYPE_CHECKING:
    from zof_neutral.onboarding.provider_config import ProviderEntry

_logger = logging.getLogger(__name__)

REASON_CREDENTIAL_PROXY_UNAVAILABLE: Final = "credential_proxy_unavailable"
# Providers whose boxes reach GitHub only through the proxy; the host credential route
# never hands their hosts the owner's token.
PROXIED_SANDBOX_PROVIDERS: Final = frozenset({"docker", "kubernetes"})
# Docker Desktop forwards this name to the host's loopback, where the proxy listens.
DOCKER_DESKTOP_HOST: Final = "host.docker.internal"
_GITHUB_HTTPS: Final = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?\Z"
)


class CredentialProxyUnavailableError(SandboxConfigError):
    """A launch that would need a credential the proxy cannot get safely; nothing is started."""

    reason = REASON_CREDENTIAL_PROXY_UNAVAILABLE

    def __init__(self, message: str) -> None:
        super().__init__(f"{message} (reason: {REASON_CREDENTIAL_PROXY_UNAVAILABLE})")


@dataclass(frozen=True)
class ProxyPlacement:
    """Where the proxy listens, and the address the sandbox's gateway relays to."""

    bind_host: str
    relay_host: str


def proxy_placement(
    *, server_container: str | None, docker_desktop: bool, bridge_gateways: Sequence[str]
) -> ProxyPlacement:
    """Listen only where the gateway can reach; the per-session token is the second lock."""
    if server_container is not None:
        return ProxyPlacement("0.0.0.0", server_container)
    if docker_desktop:
        return ProxyPlacement("127.0.0.1", DOCKER_DESKTOP_HOST)
    for gateway in bridge_gateways:
        if ipaddress.ip_address(gateway).version == 4:
            return ProxyPlacement(gateway, gateway)
    raise ValueError("no bridge address to serve the credential proxy on")


def github_repository(url: str) -> str | None:
    """``owner/name`` for a GitHub HTTPS clone URL; other URLs get no proxy route."""
    match = _GITHUB_HTTPS.fullmatch(url)
    if match is None or match.group(1).rsplit("/", 1)[1] in (".", ".."):
        return None
    return match.group(1)


def git_proxy_config(
    proxy_url: str, session_token: str, routes: Iterable[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Global git settings: each repo URL is rewritten to its proxy route, which gets the token."""
    base = proxy_url.rstrip("/")
    config: list[tuple[str, str]] = []
    for upstream, repository in routes:
        # The longest insteadOf prefix wins, so the .git form is rewritten whole.
        for original in (
            f"https://github.com/{repository}.git",
            f"https://github.com/{repository}",
        ):
            config.append((f"url.{base}/{upstream}.insteadOf", original))
    config.append((f"http.{base}/.extraHeader", f"Authorization: Bearer {session_token}"))
    return config


def repository_upstreams(
    repositories: Sequence[str], source: GitTokenSource, *, sandbox_id: str = ""
) -> list[tuple[str, Upstream]]:
    """One upstream per distinct repo, named ``repo-N``; nothing else is reachable.

    Each is read-only, with a push gate that only the server opens, for one Land at a time.
    """
    unique = list(dict.fromkeys(repo.lower() for repo in repositories))
    names = {repo: f"repo-{index}" for index, repo in enumerate(unique, start=1)}
    first: dict[str, str] = {}
    for repo in repositories:
        first.setdefault(repo.lower(), repo)
    writer = source if isinstance(source, GitWriteTokens) else None
    return [
        (
            repository,
            repository_upstream(
                names[key],
                repository,
                source,
                gate=None
                if writer is None
                else GitWriteGate(repository, writer, sandbox_id=sandbox_id),
            ),
        )
        for key, repository in first.items()
    ]


# Families whose key the proxy can attach; any other keyed family refuses the launch.
_MODEL_AUTH: Final[dict[str, UpstreamAuth]] = {"openai": "bearer", "anthropic": "x-api-key"}


@dataclass(frozen=True)
class ModelRoute:
    provider: str
    family: str
    upstream: Upstream
    # The family's base_url as configured, so a config for another endpoint never reuses it.
    configured_base_url: object = None
    # Served by this server's model relay rather than a key.
    relay: bool = False
    # The session owner's own Claude key, added to the box's config rather than taken from it.
    own: bool = False


def _has_key(family_raw: object) -> bool:
    return isinstance(family_raw, dict) and bool(
        family_raw.get("api_key") or family_raw.get("api_key_ref")
    )


def _is_relay(provider_raw: dict[str, object]) -> bool:
    # The repo's YAML loader keeps booleans as strings, so accept both spellings.
    return provider_raw.get("relay") in (True, "true")


# Relay providers speak only the OpenAI routes the relay serves.
_RELAY_FAMILIES: Final = frozenset({"openai"})

# Builds the proxy upstream for a relay provider: (upstream name, provider name) -> upstream.
RelayUpstreamFactory = Callable[[str, str], Upstream]


def model_routes(
    host_config: dict[str, object] | None, relay: RelayUpstreamFactory | None = None
) -> list[ModelRoute]:
    """A proxy upstream for every keyed or relay model family in the box config.

    The key, or the relay's token, stays here. *relay* builds a relay provider's upstream;
    without one (no relay on this server) a relay provider refuses the launch.

    :raises ValueError: For a keyed family the proxy cannot carry, a relay provider with no
        relay, or a config that fails to parse, so the launch is refused.
    """
    # Imported lazily: provider config pulls in most of onboarding.
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.onboarding.provider_config import _parse_provider

    providers = (host_config or {}).get("providers")
    if not isinstance(providers, dict):
        return []
    routes: list[ModelRoute] = []
    for name in sorted(providers):
        raw = providers[name]
        if not isinstance(raw, dict):
            continue
        try:
            entry = _parse_provider(name, raw)
        except ZofNeutralError as exc:
            raise ValueError(str(exc)) from None
        if entry.relay:
            for family_name in sorted(entry.families):
                if family_name not in _RELAY_FAMILIES:
                    raise ValueError(
                        f"providers.{name}.{family_name} is a relay family the model relay "
                        "cannot serve"
                    )
                if relay is None:
                    raise ValueError(
                        f"providers.{name} uses the model relay, which is not set in this "
                        "server's own config (model_relay)"
                    )
                upstream = relay(f"model-{len(routes) + 1}", name)
                routes.append(ModelRoute(name, family_name, upstream, None, relay=True))
            continue
        for family_name in sorted(entry.families):
            family_raw = raw.get(family_name)
            if not _has_key(family_raw):
                continue  # auth_command families keep no key in the config
            assert isinstance(family_raw, dict)
            auth = _MODEL_AUTH.get(family_name)
            if auth is None:
                raise ValueError(
                    f"providers.{name}.{family_name} has a key the credential proxy cannot carry"
                )
            try:
                family = entry.family(family_name)
            except ZofNeutralError as exc:
                raise ValueError(str(exc)) from None
            assert family is not None

            def secret(entry: ProviderEntry = entry, family_name: str = family_name) -> str:
                # Resolved per request on the server, so a rotated key applies at once.
                resolved = entry.family(family_name)
                return resolved.api_key or "" if resolved is not None else ""

            upstream = Upstream(
                name=f"model-{len(routes) + 1}",
                base_url=family.base_url,
                auth=auth,
                secret=secret,
            )
            routes.append(ModelRoute(name, family_name, upstream, family_raw.get("base_url")))
    return routes


# The provider the box's Claude Code is bound to when its owner connected their own key.
OWN_CLAUDE_PROVIDER: Final = "neutral-own-claude"
OWN_CLAUDE_UPSTREAM: Final = "claude-own"
OWN_CLAUDE_BASE_URL: Final = "https://api.anthropic.com"
_CLAUDE_HARNESSES: Final = ("claude-native", "claude-sdk")
# Model calls only: the owner's key opens nothing else on the Anthropic API.
_OWN_CLAUDE_PATH: Final = re.compile(
    r"v1/(messages|messages/count_tokens|models|models/[A-Za-z0-9._:-]+)\Z"
)

# Where the proxy gets the session owner's own Claude key; awaited per request.
ClaudeKeySource = Callable[[], Awaitable["str | None"]]
# How long the proxy reuses a key read, so removing it or the admin switch applies within this.
CLAUDE_KEY_CACHE_S: Final = 60.0
_monotonic = time.monotonic


class CachedClaudeKey:
    """A :data:`ClaudeKeySource` that reads the store off the proxy's loop, at most once a minute.

    Hits and misses are both kept for :data:`CLAUDE_KEY_CACHE_S`; a failed read is not kept.
    """

    def __init__(self, read: Callable[[], str | None], first: str | None) -> None:
        self._read = read
        self._key = first
        self._fresh_until = _monotonic() + CLAUDE_KEY_CACHE_S
        self._lock: asyncio.Lock | None = None

    async def __call__(self) -> str | None:
        if _monotonic() < self._fresh_until:
            return self._key
        # Made here, not at launch, so it belongs to the proxy's own event loop.
        self._lock = self._lock or asyncio.Lock()
        async with self._lock:
            if _monotonic() >= self._fresh_until:
                self._key = await asyncio.to_thread(self._read)
                self._fresh_until = _monotonic() + CLAUDE_KEY_CACHE_S
            return self._key


def _own_claude_permits(method: str, path: str, _query: str) -> bool:
    if _OWN_CLAUDE_PATH.fullmatch(path) is None:
        return False
    return method == ("GET" if path.startswith("v1/models") else "POST")


def own_claude_route(source: ClaudeKeySource, base_url: str | None = None) -> ModelRoute:
    """A route to the Anthropic API that carries the owner's key; the box never holds it."""

    async def secret() -> str:
        key = await source()
        if not key:
            # Removed or switched off since launch: the proxy refuses instead of sending none.
            raise LookupError("no Claude key")
        return key

    upstream = Upstream(
        name=OWN_CLAUDE_UPSTREAM,
        base_url=base_url or OWN_CLAUDE_BASE_URL,
        auth="anthropic",
        secret=secret,
        permits=_own_claude_permits,
    )
    return ModelRoute(OWN_CLAUDE_PROVIDER, "anthropic", upstream, own=True)


def with_own_claude(
    config: dict[str, object], base_url: str, credential: tuple[str, str]
) -> dict[str, object]:
    """*config* with Claude Code bound to the owner's own-key route; other harnesses unchanged.

    *credential* is the family field that carries the proxy session token, such as
    ``("api_key", token)``; never the owner's key.
    """
    from zof_neutral.models.inference_config import normalize_inference_harness

    result = copy.deepcopy(config)
    raw_providers = result.get("providers")
    providers = dict(raw_providers) if isinstance(raw_providers, dict) else {}
    field_name, value = credential
    providers[OWN_CLAUDE_PROVIDER] = {
        "kind": "key",
        "anthropic": {"base_url": base_url, field_name: value},
    }
    result["providers"] = providers
    inference = result.get("inference")
    harnesses = inference.get("harnesses") if isinstance(inference, dict) else None
    kept: dict[object, object] = {
        name: binding
        for name, binding in (harnesses if isinstance(harnesses, dict) else {}).items()
        if not isinstance(name, str) or normalize_inference_harness(name) not in _CLAUDE_HARNESSES
    }
    for harness in _CLAUDE_HARNESSES:
        kept[harness] = {"provider": OWN_CLAUDE_PROVIDER}
    result["inference"] = {"harnesses": kept}
    return result


def proxied_host_config(
    host_config: dict[str, object],
    proxy_url: str,
    session_token: str,
    routes: Sequence[ModelRoute],
) -> dict[str, object]:
    """The box's config: each keyed family points at its proxy route with the session token."""
    config = copy.deepcopy(host_config)
    for route in routes:
        if route.own:
            config = with_own_claude(
                config,
                f"{proxy_url.rstrip('/')}/{route.upstream.name}",
                ("api_key", session_token),
            )
    routes = [route for route in routes if not route.own]
    if not routes:
        return config
    providers = config["providers"]
    assert isinstance(providers, dict)
    for route in routes:
        if route.relay:
            # In the box it is a plain endpoint; only the proxy knows it is the relay.
            providers[route.provider].pop("relay", None)
        family = providers[route.provider][route.family]
        family.pop("api_key_ref", None)
        family["base_url"] = f"{proxy_url.rstrip('/')}/{route.upstream.name}"
        family["api_key"] = session_token
    return config


@dataclass(frozen=True)
class BoxModels:
    """How one box reaches its models: the proxy URL it sees, its token and the routes."""

    proxy_url: str
    session_token: str = field(repr=False)
    routes: tuple[ModelRoute, ...] = ()


def proxied_runtime_config(
    runtime_config: dict[str, object], models: BoxModels
) -> dict[str, object]:
    """A session's saved inference config as its box must see it: every key through the proxy.

    :raises CredentialProxyUnavailableError: For a keyed family the box has no route for, so
        the launch is refused instead of sending a key reference the box cannot resolve.
    """
    providers = runtime_config.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    table = {(route.provider, route.family): route for route in models.routes if not route.own}
    # The owner's own Claude route is added to every config the box gets, saved or not.
    used: list[ModelRoute] = [route for route in models.routes if route.own]
    for name in sorted(providers):
        raw = providers[name]
        if not isinstance(raw, dict):
            continue
        if name == OWN_CLAUDE_PROVIDER:
            continue  # always replaced by this box's own route
        relay = _is_relay(raw)
        for family_name in sorted(raw):
            family_raw = raw[family_name]
            if not (_has_key(family_raw) or (relay and isinstance(family_raw, dict))):
                continue
            assert isinstance(family_raw, dict)
            route = table.get((name, family_name))
            if (
                route is None
                or route.relay != relay
                or route.configured_base_url != family_raw.get("base_url")
            ):
                raise CredentialProxyUnavailableError(
                    f"this session's model providers.{name}.{family_name} is not one its "
                    "sandbox was started with, so its key cannot go through the sandbox's "
                    "credential proxy; start a new session"
                )
            used.append(route)
    if not used:
        return copy.deepcopy(runtime_config)
    return proxied_host_config(runtime_config, models.proxy_url, models.session_token, used)


class _BoxProxy(Protocol):
    @property
    def session_token(self) -> str: ...

    def stop(self) -> None: ...


class SandboxCredentialProxies:
    """The live proxies of this server process, keyed by sandbox id.

    Process-wide, because launchers are built per launch and per maintenance run.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proxies: dict[str, _BoxProxy] = {}
        self._instances: dict[str, str] = {}
        self._hosts: dict[str, str] = {}
        self._models: dict[str, BoxModels] = {}
        self._cleanups: dict[str, list[Callable[[], None]]] = {}
        self._gates: dict[str, dict[str, GitWriteGate]] = {}
        # host id -> sandbox id, for boxes started with no way for Claude Code to sign in.
        self._claude_missing: dict[str, str] = {}

    def start(
        self,
        sandbox_id: str,
        upstreams: Sequence[Upstream],
        *,
        bind_host: str,
        instance: str = "",
        host_id: str | None = None,
        on_stop: Sequence[Callable[[], None]] = (),
    ) -> LocalCredentialProxy:
        """Start a proxy on an ephemeral port; raises rather than leave a sandbox without one."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind_host, 0))
            proxy = LocalCredentialProxy(upstreams, sock=sock)
            proxy.start()
        except BaseException:
            sock.close()
            raise
        self._register(sandbox_id, proxy, upstreams, instance, host_id, on_stop)
        return proxy

    def start_routed(
        self,
        sandbox_id: str,
        upstreams: Sequence[Upstream],
        listener: SharedCredentialProxy,
        *,
        instance: str = "",
        host_id: str | None = None,
        on_stop: Sequence[Callable[[], None]] = (),
    ) -> RoutedProxy:
        """Give the box its own route and token on a shared listener."""
        proxy = listener.add(upstreams)
        self._register(sandbox_id, proxy, upstreams, instance, host_id, on_stop)
        return proxy

    def _register(
        self,
        sandbox_id: str,
        proxy: _BoxProxy,
        upstreams: Sequence[Upstream],
        instance: str,
        host_id: str | None,
        on_stop: Sequence[Callable[[], None]],
    ) -> None:
        with self._lock:
            previous = self._proxies.pop(sandbox_id, None)
            self._proxies[sandbox_id] = proxy
            self._instances[sandbox_id] = instance
            self._models.pop(sandbox_id, None)
            previous_cleanups = self._cleanups.pop(sandbox_id, [])
            self._cleanups[sandbox_id] = list(on_stop)
            self._gates[sandbox_id] = {
                upstream.gate.repository.lower(): upstream.gate
                for upstream in upstreams
                if isinstance(upstream.gate, GitWriteGate)
            }
            if host_id is not None:
                self._hosts[host_id] = sandbox_id
        if previous is not None:
            previous.stop()
        _run_cleanups(previous_cleanups)

    def stop(self, sandbox_id: str) -> None:
        with self._lock:
            proxy = self._proxies.pop(sandbox_id, None)
            self._instances.pop(sandbox_id, None)
            self._models.pop(sandbox_id, None)
            self._gates.pop(sandbox_id, None)
            cleanups = self._cleanups.pop(sandbox_id, [])
            for host_id in [host for host, box in self._hosts.items() if box == sandbox_id]:
                del self._hosts[host_id]
            for host_id in [
                host for host, box in self._claude_missing.items() if box == sandbox_id
            ]:
                del self._claude_missing[host_id]
        if proxy is not None:
            proxy.stop()
        _run_cleanups(cleanups)

    def note_claude(self, sandbox_id: str, host_id: str, configured: bool) -> None:
        """Record whether *host_id*'s box was started with any way for Claude Code to sign in."""
        with self._lock:
            if configured:
                self._claude_missing.pop(host_id, None)
            else:
                self._claude_missing[host_id] = sandbox_id

    def claude_missing(self, host_id: str) -> bool:
        with self._lock:
            return host_id in self._claude_missing

    def set_models(self, sandbox_id: str, models: BoxModels) -> None:
        """Record how the box reaches its models, for the inference config each launch sends."""
        with self._lock:
            if sandbox_id in self._proxies:
                self._models[sandbox_id] = models

    def models_for_host(self, host_id: str) -> BoxModels | None:
        with self._lock:
            sandbox_id = self._hosts.get(host_id)
            return self._models.get(sandbox_id) if sandbox_id is not None else None

    def proxied_host(self, host_id: str) -> bool:
        """Whether *host_id* is a box whose git and models go through a proxy here."""
        with self._lock:
            return host_id in self._hosts

    def push_gate(self, host_id: str, repository: str) -> GitWriteGate | None:
        """The push gate of *repository*'s route in *host_id*'s box, if it has one."""
        with self._lock:
            sandbox_id = self._hosts.get(host_id)
            gates = self._gates.get(sandbox_id, {}) if sandbox_id is not None else {}
            return gates.get(repository.lower())

    def sandbox_ids(self, instance: str | None = None) -> list[str]:
        """Sandboxes with a live proxy here, optionally only those of one launcher instance."""
        with self._lock:
            return [
                sandbox_id
                for sandbox_id in self._proxies
                if instance is None or self._instances.get(sandbox_id) == instance
            ]


def _run_cleanups(cleanups: Sequence[Callable[[], None]]) -> None:
    for cleanup in cleanups:
        try:
            cleanup()
        except Exception:
            _logger.warning("a credential proxy cleanup failed")


PROXIES = SandboxCredentialProxies()

_listeners: dict[int, SharedCredentialProxy] = {}
_listeners_lock = threading.Lock()


def shared_listener(port: int) -> SharedCredentialProxy:
    """The one listener on *port* that every cluster box of this server reaches its proxy at.

    It listens on all interfaces because pods reach it through a Service; each box's random
    route and token are the lock, and a NetworkPolicy keeps other pods away.

    :raises OSError: When the port cannot be bound, so the launch is refused.
    """
    with _listeners_lock:
        listener = _listeners.get(port)
        if listener is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", port))
                listener = SharedCredentialProxy(sock)
                listener.start()
            except BaseException:
                sock.close()
                raise
            _listeners[port] = listener
        return listener


def box_runtime_config(
    host_id: str | None, runtime_config: dict[str, object] | None
) -> dict[str, object] | None:
    """The saved inference config to send a session's host; a proxied box gets proxy routes.

    The box's own config already points at its proxy; without this, the saved config would
    replace it with key references the box cannot resolve.

    :raises ZofNeutralError: ``HARNESS_NOT_CONFIGURED`` when a key in it has no route in the box.
    """
    if runtime_config is None or host_id is None:
        return runtime_config
    models = PROXIES.models_for_host(host_id)
    if models is None:
        return runtime_config
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    try:
        return proxied_runtime_config(runtime_config, models)
    except CredentialProxyUnavailableError as exc:
        # Shown as is on the start-failure card, so the person knows to start a new session.
        raise ZofNeutralError(str(exc), code=ErrorCode.HARNESS_NOT_CONFIGURED) from None


def box_has_claude_setup(
    host_config: dict[str, object] | None, env_names: Iterable[str], *, credential: bool
) -> bool:
    """Whether a box starts with a Claude credential route or the operator's own Claude setup.

    Own setup means an Anthropic provider or a Claude binding in the box config, or a Claude
    sign-in setting in its environment (``ANTHROPIC_*``, ``CLAUDE_CODE_USE_*``,
    ``CLAUDE_CODE_OAUTH_TOKEN``), with or without the ``ZOF_NEUTRAL_`` prefix.
    """
    if credential:
        return True
    if any(_is_claude_env_name(name) for name in env_names):
        return True
    return _config_has_claude(host_config or {})


# Exact names Claude Code signs in with, besides the ANTHROPIC_* and CLAUDE_CODE_USE_* families.
_CLAUDE_ENV_NAMES: Final = frozenset(
    {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"}
)


def _is_claude_env_name(name: str) -> bool:
    bare = name.removeprefix("ZOF_NEUTRAL_")
    return bare in _CLAUDE_ENV_NAMES or bare.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))


def _config_has_claude(config: dict[str, object]) -> bool:
    from zof_neutral.models.inference_config import binding_for_harness

    providers = config.get("providers")
    if isinstance(providers, dict) and any(
        isinstance(raw, dict) and "anthropic" in raw for raw in providers.values()
    ):
        return True
    try:
        return any(binding_for_harness(config, harness) for harness in _CLAUDE_HARNESSES)
    except Exception:  # a broken binding is the box's own error to report
        return True


_NO_CLAUDE_MESSAGE: Final = (
    "Claude Code in this sandbox has no Claude credential. Add your own Claude API key in "
    "Settings > Accounts, or ask the server's admin to set sandbox.claude, then start a new "
    "session."
)


def require_box_claude(
    host_id: str | None, harness: str | None, runtime_config: dict[str, object] | None
) -> None:
    """Refuse a Claude Code launch in a box started with no way for it to sign in.

    :raises ZofNeutralError: ``HARNESS_NOT_CONFIGURED`` with what to do, instead of the box's
        "Not logged in".
    """
    from zof_neutral.models.inference_config import normalize_inference_harness

    if host_id is None or harness is None or not PROXIES.claude_missing(host_id):
        return
    if normalize_inference_harness(harness) not in _CLAUDE_HARNESSES:
        return
    if runtime_config is not None and _config_has_claude(runtime_config):
        return
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    raise ZofNeutralError(_NO_CLAUDE_MESSAGE, code=ErrorCode.HARNESS_NOT_CONFIGURED)


def port_of(proxy: LocalCredentialProxy) -> int:
    return int(proxy.base_url.rsplit(":", 1)[1])


def probe_address(placement: ProxyPlacement, port: int) -> str:
    """Where a box's proxy listens, recorded on the box for operators."""
    host = placement.relay_host if placement.bind_host == "0.0.0.0" else placement.bind_host
    return f"{host}:{port}"


__all__ = [
    "CLAUDE_KEY_CACHE_S",
    "OWN_CLAUDE_PROVIDER",
    "PROXIED_SANDBOX_PROVIDERS",
    "PROXIES",
    "REASON_CREDENTIAL_PROXY_UNAVAILABLE",
    "BoxModels",
    "CachedClaudeKey",
    "ClaudeKeySource",
    "CredentialProxyUnavailableError",
    "ModelRoute",
    "ProxyPlacement",
    "RelayUpstreamFactory",
    "SandboxCredentialProxies",
    "box_has_claude_setup",
    "box_runtime_config",
    "git_proxy_config",
    "github_repository",
    "model_routes",
    "own_claude_route",
    "port_of",
    "probe_address",
    "proxied_host_config",
    "proxied_runtime_config",
    "proxy_placement",
    "repository_upstreams",
    "require_box_claude",
    "shared_listener",
    "with_own_claude",
]
