"""Unit tests for the Docker sandbox launcher, driven by an in-memory engine."""

from __future__ import annotations

import copy
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import pytest

from zof_neutral.harnesses.codex_native.bridge import CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.base import SandboxGoneError
from zof_neutral.onboarding.sandboxes.docker import (
    DockerApiError,
    DockerSandboxError,
    DockerSandboxLauncher,
    DockerUnavailableError,
    build_container_spec,
    parse_image_reference,
)
from zof_neutral.onboarding.sandboxes.types import (
    RepoWorkspace,
    SandboxCapacityError,
    SandboxError,
)

SERVER_URL = "http://zof-neutral:8000"


class FakeEngine:
    """Records every Engine API call and keeps containers, networks and volumes in memory."""

    def __init__(
        self,
        *,
        runtimes: tuple[str, ...] = ("runc",),
        security_options: tuple[str, ...] = ("name=seccomp,profile=builtin", "name=rootless"),
    ) -> None:
        self.runtimes = runtimes
        self.security_options = security_options
        self.calls: list[tuple[str, str]] = []
        self.containers: dict[str, dict[str, Any]] = {}
        self.networks: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}
        self.known_containers: set[str] = {"server-container"}
        self.images: set[str] = set()
        self.pulled: list[str] = []
        self.fail: dict[str, Exception] = {}
        self.exit_after_start: tuple[int, str] | None = None
        self.gateway_logs = "gateway ready\n"
        self.closed = False
        # Each container's address on each network it joins, as the daemon assigns it.
        self.addresses: dict[tuple[str, str], str] = {}
        self.no_addresses = False

    def _maybe_fail(self, op: str) -> None:
        self.calls.append((op, ""))
        if op in self.fail:
            raise self.fail[op]

    def info(self) -> dict[str, Any]:
        self._maybe_fail("info")
        return {
            "Runtimes": {name: {} for name in self.runtimes},
            "SecurityOptions": list(self.security_options),
        }

    def pull_image(self, image: str) -> None:
        self._maybe_fail("pull_image")
        self.pulled.append(image)
        self.images.add(image)

    def create_volume(self, name: str, labels: dict[str, str]) -> None:
        self._maybe_fail("create_volume")
        # Docker keeps an existing volume, labels included.
        if name in self.volumes:
            return
        self.volumes[name] = {"Name": name, "Labels": labels, "CreatedAt": "2020-01-01T00:00:00Z"}

    def remove_volume(self, name: str) -> bool:
        self._maybe_fail("remove_volume")
        return self.volumes.pop(name, None) is not None

    def list_volumes(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return [v for v in self.volumes.values() if labels.items() <= v["Labels"].items()]

    def create_network(self, name: str, *, internal: bool, labels: dict[str, str]) -> None:
        self._maybe_fail("create_network")
        if name in self.networks:
            raise DockerApiError(409, f"network with name {name} already exists")
        self.networks[name] = {
            "Name": name,
            "Internal": internal,
            "Labels": labels,
            "Containers": {},
            "Created": "2020-01-01T00:00:00.123456789Z",
            "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]},
        }

    def inspect_network(self, name: str) -> dict[str, Any] | None:
        return self.networks.get(name)

    def connect_network(self, network: str, container: str, aliases: list[str]) -> None:
        self._maybe_fail("connect_network")
        if container in self.networks[network]["Containers"]:
            raise DockerApiError(403, f"endpoint with name {container} already exists")
        self.networks[network]["Containers"][container] = {"Aliases": aliases}

    def disconnect_network(self, network: str, container: str) -> bool:
        self._maybe_fail("disconnect_network")
        net = self.networks.get(network)
        if net is None:
            return False
        return net["Containers"].pop(container, None) is not None

    def remove_network(self, name: str) -> bool:
        self._maybe_fail("remove_network")
        net = self.networks.get(name)
        if net is None:
            return False
        if net["Containers"]:
            raise DockerApiError(403, "network has active endpoints")
        del self.networks[name]
        return True

    def list_networks(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        return [n for n in self.networks.values() if labels.items() <= n["Labels"].items()]

    def create_container(self, name: str, spec: dict[str, Any]) -> str:
        self._maybe_fail("create_container")
        if spec["Image"] not in self.images:
            raise DockerApiError(404, f"No such image: {spec['Image']}")
        self.containers[name] = {
            "Name": name,
            "Spec": spec,
            "Labels": spec["Labels"],
            "State": "created",
            "Created": 0,
            "ExitCode": 0,
            "Logs": "",
        }
        return f"id-{name}"

    def start_container(self, name: str) -> None:
        self._maybe_fail("start_container")
        container = self.containers[name]
        if self.exit_after_start is not None and not name.endswith("-gw"):
            container["State"] = "exited"
            container["ExitCode"], container["Logs"] = self.exit_after_start
        else:
            container["State"] = "running"
            if name.endswith("-gw"):
                container["Logs"] = self.gateway_logs

    def stop_container(self, name: str, grace_s: int) -> bool:
        self._maybe_fail("stop_container")
        container = self.containers.get(name)
        if container is None:
            return False
        if container["State"] == "running":
            container["State"] = "exited"
        return True

    def _network_settings(self, name: str) -> dict[str, Any]:
        mode = (self.containers.get(name) or {}).get("Spec", {}).get("HostConfig", {})
        joined = [
            network
            for network, details in self.networks.items()
            if name in details["Containers"] or mode.get("NetworkMode") == network
        ]
        networks = {}
        for network in joined:
            key = (network, name)
            if key not in self.addresses:
                self.addresses[key] = (
                    f"10.9.{len(self.addresses) // 200}.{len(self.addresses) % 200 + 2}"
                )
            networks[network] = {"IPAddress": "" if self.no_addresses else self.addresses[key]}
        return {"Networks": networks}

    def inspect_container(self, name: str) -> dict[str, Any] | None:
        if name in self.known_containers:
            return {
                "Id": name,
                "Name": f"/{name}",
                "State": {"Status": "running"},
                "NetworkSettings": self._network_settings(name),
            }
        container = self.containers.get(name)
        if container is None:
            return None
        return {
            "Id": f"id-{name}",
            "State": {"Status": container["State"], "ExitCode": container["ExitCode"]},
            "NetworkSettings": self._network_settings(name),
        }

    def container_logs(self, name: str, tail: int) -> str:
        return self.containers[name]["Logs"]

    def remove_container(self, name: str) -> bool:
        self._maybe_fail("remove_container")
        return self.containers.pop(name, None) is not None

    def list_containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        self._maybe_fail("list_containers")
        return [
            {
                "Names": [f"/{c['Name']}"],
                "Labels": c["Labels"],
                "State": c["State"],
                "Created": c["Created"],
            }
            for c in self.containers.values()
            if labels.items() <= c["Labels"].items()
        ]

    def close(self) -> None:
        self.closed = True


def _no_session_objects(engine: FakeEngine) -> bool:
    """Only the shared per-instance gateway network may outlive a sandbox."""
    networks = [n for n in engine.networks if not n.startswith("zof-neutral-gw-")]
    return not engine.containers and not engine.volumes and not networks


def _launcher(engine: FakeEngine, **kwargs: Any) -> DockerSandboxLauncher:
    kwargs.setdefault("server_container", "server-container")
    kwargs.setdefault("instance", "default")
    kwargs.setdefault("image", "example.com/neutral-host:1")
    engine.images.add(kwargs["image"])
    return DockerSandboxLauncher(engine=engine, sleep=lambda _s: None, **kwargs)


def _start(launcher: DockerSandboxLauncher, sandbox_id: str, **kwargs: Any) -> str:
    return launcher.start_host(
        sandbox_id,
        token="launch-token-value",
        host_id="host_1",
        host_name="managed-1",
        server_url=SERVER_URL,
        **kwargs,
    )


# ── hardening ──────────────────────────────────────────


def _spec(**kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "image": "example.com/neutral-host:1",
        "command": ["bash", "-lc", "true"],
        "env": {"HOME": "/sandbox"},
        "labels": {"k": "v"},
        "volume": "vol",
        "network": "net",
        "cpus": 2.0,
        "memory_mb": 4096,
        "pids_limit": 1024,
        "runtime": None,
    }
    args.update(kwargs)
    return build_container_spec(**args)


def test_container_spec_is_locked_down() -> None:
    spec = _spec()
    host = spec["HostConfig"]
    assert spec["User"] == "1000660000:1000660000"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert "CapAdd" not in host
    assert host["Privileged"] is False
    assert "no-new-privileges:true" in host["SecurityOpt"]
    # Docker's default seccomp and AppArmor profiles stay on.
    assert not any("unconfined" in opt for opt in host["SecurityOpt"])
    assert host["PidsLimit"] == 1024
    assert host["Memory"] == 4096 * 1024 * 1024
    assert host["MemorySwap"] == host["Memory"]
    assert host["NanoCpus"] == 2_000_000_000
    assert host["NetworkMode"] == "net"
    assert host["Init"] is True
    assert host["RestartPolicy"] == {"Name": "no"}
    assert set(host["Tmpfs"]) == {"/tmp", "/var/tmp"}
    assert all("nosuid" in opts and "nodev" in opts for opts in host["Tmpfs"].values())
    assert "Runtime" not in host


def test_container_spec_mounts_only_the_workspace_volume() -> None:
    spec = _spec()
    host = spec["HostConfig"]
    assert host["Mounts"] == [
        {"Type": "volume", "Source": "vol", "Target": "/sandbox", "ReadOnly": False}
    ]
    assert not host.get("Binds")
    assert "docker.sock" not in repr(spec)
    for forbidden in ("host", "bridge"):
        assert host["NetworkMode"] != forbidden
    assert host.get("PidMode") in (None, "")
    assert host.get("IpcMode") == "private"
    assert not host.get("Devices")


def test_container_spec_mounts_the_state_volume_outside_home() -> None:
    mounts = _spec(state_volume="state")["HostConfig"]["Mounts"]
    assert mounts[1] == {
        "Type": "volume",
        "Source": "state",
        "Target": "/var/lib/zof-neutral",
        "ReadOnly": False,
    }
    assert not mounts[1]["Target"].startswith(("/sandbox", "/tmp", "/var/tmp"))


def test_container_spec_sets_runtime_when_given() -> None:
    assert _spec(runtime="runsc")["HostConfig"]["Runtime"] == "runsc"


def test_container_spec_env_is_sorted_name_value_pairs() -> None:
    spec = _spec(env={"B": "2", "A": "1"})
    assert spec["Env"] == ["A=1", "B=2"]


# ── start_host ─────────────────────────────────────────


def _env(spec: dict[str, Any]) -> dict[str, str]:
    return dict(item.split("=", 1) for item in spec["Env"])


def test_start_host_creates_isolated_container_network_and_volume() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("managed-abc")
    workspace = _start(launcher, sandbox_id)

    assert workspace == "/sandbox/workspace"
    container = engine.containers[sandbox_id]
    assert container["State"] == "running"
    spec = container["Spec"]
    env = _env(spec)
    assert env["ZOF_NEUTRAL_HOST_TOKEN"] == "launch-token-value"
    assert env["ZOF_NEUTRAL_HOST_ID"] == "host_1"
    assert env["IS_SANDBOX"] == "1"
    assert env["ZOF_NEUTRAL_MANAGED_BOX"] == "1"
    assert env["HOME"] == "/sandbox"
    assert "HTTPS_PROXY" not in env  # network "none": no proxy, no internet
    assert spec["Labels"]["neutral.zof.ai/instance"] == "default"
    assert spec["Labels"]["neutral.zof.ai/sandbox"] == sandbox_id
    assert "zof-neutral host --server" in spec["Cmd"][-1]
    assert f"{sandbox_id}-home" in engine.volumes
    assert f"{sandbox_id}-state" in engine.volumes
    assert [mount["Source"] for mount in spec["HostConfig"]["Mounts"]] == [
        f"{sandbox_id}-home",
        f"{sandbox_id}-state",
    ]

    network = engine.networks[f"{sandbox_id}-net"]
    assert network["Internal"] is True
    # The server never joins a sandbox network; the gateway answers for it.
    assert set(network["Containers"]) == {f"{sandbox_id}-gw"}
    assert network["Containers"][f"{sandbox_id}-gw"] == {"Aliases": ["zof-neutral"]}
    gateway_net = engine.networks["zof-neutral-gw-default"]
    assert gateway_net["Internal"] is False
    assert "server-container" in gateway_net["Containers"]
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert gateway_cmd.endswith("--relay-port 8000 --relay-target server-container:8000")


def test_host_puts_provider_key_bridges_on_the_state_volume_when_writable() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    script = engine.containers[sandbox_id]["Spec"]["Cmd"][-1]
    export = (
        "if [ -w /var/lib/zof-neutral ]; then export "
        f"{CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR}=/var/lib/zof-neutral/codex-native-key; fi"
    )
    assert export in script
    assert script.index(export) < script.index("zof-neutral host --server")


def test_gateway_container_is_locked_down() -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    spec = engine.containers[f"{sandbox_id}-gw"]["Spec"]
    host = spec["HostConfig"]
    assert spec["User"] == "1000660000:1000660000"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert host["Privileged"] is False
    assert host["Mounts"] == []
    assert "docker.sock" not in repr(spec)
    assert host["NetworkMode"] == "zof-neutral-gw-default"
    # Port 8000 needs no low-port sysctl, which gVisor may not support.
    assert "Sysctls" not in host
    assert spec["Labels"]["neutral.zof.ai/role"] == "sandbox-gateway"


def _address(engine: FakeEngine, container: str, network: str) -> str:
    return engine.inspect_container(container)["NetworkSettings"]["Networks"][network]["IPAddress"]


@pytest.mark.parametrize("network", ["none", "egress"])
def test_names_are_pinned_in_hosts_since_gvisor_cannot_reach_docker_dns(network: str) -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine, network=network)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    gateway = f"{sandbox_id}-gw"
    box_network = engine.containers[sandbox_id]["Spec"]["HostConfig"]["NetworkMode"]
    at_gateway = _address(engine, gateway, box_network)
    names = ["zof-neutral", *(["egress-proxy"] if network == "egress" else [])]
    assert engine.containers[sandbox_id]["Spec"]["HostConfig"]["ExtraHosts"] == [
        f"{name}:{at_gateway}" for name in names
    ]
    at_server = _address(engine, "server-container", "zof-neutral-gw-default")
    assert engine.containers[gateway]["Spec"]["HostConfig"]["ExtraHosts"] == [
        "host.docker.internal:host-gateway",
        f"server-container:{at_server}",
    ]


def test_a_server_url_by_address_needs_no_hosts_entry() -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    launcher.start_host(
        sandbox_id,
        token="launch-token-value",
        host_id="host_1",
        host_name="managed-1",
        server_url="http://10.1.2.3:8000",
    )
    assert "ExtraHosts" not in engine.containers[sandbox_id]["Spec"]["HostConfig"]


def test_without_an_address_the_box_still_starts_on_docker_dns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    engine.no_addresses = True
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with caplog.at_level("WARNING"):
        _start(launcher, sandbox_id)
    assert "ExtraHosts" not in engine.containers[sandbox_id]["Spec"]["HostConfig"]
    assert engine.containers[f"{sandbox_id}-gw"]["Spec"]["HostConfig"]["ExtraHosts"] == [
        "host.docker.internal:host-gateway"
    ]
    assert "resolves zof-neutral through Docker DNS" in caplog.text


def test_gateway_runs_under_gvisor_when_the_sandbox_does() -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.containers[sandbox_id]["Spec"]["HostConfig"]["Runtime"] == "runsc"
    assert engine.containers[f"{sandbox_id}-gw"]["Spec"]["HostConfig"]["Runtime"] == "runsc"


def test_gateway_uses_the_default_runtime_without_gvisor() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert "Runtime" not in engine.containers[f"{sandbox_id}-gw"]["Spec"]["HostConfig"]


def test_low_server_port_allows_the_gateway_to_bind_it() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    launcher.start_host(
        sandbox_id, token="t", host_id="h", host_name="n", server_url="http://zof-neutral"
    )
    host = engine.containers[f"{sandbox_id}-gw"]["Spec"]["HostConfig"]
    assert host["Sysctls"] == {"net.ipv4.ip_unprivileged_port_start": "0"}


def test_egress_proxy_denies_host_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_sbx, "_server_addresses", lambda: ["203.0.113.10"])
    engine = FakeEngine()
    launcher = _launcher(engine, network="egress", deny_addresses=["198.51.100.0/24"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    for denied in ("198.51.100.0/24", "203.0.113.10", "172.30.0.1"):
        assert f"--deny {denied}" in gateway_cmd


def test_bad_deny_address_is_a_config_error() -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), deny_addresses=["not-an-ip"])
    assert excinfo.value.reason == "config_invalid"


def test_start_host_egress_mode_routes_through_the_proxy_only() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, network="egress")
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    # Still internal: the sandbox has no route out except the gateway's proxy.
    network = engine.networks[f"{sandbox_id}-net"]
    assert network["Internal"] is True
    assert network["Containers"][f"{sandbox_id}-gw"] == {
        "Aliases": ["zof-neutral", "egress-proxy"]
    }
    env = _env(engine.containers[sandbox_id]["Spec"])
    assert env["HTTPS_PROXY"] == "http://egress-proxy:3128"
    assert env["https_proxy"] == "http://egress-proxy:3128"
    assert "zof-neutral" in env["NO_PROXY"].split(",")
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--proxy-port 3128" in gateway_cmd.rsplit("'", 1)[-1]


def test_https_server_url_relays_port_443() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    launcher.start_host(
        sandbox_id, token="t", host_id="h", host_name="n", server_url="https://neutral.example.com"
    )
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--relay-port 443 --relay-target server-container:443" in gateway_cmd


def test_a_second_sandbox_reuses_the_gateway_network() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    _start(launcher, launcher.provision("a"))
    _start(launcher, launcher.provision("b"))
    assert len([n for n in engine.networks if n.startswith("zof-neutral-gw-")]) == 1


def test_start_host_runtime_auto_picks_gvisor_when_installed() -> None:
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.containers[sandbox_id]["Spec"]["HostConfig"]["Runtime"] == "runsc"


def test_start_host_runtime_auto_falls_back_to_rootless_without_gvisor() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert "Runtime" not in engine.containers[sandbox_id]["Spec"]["HostConfig"]


def test_start_host_runtime_runsc_required_but_missing_fails_clearly() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, runtime="runsc")
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "runtime_unavailable"
    assert _no_session_objects(engine)


def test_start_host_pulls_a_missing_image_then_retries() -> None:
    engine = FakeEngine()
    launcher = DockerSandboxLauncher(
        engine=engine,
        server_container="server-container",
        image="example.com/h:2",
        sleep=lambda _s: None,
    )
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.pulled == ["example.com/h:2"]
    assert engine.containers[sandbox_id]["State"] == "running"


def test_start_host_pull_failure_tears_down_and_names_the_reason() -> None:
    engine = FakeEngine()
    engine.fail["pull_image"] = DockerApiError(404, "manifest unknown")
    launcher = DockerSandboxLauncher(
        engine=engine,
        server_container="server-container",
        image="example.com/h:2",
        sleep=lambda _s: None,
    )
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "image_pull_failed"
    assert "example.com/h:2" in excinfo.value.message
    assert _no_session_objects(engine)


def test_start_host_daemon_unreachable_is_a_clear_error() -> None:
    engine = FakeEngine()
    engine.fail["info"] = DockerUnavailableError("connection refused")
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    err = excinfo.value
    assert err.reason == "docker_unavailable"
    assert isinstance(err, SandboxError)
    assert "Traceback" not in err.format_message()
    assert "docker_unavailable" in err.format_message()


def test_start_host_host_exits_immediately_reports_logs_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXAMPLE_REGION", "passed-through-value")
    engine = FakeEngine()
    engine.exit_after_start = (1, "boom: bad token launch-token-value at=passed-through-value\n")
    launcher = _launcher(engine, env=["EXAMPLE_REGION"])
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, sandbox_id)
    err = excinfo.value
    assert err.reason == "host_exited"
    assert "boom" in err.message
    assert "launch-token-value" not in err.message
    assert "passed-through-value" not in err.message
    assert sandbox_id not in engine.containers
    assert _no_session_objects(engine)


def test_start_host_api_error_mid_create_tears_everything_down() -> None:
    engine = FakeEngine()
    engine.fail["create_container"] = DockerApiError(500, "disk full")
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "docker_api_error"
    assert "disk full" in excinfo.value.message
    assert _no_session_objects(engine)


def test_start_host_rejects_loopback_server_url() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        launcher.start_host(
            launcher.provision("s"),
            token="t",
            host_id="h",
            host_name="n",
            server_url="http://localhost:8000",
        )
    assert excinfo.value.reason == "server_url_unreachable"
    assert not engine.containers


def test_start_host_missing_server_container_is_a_clear_error() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, server_container="missing")
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "server_container_not_found"
    assert not engine.containers


def test_server_outside_docker_is_relayed_by_its_url_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_sbx, "_running_in_container", lambda: False)
    engine = FakeEngine()
    engine.images.add("example.com/neutral-host:1")
    launcher = DockerSandboxLauncher(
        engine=engine,
        image="example.com/neutral-host:1",
        instance="default",
        sleep=lambda _s: None,
    )
    sandbox_id = launcher.provision("s")
    launcher.start_host(
        sandbox_id,
        token="t",
        host_id="h",
        host_name="n",
        server_url="http://host.docker.internal:6767",
    )
    assert engine.networks["zof-neutral-gw-default"]["Containers"] == {}
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--relay-target host.docker.internal:6767" in gateway_cmd


def test_sandbox_waits_for_its_gateway_and_gives_up_clearly() -> None:
    engine = FakeEngine()
    engine.gateway_logs = ""  # never becomes ready
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "gateway_exited"
    assert "did not start" in excinfo.value.message
    assert _no_session_objects(engine)


def test_gateway_exit_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    real_start = engine.start_container

    def start(name: str) -> None:
        real_start(name)
        if name.endswith("-gw"):
            engine.containers[name]["State"] = "exited"
            engine.containers[name]["Logs"] = "bind failed"

    monkeypatch.setattr(engine, "start_container", start)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, sandbox_id)
    assert excinfo.value.reason == "gateway_exited"
    assert "bind failed" in excinfo.value.message
    assert not engine.containers


def test_start_host_env_passthrough_reads_server_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_REGION", "value-1")
    engine = FakeEngine()
    launcher = _launcher(engine, env=["EXAMPLE_REGION"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert "EXAMPLE_REGION=value-1" in engine.containers[sandbox_id]["Spec"]["Env"]


def test_start_host_env_passthrough_missing_name_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXAMPLE_MISSING", raising=False)
    launcher = _launcher(FakeEngine(), env=["EXAMPLE_MISSING"])
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "config_invalid"
    assert "EXAMPLE_MISSING" in excinfo.value.message


@pytest.mark.parametrize("name", ["HOME", "ZOF_NEUTRAL_MANAGED_BOX"])
def test_start_host_env_passthrough_reserved_name_fails(name: str) -> None:
    launcher = _launcher(FakeEngine(), env=[name])
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "config_invalid"


def test_constructor_rejects_unknown_modes() -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), network="host")
    assert excinfo.value.reason == "config_invalid"
    with pytest.raises(DockerSandboxError):
        DockerSandboxLauncher(engine=FakeEngine(), runtime="kata")


def test_provision_names_are_docker_safe_and_unique() -> None:
    launcher = _launcher(FakeEngine())
    first = launcher.provision("Managed Session/ä")
    second = launcher.provision("Managed Session/ä")
    assert first != second
    assert docker_sbx._NAME_RE.fullmatch(first)


def test_start_host_single_repo_returns_clone_dir() -> None:
    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace

    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    repo = RepoWorkspace(url="https://example.com/org/app.git", branch=None, repo_name="app")
    assert _start(launcher, sandbox_id, repos=[repo]) == "/sandbox/workspace/app"
    assert "git clone" in engine.containers[sandbox_id]["Spec"]["Cmd"][-1]


# ── terminate ──────────────────────────────────────────


def test_terminate_removes_everything_but_the_shared_gateway_network() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    launcher.terminate(sandbox_id)
    assert not engine.containers and not engine.volumes
    assert list(engine.networks) == ["zof-neutral-gw-default"]


def test_terminate_when_already_gone_is_success() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    launcher.terminate("zof-neutral-gone-0000")
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    launcher.terminate(sandbox_id)
    launcher.terminate(sandbox_id)  # second call: everything already gone


def test_terminate_partially_gone_still_removes_the_rest() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    del engine.containers[sandbox_id]  # removed out of band
    launcher.terminate(sandbox_id)
    assert not engine.containers and not engine.volumes
    assert f"{sandbox_id}-net" not in engine.networks


def test_terminate_attempts_every_step_and_reports_a_reason() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    engine.fail["remove_container"] = DockerApiError(500, "daemon busy")
    with pytest.raises(DockerSandboxError) as excinfo:
        launcher.terminate(sandbox_id)
    assert excinfo.value.reason == "teardown_failed"
    # The network and volume steps still ran despite the container failure.
    assert ("remove_network", "") in engine.calls
    assert ("remove_volume", "") in engine.calls


def test_terminate_daemon_unreachable_is_a_clear_error() -> None:
    engine = FakeEngine()
    engine.fail["remove_container"] = DockerUnavailableError("no socket")
    engine.fail["remove_network"] = DockerUnavailableError("no socket")
    engine.fail["remove_volume"] = DockerUnavailableError("no socket")
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        launcher.terminate("zof-neutral-s-0000")
    assert excinfo.value.reason == "teardown_failed"


def test_terminate_rejects_a_malformed_id() -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        _launcher(FakeEngine()).terminate("../etc")
    assert excinfo.value.reason == "invalid_sandbox_id"


# ── orphan sweep ───────────────────────────────────────


def _orphan(engine: FakeEngine, sandbox_id: str, *, state: str, instance: str = "default") -> None:
    labels = {
        "neutral.zof.ai/managed-by": "zof-neutral",
        "neutral.zof.ai/instance": instance,
        "neutral.zof.ai/sandbox": sandbox_id,
    }
    for name, role, container_state in (
        (sandbox_id, "sandbox-host", state),
        (f"{sandbox_id}-gw", "sandbox-gateway", "running"),
    ):
        engine.containers[name] = {
            "Name": name,
            "Spec": {},
            "Labels": labels | {"neutral.zof.ai/role": role},
            "State": container_state,
            "Created": 0,
            "ExitCode": 0,
            "Logs": "",
        }
    engine.create_network(f"{sandbox_id}-net", internal=True, labels=labels)
    engine.create_volume(f"{sandbox_id}-home", labels)
    engine.create_volume(f"{sandbox_id}-state", labels)


def test_sweep_removes_stopped_sandboxes_of_this_instance_only() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-dead-1", state="exited")
    _orphan(engine, "zof-neutral-live-1", state="running")
    _orphan(engine, "zof-neutral-other-1", state="exited", instance="other")
    launcher = _launcher(engine)
    removed = launcher.sweep_orphans(now=time.time())
    assert removed == ["zof-neutral-dead-1"]
    assert "zof-neutral-dead-1" not in engine.containers
    assert "zof-neutral-dead-1-gw" not in engine.containers
    assert "zof-neutral-live-1-gw" in engine.containers
    assert "zof-neutral-dead-1-net" not in engine.networks
    assert "zof-neutral-live-1" in engine.containers
    assert "zof-neutral-other-1" in engine.containers


def test_sweep_removes_leftover_networks_and_volumes_without_a_container() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-half-1", state="exited")
    del engine.containers["zof-neutral-half-1"]
    removed = _launcher(engine).sweep_orphans(now=time.time())
    assert removed == ["zof-neutral-half-1"]
    assert _no_session_objects(engine)


def test_sweep_spares_young_resources_that_may_still_be_starting() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-new-1", state="created")
    engine.containers["zof-neutral-new-1"]["Created"] = 1_000
    del engine.networks["zof-neutral-new-1-net"]
    del engine.volumes["zof-neutral-new-1-home"]
    del engine.volumes["zof-neutral-new-1-state"]
    assert _launcher(engine).sweep_orphans(now=1_010) == []
    assert "zof-neutral-new-1" in engine.containers


def test_sweep_is_idempotent_when_resources_vanish_mid_sweep() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-dead-2", state="dead")
    launcher = _launcher(engine)
    assert launcher.sweep_orphans(now=time.time()) == ["zof-neutral-dead-2"]
    assert launcher.sweep_orphans(now=time.time()) == []


def test_starting_a_box_leaves_every_other_box_to_the_servers_upkeep() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-dead-3", state="exited")
    launcher = _launcher(engine)
    _start(launcher, launcher.provision("a"))
    assert "zof-neutral-dead-3" in engine.containers
    launcher.run_maintenance()
    assert "zof-neutral-dead-3" not in engine.containers


# ── helpers ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("alpine", ("alpine", "latest")),
        ("alpine:3.20", ("alpine", "3.20")),
        ("registry.example.com:5000/a/b:1", ("registry.example.com:5000/a/b", "1")),
        ("registry.example.com:5000/a/b", ("registry.example.com:5000/a/b", "latest")),
        ("example.com/a@sha256:abc", ("example.com/a@sha256:abc", None)),
    ],
)
def test_parse_image_reference(ref: str, expected: tuple[str, str | None]) -> None:
    assert parse_image_reference(ref) == expected


def test_registry_lists_docker_provider() -> None:
    from zof_neutral.onboarding.sandboxes import available_providers, get_launcher

    assert "docker" in available_providers()
    assert get_launcher("docker").provider == "docker"


def test_capabilities_are_managed_only() -> None:
    caps = _launcher(FakeEngine()).capabilities
    assert caps.managed_launch is True
    assert caps.cli_bootstrap is False
    assert caps.programmatic_terminate is True
    assert caps.resume_stopped is True
    assert caps.pauses_only_on_stop is True


# ── stop and resume ────────────────────────────────────


def _stopped(launcher: DockerSandboxLauncher, **kwargs: Any) -> str:
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, **kwargs)
    launcher.stop(sandbox_id)
    return sandbox_id


def test_stopping_a_box_frees_its_slot_and_keeps_its_files() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=1)
    sandbox_id = _stopped(launcher)
    assert launcher.is_running(sandbox_id) is False
    assert f"{sandbox_id}-gw" not in engine.containers
    assert f"{sandbox_id}-net" not in engine.networks
    assert {f"{sandbox_id}-home", f"{sandbox_id}-state"} <= set(engine.volumes)
    launcher.stop(sandbox_id)  # an already stopped box counts as success
    _start(launcher, launcher.provision("next"))


def test_a_resumed_box_starts_on_the_same_files_with_its_remaining_lifetime() -> None:
    engine = FakeEngine()
    now = [1_000.0]
    launcher = _launcher(engine, max_lifetime_s=500, clock=lambda: now[0])
    sandbox_id = _stopped(launcher)
    home = engine.volumes[f"{sandbox_id}-home"]
    now[0] = 1_200.0
    launcher.resume(sandbox_id)
    repo = RepoWorkspace(url="https://example.com/o/app.git", branch=None, repo_name="app")
    assert _start(launcher, sandbox_id, repos=[repo]) == "/sandbox/workspace/app"
    box = engine.containers[sandbox_id]
    assert box["State"] == "running"
    assert engine.volumes[f"{sandbox_id}-home"] is home
    assert box["Labels"]["neutral.zof.ai/expires-at"] == "1500"
    assert "-k 30 300 zof-neutral host" in box["Spec"]["Cmd"][-1]
    # The checkout may hold unsaved work, or be gone on purpose: never clone over it.
    assert "git clone" not in box["Spec"]["Cmd"][-1]


def test_a_box_without_its_files_or_past_its_lifetime_is_gone() -> None:
    engine = FakeEngine()
    now = [1_000.0]
    launcher = _launcher(engine, max_lifetime_s=500, clock=lambda: now[0])
    sandbox_id = _stopped(launcher)
    now[0] = 1_500.0
    with pytest.raises(SandboxGoneError):
        launcher.resume(sandbox_id)
    now[0] = 1_100.0
    del engine.volumes[f"{sandbox_id}-home"]
    for call in (launcher.resume, launcher.stop):
        with pytest.raises(SandboxGoneError):
            call(sandbox_id)


@pytest.mark.parametrize("step", ["create_container", "start_container", "create_network"])
def test_a_failed_restart_keeps_the_files(step: str) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = _stopped(launcher)
    launcher.resume(sandbox_id)
    engine.fail[step] = DockerApiError(500, "boom")
    with pytest.raises(DockerSandboxError):
        _start(launcher, sandbox_id)
    assert {f"{sandbox_id}-home", f"{sandbox_id}-state"} <= set(engine.volumes)
    engine.fail.clear()
    assert _launcher(engine).sweep_orphans(now=time.time() + 3_600) == []
    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id)
    assert launcher.is_running(sandbox_id) is True


@pytest.mark.parametrize("step", ["start_container", "create_container"])
def test_a_failed_restart_frees_its_slot(step: str) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=1)
    sandbox_id = _stopped(launcher)
    launcher.resume(sandbox_id)
    original = getattr(engine, step)

    def fail(name: str, *args: Any) -> Any:
        if name == sandbox_id:
            raise DockerApiError(500, "boom")
        return original(name, *args)

    setattr(engine, step, fail)
    with pytest.raises(DockerSandboxError):
        _start(launcher, sandbox_id)
    setattr(engine, step, original)
    assert engine.containers == {}
    assert {f"{sandbox_id}-home", f"{sandbox_id}-state"} <= set(engine.volumes)
    # Known to be stopped, so the session's next message wakes it.
    assert launcher.is_running(sandbox_id) is False
    _start(launcher, launcher.provision("next"))


def _cut_short(engine: FakeEngine, launcher: DockerSandboxLauncher) -> str:
    """A server that died between creating a waking box's container and starting it."""
    sandbox_id = _stopped(launcher)
    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id)
    engine.containers[sandbox_id]["State"] = "created"
    return sandbox_id


def test_a_box_created_but_never_started_stops_holding_its_slot() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=1)
    sandbox_id = _cut_short(engine, launcher)
    engine.containers[sandbox_id]["Created"] = time.time()  # another server may start it still
    with pytest.raises(SandboxCapacityError):
        _start(launcher, launcher.provision("early"))
    engine.containers[sandbox_id]["Created"] = time.time() - 600
    _start(launcher, launcher.provision("next"))


def test_the_sweep_clears_a_restart_cut_short_but_keeps_its_files() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = _cut_short(engine, launcher)
    now = time.time()
    with docker_sbx._changing_box(sandbox_id):
        launcher.sweep_orphans(now=now + 3_600)
    assert sandbox_id in engine.containers
    assert launcher.sweep_orphans(now=now + 3_600) == []
    assert engine.containers == {}
    assert f"{sandbox_id}-net" not in engine.networks
    assert {f"{sandbox_id}-home", f"{sandbox_id}-state"} <= set(engine.volumes)
    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id)


def test_a_box_that_died_on_its_own_keeps_its_files_until_its_lifetime_ends() -> None:
    # As when the Docker daemon or the machine restarts.
    engine = FakeEngine()
    now = time.time()
    launcher = _launcher(engine, max_lifetime_s=10_000, clock=lambda: now)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    for container in engine.containers.values():
        container["State"] = "exited"
    assert launcher.sweep_orphans(now=now + 3_600) == []
    assert f"{sandbox_id}-gw" not in engine.containers
    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id)
    engine.containers[sandbox_id]["State"] = "exited"
    assert launcher.sweep_orphans(now=now + 10_001) == [sandbox_id]
    assert _no_session_objects(engine)


def test_the_host_starts_without_reading_the_boxs_own_shell_profile() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = _stopped(launcher)
    _start(launcher, sandbox_id)
    shell, flag, script = engine.containers[sandbox_id]["Spec"]["Cmd"]
    assert (shell, flag) == ("bash", "-c")
    # The image's own profile puts zof-neutral on PATH.
    assert script.startswith("[ -r /etc/profile ] && . /etc/profile\n")


def test_waking_survives_a_broken_git_config(tmp_path: Any) -> None:
    import subprocess

    (tmp_path / ".gitconfig").write_text("[user\nname = broken")
    script = docker_sbx._reset_git_proxy_command("server") + (
        "git config --global --add credential.helper test"
    )
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    subprocess.run(["bash", "-ec", script], check=True, env=env)
    assert (tmp_path / ".gitconfig.unreadable").read_text() == "[user\nname = broken"


def test_a_box_that_cannot_be_stopped_is_left_working() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    engine.fail["stop_container"] = DockerApiError(500, "boom")
    with pytest.raises(DockerSandboxError):
        launcher.stop(sandbox_id)
    assert launcher.is_running(sandbox_id) is True
    assert f"{sandbox_id}-gw" in engine.containers


def test_a_restart_needs_a_free_slot_but_does_not_count_its_own() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=1)
    sandbox_id = _stopped(launcher)
    other = launcher.provision("other")
    _start(launcher, other)
    launcher.resume(sandbox_id)
    with pytest.raises(SandboxCapacityError):
        _start(launcher, sandbox_id)
    assert f"{sandbox_id}-home" in engine.volumes
    launcher.stop(other)
    _start(launcher, sandbox_id)
    # The server lost its connection to a box that still runs: it may replace itself.
    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id)


def test_sweep_keeps_a_stopped_box_until_its_lifetime_ends() -> None:
    engine = FakeEngine()
    now = time.time()
    launcher = _launcher(engine, max_lifetime_s=10_000, clock=lambda: now)
    sandbox_id = _stopped(launcher)
    assert launcher.sweep_orphans(now=now + 9_000) == []
    # A restart cut short can leave only the files; those are kept too.
    del engine.containers[sandbox_id]
    assert launcher.sweep_orphans(now=now + 9_000) == []
    assert launcher.sweep_orphans(now=now + 10_001) == [sandbox_id]
    assert _no_session_objects(engine)


def test_removing_a_stopped_box_leaves_nothing_behind() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    launcher.terminate(_stopped(launcher))
    assert _no_session_objects(engine)


def test_sweep_leaves_a_box_alone_while_it_is_being_started_or_stopped() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-busy-1", state="exited")
    launcher = _launcher(engine)
    with docker_sbx._changing_box("zof-neutral-busy-1"):
        assert launcher.sweep_orphans(now=time.time()) == []
    assert launcher.sweep_orphans(now=time.time()) == ["zof-neutral-busy-1"]


def test_a_stop_waits_for_a_start_in_progress() -> None:
    import threading

    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    with docker_sbx._changing_box(sandbox_id):
        stopping = threading.Thread(target=launcher.stop, args=(sandbox_id,))
        stopping.start()
        stopping.join(timeout=0.2)
        assert stopping.is_alive() and launcher.is_running(sandbox_id) is True
    stopping.join(timeout=5)
    assert launcher.is_running(sandbox_id) is False


# ── instance id and Docker host ────────────────────────


def test_instance_id_is_random_persisted_and_shared(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_INSTANCE", raising=False)
    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: tmp_path / "data")
    first = DockerSandboxLauncher(engine=FakeEngine())._instance_id()
    second = DockerSandboxLauncher(engine=FakeEngine())._instance_id()
    assert first == second
    assert first != "default"
    assert re.fullmatch(r"zn-[0-9a-f]{12}", first)
    assert (tmp_path / "data" / "docker-sandbox-instance").read_text().strip() == first
    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: tmp_path / "other")
    assert DockerSandboxLauncher(engine=FakeEngine())._instance_id() != first


def test_instance_id_unwritable_data_dir_is_a_clear_error(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_INSTANCE", raising=False)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: blocker / "data")
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine())._instance_id()
    assert excinfo.value.reason == "config_invalid"


def test_tcp_docker_host_without_tls_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    with pytest.raises(DockerSandboxError) as excinfo:
        docker_sbx.HttpDockerEngine("tcp://docker-proxy:2375")
    assert excinfo.value.reason == "config_invalid"
    assert "TLS" in excinfo.value.message
    docker_sbx.HttpDockerEngine("tcp://docker-proxy:2375", allow_insecure_tcp=True).close()


# ── docker-check ───────────────────────────────────────

_GOOD_PROBE = "direct-blocked\nserver-reachable\nmetadata-blocked\nprivate-blocked\ninternet-ok\n"


def test_probe_passes_when_the_sandbox_is_isolated() -> None:
    engine = FakeEngine()
    engine.exit_after_start = (0, _GOOD_PROBE)
    launcher = _launcher(engine, network="egress")
    results = launcher.diagnose(server_url=SERVER_URL)
    assert all(ok for ok, _ in results), results
    assert any("metadata" in message for _, message in results)
    assert _no_session_objects(engine)  # the probe sandbox is removed


def test_probe_fails_when_metadata_is_reachable() -> None:
    engine = FakeEngine()
    engine.exit_after_start = (0, _GOOD_PROBE.replace("metadata-blocked", "metadata-open"))
    launcher = _launcher(engine, network="egress")
    failed = [message for ok, message in launcher.diagnose(server_url=SERVER_URL) if not ok]
    assert len(failed) == 1
    assert "169.254.169.254" in failed[0]


def test_probe_fails_with_a_direct_route_out() -> None:
    engine = FakeEngine()
    engine.exit_after_start = (0, "direct-open\nserver-reachable\n")
    failed = [m for ok, m in _launcher(engine).diagnose(server_url=SERVER_URL) if not ok]
    assert failed and "direct route" in failed[0]


def _objects(engine: FakeEngine) -> Any:
    return copy.deepcopy((engine.containers, engine.networks, engine.volumes))


@pytest.mark.parametrize("network", ["none", "egress"])
def test_the_check_changes_no_sandbox_of_the_running_server(network: str) -> None:
    engine = FakeEngine()
    # Not started here, as the server is another process: its proxies are unknown to this one.
    instance = f"checked-{network}"
    _orphan(engine, "zof-neutral-live-1", state="running", instance=instance)
    _orphan(engine, "zof-neutral-dead-1", state="exited", instance=instance)
    engine.containers["zof-neutral-live-1"]["Labels"]["neutral.zof.ai/credential-proxy"] = (
        "server-container:4100"
    )
    launcher = _launcher(engine, instance=instance, network=network)
    launcher._ensure_gateway_network(engine, "server-container")
    before = _objects(engine)
    engine.exit_after_start = (0, _GOOD_PROBE)
    results = launcher.diagnose(server_url=SERVER_URL)
    assert all(ok for ok, _ in results), results
    live = engine.containers.get("zof-neutral-live-1")
    assert live is not None and live["State"] == "running"
    assert _objects(engine) == before


def test_the_servers_upkeep_leaves_a_probe_in_progress() -> None:
    class SlowPull(FakeEngine):
        def pull_image(self, image: str) -> None:
            upkeep(0)
            super().pull_image(image)

    engine = SlowPull()
    server, check = _launcher(engine), _launcher(engine)
    engine.images.clear()
    seen: list[int] = []

    def upkeep(_seconds: float) -> None:
        before = _objects(engine)
        # As late as the slowest image pull allows.
        assert server.sweep_orphans(now=time.time() + 960) == []
        assert _objects(engine) == before
        seen.append(len(engine.containers))
        for name, container in engine.containers.items():
            if not name.endswith("-gw"):
                container |= {"State": "exited", "Logs": _GOOD_PROBE}

    check._sleep = upkeep
    results = check.diagnose(server_url=SERVER_URL)
    assert all(ok for ok, _ in results), results
    assert seen == [0, 2] and _no_session_objects(engine)


def test_an_interrupted_probe_is_removed_by_the_servers_upkeep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()
    engine.exit_after_start = (0, _GOOD_PROBE)
    check = _launcher(engine)
    # The process was killed, so nothing after the probe ran.
    monkeypatch.setattr(check, "_best_effort_teardown", lambda _sandbox_id: None)
    check.diagnose(server_url=SERVER_URL)
    assert not _no_session_objects(engine)
    # Its host container may be the part that was never created.
    [probe] = [name for name in engine.containers if not name.endswith("-gw")]
    del engine.containers[probe]
    server = _launcher(engine)
    assert server.sweep_orphans(now=time.time() + 60) == []
    assert server.sweep_orphans(now=time.time() + 1_260) == [probe]
    assert _no_session_objects(engine)


def test_the_check_says_when_every_place_is_in_use_and_starts_nothing() -> None:
    engine = FakeEngine()
    _running_sandbox(engine, "zof-neutral-a-1", instance="default", state="running")
    before = _objects(engine)
    results = _launcher(engine, max_concurrent=1).diagnose(server_url=SERVER_URL)
    assert [message for ok, message in results if not ok] == [
        "every sandbox place on this Docker host is in use (sandbox.docker.max_concurrent: 1), "
        "so no test sandbox was started and nothing was stopped; run the check again when a "
        "session ends"
    ]
    assert _objects(engine) == before


def test_a_probe_takes_no_place_from_a_session() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=1)
    started: list[str] = []

    def session_starts(_seconds: float) -> None:
        if not started:
            started.append(launcher.provision("s"))
            _start(launcher, started[0])
        for name, container in engine.containers.items():
            if "-probe-" in name and not name.endswith("-gw"):
                container |= {"State": "exited", "Logs": _GOOD_PROBE}

    check = _launcher(engine, max_concurrent=1)
    check._sleep = session_starts
    assert all(ok for ok, _ in check.diagnose(server_url=SERVER_URL))
    assert engine.containers[started[0]]["State"] == "running"


def _fake_engine_factory(engine: FakeEngine) -> Any:
    return lambda _host=None, **_kwargs: engine


def test_docker_check_reports_an_unreachable_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    engine = FakeEngine()
    engine.fail["info"] = DockerUnavailableError("connection refused")
    monkeypatch.setattr(docker_sbx, "HttpDockerEngine", _fake_engine_factory(engine))
    result = CliRunner().invoke(
        sandbox, ["docker-check", "--server-container", "server-container"]
    )
    assert result.exit_code == 1
    assert "docker_unavailable" in result.output
    assert "Is Docker running?" in result.output
    assert "Traceback" not in result.output


def test_docker_check_runs_the_probe_and_prints_config(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: tmp_path)
    monkeypatch.setattr(docker_sbx.time, "sleep", lambda _s: None)
    engine = FakeEngine(runtimes=("runc", "runsc"))
    engine.images.add(docker_sbx.DEFAULT_HOST_IMAGE)
    engine.exit_after_start = (0, _GOOD_PROBE)
    monkeypatch.setattr(docker_sbx, "HttpDockerEngine", _fake_engine_factory(engine))
    result = CliRunner().invoke(
        sandbox,
        ["docker-check", "--server-container", "server-container", "--network", "egress"],
    )
    assert result.exit_code == 0, result.output
    assert "gVisor" in result.output
    assert "cloud metadata" in result.output
    assert "provider: docker" in result.output


@pytest.mark.parametrize("shape", ["single", "listed", "shared"])
def test_docker_check_uses_the_servers_sandbox_settings_and_flags_win(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    settings = {
        "image": "registry.example.com/host:1",
        "instance": "team",
        "network": "egress",
        "egress_allow_hosts": ["example.com"],
        "server_container": "from-config",
    }
    entry = {"provider": "docker", "docker": settings}
    others = [{"provider": "kubernetes"}]
    section = {
        "server_url": SERVER_URL,
        **{
            "single": entry,
            "listed": {"providers": [entry, *others]},
            # A block beside the list applies to its entry, as it does on the server.
            "shared": {"docker": settings, "providers": [{"provider": "docker"}, *others]},
        }[shape],
    }
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"sandbox": section}))
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG", str(config))
    seen: list[tuple[Any, str]] = []

    def diagnose(self: Any, *, server_url: str, probe: bool) -> list[tuple[bool, str]]:
        seen.append((self, server_url))
        return [(True, "checked")]

    monkeypatch.setattr(docker_sbx.DockerSandboxLauncher, "diagnose", diagnose)

    result = CliRunner().invoke(sandbox, ["docker-check"])
    assert result.exit_code == 0, result.output
    assert "Add this to the server config" not in result.output
    flags = ["--network", "none", "--server-container", "mine", "--server-url", "http://other:1"]
    result = CliRunner().invoke(sandbox, ["docker-check", *flags])
    assert result.exit_code == 0, result.output

    (configured, url), (flagged, flagged_url) = seen
    assert configured._resolve_image() == flagged._resolve_image() == "registry.example.com/host:1"
    assert configured._instance_id() == flagged._instance_id() == "team"
    assert (configured._network, configured._server_container) == ("egress", "from-config")
    assert (flagged._network, flagged._server_container) == ("none", "mine")
    assert (url, flagged_url) == (SERVER_URL, "http://other:1")


@pytest.mark.parametrize("scheme", ["tcp://", "ssh://", ""])
@pytest.mark.parametrize("insecure", [False, True])
@pytest.mark.parametrize("password", ["FAKE-PASSWORD", "FAKE/PASS@WORD"])
def test_docker_check_never_shows_a_docker_hosts_password(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scheme: str,
    insecure: bool,
    password: str,
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    caplog.set_level("DEBUG")
    args = ["docker-check", "--docker-host", f"{scheme}user:{password}@127.0.0.1:1", "--no-probe"]
    result = CliRunner().invoke(sandbox, [*args, *(["--allow-insecure-tcp"] if insecure else [])])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "FAKE" not in result.output + caplog.text
    assert "WORD" not in result.output + caplog.text


def test_a_docker_hosts_sign_in_is_sent_but_kept_out_of_its_address() -> None:
    engine = docker_sbx.HttpDockerEngine(
        "tcp://user:FAKE-PASSWORD@docker-proxy:2375", allow_insecure_tcp=True
    )
    request = engine._client.build_request("GET", "/info")
    signed = next(engine._client.auth.auth_flow(request))
    assert "FAKE" not in str(request.url)
    assert signed.headers["Authorization"].startswith("Basic ")
    engine.close()


def test_docker_check_reports_a_server_config_it_cannot_use(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {"sandbox": {"provider": "docker", "server_url": SERVER_URL, "docker": {"imag": "x"}}}
        )
    )
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG", str(config))
    result = CliRunner().invoke(sandbox, ["docker-check"])
    assert result.exit_code == 1
    assert "imag" in result.output
    assert "Traceback" not in result.output


# ── isolation ──────────────────────────────────────────

_ROOTFUL = ("name=seccomp,profile=builtin", "name=cgroupns")


@pytest.mark.parametrize(
    ("runtimes", "options", "runtime", "isolation"),
    [
        (("runc", "runsc"), _ROOTFUL, "runsc", "gVisor"),
        (("runc", "runsc"), ("name=rootless",), "runsc", "gVisor"),
        (("runc",), ("name=seccomp,profile=builtin", "name=rootless"), None, "rootless"),
        (("runc",), ("name=userns",), None, "user namespaces"),
    ],
)
def test_auto_picks_the_strongest_isolation_the_daemon_has(
    runtimes: tuple[str, ...],
    options: tuple[str, ...],
    runtime: str | None,
    isolation: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine = FakeEngine(runtimes=runtimes, security_options=options)
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.containers[sandbox_id]["Spec"]["HostConfig"].get("Runtime") == runtime
    assert f"isolation: {isolation}" in capsys.readouterr().out


def test_plain_rootful_docker_is_refused_before_anything_is_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", raising=False)
    engine = FakeEngine(security_options=_ROOTFUL)
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    err = excinfo.value
    assert err.reason == "isolation_unavailable"
    for remedy in ("gVisor", "rootless", "userns-remap", "allow_shared_kernel"):
        assert remedy in err.message
    assert not engine.containers
    assert not engine.volumes


def test_prepare_refuses_plain_rootful_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", raising=False)
    launcher = _launcher(FakeEngine(security_options=_ROOTFUL))
    with pytest.raises(DockerSandboxError) as excinfo:
        launcher.prepare()
    assert excinfo.value.reason == "isolation_unavailable"


def test_runtime_default_still_needs_rootless_or_userns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", raising=False)
    engine = FakeEngine(runtimes=("runc", "runsc"), security_options=_ROOTFUL)
    with pytest.raises(DockerSandboxError) as excinfo:
        _launcher(engine, runtime="default").prepare()
    assert excinfo.value.reason == "isolation_unavailable"


def test_shared_kernel_runs_only_when_explicitly_allowed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine = FakeEngine(security_options=_ROOTFUL)
    launcher = _launcher(engine, allow_shared_kernel=True)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert "Runtime" not in engine.containers[sandbox_id]["Spec"]["HostConfig"]
    assert "isolation: shared kernel" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_shared_kernel_allowed_by_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", value)
    _launcher(FakeEngine(security_options=_ROOTFUL)).prepare()


@pytest.mark.parametrize("value", ["", "0", "false", "maybe"])
def test_shared_kernel_env_other_values_keep_refusing(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", value)
    with pytest.raises(DockerSandboxError):
        _launcher(FakeEngine(security_options=_ROOTFUL)).prepare()


def test_diagnose_names_the_isolation_and_the_shared_kernel_risk() -> None:
    launcher = _launcher(FakeEngine(security_options=_ROOTFUL), allow_shared_kernel=True)
    messages = " ".join(message for _, message in launcher.diagnose(probe=False))
    assert "shared kernel" in messages
    rootless = _launcher(FakeEngine())
    assert "rootless" in " ".join(m for _, m in rootless.diagnose(probe=False))


def test_gateway_is_never_given_the_docker_socket_or_host_mounts() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    for name in (sandbox_id, f"{sandbox_id}-gw"):
        spec = engine.containers[name]["Spec"]
        host = spec["HostConfig"]
        assert "docker.sock" not in repr(spec)
        assert not host.get("Binds")
        assert all(mount["Type"] == "volume" for mount in host["Mounts"])
        assert host["CapDrop"] == ["ALL"]
        assert "no-new-privileges:true" in host["SecurityOpt"]
        assert host["ReadonlyRootfs"] is True
        assert spec["User"] == "1000660000:1000660000"
        assert host["PidsLimit"] > 0 and host["Memory"] > 0 and host["NanoCpus"] > 0


# ── no credentials through env ─────────────────────────

_CREDENTIAL_NAMES = [
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "AZURE_OPENAI_AD_TOKEN",
    "GEMINI_API_KEY",
    "ZOF_HOST_MODEL_TOKEN",
    "GIT_TOKEN",
    "GH_TOKEN",
    "GITHUB_PAT",
    "AWS_SECRET_ACCESS_KEY",
    "DB_PASSWORD",
    "SOME_CREDENTIALS",
    "OPENAIAPIKEY",
    "my_private_key",
    "SERVICE_BEARER",
]


@pytest.mark.parametrize("name", _CREDENTIAL_NAMES)
def test_env_passthrough_refuses_credential_names(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "value-that-must-stay-out")
    engine = FakeEngine()
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=engine, env=[name])
    err = excinfo.value
    assert err.reason == "credential_env_refused"
    assert name in err.message
    assert "value-that-must-stay-out" not in err.message


@pytest.mark.parametrize("name", _CREDENTIAL_NAMES[:3])
def test_env_passthrough_from_server_env_refuses_credential_names(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "value-that-must-stay-out")
    monkeypatch.setenv("ZOF_NEUTRAL_DOCKER_SANDBOX_ENV", f"EXAMPLE_REGION,{name}")
    monkeypatch.setenv("EXAMPLE_REGION", "eu")
    engine = FakeEngine()
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "credential_env_refused"
    assert not engine.containers


@pytest.mark.parametrize(
    "name", ["EXAMPLE_REGION", "GIT_AUTHOR_NAME", "NODE_OPTIONS", "TZ", "PIP_INDEX_URL"]
)
def test_env_passthrough_allows_plain_settings(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "x")
    engine = FakeEngine()
    launcher = _launcher(engine, env=[name])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert f"{name}=x" in engine.containers[sandbox_id]["Spec"]["Env"]


@pytest.mark.parametrize("network", ["none", "egress"])
def test_no_model_key_reaches_any_container_env(
    monkeypatch: pytest.MonkeyPatch, network: str
) -> None:
    for name in _CREDENTIAL_NAMES:
        monkeypatch.setenv(name, f"server-side-{name}")
    engine = FakeEngine()
    launcher = _launcher(engine, network=network)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    for container in engine.containers.values():
        env = _env(container["Spec"])
        assert not set(env) & set(_CREDENTIAL_NAMES)
        assert not any(value.startswith("server-side-") for value in env.values())
    # The launch token is the only credential left; step 7b moves it out of env.
    host_env = _env(engine.containers[sandbox_id]["Spec"])
    credentials = {n for n in host_env if docker_sbx.is_credential_env_name(n)}
    assert credentials == {"ZOF_NEUTRAL_HOST_TOKEN"}
    gateway_env = _env(engine.containers[f"{sandbox_id}-gw"]["Spec"])
    assert "ZOF_NEUTRAL_HOST_TOKEN" not in gateway_env


# ── lifetime and liveness ──────────────────────────────


def test_sandbox_has_a_default_lifetime_enforced_inside_and_labelled() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, clock=lambda: 1_000.0)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    spec = engine.containers[sandbox_id]["Spec"]
    assert "exec timeout -s TERM -k 30 86400 zof-neutral host --server" in spec["Cmd"][-1]
    assert spec["Labels"]["neutral.zof.ai/expires-at"] == str(1_000 + 86_400)


def test_lifetime_is_configurable() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_lifetime_s=3_600, clock=lambda: 50.0)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    spec = engine.containers[sandbox_id]["Spec"]
    assert "exec timeout -s TERM -k 30 3600 zof-neutral host" in spec["Cmd"][-1]
    assert spec["Labels"]["neutral.zof.ai/expires-at"] == "3650"


@pytest.mark.parametrize("value", [0, -1, 30 * 24 * 3600 + 1])
def test_lifetime_out_of_range_is_a_config_error(value: int) -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), max_lifetime_s=value)
    assert excinfo.value.reason == "config_invalid"


def test_sweep_removes_running_sandboxes_past_their_lifetime() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-old-1", state="running")
    _orphan(engine, "zof-neutral-young-1", state="running")
    _orphan(engine, "zof-neutral-unlabelled-1", state="running")
    for name, expires in (("zof-neutral-old-1", "1000"), ("zof-neutral-young-1", "5000")):
        engine.containers[name]["Labels"]["neutral.zof.ai/expires-at"] = expires
    removed = _launcher(engine).sweep_orphans(now=2_000)
    assert removed == ["zof-neutral-old-1"]
    assert "zof-neutral-young-1" in engine.containers
    assert "zof-neutral-unlabelled-1" in engine.containers


def test_sweep_ignores_a_malformed_expiry_label() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-odd-1", state="running")
    engine.containers["zof-neutral-odd-1"]["Labels"]["neutral.zof.ai/expires-at"] = "soon"
    assert _launcher(engine).sweep_orphans(now=10**12) == []


def test_is_running_reports_the_container_state() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert launcher.is_running(sandbox_id) is True
    engine.containers[sandbox_id]["State"] = "exited"
    assert launcher.is_running(sandbox_id) is False
    engine.containers[sandbox_id]["State"] = "dead"
    assert launcher.is_running(sandbox_id) is False


def test_is_running_is_unknown_for_a_sandbox_this_daemon_does_not_hold() -> None:
    """Another replica's daemon may hold it, so a miss here must not read as stopped."""
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    assert launcher.is_running(sandbox_id) is None
    _start(launcher, sandbox_id)
    launcher.terminate(sandbox_id)
    assert launcher.is_running(sandbox_id) is None


def test_is_running_is_unknown_when_the_daemon_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)

    def down(_name: str) -> None:
        raise DockerUnavailableError("connection refused")

    monkeypatch.setattr(engine, "inspect_container", down)
    assert launcher.is_running("zof-neutral-s-1") is None
    assert launcher.is_running("../bad") is None


def test_docker_check_accepts_allow_shared_kernel(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: tmp_path)
    monkeypatch.delenv("ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL", raising=False)
    engine = FakeEngine(security_options=_ROOTFUL)
    monkeypatch.setattr(docker_sbx, "HttpDockerEngine", _fake_engine_factory(engine))
    args = ["docker-check", "--server-container", "server-container", "--no-probe"]
    refused = CliRunner().invoke(sandbox, args)
    assert refused.exit_code == 1
    assert "isolation_unavailable" in refused.output
    allowed = CliRunner().invoke(sandbox, [*args, "--allow-shared-kernel"])
    assert allowed.exit_code == 0, allowed.output
    assert "allow_shared_kernel: true" in allowed.output


# ── review follow-ups ──────────────────────────────────


def test_maintenance_removes_expired_running_sandboxes() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-stopped-agent-1", state="running")
    engine.containers["zof-neutral-stopped-agent-1"]["Labels"]["neutral.zof.ai/expires-at"] = "10"
    launcher = _launcher(engine)
    assert launcher.maintenance_interval_s is not None and launcher.maintenance_interval_s <= 60
    launcher.run_maintenance()
    assert "zof-neutral-stopped-agent-1" not in engine.containers


def test_parse_docker_sets_a_maintenance_interval() -> None:
    from zof_neutral.server.managed_hosts import parse_sandbox_config

    cfg = parse_sandbox_config({"provider": "docker", "server_url": SERVER_URL})
    assert cfg is not None
    assert cfg.default.maintenance_interval_s == 60


def test_shared_kernel_opt_in_logs_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    launcher = _launcher(FakeEngine(security_options=_ROOTFUL), allow_shared_kernel=True)
    with caplog.at_level("WARNING", logger="zof_neutral.onboarding.sandboxes.docker"):
        launcher.prepare()
    assert any(
        r.levelname == "WARNING" and "shared kernel" in r.getMessage() for r in caplog.records
    )


def test_docker_check_marks_the_shared_kernel_as_a_warning(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli_sandbox import sandbox

    monkeypatch.setattr(docker_sbx, "_resolve_data_dir", lambda: tmp_path)
    engine = FakeEngine(security_options=_ROOTFUL)
    monkeypatch.setattr(docker_sbx, "HttpDockerEngine", _fake_engine_factory(engine))
    result = CliRunner().invoke(
        sandbox,
        [
            "docker-check",
            "--server-container",
            "server-container",
            "--no-probe",
            "--allow-shared-kernel",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "WARNING" in result.output and "shared kernel" in result.output


@pytest.mark.parametrize(
    "name",
    [
        "OPENAIKEY",
        "GITHUBPAT",
        "DB_PASS",
        "MYSQL_PWD",
        "SMTPPASSWD",
        "MYSECRETVALUE",
        "XTOKENX",
        "SIGNINGKEYID",
    ],
)
def test_env_refusal_catches_names_without_separators(name: str) -> None:
    assert docker_sbx.is_credential_env_name(name)
    with pytest.raises(DockerSandboxError):
        DockerSandboxLauncher(engine=FakeEngine(), env=[name])


@pytest.mark.parametrize(
    "value",
    [
        "https://user:pass@registry.example.com/simple",
        "https://ghp_abc@github.com/org/repo.git",
        "postgres://app:pw@db:5432/x",
    ],
)
def test_env_value_with_url_credentials_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("EXAMPLE_INDEX_URL", value)
    engine = FakeEngine()
    launcher = _launcher(engine, env=["EXAMPLE_INDEX_URL"])
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "credential_env_refused"
    assert "EXAMPLE_INDEX_URL" in excinfo.value.message
    assert value not in excinfo.value.message
    assert not engine.containers


def test_env_value_url_without_credentials_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_INDEX_URL", "https://registry.example.com/simple?a=b@c")
    engine = FakeEngine()
    launcher = _launcher(engine, env=["EXAMPLE_INDEX_URL"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert sandbox_id in engine.containers


# ── capacity, tmpfs and env scrub ──────────────────────


def _running_sandbox(engine: FakeEngine, sandbox_id: str, *, instance: str, state: str) -> None:
    _orphan(engine, sandbox_id, state=state, instance=instance)


def test_launch_is_refused_at_the_host_wide_cap() -> None:
    engine = FakeEngine()
    # Another server instance on the same daemon counts too: the cap is per host.
    _running_sandbox(engine, "zof-neutral-a-1", instance="default", state="running")
    _running_sandbox(engine, "zof-neutral-b-1", instance="other", state="running")
    _running_sandbox(engine, "zof-neutral-c-1", instance="default", state="exited")
    launcher = _launcher(engine, max_concurrent=2)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    err = excinfo.value
    assert err.reason == "sandbox_at_capacity"
    assert "try again shortly" in err.message
    assert not [c for c in engine.containers if c.startswith("zof-neutral-s-")]


def test_launch_proceeds_below_the_cap() -> None:
    engine = FakeEngine()
    _running_sandbox(engine, "zof-neutral-a-1", instance="default", state="running")
    launcher = _launcher(engine, max_concurrent=2)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.containers[sandbox_id]["State"] == "running"


def test_default_cap_is_four() -> None:
    engine = FakeEngine()
    for i in range(4):
        _running_sandbox(engine, f"zof-neutral-r-{i}", instance="default", state="running")
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "sandbox_at_capacity"


def test_cap_zero_refuses_every_launch() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, max_concurrent=0)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "sandbox_at_capacity"
    # No slot will ever free up, so idle sandboxes must not be stopped for one.
    assert not isinstance(excinfo.value, SandboxCapacityError)
    assert not engine.containers


def test_cap_holds_across_launcher_instances_racing(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    engine = FakeEngine()
    launchers = [_launcher(engine, max_concurrent=1) for _ in range(4)]
    results: list[str] = []

    def go(launcher: DockerSandboxLauncher) -> None:
        try:
            _start(launcher, launcher.provision("s"))
            results.append("ok")
        except DockerSandboxError as exc:
            results.append(exc.reason)

    threads = [threading.Thread(target=go, args=(launcher,)) for launcher in launchers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [
        "ok",
        "sandbox_at_capacity",
        "sandbox_at_capacity",
        "sandbox_at_capacity",
    ]


@pytest.mark.parametrize("value", [-1, 1001])
def test_bad_cap_is_a_config_error(value: int) -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), max_concurrent=value)
    assert excinfo.value.reason == "config_invalid"


def test_tmp_is_noexec() -> None:
    tmpfs = _spec()["HostConfig"]["Tmpfs"]
    for path in ("/tmp", "/var/tmp"):
        options = tmpfs[path].split(",")
        assert {"rw", "noexec", "nosuid", "nodev"} <= set(options)
        assert any(o.startswith("size=") for o in options)


def test_container_env_is_exactly_the_allowed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing from the server's own environment passes unless named.
    monkeypatch.setenv("SOME_SERVER_SETTING", "x")
    monkeypatch.setenv("DATABASE_URL", "postgres://app:pw@db/x")
    engine = FakeEngine()
    launcher = _launcher(engine, env=["TZ"])
    monkeypatch.setenv("TZ", "UTC")
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert set(_env(engine.containers[sandbox_id]["Spec"])) == {
        "HOME",
        "IS_SANDBOX",
        "ZOF_NEUTRAL_MANAGED_BOX",
        "ZOF_NEUTRAL_HOST_ID",
        "ZOF_NEUTRAL_HOST_NAME",
        "ZOF_NEUTRAL_HOST_TOKEN",
        "TZ",
    }
    assert set(_env(engine.containers[f"{sandbox_id}-gw"]["Spec"])) == {"PYTHONDONTWRITEBYTECODE"}


def test_capacity_check_fails_closed_when_the_daemon_cannot_list() -> None:
    engine = FakeEngine()
    engine.fail["list_containers"] = DockerApiError(500, "list failed")
    launcher = _launcher(engine)
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "docker_api_error"
    assert not engine.containers


# ── egress allow-list ──────────────────────────────────


def test_egress_allow_list_reaches_the_gateway() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, network="egress", egress_allow_hosts=["github.com", "*.pypi.org"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--restrict-hosts --allow-host github.com --allow-host '*.pypi.org'" in cmd


def test_no_allow_list_passes_no_allow_flag() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, network="egress")
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    args = cmd.rpartition("--relay-port")[2]
    assert "--allow-host" not in args and "--restrict-hosts" not in args


def test_empty_allow_list_restricts_to_nothing() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine, network="egress", egress_allow_hosts=[])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    args = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1].rpartition("--relay-port")[2]
    assert "--restrict-hosts" in args and "--allow-host" not in args


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        "*",
        "*.",
        "http://github.com",
        "git hub.com",
        "a/b",
        "**.x.org",
        "x.*.org",
        "1.1.1.1",
        "*.0.0.1",
        "*.10",
        "::1",
    ],
)
def test_bad_allow_list_entry_is_a_config_error(pattern: str) -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), network="egress", egress_allow_hosts=[pattern])
    assert excinfo.value.reason == "config_invalid"


def test_allow_list_needs_egress_mode() -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), egress_allow_hosts=["github.com"])
    assert excinfo.value.reason == "config_invalid"
    assert "network: egress" in excinfo.value.message


def test_a_gvisor_egress_gateway_gets_its_own_resolvers(monkeypatch: pytest.MonkeyPatch) -> None:
    """gVisor can't reach Docker's embedded DNS, so the proxy resolves names itself."""
    monkeypatch.setattr(docker_sbx, "_host_resolvers", lambda: ["168.63.129.16"])
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine, network="egress")
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)

    cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--dns 168.63.129.16" in cmd


def test_configured_egress_resolvers_win(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_sbx, "_host_resolvers", lambda: ["168.63.129.16"])
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine, network="egress", egress_dns=["9.9.9.9"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)

    cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--dns 9.9.9.9" in cmd and "168.63.129.16" not in cmd


def test_without_host_resolvers_gvisor_uses_dockers_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(docker_sbx, "_host_resolvers", list)
    engine = FakeEngine(runtimes=("runc", "runsc"))
    launcher = _launcher(engine, network="egress")
    sandbox_id = launcher.provision("s")
    with caplog.at_level("WARNING"):
        _start(launcher, sandbox_id)

    cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "--dns 8.8.8.8 --dns 8.8.4.4" in cmd
    assert "8.8.8.8, 8.8.4.4" in caplog.text
    assert "sandbox.docker.egress_dns" in caplog.text


@pytest.mark.parametrize(("runtimes", "network"), [((), "egress"), (("runc", "runsc"), "none")])
def test_docker_dns_is_kept_where_it_works(runtimes: tuple[str, ...], network: str) -> None:
    engine = FakeEngine(runtimes=runtimes) if runtimes else FakeEngine()
    launcher = _launcher(engine, network=network)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)

    args = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1].rpartition("--relay-port")[2]
    assert "--dns" not in args


@pytest.mark.parametrize("entry", ["dns.example", "1.1.1.1/32", ""])
def test_a_bad_egress_resolver_is_a_config_error(entry: str) -> None:
    with pytest.raises(DockerSandboxError) as excinfo:
        DockerSandboxLauncher(engine=FakeEngine(), network="egress", egress_dns=[entry])
    assert excinfo.value.reason == "config_invalid"


def test_host_resolvers_skip_loopback(tmp_path: Path) -> None:
    resolv = tmp_path / "resolv.conf"
    resolv.write_text(
        "nameserver 127.0.0.11\nnameserver 10.0.0.2\noptions ndots:0\nnameserver ::1\n"
    )

    assert docker_sbx._host_resolvers(resolv) == ["10.0.0.2"]
