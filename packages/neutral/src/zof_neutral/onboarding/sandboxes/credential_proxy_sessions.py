"""One credential proxy per sandbox, run in the server; the box gets its URL and token only."""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from zof_neutral.inner.git_token_sources import GitTokenSource, repository_upstream
from zof_neutral.inner.local_credential_proxy import LocalCredentialProxy, Upstream
from zof_neutral.onboarding.sandboxes.types import SandboxConfigError

REASON_CREDENTIAL_PROXY_UNAVAILABLE: Final = "credential_proxy_unavailable"
# Providers whose boxes reach GitHub only through the proxy; the host credential route
# never hands their hosts the owner's token.
PROXIED_SANDBOX_PROVIDERS: Final = frozenset({"docker"})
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
    repositories: Sequence[str], source: GitTokenSource
) -> list[tuple[str, Upstream]]:
    """One upstream per distinct repo, named ``repo-N``; nothing else is reachable."""
    unique = list(dict.fromkeys(repo.lower() for repo in repositories))
    names = {repo: f"repo-{index}" for index, repo in enumerate(unique, start=1)}
    first: dict[str, str] = {}
    for repo in repositories:
        first.setdefault(repo.lower(), repo)
    return [
        (repository, repository_upstream(names[key], repository, source))
        for key, repository in first.items()
    ]


class SandboxCredentialProxies:
    """The live proxies of this server process, keyed by sandbox id.

    Process-wide, because launchers are built per launch and per maintenance run.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proxies: dict[str, LocalCredentialProxy] = {}
        self._instances: dict[str, str] = {}

    def start(
        self,
        sandbox_id: str,
        upstreams: Sequence[Upstream],
        *,
        bind_host: str,
        instance: str = "",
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
        with self._lock:
            previous = self._proxies.pop(sandbox_id, None)
            self._proxies[sandbox_id] = proxy
            self._instances[sandbox_id] = instance
        if previous is not None:
            previous.stop()
        return proxy

    def stop(self, sandbox_id: str) -> None:
        with self._lock:
            proxy = self._proxies.pop(sandbox_id, None)
            self._instances.pop(sandbox_id, None)
        if proxy is not None:
            proxy.stop()

    def sandbox_ids(self, instance: str | None = None) -> list[str]:
        """Sandboxes with a live proxy here, optionally only those of one launcher instance."""
        with self._lock:
            return [
                sandbox_id
                for sandbox_id in self._proxies
                if instance is None or self._instances.get(sandbox_id) == instance
            ]


PROXIES = SandboxCredentialProxies()


def port_of(proxy: LocalCredentialProxy) -> int:
    return int(proxy.base_url.rsplit(":", 1)[1])


def probe_address(placement: ProxyPlacement, port: int) -> str:
    """Where a box's proxy listens, recorded on the box for operators."""
    host = placement.relay_host if placement.bind_host == "0.0.0.0" else placement.bind_host
    return f"{host}:{port}"


__all__ = [
    "PROXIED_SANDBOX_PROVIDERS",
    "PROXIES",
    "REASON_CREDENTIAL_PROXY_UNAVAILABLE",
    "CredentialProxyUnavailableError",
    "ProxyPlacement",
    "SandboxCredentialProxies",
    "git_proxy_config",
    "github_repository",
    "port_of",
    "probe_address",
    "proxy_placement",
    "repository_upstreams",
]
