"""Unit tests for the Docker sandbox launcher, driven by an in-memory engine."""

from __future__ import annotations

import re
import time
from typing import Any

import pytest

from zof_neutral.harnesses.codex_native.bridge import CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.docker import (
    DockerApiError,
    DockerSandboxError,
    DockerSandboxLauncher,
    DockerUnavailableError,
    build_container_spec,
    parse_image_reference,
)
from zof_neutral.onboarding.sandboxes.types import SandboxError

SERVER_URL = "http://zof-neutral:8000"


class FakeEngine:
    """Records every Engine API call and keeps containers, networks and volumes in memory."""

    def __init__(self, *, runtimes: tuple[str, ...] = ("runc",)) -> None:
        self.runtimes = runtimes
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

    def _maybe_fail(self, op: str) -> None:
        self.calls.append((op, ""))
        if op in self.fail:
            raise self.fail[op]

    def info(self) -> dict[str, Any]:
        self._maybe_fail("info")
        return {"Runtimes": {name: {} for name in self.runtimes}}

    def pull_image(self, image: str) -> None:
        self._maybe_fail("pull_image")
        self.pulled.append(image)
        self.images.add(image)

    def create_volume(self, name: str, labels: dict[str, str]) -> None:
        self._maybe_fail("create_volume")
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

    def inspect_container(self, name: str) -> dict[str, Any] | None:
        if name in self.known_containers:
            return {"Id": name, "Name": f"/{name}", "State": {"Status": "running"}}
        container = self.containers.get(name)
        if container is None:
            return None
        return {
            "Id": f"id-{name}",
            "State": {"Status": container["State"], "ExitCode": container["ExitCode"]},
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


@pytest.fixture(autouse=True)
def _reset_sweep_clock() -> None:
    docker_sbx.reset_sweep_state_for_tests()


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
    assert script.index(export) < script.index("exec zof-neutral host")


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


def test_start_host_runtime_auto_falls_back_without_gvisor() -> None:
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
    monkeypatch.setenv("EXAMPLE_API_KEY", "secret-model-key")
    engine = FakeEngine()
    engine.exit_after_start = (1, "boom: bad token launch-token-value key=secret-model-key\n")
    launcher = _launcher(engine, env=["EXAMPLE_API_KEY"])
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, sandbox_id)
    err = excinfo.value
    assert err.reason == "host_exited"
    assert "boom" in err.message
    assert "launch-token-value" not in err.message
    assert "secret-model-key" not in err.message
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
    monkeypatch.setenv("EXAMPLE_API_KEY", "value-1")
    engine = FakeEngine()
    launcher = _launcher(engine, env=["EXAMPLE_API_KEY"])
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert "EXAMPLE_API_KEY=value-1" in engine.containers[sandbox_id]["Spec"]["Env"]


def test_start_host_env_passthrough_missing_name_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXAMPLE_MISSING", raising=False)
    launcher = _launcher(FakeEngine(), env=["EXAMPLE_MISSING"])
    with pytest.raises(DockerSandboxError) as excinfo:
        _start(launcher, launcher.provision("s"))
    assert excinfo.value.reason == "config_invalid"
    assert "EXAMPLE_MISSING" in excinfo.value.message


def test_start_host_env_passthrough_reserved_name_fails() -> None:
    launcher = _launcher(FakeEngine(), env=["HOME"])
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


def test_start_host_sweeps_orphans_at_most_once_per_interval() -> None:
    engine = FakeEngine()
    _orphan(engine, "zof-neutral-dead-3", state="exited")
    launcher = _launcher(engine)
    _start(launcher, launcher.provision("a"))
    assert "zof-neutral-dead-3" not in engine.containers
    _orphan(engine, "zof-neutral-dead-4", state="exited")
    _start(launcher, launcher.provision("b"))
    assert "zof-neutral-dead-4" in engine.containers  # rate-limited


def test_start_host_survives_a_failing_sweep() -> None:
    engine = FakeEngine()
    engine.fail["list_containers"] = DockerApiError(500, "list failed")
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert engine.containers[sandbox_id]["State"] == "running"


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
