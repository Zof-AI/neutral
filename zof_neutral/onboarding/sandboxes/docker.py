"""
Docker sandbox launcher: one locked-down container per server-managed host.

For self-hosters who run Zof Neutral with Docker. The server talks to the
Docker Engine API (a unix socket or a ``tcp://`` socket proxy) with the
``httpx`` client it already ships, so the provider needs no extra package.

The model is entrypoint-as-host, like the Kubernetes launcher:
:meth:`DockerSandboxLauncher.provision` only reserves a name and
:meth:`DockerSandboxLauncher.start_host` creates, per sandbox:

- a named volume mounted as the writable ``HOME`` (the workspace lives in it);
- a network of its own that the server container joins under the
  ``server_url`` host name, so the sandbox reaches the server and nothing else
  on the Docker host (``network: none`` makes it internal, with no route out;
  ``network: egress`` adds outbound internet access);
- a container that prepares the workspace and then runs ``zof-neutral host``.

The container runs as the host image's non-root ``sandbox`` user with a
read-only root filesystem, tmpfs scratch space, every capability dropped,
``no-new-privileges``, Docker's default seccomp and AppArmor profiles, pids,
memory and CPU limits, no host network or namespaces, no bind mounts and so no
Docker socket. gVisor (``runsc``) is used when the daemon has it.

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
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol
from urllib.parse import quote, urlsplit

import click

from zof_neutral.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from zof_neutral.host.identity_env import MANAGED_SANDBOX_ENV_VAR
from zof_neutral.onboarding.sandboxes.base import DEFAULT_HOST_IMAGE, SandboxHostLauncher
from zof_neutral.onboarding.sandboxes.kubernetes import _render_workspace_prep_command
from zof_neutral.onboarding.sandboxes.types import SandboxCapabilities, SandboxError

if TYPE_CHECKING:
    import httpx

    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace

_logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────

HOST_IMAGE_ENV_VAR = "ZOF_NEUTRAL_DOCKER_HOST_IMAGE"
"""Overrides the host image when ``sandbox.docker.image`` is unset."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR = "ZOF_NEUTRAL_DOCKER_SANDBOX_ENV"
"""Comma-separated server env var names injected into every sandbox when
``sandbox.docker.env`` is unset."""

INSTANCE_ENV_VAR = "ZOF_NEUTRAL_DOCKER_INSTANCE"
"""Server instance label when ``sandbox.docker.instance`` is unset."""

NETWORK_MODES: tuple[str, ...] = ("none", "egress")
RUNTIME_MODES: tuple[str, ...] = ("auto", "runsc", "default")

# Reason codes carried by DockerSandboxError, stable for logs and docs.
REASON_DOCKER_UNAVAILABLE = "docker_unavailable"
REASON_DOCKER_API_ERROR = "docker_api_error"
REASON_IMAGE_PULL_FAILED = "image_pull_failed"
REASON_RUNTIME_UNAVAILABLE = "runtime_unavailable"
REASON_SERVER_CONTAINER_NOT_FOUND = "server_container_not_found"
REASON_SERVER_URL_UNREACHABLE = "server_url_unreachable"
REASON_CONFIG_INVALID = "config_invalid"
REASON_HOST_EXITED = "host_exited"
REASON_TEARDOWN_FAILED = "teardown_failed"
REASON_INVALID_SANDBOX_ID = "invalid_sandbox_id"

# The official host image's non-root `sandbox` user and its home (see
# deploy/docker/Dockerfile). Docker copies the image's /sandbox into a fresh
# named volume, so the volume root keeps that user's ownership.
_RUN_AS_USER = "1000660000:1000660000"
_HOME_DIR = "/sandbox"
_WORKSPACE = f"{_HOME_DIR}/workspace"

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

# Docker object names; also guards ids that reach Engine API paths.
_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_INSTANCE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")

_RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {"HOME", MANAGED_SANDBOX_ENV_VAR, HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR}
)

# How long start_host watches a fresh container for an immediate crash (a bad
# image or a failed clone); the shared host-online wait covers the rest.
_START_SETTLE_S = 3.0
_START_POLL_S = 0.5
_LOG_TAIL_LINES = 20

# Orphans younger than this may belong to a start_host still in flight.
_ORPHAN_GRACE_S = 600.0
# start_host runs the orphan sweep at most this often per instance.
_SWEEP_INTERVAL_S = 300.0
_STOPPED_STATES: frozenset[str] = frozenset({"created", "exited", "dead"})

_API_TIMEOUT_S = 30.0
_PULL_TIMEOUT_S = 900.0

_sweep_lock = threading.Lock()
_last_sweep: dict[str, float] = {}


def reset_sweep_state_for_tests() -> None:
    """Forget when each instance last swept, so tests start fresh."""
    with _sweep_lock:
        _last_sweep.clear()


# ── Errors ─────────────────────────────────────────────


class DockerSandboxError(click.ClickException, SandboxError):
    """A Docker sandbox operation failed; ``reason`` is a stable code for the cause."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{message} (reason: {reason})")
        self.reason = reason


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

    def __init__(self, docker_host: str | None = None) -> None:
        import httpx

        host = docker_host or os.environ.get("DOCKER_HOST") or "unix:///var/run/docker.sock"
        if host.startswith("unix://"):
            transport = httpx.HTTPTransport(uds=host.removeprefix("unix://"))
            self._client = httpx.Client(
                transport=transport, base_url="http://docker", timeout=_API_TIMEOUT_S
            )
        elif host.startswith("tcp://"):
            self._client = httpx.Client(
                base_url=f"http://{host.removeprefix('tcp://')}", timeout=_API_TIMEOUT_S
            )
        else:
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"Docker host '{host}' is not supported; use unix:///path/to/docker.sock "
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
) -> dict[str, Any]:
    """Build the ``/containers/create`` body; every hardening decision lives here."""
    host_config: dict[str, Any] = {
        "Mounts": [{"Type": "volume", "Source": volume, "Target": _HOME_DIR, "ReadOnly": False}],
        "ReadonlyRootfs": True,
        "Tmpfs": {
            "/tmp": f"rw,nosuid,nodev,size={_TMP_SIZE_MB}m",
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


def _host_command(
    *,
    server_url: str,
    host_id: str,
    repos: Sequence[RepoWorkspace],
    host_config: dict[str, object] | None,
) -> list[str]:
    """Prepare the workspace in a child shell, then exec the host under Docker's init."""
    prep = _render_workspace_prep_command(_WORKSPACE, repos, server_url, host_id, host_config)[2]
    # The child shell keeps prep-only state (GIT_CONFIG_GLOBAL, its EXIT trap) out of the host.
    script = (
        f"bash -c {shlex.quote(prep)} || exit $?\n"
        f"exec zof-neutral host --server {shlex.quote(server_url)}"
    )
    return ["bash", "-lc", script]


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


# ── Launcher ───────────────────────────────────────────


class DockerSandboxLauncher(SandboxHostLauncher):
    """Server-managed hosts in hardened per-session Docker containers."""

    provider: ClassVar[str] = "docker"
    supports_cli_bootstrap: ClassVar[bool] = False
    can_resume: ClassVar[bool] = False

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            cli_bootstrap=False,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=False,
            programmatic_terminate=True,
            classifies_runner_by_agent=True,
            multi_repo=True,
            git_clone_options=True,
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
        engine: DockerEngine | None = None,
        sleep: Callable[[float], None] = time.sleep,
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
        instance = instance or os.environ.get(INSTANCE_ENV_VAR) or "default"
        if not _INSTANCE_RE.fullmatch(instance):
            raise DockerSandboxError(
                REASON_CONFIG_INVALID,
                f"docker sandbox instance '{instance}' must be 1-63 letters, digits, "
                "'.', '_' or '-'",
            )
        self._image = image
        self._env_names = tuple(env) if env is not None else None
        self._network = network
        self._runtime = runtime
        self._cpus = cpus or _DEFAULT_CPUS
        self._memory_mb = memory_mb or _DEFAULT_MEMORY_MB
        self._pids_limit = pids_limit or _DEFAULT_PIDS_LIMIT
        self._instance = instance
        self._server_container = server_container
        self._docker_host = docker_host
        self._engine = engine
        self._sleep = sleep

    # ── config ──────────────────────────────────────────

    def _client(self) -> DockerEngine:
        if self._engine is None:
            self._engine = HttpDockerEngine(self._docker_host)
        return self._engine

    def _resolve_image(self) -> str:
        return self._image or os.environ.get(HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def _resolve_env(self) -> dict[str, str]:
        if self._env_names is not None:
            names: Sequence[str] = self._env_names
        else:
            raw = os.environ.get(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "")
            names = [name.strip() for name in raw.split(",") if name.strip()]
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
            resolved[name] = value
        return resolved

    def _base_labels(self) -> dict[str, str]:
        return {_MANAGED_BY_LABEL: _MANAGED_BY_VALUE, _INSTANCE_LABEL: self._instance}

    def _labels(self, sandbox_id: str) -> dict[str, str]:
        return self._base_labels() | {_SANDBOX_LABEL: sandbox_id, _ROLE_LABEL: _ROLE_VALUE}

    @staticmethod
    def _network_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-net"

    @staticmethod
    def _volume_name(sandbox_id: str) -> str:
        return f"{sandbox_id}-home"

    @staticmethod
    def _check_sandbox_id(sandbox_id: str) -> None:
        if not _NAME_RE.fullmatch(sandbox_id):
            raise DockerSandboxError(
                REASON_INVALID_SANDBOX_ID, f"'{sandbox_id}' is not a docker sandbox id"
            )

    def _resolve_runtime(self, engine: DockerEngine) -> str | None:
        try:
            info = engine.info()
        except DockerUnavailableError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_UNAVAILABLE,
                "cannot reach the Docker daemon. Mount the Docker socket into the server "
                f"container or set sandbox.docker.docker_host ({exc})",
            ) from None
        except DockerApiError as exc:
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR, f"the Docker daemon refused /info ({exc})"
            ) from None
        runtimes = info.get("Runtimes") or {}
        has_gvisor = isinstance(runtimes, dict) and "runsc" in runtimes
        if self._runtime == "default":
            return None
        if self._runtime == "runsc" and not has_gvisor:
            raise DockerSandboxError(
                REASON_RUNTIME_UNAVAILABLE,
                "sandbox.docker.runtime is 'runsc' but the Docker daemon has no runsc runtime; "
                "install gVisor and register it in daemon.json, or use runtime: auto",
            )
        return "runsc" if has_gvisor else None

    def _resolve_server_container(self, engine: DockerEngine) -> str | None:
        name = self._server_container
        if name is None and _running_in_container():
            name = socket.gethostname()
        if name is None:
            if self._network == "none":
                raise DockerSandboxError(
                    REASON_SERVER_CONTAINER_NOT_FOUND,
                    "network mode 'none' needs the server to run in a container on the same "
                    "Docker daemon; set sandbox.docker.server_container or use network: egress",
                )
            return None
        if engine.inspect_container(name) is None:
            raise DockerSandboxError(
                REASON_SERVER_CONTAINER_NOT_FOUND,
                f"server container '{name}' was not found on the Docker daemon; set "
                "sandbox.docker.server_container to the server's container name",
            )
        return name

    # ── lifecycle ───────────────────────────────────────

    def prepare(self) -> None:
        """Check the daemon is reachable and the requested runtime exists."""
        self._resolve_runtime(self._client())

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
    ) -> str:
        """Create the volume, network and container, start the host, return the workspace."""
        self._check_sandbox_id(sandbox_id)
        server_host = urlsplit(server_url).hostname or ""
        if not server_host or _is_loopback_host(server_host):
            raise DockerSandboxError(
                REASON_SERVER_URL_UNREACHABLE,
                f"sandbox server_url '{server_url}' points at loopback, which inside a sandbox "
                "is the sandbox itself; use the server's container name, e.g. "
                "http://zof-neutral:8000",
            )
        if on_stage is not None:
            on_stage("starting")
        engine = self._client()
        runtime = self._resolve_runtime(engine)
        self._maybe_sweep_orphans()
        env = self._resolve_env() | {
            "HOME": _HOME_DIR,
            MANAGED_SANDBOX_ENV_VAR: "1",
            HOST_ID_ENV_VAR: host_id,
            HOST_NAME_ENV_VAR: host_name,
            HOST_TOKEN_ENV_VAR: token,
        }
        server_container = self._resolve_server_container(engine)
        labels = self._labels(sandbox_id)
        if agent_name and _NAME_RE.fullmatch(agent_name):
            labels[_AGENT_LABEL] = agent_name
        image = self._resolve_image()
        network = self._network_name(sandbox_id)
        volume = self._volume_name(sandbox_id)
        spec = build_container_spec(
            image=image,
            command=_host_command(
                server_url=server_url, host_id=host_id, repos=repos, host_config=host_config
            ),
            env=env,
            labels=labels,
            volume=volume,
            network=network,
            cpus=self._cpus,
            memory_mb=self._memory_mb,
            pids_limit=self._pids_limit,
            runtime=runtime,
        )
        click.echo(
            f"▸ Creating Docker sandbox '{sandbox_id}' from {image} "
            f"(network: {self._network}, runtime: {runtime or 'default'})"
        )
        try:
            engine.create_volume(volume, labels)
            engine.create_network(network, internal=self._network == "none", labels=labels)
            if server_container is not None:
                engine.connect_network(network, server_container, [server_host])
            self._create_container(engine, sandbox_id, image, spec)
            engine.start_container(sandbox_id)
            self._wait_started(engine, sandbox_id, token)
        except DockerSandboxError:
            self._best_effort_teardown(sandbox_id)
            raise
        except DockerApiError as exc:
            self._best_effort_teardown(sandbox_id)
            raise DockerSandboxError(
                REASON_DOCKER_API_ERROR,
                f"the Docker daemon refused to start sandbox '{sandbox_id}': {exc.detail}",
            ) from None
        except DockerUnavailableError as exc:
            self._best_effort_teardown(sandbox_id)
            raise DockerSandboxError(
                REASON_DOCKER_UNAVAILABLE,
                f"lost the Docker daemon while starting sandbox '{sandbox_id}' ({exc})",
            ) from None
        click.echo(f"  → container '{sandbox_id}' is starting the host")
        return f"{_WORKSPACE}/{repos[0].repo_name}" if len(repos) == 1 else _WORKSPACE

    def _create_container(
        self, engine: DockerEngine, sandbox_id: str, image: str, spec: dict[str, Any]
    ) -> None:
        try:
            engine.create_container(sandbox_id, spec)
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
        engine.create_container(sandbox_id, spec)

    def _wait_started(self, engine: DockerEngine, sandbox_id: str, token: str) -> None:
        for attempt in range(round(_START_SETTLE_S / _START_POLL_S) + 1):
            state = (engine.inspect_container(sandbox_id) or {}).get("State") or {}
            status = state.get("Status")
            if status in ("exited", "dead") or status is None:
                try:
                    tail = engine.container_logs(sandbox_id, _LOG_TAIL_LINES)
                except (DockerApiError, DockerUnavailableError):
                    tail = ""
                tail = tail.replace(token, "***").strip() if token else tail.strip()
                raise DockerSandboxError(
                    REASON_HOST_EXITED,
                    f"sandbox '{sandbox_id}' stopped right after starting "
                    f"(exit code {state.get('ExitCode', 'unknown')})"
                    + (f":\n{tail}" if tail else ""),
                )
            if attempt * _START_POLL_S < _START_SETTLE_S:
                self._sleep(_START_POLL_S)

    def _remove_network(self, engine: DockerEngine, network: str) -> None:
        details = engine.inspect_network(network)
        if details is None:
            return
        # The server (and anything else) must leave before the network can go.
        for container in sorted((details.get("Containers") or {}).keys()):
            engine.disconnect_network(network, container)
        engine.remove_network(network)

    def _teardown_steps(self, sandbox_id: str) -> list[tuple[str, Callable[[], object]]]:
        engine = self._client()
        network = self._network_name(sandbox_id)
        volume = self._volume_name(sandbox_id)
        return [
            ("container", lambda: engine.remove_container(sandbox_id)),
            ("network", lambda: self._remove_network(engine, network)),
            ("volume", lambda: engine.remove_volume(volume)),
        ]

    def _best_effort_teardown(self, sandbox_id: str) -> None:
        for kind, step in self._teardown_steps(sandbox_id):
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
        """Remove the container, network and volume; anything already gone counts as removed."""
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

    # ── orphan sweep ────────────────────────────────────

    def _maybe_sweep_orphans(self) -> None:
        now = time.monotonic()
        with _sweep_lock:
            last = _last_sweep.get(self._instance)
            if last is not None and now - last < _SWEEP_INTERVAL_S:
                return
            _last_sweep[self._instance] = now
        try:
            removed = self.sweep_orphans()
        except Exception:
            _logger.warning("docker sandbox orphan sweep failed; retrying later", exc_info=True)
            return
        if removed:
            _logger.info("removed %d orphaned docker sandbox(es): %s", len(removed), removed)

    def sweep_orphans(self, *, now: float | None = None) -> list[str]:
        """
        Remove this instance's stopped sandboxes and leftover networks or volumes.

        Running containers are left to the server's managed-sandbox reaper, which
        knows which sessions are live. Objects younger than the grace period are
        skipped because a start may still be creating them.
        """
        engine = self._client()
        now = time.time() if now is None else now
        cutoff = now - _ORPHAN_GRACE_S
        base = self._base_labels()
        candidates: set[str] = set()
        with_container: set[str] = set()
        for container in engine.list_containers(base):
            sandbox_id = (container.get("Labels") or {}).get(_SANDBOX_LABEL)
            if not sandbox_id:
                continue
            with_container.add(sandbox_id)
            created = container.get("Created")
            old = isinstance(created, (int, float)) and created <= cutoff
            if container.get("State") in _STOPPED_STATES and old:
                candidates.add(sandbox_id)
        for item, created_key in (
            *((net, "Created") for net in engine.list_networks(base)),
            *((vol, "CreatedAt") for vol in engine.list_volumes(base)),
        ):
            sandbox_id = (item.get("Labels") or {}).get(_SANDBOX_LABEL)
            if not sandbox_id or sandbox_id in with_container:
                continue
            created_at = _parse_rfc3339(item.get(created_key))
            if created_at is not None and created_at <= cutoff:
                candidates.add(sandbox_id)
        removed: list[str] = []
        for sandbox_id in sorted(candidates):
            if not _NAME_RE.fullmatch(sandbox_id):
                continue
            try:
                self.terminate(sandbox_id)
            except DockerSandboxError as exc:
                _logger.warning("orphan sweep could not remove %s: %s", sandbox_id, exc.message)
                continue
            removed.append(sandbox_id)
        return removed

    def diagnose(self) -> list[tuple[bool, str]]:
        """Readiness checks for ``zof-neutral sandbox docker-check``, as (ok, message) pairs."""
        results: list[tuple[bool, str]] = []
        engine = self._client()
        try:
            runtime = self._resolve_runtime(engine)
        except DockerSandboxError as exc:
            return [(False, exc.message)]
        results.append((True, "Docker daemon is reachable"))
        results.append(
            (
                True,
                "gVisor (runsc) will isolate sandboxes"
                if runtime == "runsc"
                else "sandboxes use the default runtime (install gVisor for stronger isolation)",
            )
        )
        try:
            server = self._resolve_server_container(engine)
        except DockerSandboxError as exc:
            results.append((False, exc.message))
        else:
            results.append(
                (
                    True,
                    f"server container '{server}' joins each sandbox network"
                    if server
                    else "server runs outside Docker; sandboxes reach it over egress",
                )
            )
        results.append((True, f"network mode '{self._network}', instance '{self._instance}'"))
        return results
