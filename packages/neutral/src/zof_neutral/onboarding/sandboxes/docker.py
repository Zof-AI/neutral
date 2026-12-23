"""
Docker sandbox launcher: one locked-down container per server-managed host.

For self-hosters who run Zof Neutral with Docker. The server talks to the
Docker Engine API (a unix socket, or ``tcp://`` with TLS) with the ``httpx``
client it already ships, so the provider needs no extra package.

The model is entrypoint-as-host, like the Kubernetes launcher:
:meth:`DockerSandboxLauncher.provision` only reserves a name and
:meth:`DockerSandboxLauncher.start_host` creates, per sandbox:

- a named volume mounted as the writable ``HOME`` (the workspace lives in it);
- a named state volume outside ``HOME`` for the files an agent must not write,
  such as provider-key Codex bridges;
- an internal network with no route out;
- a gateway container on that network and on a per-instance network shared
  with the server. It relays the ``server_url`` port to the server and nothing
  else and, with ``network: egress``, runs a proxy that reaches only public
  internet addresses (see :mod:`.docker_gateway`);
- a container that prepares the workspace and then runs ``zof-neutral host``.

Both containers run non-root with a read-only root filesystem, tmpfs scratch
space, every capability dropped, ``no-new-privileges``, Docker's default
seccomp and AppArmor profiles, pids, memory and CPU limits, no host network or
namespaces, no bind mounts and so no Docker socket. They run under gVisor
(``runsc``), rootless Docker or user namespaces; a plain rootful daemon is
refused unless ``allow_shared_kernel`` accepts the shared kernel. No credential
reaches a sandbox through ``env``, and every sandbox has a maximum lifetime.

Every object carries the server instance label, so :meth:`terminate` and the
orphan sweep find them again after a restart. Removing an object that is
already gone counts as success.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol
from urllib.parse import quote, unquote, urlsplit

import click

from zof_neutral.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from zof_neutral.host.identity_env import (
    GIT_PROXY_URL_ENV_VAR,
    MANAGED_BOX_ENV_VAR,
    MANAGED_SANDBOX_ENV_VAR,
)
from zof_neutral.inner.local_credential_proxy import Upstream, proxy_answers
from zof_neutral.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    SandboxGoneError,
    SandboxHostLauncher,
)
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    PROXIES,
    REASON_CREDENTIAL_PROXY_UNAVAILABLE,
    BoxModels,
    ClaudeKeySource,
    ProxyPlacement,
    RelayUpstreamFactory,
    box_has_claude_setup,
    git_proxy_config,
    github_repository,
    model_routes,
    own_claude_route,
    port_of,
    probe_address,
    proxied_host_config,
    proxy_placement,
    repository_upstreams,
)
from zof_neutral.onboarding.sandboxes.docker_gateway import gateway_source
from zof_neutral.onboarding.sandboxes.kubernetes import _render_workspace_prep_command
from zof_neutral.onboarding.sandboxes.relay_tokens import (
    RelayTokens,
    relay_is_ready,
    relay_models,
    relay_upstream,
)
from zof_neutral.onboarding.sandboxes.types import (
    SandboxCapabilities,
    SandboxCapacityError,
    SandboxError,
)

if TYPE_CHECKING:
    import httpx

    from zof_neutral.inner.git_token_sources import GitTokenSource
    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace

_logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────

HOST_IMAGE_ENV_VAR = "ZOF_NEUTRAL_DOCKER_HOST_IMAGE"
"""Overrides the host image when ``sandbox.docker.image`` is unset."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR = "ZOF_NEUTRAL_DOCKER_SANDBOX_ENV"
"""Comma-separated server env var names injected into every sandbox when
``sandbox.docker.env`` is unset."""

ALLOW_SHARED_KERNEL_ENV_VAR = "ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL"
"""Accepts plain rootful Docker when ``sandbox.docker.allow_shared_kernel`` is unset."""

INSTANCE_ENV_VAR = "ZOF_NEUTRAL_DOCKER_INSTANCE"
"""Server instance label when ``sandbox.docker.instance`` is unset; otherwise a random
id is minted on first start and kept in the server data dir."""

NETWORK_MODES: tuple[str, ...] = ("none", "egress")
RUNTIME_MODES: tuple[str, ...] = ("auto", "runsc", "default")

# Reason codes carried by DockerSandboxError, stable for logs and docs.
REASON_DOCKER_UNAVAILABLE = "docker_unavailable"
REASON_DOCKER_API_ERROR = "docker_api_error"
REASON_IMAGE_PULL_FAILED = "image_pull_failed"
REASON_RUNTIME_UNAVAILABLE = "runtime_unavailable"
REASON_ISOLATION_UNAVAILABLE = "isolation_unavailable"
REASON_AT_CAPACITY = "sandbox_at_capacity"
REASON_CREDENTIAL_ENV_REFUSED = "credential_env_refused"
REASON_SERVER_CONTAINER_NOT_FOUND = "server_container_not_found"
REASON_SERVER_URL_UNREACHABLE = "server_url_unreachable"
REASON_CONFIG_INVALID = "config_invalid"
REASON_HOST_EXITED = "host_exited"
REASON_GATEWAY_EXITED = "gateway_exited"
REASON_TEARDOWN_FAILED = "teardown_failed"
REASON_INVALID_SANDBOX_ID = "invalid_sandbox_id"

# The official host image's non-root `sandbox` user and its home (see
# deploy/docker/Dockerfile). Docker copies the image's /sandbox into a fresh
# named volume, so the volume root keeps that user's ownership.
_RUN_AS_USER = "1000660000:1000660000"
_HOME_DIR = "/sandbox"
_WORKSPACE = f"{_HOME_DIR}/workspace"
# Persistent and outside every root an agent's commands can write. The host
# image creates it owned by `sandbox`, and a fresh volume copies that owner.
_STATE_DIR = "/var/lib/zof-neutral"
_KEY_BRIDGE_ROOT = f"{_STATE_DIR}/codex-native-key"
# codex_native.bridge.CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR, named here so the
# server doesn't import a harness module.
_KEY_BRIDGE_ROOT_ENV_VAR = "ZOF_NEUTRAL_CODEX_NATIVE_KEY_BRIDGE_ROOT"

_DEFAULT_MAX_LIFETIME_S = 24 * 60 * 60
MAINTENANCE_INTERVAL_S = 60.0
DEFAULT_MAX_CONCURRENT = 4
MAX_CONCURRENT_LIMIT = 1000
MAX_LIFETIME_LIMIT_S = 30 * 24 * 60 * 60
# Seconds between timeout's TERM and its KILL at the end of a sandbox's lifetime.
_LIFETIME_KILL_AFTER_S = 30
# How long a stopped box's processes get to save their work before the kill.
_STOP_GRACE_S = 15

ISOLATION_GVISOR = "gVisor"
ISOLATION_ROOTLESS = "rootless"
ISOLATION_USERNS = "user namespaces"
ISOLATION_SHARED_KERNEL = "shared kernel"

_DEFAULT_CPUS = 2.0
_DEFAULT_MEMORY_MB = 4096
_DEFAULT_PIDS_LIMIT = 1024
_TMP_SIZE_MB = 1024
_VAR_TMP_SIZE_MB = 256
_SHM_SIZE_MB = 256
_NOFILE_LIMIT = 65536
_MIB = 1024 * 1024

_LABEL_PREFIX = "neutral.zof.ai"
_MANAGED_BY_LABEL = f"{_LABEL_PREFIX}/managed-by"
_MANAGED_BY_VALUE = "zof-neutral"
_INSTANCE_LABEL = f"{_LABEL_PREFIX}/instance"
_SANDBOX_LABEL = f"{_LABEL_PREFIX}/sandbox"
_ROLE_LABEL = f"{_LABEL_PREFIX}/role"
_ROLE_VALUE = "sandbox-host"
_AGENT_LABEL = f"{_LABEL_PREFIX}/agent"
_EXPIRES_LABEL = f"{_LABEL_PREFIX}/expires-at"
# Where the box's credential proxy listens; a box whose proxy is gone cannot reach git.
_PROXY_LABEL = f"{_LABEL_PREFIX}/credential-proxy"
# What that proxy answers with, so a server can tell it from anything else on the port.
_PROXY_ID_LABEL = f"{_LABEL_PREFIX}/credential-proxy-id"
# On everything docker-check creates: the time after which the server removes it.
_PROBE_LABEL = f"{_LABEL_PREFIX}/probe-until"
_GATEWAY_ROLE = "sandbox-gateway"
_GATEWAY_NETWORK_ROLE = "gateway-network"
# Marks a box that has started once; the sweep keeps its files until the box's lifetime ends.
_KEPT_ROLE = "kept"

# The gateway answers on the session network as the server_url host (a relay
# to the server's port only) and, in egress mode, as the proxy below.
_PROXY_ALIAS = "egress-proxy"
_PROXY_PORT = 3128
_GATEWAY_CPUS = 0.5
_GATEWAY_MEMORY_MB = 128
_GATEWAY_PIDS_LIMIT = 128
_GATEWAY_READY_LINE = "gateway ready"
_GATEWAY_READY_TIMEOUT_S = 30.0
_GATEWAY_READY_POLL_S = 0.2

# Under the server data dir; holds this server's random instance id.
_INSTANCE_FILE = "docker-sandbox-instance"
# Shorter values would mask ordinary words in a log tail.
_MIN_REDACT_LEN = 4
_PROBE_TIMEOUT_S = 60.0

# An egress allow-list entry: a host name, or ``*.`` and a domain for its subdomains.
_ALLOW_HOST_RE = re.compile(
    r"(\*\.)?(?=.{1,253}$)[a-zA-Z0-9]([a-zA-Z0-9-]{0,62})?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,62})?)*"
)

# Docker object names; also guards ids that reach Engine API paths.
_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_INSTANCE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")

_RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {
        "HOME",
        MANAGED_SANDBOX_ENV_VAR,
        MANAGED_BOX_ENV_VAR,
        HOST_ID_ENV_VAR,
        HOST_NAME_ENV_VAR,
        HOST_TOKEN_ENV_VAR,
        GIT_PROXY_URL_ENV_VAR,
    }
)

# How long start_host watches a fresh container for an immediate crash (a bad
# image or a failed clone); the shared host-online wait covers the rest.
_START_SETTLE_S = 3.0
_START_POLL_S = 0.5
_LOG_TAIL_LINES = 20

# Orphans younger than this may belong to a start_host still in flight.
_ORPHAN_GRACE_S = 600.0
# A container is started right after it is created; one older than this never will be.
_CREATED_GRACE_S = 120.0
_STOPPED_STATES: frozenset[str] = frozenset({"created", "exited", "dead"})

_API_TIMEOUT_S = 30.0
_PULL_TIMEOUT_S = 900.0
# Longer than a probe that also pulls its image; an interrupted one goes after this.
_PROBE_LIFETIME_S = _PULL_TIMEOUT_S + 300.0

# Name parts and fragments that mark a credential. Matching is deliberately broad:
# a refused harmless name costs a rename, a passed key costs a leak.
_CREDENTIAL_PARTS: frozenset[str] = frozenset(
    {
        "KEY",
        "KEYS",
        "TOKEN",
        "TOKENS",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWD",
        "PASS",
        "PWD",
        "PAT",
        "CREDENTIAL",
        "CREDENTIALS",
        "CREDS",
        "AUTH",
        "BEARER",
        "COOKIE",
        "PRIVATE",
        "SESSION",
    }
)
_CREDENTIAL_FRAGMENTS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
)
_CREDENTIAL_SUFFIXES: tuple[str, ...] = ("PAT", "PASS", "PWD")
# scheme://user:pass@host or scheme://token@host; the userinfo ends at the first "/".
_URL_USERINFO_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s@]+@")

# Serializes the capacity check across every launcher in this process; launches
# reserved here but not yet visible on the daemon count toward the cap.
_capacity_lock = threading.Lock()
_inflight: set[str] = set()

# Boxes being started, stopped or removed here, so those steps never overlap for one box.
_changing: set[str] = set()
_changing_done = threading.Condition()


@contextmanager
def _changing_box(sandbox_id: str, *, wait: bool = True) -> Iterator[bool]:
    """Hold *sandbox_id* while its containers change; ``False`` when busy and not waiting."""
    with _changing_done:
        while wait and sandbox_id in _changing:
            _changing_done.wait()
        held = sandbox_id not in _changing
        if held:
            _changing.add(sandbox_id)
    try:
        yield held
    finally:
        if held:
            with _changing_done:
                _changing.discard(sandbox_id)
                _changing_done.notify_all()


def is_credential_env_name(name: str) -> bool:
    """Whether an env var name looks like it holds a key, token or password."""
    upper = name.upper()
    if any(fragment in upper for fragment in _CREDENTIAL_FRAGMENTS):
        return True
    if upper.endswith(_CREDENTIAL_SUFFIXES):
        return True
    return any(part in _CREDENTIAL_PARTS for part in re.split(r"[^A-Z0-9]+", upper))


def credential_env_names(names: Sequence[str]) -> list[str]:
    """The names in ``names`` that may not be passed into a sandbox."""
    from zof_neutral.runner.model_relay_session import HOST_MODEL_CREDENTIAL_ENV_NAMES

    return [n for n in names if n in HOST_MODEL_CREDENTIAL_ENV_NAMES or is_credential_env_name(n)]


def has_url_credentials(value: str) -> bool:
    """Whether ``value`` holds a URL with a user or password, e.g. a private index URL."""
    return _URL_USERINFO_RE.search(value) is not None


def credential_env_message(names: Sequence[str]) -> str:
    """Why credential names in ``sandbox.docker.env`` are refused, and what to do instead."""
    return (
        f"sandbox.docker.env names {', '.join(names)}, which look like credentials. Keys and "
        "tokens never enter a Docker sandbox through env, because the agent can read them. "
        "Keep model keys on the server and give harnesses a model endpoint that needs no key "
        "inside the sandbox; remove these names (rename a variable that is not a secret)"
    )


def _parse_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


# ── Errors ─────────────────────────────────────────────


class DockerSandboxError(click.ClickException, SandboxError):
    """A Docker sandbox operation failed; ``reason`` is a stable code for the cause."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{message} (reason: {reason})")
        self.reason = reason


class DockerCapacityError(DockerSandboxError, SandboxCapacityError):
    """This Docker host already runs as many sandboxes as it allows."""


class DockerApiError(Exception):
    """The Engine API answered with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status
        self.detail = message


class DockerUnavailableError(Exception):
    """The Engine API could not be reached at all."""


# ── Engine client ──────────────────────────────────────


class DockerEngine(Protocol):
    """The slice of the Docker Engine API the launcher uses; "not found" returns None or False."""

    def info(self) -> dict[str, Any]: ...
    def pull_image(self, image: str) -> None: ...
    def create_volume(self, name: str, labels: dict[str, str]) -> None: ...
    def remove_volume(self, name: str) -> bool: ...
    def list_volumes(self, labels: dict[str, str]) -> list[dict[str, Any]]: ...
    def create_network(self, name: str, *, internal: bool, labels: dict[str, str]) -> None: ...
    def inspect_network(self, name: str) -> dict[str, Any] | None: ...
    def connect_network(self, network: str, container: str, aliases: list[str]) -> None: ...
    def disconnect_network(self, network: str, container: str) -> bool: ...
    def remove_network(self, name: str) -> bool: ...
    def list_networks(self, labels: dict[str, str]) -> list[dict[str, Any]]: ...
    def create_container(self, name: str, spec: dict[str, Any]) -> str: ...
    def start_container(self, name: str) -> None: ...
    def stop_container(self, name: str, grace_s: int) -> bool: ...
    def inspect_container(self, name: str) -> dict[str, Any] | None: ...
    def container_logs(self, name: str, tail: int) -> str: ...
    def remove_container(self, name: str) -> bool: ...
    def list_containers(self, labels: dict[str, str]) -> list[dict[str, Any]]: ...
    def close(self) -> None: ...


def _label_filters(labels: Mapping[str, str]) -> dict[str, str]:
    return {"filters": json.dumps({"label": [f"{k}={v}" for k, v in sorted(labels.items())]})}


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:500] or response.reason_phrase
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"]
    return str(body)[:500]


def _demux_logs(raw: bytes) -> str:
    """Decode the Engine API's multiplexed stdout/stderr frames (non-TTY containers)."""
    out = bytearray()
    offset = 0
    while (
        offset + 8 <= len(raw)
        and raw[offset] in (0, 1, 2)
        and raw[offset + 1 : offset + 4] == b"\0\0\0"
    ):
        (size,) = struct.unpack(">I", raw[offset + 4 : offset + 8])
        out += raw[offset + 8 : offset + 8 + size]
        offset += 8 + size
    if offset == 0:
        return raw.decode("utf-8", errors="replace")
    return out.decode("utf-8", errors="replace")


def parse_image_reference(image: str) -> tuple[str, str | None]:
    """Split an image ref into the ``fromImage`` and ``tag`` the pull endpoint takes."""
    if "@" in image:
        return image, None
    last_segment = image.rsplit("/", 1)[-1]
    if ":" in last_segment:
        repo, tag = image.rsplit(":", 1)
        return repo, tag
    return image, "latest"


class HttpDockerEngine:
    """Engine API client over a unix socket or a ``tcp://`` endpoint such as a socket proxy."""

    def __init__(
        self, docker_host: str | None = None, *, allow_insecure_tcp: bool = False
    ) -> None:
        import httpx

        host = docker_host or os.environ.get("DOCKER_HOST") or "unix:///var/run/docker.sock"
        if host.startswith("unix://"):
            transport = httpx.HTTPTransport(uds=host.removeprefix("unix://"))
            self._client = httpx.Client(
                transport=transport, base_url="http://docker", timeout=_API_TIMEOUT_S
            )
        elif host.startswith("tcp://"):
            # Sent as a header, so request logs and errors that name the address can't show it.
            userinfo, _, address = host.removeprefix("tcp://").rpartition("@")
            user, _, password = userinfo.partition(":")
            auth = (unquote(user), unquote(password)) if userinfo else None
            shown = f"tcp://{address}"
            cert_dir = os.environ.get("DOCKER_CERT_PATH")
            if os.environ.get("DOCKER_TLS_VERIFY") == "1" and cert_dir:
                import ssl

                context = ssl.create_default_context(cafile=str(Path(cert_dir) / "ca.pem"))
                context.load_cert_chain(Path(cert_dir) / "cert.pem", Path(cert_dir) / "key.pem")
                self._client = httpx.Client(
                    base_url=f"https://{address}",
                    verify=context,
                    auth=auth,
                    timeout=_API_TIMEOUT_S,
                )
            elif allow_insecure_tcp:
                self._client = httpx.Client(
                    base_url=f"http://{address}", auth=auth, timeout=_API_TIMEOUT_S
                )
            else:
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"Docker host '{shown}' has no TLS. Set DOCKER_TLS_VERIFY=1 and "
                    "DOCKER_CERT_PATH, or set sandbox.docker.allow_insecure_tcp: true for an "
                    "endpoint on a private network only the server can reach",
                )
        else:
            scheme = "".join(host.partition("://")[:2]) if "://" in host else ""
            shown = scheme + host.removeprefix(scheme).rpartition("@")[2]
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"Docker host '{shown}' is not supported; use unix:///path/to/docker.sock "
                "or tcp://host:port (for example a Docker socket proxy)",
            )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: object = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        import httpx

        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=body,
                timeout=timeout if timeout is not None else _API_TIMEOUT_S,
            )
        except httpx.HTTPError as exc:
            raise DockerUnavailableError(f"{type(exc).__name__}: {exc}") from None
        if response.status_code >= 400:
            raise DockerApiError(response.status_code, _error_detail(response))
        return response

    def _absent_ok(
        self, method: str, path: str, *, params: Mapping[str, str] | None = None
    ) -> bool:
        try:
            self._request(method, path, params=params)
        except DockerApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def info(self) -> dict[str, Any]:
        return self._request("GET", "/info").json()

    def pull_image(self, image: str) -> None:
        import httpx

        repo, tag = parse_image_reference(image)
        params = {"fromImage": repo} | ({"tag": tag} if tag else {})
        try:
            with self._client.stream(
                "POST", "/images/create", params=params, timeout=_PULL_TIMEOUT_S
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    raise DockerApiError(response.status_code, _error_detail(response))
                # The pull reports failures inside its progress stream, not its status.
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("error"):
                        raise DockerApiError(500, str(event["error"]))
        except httpx.HTTPError as exc:
            raise DockerUnavailableError(f"{type(exc).__name__}: {exc}") from None

    def create_volume(self, name: str, labels: dict[str, str]) -> None:
        self._request("POST", "/volumes/create", body={"Name": name, "Labels": labels})

    def remove_volume(self, name: str) -> bool:
        return self._absent_ok(
            "DELETE", f"/volumes/{quote(name, safe='')}", params={"force": "true"}
        )

    def list_volumes(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return (
            self._request("GET", "/volumes", params=_label_filters(labels)).json().get("Volumes")
            or []
        )

    def create_network(self, name: str, *, internal: bool, labels: dict[str, str]) -> None:
        self._request(
            "POST",
            "/networks/create",
            body={
                "Name": name,
                "Driver": "bridge",
                "Internal": internal,
                "Attachable": False,
                "Labels": labels,
            },
        )

    def inspect_network(self, name: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/networks/{quote(name, safe='')}").json()
        except DockerApiError as exc:
            if exc.status == 404:
                return None
            raise

    def connect_network(self, network: str, container: str, aliases: list[str]) -> None:
        self._request(
            "POST",
            f"/networks/{quote(network, safe='')}/connect",
            body={"Container": container, "EndpointConfig": {"Aliases": aliases}},
        )

    def disconnect_network(self, network: str, container: str) -> bool:
        try:
            self._request(
                "POST",
                f"/networks/{quote(network, safe='')}/disconnect",
                body={"Container": container, "Force": True},
            )
        except DockerApiError as exc:
            # 404 for a missing network or container; 403 when it was not connected.
            if exc.status in (403, 404):
                return False
            raise
        return True

    def remove_network(self, name: str) -> bool:
        return self._absent_ok("DELETE", f"/networks/{quote(name, safe='')}")

    def list_networks(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return self._request("GET", "/networks", params=_label_filters(labels)).json() or []

    def create_container(self, name: str, spec: dict[str, Any]) -> str:
        response = self._request("POST", "/containers/create", params={"name": name}, body=spec)
        return str(response.json().get("Id", ""))

    def start_container(self, name: str) -> None:
        self._request("POST", f"/containers/{quote(name, safe='')}/start")

    def stop_container(self, name: str, grace_s: int) -> bool:
        try:
            self._request(
                "POST",
                f"/containers/{quote(name, safe='')}/stop",
                params={"t": str(grace_s)},
                timeout=grace_s + _API_TIMEOUT_S,
            )
        except DockerApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def inspect_container(self, name: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/containers/{quote(name, safe='')}/json").json()
        except DockerApiError as exc:
            if exc.status == 404:
                return None
            raise

    def container_logs(self, name: str, tail: int) -> str:
        response = self._request(
            "GET",
            f"/containers/{quote(name, safe='')}/logs",
            params={"stdout": "1", "stderr": "1", "tail": str(tail)},
        )
        return _demux_logs(response.content)

    def remove_container(self, name: str) -> bool:
        try:
            return self._absent_ok(
                "DELETE",
                f"/containers/{quote(name, safe='')}",
                params={"force": "true", "v": "true"},
            )
        except DockerApiError as exc:
            # 409: another caller is already removing it.
            if exc.status == 409 and "in progress" in exc.detail:
                return True
            raise

    def list_containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        params = {"all": "true"} | _label_filters(labels)
        return self._request("GET", "/containers/json", params=params).json() or []

    def close(self) -> None:
        self._client.close()


# ── Pure helpers ───────────────────────────────────────


def build_container_spec(
    *,
    image: str,
    command: Sequence[str],
    env: Mapping[str, str],
    labels: Mapping[str, str],
    volume: str,
    network: str,
    cpus: float,
    memory_mb: int,
    pids_limit: int,
    runtime: str | None,
    user: str = _RUN_AS_USER,
    state_volume: str | None = None,
) -> dict[str, Any]:
    """Build the ``/containers/create`` body; every hardening decision lives here."""
    mounts = [{"Type": "volume", "Source": volume, "Target": _HOME_DIR, "ReadOnly": False}]
    if state_volume is not None:
        mounts.append(
            {"Type": "volume", "Source": state_volume, "Target": _STATE_DIR, "ReadOnly": False}
        )
    host_config: dict[str, Any] = {
        "Mounts": mounts,
        "ReadonlyRootfs": True,
        "Tmpfs": {
            "/tmp": f"rw,noexec,nosuid,nodev,size={_TMP_SIZE_MB}m",
            "/var/tmp": f"rw,nosuid,nodev,noexec,size={_VAR_TMP_SIZE_MB}m",
        },
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
        "Privileged": False,
        "PidsLimit": pids_limit,
        "Memory": memory_mb * _MIB,
        "MemorySwap": memory_mb * _MIB,
        "NanoCpus": int(cpus * 1_000_000_000),
        "NetworkMode": network,
        "IpcMode": "private",
        "ShmSize": _SHM_SIZE_MB * _MIB,
        "Init": True,
        "RestartPolicy": {"Name": "no"},
        "Ulimits": [{"Name": "nofile", "Soft": _NOFILE_LIMIT, "Hard": _NOFILE_LIMIT}],
        "LogConfig": {"Type": "local", "Config": {"max-size": "10m", "max-file": "2"}},
    }
    if runtime is not None:
        host_config["Runtime"] = runtime
    return {
        "Image": image,
        "Cmd": list(command),
        "Env": [f"{key}={value}" for key, value in sorted(env.items())],
        "User": user,
        "WorkingDir": _HOME_DIR,
        "Labels": dict(labels),
        "HostConfig": host_config,
        "NetworkingConfig": {"EndpointsConfig": {network: {}}},
    }


GH_OFF_MESSAGE = (
    "gh is off in this sandbox: it never holds a GitHub token. Git clone, fetch and pull go "
    "through Neutral's credential proxy; gh commands, including opening pull requests, do not "
    "work here yet."
)
_SHIM_DIR = f"{_HOME_DIR}/.zof-neutral/bin"


def _gh_shim_command() -> str:
    """Put a ``gh`` first on PATH that explains why GitHub CLI calls fail here."""
    shim = f"#!/bin/sh\necho {shlex.quote(GH_OFF_MESSAGE)} >&2\nexit 1\n"
    return (
        f"mkdir -p {_SHIM_DIR} && printf '%s' {shlex.quote(shim)} > {_SHIM_DIR}/gh "
        f"&& chmod 0755 {_SHIM_DIR}/gh\nexport PATH={_SHIM_DIR}:$PATH\n"
    )


def _host_command(
    *,
    server_url: str,
    host_id: str,
    repos: Sequence[RepoWorkspace],
    host_config: dict[str, object] | None,
    max_lifetime_s: int = _DEFAULT_MAX_LIFETIME_S,
    git_config: Sequence[tuple[str, str]] | None = None,
    reset_git_proxy: bool = False,
) -> list[str]:
    """Prepare the workspace in a child shell, then exec the host under Docker's init."""
    prep = _render_workspace_prep_command(
        _WORKSPACE, repos, server_url, host_id, host_config, git_config=git_config
    )[2]
    if reset_git_proxy:
        prep = _reset_git_proxy_command(urlsplit(server_url).hostname or "") + prep
    # The child shell keeps prep-only state (GIT_CONFIG_GLOBAL, its EXIT trap) out of the host.
    # Provider-key Codex bridges go to the state volume, not the 256 MB /var/tmp
    # tmpfs. An image without the state dir leaves the volume root-owned, so
    # the host keeps the old default rather than fail every key session.
    script = (
        f"bash -c {shlex.quote(prep)} || exit $?\n"
        # The server never gives a docker box the owner's GitHub token, so gh cannot work.
        + _gh_shim_command()
        + f"if [ -w {_STATE_DIR} ]; then "
        f"export {_KEY_BRIDGE_ROOT_ENV_VAR}={_KEY_BRIDGE_ROOT}; fi\n"
        # timeout ends the sandbox at its lifetime even if the server never comes back.
        f"exec timeout -s TERM -k {_LIFETIME_KILL_AFTER_S} {max_lifetime_s} "
        f"zof-neutral host --server {shlex.quote(server_url)}"
    )
    # The image's profile, but never the box's own saved one: a broken one would stop it waking.
    return ["bash", "-c", f"[ -r /etc/profile ] && . /etc/profile\n{script}"]


def _reset_git_proxy_command(server_host: str) -> str:
    """Drop the git settings of the box's earlier proxy; its home keeps them across a stop.

    A killed git can leave its settings locked, and nothing else runs in the box yet.
    """
    pattern = rf"^(url|http)\.http://{re.escape(server_host)}:[0-9]+/"
    return (
        'rm -f -- "$HOME/.gitconfig.lock"\n'
        # Set aside rather than fail: the box could never wake again.
        'if [ -e "$HOME/.gitconfig" ] && ! git config --global --list >/dev/null 2>&1; then '
        'mv -f -- "$HOME/.gitconfig" "$HOME/.gitconfig.unreadable"; fi\n'
        f"git config --global --name-only --get-regexp {shlex.quote(pattern)} 2>/dev/null "
        "| sort -u | while IFS= read -r key; do "
        'git config --global --unset-all "$key" || true; done\n'
    )


def _running_in_container() -> bool:
    return Path("/.dockerenv").exists()


def _parse_rfc3339(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    # Docker reports nanoseconds; datetime takes at most microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _is_loopback_host(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def build_gateway_spec(
    *,
    image: str,
    labels: Mapping[str, str],
    network: str,
    relay_port: int,
    relay_target: str,
    proxy: bool,
    runtime: str | None = None,
    deny: Sequence[str] = (),
    allow_hosts: Sequence[str] | None = None,
    dns: Sequence[str] = (),
    extra_relays: Sequence[tuple[int, str]] = (),
    extra_hosts: Sequence[str] = (),
) -> dict[str, Any]:
    """The sandbox's gateway: same lockdown and runtime, our own code, no volume, small limits."""
    command = (
        f"exec python3 -c {shlex.quote(gateway_source())} "
        f"--relay-port {relay_port} --relay-target {shlex.quote(relay_target)}"
        + "".join(
            f" --extra-relay {shlex.quote(f'{port}={target}')}" for port, target in extra_relays
        )
        + (f" --proxy-port {_PROXY_PORT}" if proxy else "")
        + "".join(f" --deny {shlex.quote(item)}" for item in deny)
        + (" --restrict-hosts" if allow_hosts is not None else "")
        + "".join(f" --allow-host {shlex.quote(item)}" for item in allow_hosts or ())
        + "".join(f" --dns {shlex.quote(item)}" for item in dns)
    )
    spec = build_container_spec(
        image=image,
        command=["bash", "-lc", command],
        env={"PYTHONDONTWRITEBYTECODE": "1"},
        labels=labels,
        volume="",
        network=network,
        cpus=_GATEWAY_CPUS,
        memory_mb=_GATEWAY_MEMORY_MB,
        pids_limit=_GATEWAY_PIDS_LIMIT,
        runtime=runtime,
    )
    host = spec["HostConfig"]
    host["Mounts"] = []
    host["Tmpfs"] = {"/tmp": "rw,nosuid,nodev,noexec,size=16m"}
    if relay_port < 1024:
        # Lets the non-root relay listen on a low server port without a capability.
        host["Sysctls"] = {"net.ipv4.ip_unprivileged_port_start": "0"}
    # A server running on the Docker host itself is reachable under this name.
    host["ExtraHosts"] = ["host.docker.internal:host-gateway", *extra_hosts]
    spec["WorkingDir"] = "/tmp"
    return spec


def _probe_command(*, server_host: str, server_port: int, egress: bool) -> list[str]:
    """Probe run by ``docker-check`` from inside a real sandbox; prints one verdict per line."""
    script = f"""
import socket
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=5).close()
        return True
    except OSError:
        return False
def via_proxy(target):
    try:
        conn = socket.create_connection(("{_PROXY_ALIAS}", {_PROXY_PORT}), timeout=10)
        conn.sendall(("CONNECT " + target + " HTTP/1.1\\r\\n\\r\\n").encode())
        reply = conn.recv(64)
        conn.close()
        return reply.split(b" ")[1:2] == [b"200"]
    except OSError:
        return False
print("direct-open" if tcp("1.1.1.1", 443) or tcp("169.254.169.254", 80) else "direct-blocked")
print("server-reachable" if tcp({server_host!r}, {server_port}) else "server-unreachable")
if {egress!r}:
    print("metadata-open" if via_proxy("169.254.169.254:80") else "metadata-blocked")
    print("private-open" if via_proxy("172.17.0.1:2375") else "private-blocked")
    print("internet-ok" if via_proxy("example.com:443") else "internet-failed")
"""
    return ["bash", "-lc", f"exec python3 -c {shlex.quote(script)}"]


# What Docker itself falls back to when the host has no usable resolver.
_DOCKER_FALLBACK_RESOLVERS: tuple[str, ...] = ("8.8.8.8", "8.8.4.4")


def _host_resolvers(resolv_conf: Path = Path("/etc/resolv.conf")) -> list[str]:
    """This server's non-loopback nameservers; inside a container usually none (127.0.0.11)."""
    try:
        lines = resolv_conf.read_text().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "nameserver" and _is_ip(fields[1]):
            if not ipaddress.ip_address(fields[1]).is_loopback:
                found.append(fields[1])
    return found


def _server_addresses() -> list[str]:
    """This server's own addresses; on a host-run server these include the host's NICs."""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None)
    except OSError:
        return []
    return sorted({str(info[4][0]) for info in infos})


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _container_ip(engine: DockerEngine, container: str, network: str) -> str | None:
    """*container*'s IPv4 address on *network*, or ``None`` when it has none (yet)."""
    details = engine.inspect_container(container) or {}
    networks = (details.get("NetworkSettings") or {}).get("Networks") or {}
    address = str((networks.get(network) or {}).get("IPAddress") or "")
    return address if _is_ip(address) else None


def _network_gateways(details: Mapping[str, Any] | None) -> list[str]:
    configs = ((details or {}).get("IPAM") or {}).get("Config") or []
    return [str(c["Gateway"]) for c in configs if isinstance(c, dict) and c.get("Gateway")]


def _resolve_data_dir() -> Path:
    # Imported lazily: onboarding code doesn't otherwise depend on the server package.
    from zof_neutral.server.admin_list import resolve_data_dir

    return resolve_data_dir()


def load_or_create_instance_id(data_dir: Path) -> str:
    """Read this server's instance id, minting a random one on first start."""
    path = data_dir / _INSTANCE_FILE
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        existing = ""
    except OSError as exc:
        raise DockerSandboxError(
            REASON_CONFIG_INVALID, f"cannot read the docker sandbox instance id at {path}: {exc}"
        ) from None
    if existing:
        if not _INSTANCE_RE.fullmatch(existing):
            raise DockerSandboxError(
                REASON_CONFIG_INVALID, f"{path} holds an invalid docker sandbox instance id"
            )
        return existing
    minted = f"zn-{secrets.token_hex(6)}"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        # O_EXCL: when two processes race, the first writer wins and both read it back.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return load_or_create_instance_id(data_dir)
    except OSError as exc:
        raise DockerSandboxError(
            REASON_CONFIG_INVALID,
            f"cannot save the docker sandbox instance id under {data_dir} ({exc}); "
            "set sandbox.docker.instance instead",
        ) from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(minted + "\n")
    return minted


# ── Launcher ───────────────────────────────────────────


class DockerSandboxLauncher(SandboxHostLauncher):
    """Server-managed hosts in hardened per-session Docker containers."""

    provider: ClassVar[str] = "docker"
    # The in-box timeout can be stopped by the agent; this server-side sweep can't.
    maintenance_interval_s: ClassVar[float | None] = MAINTENANCE_INTERVAL_S
    supports_cli_bootstrap: ClassVar[bool] = False
    can_resume: ClassVar[bool] = True

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            cli_bootstrap=False,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=True,
            pauses_only_on_stop=True,
            programmatic_terminate=True,
            classifies_runner_by_agent=True,
            multi_repo=True,
            git_clone_options=True,
            uses_credential_proxy=True,
        )

    def __init__(
        self,
        *,
        image: str | None = None,
        env: Sequence[str] | None = None,
        network: str | None = None,
        runtime: str | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        pids_limit: int | None = None,
        instance: str | None = None,
        server_container: str | None = None,
        docker_host: str | None = None,
        allow_insecure_tcp: bool = False,
        deny_addresses: Sequence[str] | None = None,
        allow_shared_kernel: bool | None = None,
        max_lifetime_s: int | None = None,
        egress_allow_hosts: Sequence[str] | None = None,
        egress_dns: Sequence[str] | None = None,
        max_concurrent: int | None = None,
        engine: DockerEngine | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Validate config without touching the daemon; ``engine`` lets tests inject a fake."""
        network = network or "none"
        if network not in NETWORK_MODES:
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"unknown docker sandbox network mode '{network}'; expected one of "
                f"{', '.join(NETWORK_MODES)}",
            )
        runtime = runtime or "auto"
        if runtime not in RUNTIME_MODES:
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"unknown docker sandbox runtime '{runtime}'; expected one of "
                f"{', '.join(RUNTIME_MODES)}",
            )
        instance = instance or os.environ.get(INSTANCE_ENV_VAR) or None
        if instance is not None and not _INSTANCE_RE.fullmatch(instance):
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"docker sandbox instance '{instance}' must be 1-63 letters, digits, "
                "'.', '_' or '-'",
            )
        for item in deny_addresses or ():
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"sandbox.docker.deny_addresses entry '{item}' is not an address or CIDR",
                ) from None
        if max_lifetime_s is not None and not 1 <= max_lifetime_s <= MAX_LIFETIME_LIMIT_S:
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"sandbox.docker.max_lifetime_s must be 1 to {MAX_LIFETIME_LIMIT_S} seconds",
            )
        refused = credential_env_names(env or ())
        if refused:
            raise DockerSandboxError(
                REASON_CREDENTIAL_ENV_REFUSED, credential_env_message(refused)
            )
        for item in egress_allow_hosts or ():
            # A numeric last label could only match an address literal: no TLD is numeric.
            if not _ALLOW_HOST_RE.fullmatch(item) or item.rsplit(".", 1)[-1].isdigit():
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"sandbox.docker.egress_allow_hosts entry '{item}' is not a host name or "
                    "*.domain",
                )
        if egress_allow_hosts is not None and network != "egress":
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                "sandbox.docker.egress_allow_hosts applies only with network: egress",
            )
        for item in egress_dns or ():
            if not _is_ip(item):
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"sandbox.docker.egress_dns entry '{item}' is not an IP address",
                )
        self._egress_dns = tuple(egress_dns or ())
        # None: any public host. Empty: no external host at all.
        self._egress_allow_hosts = (
            tuple(egress_allow_hosts) if egress_allow_hosts is not None else None
        )
        self._deny_addresses = tuple(deny_addresses or ())
        self._image = image
        self._env_names = tuple(env) if env is not None else None
        self._allow_shared_kernel = (
            allow_shared_kernel
            if allow_shared_kernel is not None
            else _parse_truthy(os.environ.get(ALLOW_SHARED_KERNEL_ENV_VAR))
        )
        self._max_lifetime_s = max_lifetime_s or _DEFAULT_MAX_LIFETIME_S
        if max_concurrent is not None and not 0 <= max_concurrent <= MAX_CONCURRENT_LIMIT:
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"sandbox.docker.max_concurrent must be 0 to {MAX_CONCURRENT_LIMIT}",
            )
        self._max_concurrent = DEFAULT_MAX_CONCURRENT if max_concurrent is None else max_concurrent
        self._clock = clock
        self._network = network
        self._runtime = runtime
        self._cpus = cpus or _DEFAULT_CPUS
        self._memory_mb = memory_mb or _DEFAULT_MEMORY_MB
        self._pids_limit = pids_limit or _DEFAULT_PIDS_LIMIT
        self._instance = instance
        self._server_container = server_container
        self._docker_host = docker_host
        self._allow_insecure_tcp = allow_insecure_tcp
        self._engine = engine
        self._sleep = sleep

    # ── config ──────────────────────────────────────────

    def _client(self) -> DockerEngine:
        if self._engine is None:
            self._engine = HttpDockerEngine(
                self._docker_host, allow_insecure_tcp=self._allow_insecure_tcp
            )
        return self._engine

    def _instance_id(self) -> str:
        if self._instance is None:
            self._instance = load_or_create_instance_id(_resolve_data_dir())
        return self._instance

    def _resolve_image(self) -> str:
        return self._image or os.environ.get(HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def passthrough_env_names(self) -> Sequence[str]:
        """The server env names a box gets, unchecked; a launch still validates them."""
        if self._env_names is not None:
            return self._env_names
        raw = os.environ.get(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "")
        return [name.strip() for name in raw.split(",") if name.strip()]

    def _resolve_env(self) -> dict[str, str]:
        names = self.passthrough_env_names()
        refused = credential_env_names(names)
        if refused:
            raise DockerSandboxError(
                REASON_CREDENTIAL_ENV_REFUSED, credential_env_message(refused)
            )
        resolved: dict[str, str] = {}
        for name in names:
            if name in _RESERVED_ENV_NAMES:
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"sandbox.docker.env names '{name}', which the launcher sets itself; "
                    "remove it",
                )
            value = os.environ.get(name)
            if value is None:
                raise DockerSandboxError(
                    REASON_CONFIG_INVALID,
                    f"sandbox.docker.env names '{name}' but it is not set in the server's "
                    "environment; set it or remove it from the list",
                )
            if has_url_credentials(value):
                raise DockerSandboxError(
                    REASON_CREDENTIAL_ENV_REFUSED,
                    f"the value of sandbox.docker.env name '{name}' holds a URL with a user or "
                    "password; credentials never enter a Docker sandbox through env",
                )
            resolved[name] = value
        return resolved

    def _base_labels(self) -> dict[str, str]:
        return {_MANAGED_BY_LABEL: _MANAGED_BY_VALUE, _INSTANCE_LABEL: self._instance_id()}

    def _labels(self, sandbox_id: str, role: str = _ROLE_VALUE) -> dict[str, str]:
        return self._base_labels() | {_SANDBOX_LABEL: sandbox_id, _ROLE_LABEL: role}

    @staticmethod
    def _network_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-net"

    @staticmethod
    def _volume_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-home"

    @staticmethod
    def _state_volume_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-state"

    @staticmethod
    def _kept_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-kept"

    @staticmethod
    def _gateway_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-gw"

    def _gateway_network_name(self) -> str:
        return f"zof-neutral-gw-{self._instance_id()}"

    @staticmethod
    def _check_sandbox_id(sandbox_id: str) -> None:
        if not _NAME_RE.fullmatch(sandbox_id):
            raise DockerSandboxError(
                REASON_INVALID_SANDBOX_ID, f"'{sandbox_id}' is not a docker sandbox id"
            )

    def _resolve_runtime(self, engine: DockerEngine) -> str | None:
        return self._resolve_isolation(engine)[0]

    def _resolve_isolation(self, engine: DockerEngine) -> tuple[str | None, str]:
        """The runtime to request and the isolation it gives; refuses a bare shared kernel."""
        try:
            info = engine.info()
        except DockerUnavailableError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_UNAVAILABLE,
                "cannot reach the Docker daemon. Is Docker running? Start it (Docker "
                "Desktop on a laptop). If the server runs in a container, mount the Docker "
                f"socket into it or set sandbox.docker.docker_host ({exc})",
            ) from None
        except DockerApiError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR, f"the Docker daemon refused /info ({exc})"
            ) from None
        runtimes = info.get("Runtimes") or {}
        has_gvisor = isinstance(runtimes, dict) and "runsc" in runtimes
        options = info.get("SecurityOptions") or []
        names = {
            str(opt).split(",", 1)[0].removeprefix("name=")
            for opt in options
            if isinstance(opt, str)
        }
        if self._runtime == "runsc" and not has_gvisor:
            raise DockerSandboxError(
                REASON_RUNTIME_UNAVAILABLE,
                "sandbox.docker.runtime is 'runsc' but the Docker daemon has no runsc runtime; "
                "install gVisor and register it in daemon.json, or use runtime: auto",
            )
        if has_gvisor and self._runtime != "default":
            return "runsc", ISOLATION_GVISOR
        if "rootless" in names:
            return None, ISOLATION_ROOTLESS
        if "userns" in names:
            return None, ISOLATION_USERNS
        if self._allow_shared_kernel:
            return None, ISOLATION_SHARED_KERNEL
        raise DockerSandboxError(
            REASON_ISOLATION_UNAVAILABLE,
            "the Docker daemon runs containers as root on a kernel they share with the server, "
            "which holds the Docker socket. Install gVisor (runsc) and register it in "
            "daemon.json, run Docker rootless, or enable userns-remap. On a machine only you "
            "use, set sandbox.docker.allow_shared_kernel: true (or "
            f"{ALLOW_SHARED_KERNEL_ENV_VAR}=1) to accept the shared kernel",
        )

    def _resolve_server_container(self, engine: DockerEngine) -> str | None:
        """The server's container name, or None when the server runs outside Docker."""
        name = self._server_container
        if name is None and _running_in_container():
            name = socket.gethostname()
        if name is None:
            return None
        details = engine.inspect_container(name)
        if details is None:
            raise DockerSandboxError(
                REASON_SERVER_CONTAINER_NOT_FOUND,
                f"server container '{name}' was not found on the Docker daemon; set "
                "sandbox.docker.server_container to the server's container name",
            )
        return str(details.get("Name") or name).lstrip("/")

    @staticmethod
    def _server_endpoint(server_url: str) -> tuple[str, int]:
        url = urlsplit(server_url)
        host = url.hostname or ""
        if not host or _is_loopback_host(host):
            raise DockerSandboxError(
                REASON_SERVER_URL_UNREACHABLE,
                f"sandbox server_url '{server_url}' points at loopback, which inside a sandbox "
                "is the sandbox itself; use the server's container name, e.g. "
                "http://zof-neutral:8000",
            )
        try:
            port = url.port or (443 if url.scheme == "https" else 80)
        except ValueError:
            raise DockerSandboxError(
                REASON_SERVER_URL_UNREACHABLE, f"sandbox server_url '{server_url}' has a bad port"
            ) from None
        return host, port

    @staticmethod
    def _ignore_exists(call: Callable[[], object]) -> None:
        try:
            call()
        except DockerApiError as exc:
            if exc.status not in (403, 409) or "exist" not in exc.detail:
                raise

    def _host_denylist(self, engine: DockerEngine, gateway_network: str) -> list[str]:
        """Host addresses the proxy must refuse: configured ones, ours and the bridge gateway."""
        found = [
            *self._deny_addresses,
            *_server_addresses(),
            *_network_gateways(engine.inspect_network(gateway_network)),
        ]
        return list(dict.fromkeys(found))

    def _ensure_gateway_network(self, engine: DockerEngine, server_container: str | None) -> str:
        """The per-instance network shared by the server and every sandbox gateway."""
        name = self._gateway_network_name()
        labels = self._base_labels() | {_ROLE_LABEL: _GATEWAY_NETWORK_ROLE}
        self._ignore_exists(lambda: engine.create_network(name, internal=False, labels=labels))
        if server_container is not None:
            self._ignore_exists(lambda: engine.connect_network(name, server_container, []))
        return name

    def _proxy_env(self, server_host: str) -> dict[str, str]:
        proxy = f"http://{_PROXY_ALIAS}:{_PROXY_PORT}"
        no_proxy = f"{server_host},localhost,127.0.0.1"
        return {
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
            # Node's built-in fetch ignores the proxy variables without this.
            "NODE_USE_ENV_PROXY": "1",
        }

    # ── lifecycle ───────────────────────────────────────

    def prepare(self) -> None:
        """Check the daemon is reachable and offers isolation we accept."""
        _runtime, isolation = self._resolve_isolation(self._client())
        self._log_isolation(isolation)

    @staticmethod
    def _log_isolation(isolation: str) -> None:
        if isolation == ISOLATION_SHARED_KERNEL:
            _logger.warning(
                "docker sandboxes run on a shared kernel with the server (allow_shared_kernel); "
                "a kernel escape reaches the Docker socket. Use gVisor, rootless Docker or "
                "user namespaces outside a machine only you use"
            )
        else:
            _logger.info("docker sandboxes run with isolation: %s", isolation)

    def provision(self, name: str) -> str:
        """Reserve a unique, Docker-safe name; nothing is created until :meth:`start_host`."""
        label = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40] or "session"
        return f"zof-neutral-{label}-{secrets.token_hex(4)}"

    def start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        repos: Sequence[RepoWorkspace] = (),
        host_config: dict[str, object] | None = None,
        agent_name: str | None = None,
        on_stage: Callable[[str], None] | None = None,
        git_tokens: GitTokenSource | None = None,
        claude_key: ClaudeKeySource | None = None,
    ) -> str:
        """Create the sandbox, its gateway, network and volume; return the workspace path.

        *claude_key* reads the owner's own Claude key for the proxy; the box never gets it.
        """
        self._check_sandbox_id(sandbox_id)
        with _changing_box(sandbox_id):
            return self._start_host(
                sandbox_id,
                token=token,
                host_id=host_id,
                host_name=host_name,
                server_url=server_url,
                repos=repos,
                host_config=host_config,
                agent_name=agent_name,
                on_stage=on_stage,
                git_tokens=git_tokens,
                claude_key=claude_key,
            )

    def _start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        repos: Sequence[RepoWorkspace],
        host_config: dict[str, object] | None,
        agent_name: str | None,
        on_stage: Callable[[str], None] | None,
        git_tokens: GitTokenSource | None,
        claude_key: ClaudeKeySource | None,
    ) -> str:
        server_host, _server_port = self._server_endpoint(server_url)
        if on_stage is not None:
            on_stage("starting")
        # A box with a home volume was stopped: it starts again on the files it has.
        expires_at = self._kept_until(sandbox_id)
        passthrough = self._resolve_env()
        env = passthrough | {
            "HOME": _HOME_DIR,
            MANAGED_SANDBOX_ENV_VAR: "1",
            MANAGED_BOX_ENV_VAR: "1",
            HOST_ID_ENV_VAR: host_id,
            HOST_NAME_ENV_VAR: host_name,
            HOST_TOKEN_ENV_VAR: token,
        }
        secret_values = [token, *passthrough.values()]
        git_config, extra_relays, host_config, session_token, proxy_labels = (
            self._start_credential_proxy(
                sandbox_id,
                repos,
                git_tokens,
                server_host,
                host_config,
                host_id=host_id,
                claude_key=claude_key,
            )
        )
        PROXIES.note_claude(
            sandbox_id,
            host_id,
            box_has_claude_setup(host_config, passthrough, credential=claude_key is not None),
        )
        if session_token is not None:
            secret_values.append(session_token)
        box = PROXIES.models_for_host(host_id) if git_config else None
        if box is not None:
            # Lets Land push to this box's own proxy routes, and to no other http remote.
            env[GIT_PROXY_URL_ENV_VAR] = box.proxy_url
        command = _host_command(
            server_url=server_url,
            host_id=host_id,
            # The person's files are in place already; cloning could only refuse or change them.
            repos=repos if expires_at is None else (),
            # Empty rather than none: the write also drops what the last start put there.
            host_config=host_config if expires_at is None else host_config or {},
            max_lifetime_s=self._max_lifetime_s
            if expires_at is None
            else max(1, expires_at - int(self._clock())),
            git_config=git_config,
            reset_git_proxy=expires_at is not None,
        )
        try:
            self._launch(
                sandbox_id,
                command=command,
                env=env,
                server_url=server_url,
                agent_name=agent_name,
                secret_values=secret_values,
                extra_relays=extra_relays,
                extra_labels=proxy_labels,
                expires_at=expires_at,
            )
        except BaseException:
            self._stop_credential_proxy(sandbox_id)
            raise
        click.echo(f"  → container '{sandbox_id}' is starting the host")
        return f"{_WORKSPACE}/{repos[0].repo_name}" if len(repos) == 1 else _WORKSPACE

    def _launch(
        self,
        sandbox_id: str,
        *,
        command: list[str],
        env: dict[str, str],
        server_url: str,
        agent_name: str | None,
        secret_values: Sequence[str],
        probe: bool = False,
        extra_relays: Sequence[tuple[int, str]] = (),
        extra_labels: Mapping[str, str] | None = None,
        expires_at: int | None = None,
    ) -> None:
        """Create and start the box; *expires_at* is set when it restarts on its own files.

        A *probe* is docker-check's own box: no session's, never kept, and gone soon after.
        """
        server_host, server_port = self._server_endpoint(server_url)
        engine = self._client()
        runtime, isolation = self._resolve_isolation(engine)
        self._log_isolation(isolation)
        server_container = self._resolve_server_container(engine)
        egress = self._network == "egress"
        if egress:
            env = env | self._proxy_env(server_host)
        probe_labels = {_PROBE_LABEL: str(int(self._clock() + _PROBE_LIFETIME_S))} if probe else {}
        labels = self._labels(sandbox_id) | dict(extra_labels or {}) | probe_labels
        restarting = expires_at is not None
        labels[_EXPIRES_LABEL] = str(
            expires_at if restarting else int(self._clock()) + self._max_lifetime_s
        )
        give_up = self._abandon_restart if restarting else self._best_effort_teardown
        if agent_name and _NAME_RE.fullmatch(agent_name):
            labels[_AGENT_LABEL] = agent_name
        image = self._resolve_image()
        network = self._network_name(sandbox_id)
        volume = self._volume_name(sandbox_id)
        state_volume = self._state_volume_name(sandbox_id)
        gateway = self._gateway_name(sandbox_id)
        spec = build_container_spec(
            image=image,
            command=command,
            env=env,
            labels=labels,
            volume=volume,
            state_volume=state_volume,
            network=network,
            cpus=self._cpus,
            memory_mb=self._memory_mb,
            pids_limit=self._pids_limit,
            runtime=runtime,
        )
        click.echo(
            f"▸ Creating Docker sandbox '{sandbox_id}' from {image} "
            f"(network: {self._network}, runtime: {runtime or 'default'}, isolation: {isolation})"
        )
        try:
            self._reserve_slot(engine, sandbox_id)
            if restarting:
                engine.remove_container(sandbox_id)
                engine.remove_container(gateway)
                self._remove_network(engine, network)
            gateway_network = self._ensure_gateway_network(engine, server_container)
            relay_host = server_container or server_host
            # gVisor's netstack can't reach Docker's embedded DNS, so names are pinned in hosts.
            server_ip = (
                _container_ip(engine, server_container, gateway_network)
                if server_container is not None
                else None
            )
            gateway_spec = build_gateway_spec(
                image=image,
                labels=self._labels(sandbox_id, _GATEWAY_ROLE) | probe_labels,
                network=gateway_network,
                relay_port=server_port,
                relay_target=f"{relay_host}:{server_port}",
                proxy=egress,
                runtime=runtime,
                deny=self._host_denylist(engine, gateway_network) if egress else (),
                allow_hosts=self._egress_allow_hosts if egress else None,
                dns=self._egress_resolvers(runtime) if egress else (),
                extra_relays=extra_relays,
                extra_hosts=[f"{server_container}:{server_ip}"] if server_ip else (),
            )
            if not restarting:
                engine.create_volume(volume, labels)
                engine.create_volume(state_volume, labels)
            # Internal in both modes: the gateway is the sandbox's only way off it.
            engine.create_network(network, internal=True, labels=labels)
            self._create_container(engine, gateway, image, gateway_spec)
            aliases = [server_host, *([_PROXY_ALIAS] if egress else [])]
            engine.connect_network(network, gateway, aliases)
            engine.start_container(gateway)
            self._wait_gateway_ready(engine, sandbox_id)
            self._pin_gateway_names(engine, spec, gateway, network, aliases)
            self._create_container(engine, sandbox_id, image, spec)
            engine.start_container(sandbox_id)
            if probe:
                return
            self._wait_started(engine, sandbox_id, secret_values)
            if not restarting:
                # From here on it has work worth keeping, even if the machine restarts.
                try:
                    self._mark_kept(engine, sandbox_id, int(labels[_EXPIRES_LABEL]))
                except (DockerApiError, DockerUnavailableError):
                    _logger.warning(
                        "could not mark the files of docker sandbox %s as kept", sandbox_id
                    )
        except DockerSandboxError:
            give_up(sandbox_id)
            raise
        except DockerApiError as exc:
            give_up(sandbox_id)
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR,
                f"the Docker daemon refused to start sandbox '{sandbox_id}': {exc.detail}",
            ) from None
        except DockerUnavailableError as exc:
            give_up(sandbox_id)
            raise DockerSandboxError(
                REASON_DOCKER_UNAVAILABLE,
                f"lost the Docker daemon while starting sandbox '{sandbox_id}' ({exc})",
            ) from None
        finally:
            with _capacity_lock:
                _inflight.discard(sandbox_id)

    def _egress_resolvers(self, runtime: str | None) -> tuple[str, ...]:
        """Resolvers the egress proxy asks itself; none where Docker's embedded DNS works."""
        if self._egress_dns:
            return self._egress_dns
        if runtime != "runsc":
            return ()
        # gVisor's netstack can't reach Docker's embedded DNS (127.0.0.11).
        found = tuple(_host_resolvers())
        if found:
            return found
        _logger.warning(
            "the egress proxy resolves names with Docker's fallback resolvers (%s): this "
            "server has no non-loopback nameserver. Set sandbox.docker.egress_dns to use "
            "your own",
            ", ".join(_DOCKER_FALLBACK_RESOLVERS),
        )
        return _DOCKER_FALLBACK_RESOLVERS

    @staticmethod
    def _pin_gateway_names(
        engine: DockerEngine,
        spec: dict[str, Any],
        gateway: str,
        network: str,
        aliases: Sequence[str],
    ) -> None:
        """Point the box's names for its gateway at the gateway's address, in /etc/hosts.

        Under gVisor (runsc) Docker's embedded DNS at 127.0.0.11 can't be reached, so the box
        couldn't resolve the server's name; a hosts entry works on every runtime.
        """
        names = [name for name in aliases if not _is_ip(name)]
        if not names:
            return
        address = _container_ip(engine, gateway, network)
        if address is None:
            _logger.warning(
                "gateway %s has no address on %s yet; the sandbox resolves %s through Docker DNS",
                gateway,
                network,
                ", ".join(names),
            )
            return
        spec["HostConfig"]["ExtraHosts"] = [f"{name}:{address}" for name in names]

    def _proxy_placement(self, engine: DockerEngine) -> ProxyPlacement:
        server_container = self._resolve_server_container(engine)
        gateway_network = self._ensure_gateway_network(engine, server_container)
        return proxy_placement(
            server_container=server_container,
            docker_desktop=engine.info().get("OperatingSystem") == "Docker Desktop",
            bridge_gateways=_network_gateways(engine.inspect_network(gateway_network)),
        )

    def _start_credential_proxy(
        self,
        sandbox_id: str,
        repos: Sequence[RepoWorkspace],
        git_tokens: GitTokenSource | None,
        server_host: str,
        host_config: dict[str, object] | None,
        *,
        host_id: str | None = None,
        claude_key: ClaudeKeySource | None = None,
    ) -> tuple[
        list[tuple[str, str]],
        list[tuple[int, str]],
        dict[str, object] | None,
        str | None,
        dict[str, str],
    ]:
        """Serve the session's GitHub repos and model keys through a proxy here.

        Returns the box's git settings, the gateway relay, the box's config with each key
        replaced by the proxy route, the session token and the labels that say where the proxy
        listens. Refuses rather than pass a key.
        The box never gets the launch-token credential helper: with no token source its
        clones run without credentials, so only public repos work.
        """
        repositories = [
            repository
            for repository in (github_repository(repo.url) for repo in repos)
            if repository is not None
        ]
        if repositories and git_tokens is None:
            _logger.info(
                "no git token source for sandbox %s; GitHub repos clone without credentials",
                sandbox_id,
            )
        pairs = (
            repository_upstreams(repositories, git_tokens, sandbox_id=sandbox_id)
            if repositories and git_tokens is not None
            else []
        )
        relay, relay_cleanups = self._relay_upstreams(sandbox_id, host_config)
        try:
            routes = model_routes(host_config, relay)
        except ValueError as exc:
            raise DockerSandboxError(
                REASON_CREDENTIAL_PROXY_UNAVAILABLE,
                f"a model key in sandbox.host_config cannot go through the credential proxy "
                f"({exc}); the sandbox was not created",
            ) from None
        if claude_key is not None:
            routes.append(own_claude_route(claude_key))
        if not pairs and not routes:
            return [], [], host_config, None, {}
        upstreams = [upstream for _, upstream in pairs] + [route.upstream for route in routes]
        try:
            placement = self._proxy_placement(self._client())
            proxy = PROXIES.start(
                sandbox_id,
                upstreams,
                bind_host=placement.bind_host,
                instance=self._instance_id(),
                host_id=host_id,
                on_stop=relay_cleanups,
            )
        except (OSError, ValueError, DockerApiError, DockerUnavailableError):
            _logger.warning("credential proxy for sandbox %s did not start", sandbox_id)
            raise DockerSandboxError(
                REASON_CREDENTIAL_PROXY_UNAVAILABLE,
                f"the credential proxy for sandbox '{sandbox_id}' could not start; "
                "the sandbox was not created",
            ) from None
        port = port_of(proxy)
        proxy_url = f"http://{server_host}:{port}"
        git_config = (
            git_proxy_config(
                proxy_url,
                proxy.session_token,
                [(upstream.name, repository) for repository, upstream in pairs],
            )
            if pairs
            else []
        )
        if routes and (host_config is not None or claude_key is not None):
            host_config = proxied_host_config(
                host_config or {}, proxy_url, proxy.session_token, routes
            )
        PROXIES.set_models(sandbox_id, BoxModels(proxy_url, proxy.session_token, tuple(routes)))
        relays = [(port, f"{placement.relay_host}:{port}")]
        labels = {
            _PROXY_LABEL: probe_address(placement, port),
            _PROXY_ID_LABEL: proxy.identity,
        }
        return git_config, relays, host_config, proxy.session_token, labels

    def _relay_upstreams(
        self, sandbox_id: str, host_config: dict[str, object] | None
    ) -> tuple[RelayUpstreamFactory | None, list[Callable[[], None]]]:
        """Relay providers go through this server's own model relay; the box never sees it.

        Returns no factory when the config has no relay provider or this server has no relay,
        so ``model_routes`` refuses a relay provider with nothing to serve it.
        """
        providers = (host_config or {}).get("providers")
        if not isinstance(providers, dict) or not any(
            isinstance(raw, dict) and raw.get("relay") in (True, "true")
            for raw in providers.values()
        ):
            return None, []
        assert host_config is not None
        # Imported lazily: provider config pulls in most of onboarding.
        from zof_neutral.onboarding.provider_config import (
            ModelRelayConfigError,
            load_model_relay_settings,
        )

        try:
            settings = load_model_relay_settings()
        except ModelRelayConfigError:
            raise DockerSandboxError(
                REASON_CREDENTIAL_PROXY_UNAVAILABLE,
                "this server's model_relay settings can't be read, so a relay provider has "
                "no route; the sandbox was not created",
            ) from None
        if settings is None:
            return None, []
        if not relay_is_ready(settings):
            raise DockerSandboxError(
                REASON_CREDENTIAL_PROXY_UNAVAILABLE,
                "this server's model relay isn't running or can't reach its credential; "
                "start it, then retry. The sandbox was not created",
            )
        cleanups: list[Callable[[], None]] = []

        def upstream(name: str, provider: str) -> Upstream:
            models = relay_models(host_config, provider)
            if not models:
                raise ValueError(f"providers.{provider} names no model for the relay to serve")
            # One relay session per provider: registering a session again revokes its token.
            tokens = RelayTokens(settings, f"sandbox:{sandbox_id}:{provider}", models)
            cleanups.append(tokens.revoke)
            return relay_upstream(name, settings, tokens)

        return upstream, cleanups

    def _stop_credential_proxy(self, sandbox_id: str) -> None:
        PROXIES.stop(sandbox_id)

    def _reserve_slot(self, engine: DockerEngine, sandbox_id: str) -> None:
        """Count every live sandbox on this Docker host, any server instance, then reserve one."""
        labels = {_MANAGED_BY_LABEL: _MANAGED_BY_VALUE, _ROLE_LABEL: _ROLE_VALUE}
        abandoned = time.time() - _CREATED_GRACE_S
        with _capacity_lock:
            live = {
                str((c.get("Labels") or {}).get(_SANDBOX_LABEL) or "")
                for c in engine.list_containers(labels)
                if c.get("State") not in ("exited", "dead")
                # docker-check's box is gone in seconds; no session is paused or refused for it.
                and _PROBE_LABEL not in (c.get("Labels") or {})
                # A server that died mid-start never starts it; the sweep removes it.
                and not (c.get("State") == "created" and (c.get("Created") or 0) <= abandoned)
            } - {sandbox_id}
            if len(live | _inflight) >= self._max_concurrent:
                # With no slots at all, stopping idle sandboxes would free none.
                refusal = DockerCapacityError if self._max_concurrent else DockerSandboxError
                raise refusal(
                    REASON_AT_CAPACITY,
                    f"this Docker host is at its limit of {self._max_concurrent} running "
                    "sandboxes (sandbox.docker.max_concurrent); try again shortly, when a "
                    "session ends",
                )
            _inflight.add(sandbox_id)

    def _create_container(
        self, engine: DockerEngine, name: str, image: str, spec: dict[str, Any]
    ) -> None:
        try:
            engine.create_container(name, spec)
            return
        except DockerApiError as exc:
            if exc.status != 404:
                raise
        click.echo(f"  → pulling {image}")
        try:
            engine.pull_image(image)
        except DockerApiError as exc:
            raise DockerSandboxError(
                REASON_IMAGE_PULL_FAILED,
                f"could not pull image '{image}': {exc.detail}. For a private registry, "
                "run `docker pull` on the Docker host first",
            ) from None
        engine.create_container(name, spec)

    @staticmethod
    def _redact(text: str, secret_values: Sequence[str]) -> str:
        # Longest first, so a value containing another is masked whole.
        for value in sorted(secret_values, key=len, reverse=True):
            if len(value) >= _MIN_REDACT_LEN:
                text = text.replace(value, "***")
        return text.strip()

    def _exited(
        self, engine: DockerEngine, name: str, secret_values: Sequence[str]
    ) -> tuple[object, str] | None:
        state = (engine.inspect_container(name) or {}).get("State") or {}
        status = state.get("Status")
        if status not in ("exited", "dead") and status is not None:
            return None
        try:
            tail = engine.container_logs(name, _LOG_TAIL_LINES)
        except (DockerApiError, DockerUnavailableError):
            tail = ""
        return state.get("ExitCode", "unknown"), self._redact(tail, secret_values)

    def _wait_gateway_ready(self, engine: DockerEngine, sandbox_id: str) -> None:
        """Start the sandbox only once its gateway listens, so its first dial-back lands."""
        gateway = self._gateway_name(sandbox_id)
        for _ in range(round(_GATEWAY_READY_TIMEOUT_S / _GATEWAY_READY_POLL_S)):
            exited = self._exited(engine, gateway, ())
            if exited is not None:
                code, tail = exited
                raise DockerSandboxError(
                    REASON_GATEWAY_EXITED,
                    f"gateway of sandbox '{sandbox_id}' stopped (exit code {code})"
                    + (f":\n{tail}" if tail else ""),
                )
            if _GATEWAY_READY_LINE in engine.container_logs(gateway, _LOG_TAIL_LINES):
                return
            self._sleep(_GATEWAY_READY_POLL_S)
        raise DockerSandboxError(
            REASON_GATEWAY_EXITED,
            f"gateway of sandbox '{sandbox_id}' did not start within "
            f"{_GATEWAY_READY_TIMEOUT_S:.0f}s",
        )

    def _wait_started(
        self, engine: DockerEngine, sandbox_id: str, secret_values: Sequence[str]
    ) -> None:
        checks = (
            (sandbox_id, REASON_HOST_EXITED, "sandbox"),
            (self._gateway_name(sandbox_id), REASON_GATEWAY_EXITED, "gateway of sandbox"),
        )
        for attempt in range(round(_START_SETTLE_S / _START_POLL_S) + 1):
            for name, reason, what in checks:
                exited = self._exited(engine, name, secret_values)
                if exited is not None:
                    code, tail = exited
                    raise DockerSandboxError(
                        reason,
                        f"{what} '{sandbox_id}' stopped right after starting (exit code {code})"
                        + (f":\n{tail}" if tail else ""),
                    )
            if attempt * _START_POLL_S < _START_SETTLE_S:
                self._sleep(_START_POLL_S)

    def _remove_network(self, engine: DockerEngine, network: str) -> None:
        details = engine.inspect_network(network)
        if details is None:
            return
        # Anything still attached must leave before the network can go.
        for container in sorted((details.get("Containers") or {}).keys()):
            engine.disconnect_network(network, container)
        engine.remove_network(network)

    def _teardown_steps(self, sandbox_id: str) -> list[tuple[str, Callable[[], object]]]:
        engine = self._client()
        network = self._network_name(sandbox_id)
        volume = self._volume_name(sandbox_id)
        state_volume = self._state_volume_name(sandbox_id)
        gateway = self._gateway_name(sandbox_id)
        return [
            # First, so a removal that stops halfway is finished by the sweep.
            ("kept marker", lambda: engine.remove_volume(self._kept_name(sandbox_id))),
            ("credential proxy", lambda: self._stop_credential_proxy(sandbox_id)),
            ("container", lambda: engine.remove_container(sandbox_id)),
            ("gateway", lambda: engine.remove_container(gateway)),
            ("network", lambda: self._remove_network(engine, network)),
            ("volume", lambda: engine.remove_volume(volume)),
            ("state volume", lambda: engine.remove_volume(state_volume)),
        ]

    def _best_effort_teardown(self, sandbox_id: str) -> None:
        self._run_steps(sandbox_id, self._teardown_steps(sandbox_id))

    @staticmethod
    def _run_steps(sandbox_id: str, steps: Sequence[tuple[str, Callable[[], object]]]) -> None:
        for kind, step in steps:
            try:
                step()
            except Exception:
                _logger.warning(
                    "could not remove docker sandbox %s %s; the orphan sweep will retry",
                    sandbox_id,
                    kind,
                    exc_info=True,
                )

    def terminate(self, sandbox_id: str) -> None:
        """Remove the container, gateway, network and volume; anything gone counts as removed."""
        self._check_sandbox_id(sandbox_id)
        failures: list[str] = []
        for kind, step in self._teardown_steps(sandbox_id):
            try:
                step()
            except (DockerApiError, DockerUnavailableError) as exc:
                failures.append(f"{kind}: {exc}")
        if failures:
            raise DockerSandboxError(
                REASON_TEARDOWN_FAILED,
                f"could not fully remove docker sandbox '{sandbox_id}' ({'; '.join(failures)}); "
                "the orphan sweep retries stopped sandboxes",
            )

    # ── stop and resume ─────────────────────────────────

    def _kept_until(self, sandbox_id: str) -> int | None:
        """When the box whose files this daemon still holds expires; ``None`` without files."""
        try:
            volumes = self._client().list_volumes(
                self._base_labels() | {_SANDBOX_LABEL: sandbox_id}
            )
        except DockerApiError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR,
                f"the Docker daemon could not list the files of sandbox '{sandbox_id}': "
                f"{exc.detail}",
            ) from None
        except DockerUnavailableError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_UNAVAILABLE,
                f"cannot reach the Docker daemon for sandbox '{sandbox_id}' ({exc})",
            ) from None
        for volume in volumes:
            if volume.get("Name") == self._volume_name(sandbox_id):
                expires = str((volume.get("Labels") or {}).get(_EXPIRES_LABEL) or "")
                return int(expires) if expires.isdigit() else 0
        return None

    def stop_when_archived(self, *, owner: str, configured: bool) -> bool:
        """Always: a running box holds one of few slots, and stopping it keeps its files."""
        return True

    def stop(self, sandbox_id: str) -> None:
        """Stop the box and its proxy, freeing its slot; its files stay until its lifetime ends."""
        self._check_sandbox_id(sandbox_id)
        with _changing_box(sandbox_id):
            self._stop_keeping_files(sandbox_id)

    def _stop_keeping_files(self, sandbox_id: str) -> None:
        expires_at = self._kept_until(sandbox_id)
        if expires_at is None:
            raise SandboxGoneError(f"docker sandbox '{sandbox_id}' no longer exists")
        engine = self._client()
        try:
            # Before the stop, so no sweep ever sees a stopped box without its marker.
            self._mark_kept(engine, sandbox_id, expires_at)
            engine.stop_container(sandbox_id, _STOP_GRACE_S)
        except (DockerApiError, DockerUnavailableError) as exc:
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR, f"could not stop docker sandbox '{sandbox_id}' ({exc})"
            ) from None
        self._power_off_best_effort(sandbox_id)

    def _mark_kept(self, engine: DockerEngine, sandbox_id: str, expires_at: int) -> None:
        labels = self._labels(sandbox_id, _KEPT_ROLE) | {_EXPIRES_LABEL: str(expires_at)}
        engine.create_volume(self._kept_name(sandbox_id), labels)

    def _power_off_best_effort(self, sandbox_id: str) -> None:
        """End everything a box runs here and revoke its credentials; never touches its files."""
        engine = self._client()
        steps: list[tuple[str, Callable[[], object]]] = [
            ("credential proxy", lambda: self._stop_credential_proxy(sandbox_id)),
            ("container", lambda: engine.stop_container(sandbox_id, _STOP_GRACE_S)),
            ("gateway", lambda: engine.remove_container(self._gateway_name(sandbox_id))),
            ("network", lambda: self._remove_network(engine, self._network_name(sandbox_id))),
        ]
        self._run_steps(sandbox_id, steps)

    def _abandon_restart(self, sandbox_id: str) -> None:
        """Undo a restart that failed or was cut short: only the box's files stay."""
        self._power_off_best_effort(sandbox_id)
        # A container that was created but not started would go on holding a slot.
        self._run_steps(
            sandbox_id,
            [("container", lambda: self._client().remove_container(sandbox_id))],
        )

    def resume(self, sandbox_id: str) -> None:
        """Check a stopped box still has its files; :meth:`start_host` then runs it again."""
        self._check_sandbox_id(sandbox_id)
        with _changing_box(sandbox_id):
            expires_at = self._kept_until(sandbox_id)
            if expires_at is None or expires_at <= self._clock() + _START_SETTLE_S:
                raise SandboxGoneError(f"docker sandbox '{sandbox_id}' no longer exists")
            try:
                # Also covers a box from before every started box had a marker.
                self._mark_kept(self._client(), sandbox_id, expires_at)
            except (DockerApiError, DockerUnavailableError) as exc:
                raise DockerSandboxError(
                    REASON_DOCKER_API_ERROR,
                    f"could not resume docker sandbox '{sandbox_id}' ({exc})",
                ) from None

    def run_maintenance(self) -> None:
        """Remove expired and stopped sandboxes; the server runs this on a timer."""
        removed = self.sweep_orphans()
        if removed:
            _logger.info(
                "removed %d expired or stopped docker sandbox(es): %s", len(removed), removed
            )
        # A proxy never outlives its box, even one removed outside this server.
        for sandbox_id in PROXIES.sandbox_ids(self._instance_id()):
            with _changing_box(sandbox_id, wait=False) as held:
                # A box being started again has its new proxy before its new container.
                if held and (sandbox_id in removed or self.is_running(sandbox_id) is False):
                    self._stop_credential_proxy(sandbox_id)

    def is_running(self, sandbox_id: str) -> bool | None:
        """Whether the sandbox container runs; ``None`` when this daemon can't say.

        Only a box whose container or files this daemon holds can be reported stopped. Others may
        live on another replica's daemon, so it is unknown and callers keep relying on
        the host's heartbeat.
        """
        if not _NAME_RE.fullmatch(sandbox_id):
            return None
        try:
            details = self._client().inspect_container(sandbox_id)
            if details is None:
                # A restart that failed leaves only the files.
                labels = self._base_labels() | {_SANDBOX_LABEL: sandbox_id}
                volumes = self._client().list_volumes(labels)
                return False if self._kept_boxes(volumes, time.time()) else None
        except (DockerApiError, DockerUnavailableError):
            return None
        return (details.get("State") or {}).get("Status") == "running"

    # ── orphan sweep ────────────────────────────────────

    def sweep_orphans(self, *, now: float | None = None) -> list[str]:
        """
        Remove this instance's stopped sandboxes and their leftover gateways, networks
        and volumes. For the server's own upkeep only: other commands must not call it.

        A box that once started keeps its files until its lifetime ends. Running sandboxes
        are left to the server's managed-sandbox reaper, which knows which sessions are live.
        Objects younger than the grace period are skipped because a start may still be
        creating them.
        """
        engine = self._client()
        now = time.time() if now is None else now
        cutoff = now - _ORPHAN_GRACE_S
        base = self._base_labels()
        candidates: set[str] = set()

        def sessions(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            """*items* without docker-check's; one it left behind becomes a candidate."""
            found = []
            for item in items:
                labels = item.get("Labels") or {}
                until = labels.get(_PROBE_LABEL)
                if until is None:
                    found.append(item)
                elif str(until).isdigit() and int(until) <= now and labels.get(_SANDBOX_LABEL):
                    candidates.add(labels[_SANDBOX_LABEL])
            return found

        volumes = sessions(engine.list_volumes(base))
        kept = self._kept_boxes(volumes, now)
        # Its proxy is not ours (a restart took it); stopped, it starts again with a new one.
        without_proxy: dict[str, Mapping[str, str]] = {}
        with_host: set[str] = set()
        leftovers: list[tuple[str, float | None]] = []
        running: set[str] = set()
        # What a stop or restart cut short left of a kept box, besides its files.
        half_done: set[str] = set()
        for container in sessions(engine.list_containers(base)):
            labels = container.get("Labels") or {}
            sandbox_id = labels.get(_SANDBOX_LABEL)
            if not sandbox_id:
                continue
            created = container.get("Created")
            created_at = float(created) if isinstance(created, (int, float)) else None
            if labels.get(_ROLE_LABEL) == _ROLE_VALUE:
                with_host.add(sandbox_id)
                stopped = container.get("State") in _STOPPED_STATES
                old = created_at is not None and created_at <= cutoff
                if not stopped:
                    running.add(sandbox_id)
                elif old and container.get("State") == "created":
                    half_done.add(sandbox_id)
                if stopped and old and sandbox_id not in kept:
                    candidates.add(sandbox_id)
                expires = str(labels.get(_EXPIRES_LABEL) or "")
                if expires.isdigit() and int(expires) <= now:
                    candidates.add(sandbox_id)
                proxy = labels.get(_PROXY_LABEL)
                if proxy and not stopped and sandbox_id not in PROXIES.sandbox_ids():
                    # Whatever listens on that port now could take the box's traffic.
                    without_proxy[sandbox_id] = labels
            else:
                leftovers.append((sandbox_id, created_at))
        networks = sessions(engine.list_networks(base))
        for net in networks:
            created_at = _parse_rfc3339(net.get("Created"))
            sandbox_id = (net.get("Labels") or {}).get(_SANDBOX_LABEL)
            # Its network goes last, so one that is still here means it was not finished.
            if sandbox_id and created_at is not None and created_at <= cutoff:
                half_done.add(sandbox_id)
        for item, created_key in (
            *((net, "Created") for net in networks),
            *((vol, "CreatedAt") for vol in volumes),
        ):
            sandbox_id = (item.get("Labels") or {}).get(_SANDBOX_LABEL)
            if sandbox_id:
                leftovers.append((sandbox_id, _parse_rfc3339(item.get(created_key))))
        for sandbox_id, created_at in leftovers:
            if sandbox_id in with_host or sandbox_id in kept:
                continue
            if created_at is not None and created_at <= cutoff:
                candidates.add(sandbox_id)
        for sandbox_id in sorted(without_proxy.keys() - candidates):
            self._stop_without_proxy(sandbox_id, without_proxy[sandbox_id])
        for sandbox_id in sorted((half_done & kept) - running - candidates):
            with _changing_box(sandbox_id, wait=False) as held:
                if held and self.is_running(sandbox_id) is False:
                    self._abandon_restart(sandbox_id)
        removed: list[str] = []
        for sandbox_id in sorted(candidates):
            if not _NAME_RE.fullmatch(sandbox_id):
                continue
            with _changing_box(sandbox_id, wait=False) as held:
                # A box started or stopped again since the listing is no orphan.
                if not held or sandbox_id in self._kept_boxes(engine.list_volumes(base), now):
                    continue
                try:
                    self.terminate(sandbox_id)
                except DockerSandboxError as exc:
                    _logger.warning(
                        "orphan sweep could not remove %s: %s", sandbox_id, exc.message
                    )
                    continue
            removed.append(sandbox_id)
        return removed

    @staticmethod
    def _kept_boxes(volumes: Sequence[Mapping[str, Any]], now: float) -> set[str]:
        """Boxes that once started, whose files are still here and whose lifetime runs."""
        names = {volume.get("Name") for volume in volumes}
        kept: set[str] = set()
        for volume in volumes:
            labels = volume.get("Labels") or {}
            sandbox_id = labels.get(_SANDBOX_LABEL)
            expires = str(labels.get(_EXPIRES_LABEL) or "")
            if (
                sandbox_id
                and labels.get(_ROLE_LABEL) == _KEPT_ROLE
                and expires.isdigit()
                and int(expires) > now
                and DockerSandboxLauncher._volume_name(sandbox_id) in names
            ):
                kept.add(sandbox_id)
        return kept

    def _stop_without_proxy(self, sandbox_id: str, labels: Mapping[str, str]) -> None:
        """Stop a running box whose credential proxy is gone; the next message restarts it."""
        if not _NAME_RE.fullmatch(sandbox_id):
            return
        with _changing_box(sandbox_id, wait=False) as held:
            if not held or sandbox_id in PROXIES.sandbox_ids():
                return
            if proxy_answers(labels[_PROXY_LABEL], labels.get(_PROXY_ID_LABEL, "")):
                return  # Another live server with this instance runs it.
            _logger.warning(
                "docker sandbox %s has lost its credential proxy (its server restarted); "
                "stopping it so its session starts it again with a new one",
                sandbox_id,
            )
            try:
                self._stop_keeping_files(sandbox_id)
            except SandboxGoneError:
                self._best_effort_teardown(sandbox_id)  # No files left to keep.
            except DockerSandboxError as exc:
                _logger.warning("could not stop %s: %s", sandbox_id, exc.message)

    # ── readiness ───────────────────────────────────────

    def diagnose(
        self, *, server_url: str = "http://zof-neutral:8000", probe: bool = True
    ) -> list[tuple[bool, str]]:
        """Readiness checks for ``zof-neutral sandbox docker-check``, as (ok, message) pairs."""
        results: list[tuple[bool, str]] = []
        engine = self._client()
        try:
            _runtime, isolation = self._resolve_isolation(engine)
        except DockerSandboxError as exc:
            return [(False, exc.message)]
        results.append((True, "Docker daemon is reachable"))
        results.append(
            (
                True,
                {
                    ISOLATION_GVISOR: "gVisor (runsc) will isolate sandboxes",
                    ISOLATION_ROOTLESS: "rootless Docker isolates sandboxes "
                    "(install gVisor for stronger isolation)",
                    ISOLATION_USERNS: "user namespaces isolate sandboxes "
                    "(install gVisor for stronger isolation)",
                }.get(
                    isolation,
                    "WARNING: sandboxes run on a shared kernel with the server, as "
                    "allow_shared_kernel "
                    "accepts; use this only on a machine you alone use",
                ),
            )
        )
        try:
            server = self._resolve_server_container(engine)
        except DockerSandboxError as exc:
            return [*results, (False, exc.message)]
        results.append(
            (
                True,
                f"server container '{server}' shares a network with sandbox gateways"
                if server
                else "server runs outside Docker; gateways reach it at the server_url host",
            )
        )
        results.append((True, f"network mode '{self._network}', instance '{self._instance_id()}'"))
        if probe:
            results.extend(self._probe(engine, server_url))
        return results

    def _probe(self, engine: DockerEngine, server_url: str) -> list[tuple[bool, str]]:
        """Start a throwaway sandbox and check from inside what it can and cannot reach."""
        try:
            server_host, server_port = self._server_endpoint(server_url)
        except DockerSandboxError as exc:
            return [(False, exc.message)]
        egress = self._network == "egress"
        probe_id = self.provision("probe")
        try:
            self._launch(
                probe_id,
                command=_probe_command(
                    server_host=server_host, server_port=server_port, egress=egress
                ),
                env={"HOME": _HOME_DIR},
                server_url=server_url,
                agent_name=None,
                secret_values=(),
                probe=True,
            )
            output = ""
            for _ in range(round(_PROBE_TIMEOUT_S / _START_POLL_S)):
                exited = self._exited(engine, probe_id, ())
                if exited is not None:
                    output = exited[1]
                    break
                self._sleep(_START_POLL_S)
        except DockerCapacityError:
            message = (
                "every sandbox place on this Docker host is in use "
                f"(sandbox.docker.max_concurrent: {self._max_concurrent}), so no test sandbox "
                "was started and nothing was stopped; run the check again when a session ends"
            )
            return [(False, message)]
        except DockerSandboxError as exc:
            return [(False, f"isolation probe could not run: {exc.message}")]
        finally:
            self._best_effort_teardown(probe_id)
        verdicts = set(output.split())
        checks = [
            ("direct-blocked", "no direct route out of the sandbox network", True),
            (
                "server-reachable",
                f"the sandbox reaches the server at {server_host}:{server_port}",
                True,
            ),
        ]
        if egress:
            checks += [
                (
                    "metadata-blocked",
                    "the egress proxy refuses cloud metadata (169.254.169.254)",
                    True,
                ),
                ("private-blocked", "the egress proxy refuses private and host addresses", True),
                ("internet-ok", "the egress proxy reaches the internet", False),
            ]
        results: list[tuple[bool, str]] = []
        for verdict, message, required in checks:
            if verdict in verdicts:
                results.append((True, message))
            elif required:
                results.append((False, f"probe failed: {message} (got: {output or 'no output'})"))
            else:
                results.append((True, f"warning: {message} did not work (offline?)"))
        return results
