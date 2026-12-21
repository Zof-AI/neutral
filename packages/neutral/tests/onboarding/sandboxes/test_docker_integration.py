"""Runs the hardened container spec on a real Docker daemon; skipped when none is reachable."""

from __future__ import annotations

import time
from typing import Any

import pytest

from zof_neutral.onboarding.sandboxes.docker import (
    DockerApiError,
    DockerSandboxLauncher,
    DockerUnavailableError,
    HttpDockerEngine,
    build_container_spec,
)

_IMAGE = "alpine:3.20"


def _docker_reachable() -> bool:
    try:
        engine = HttpDockerEngine()
    except Exception:
        return False
    try:
        engine.info()
    except (DockerApiError, DockerUnavailableError):
        return False
    finally:
        engine.close()
    return True


pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(not _docker_reachable(), reason="needs a reachable Docker daemon"),
]


def test_hardened_container_runs_locked_down_and_tears_down_idempotently() -> None:
    engine = HttpDockerEngine()
    launcher = DockerSandboxLauncher(engine=engine, instance="it-test", network="egress")
    sandbox_id = launcher.provision("it")
    labels = launcher._labels(sandbox_id)
    network, volume = f"{sandbox_id}-net", f"{sandbox_id}-home"
    try:
        engine.pull_image(_IMAGE)
        engine.create_volume(volume, labels)
        engine.create_network(network, internal=True, labels=labels)
        probe = (
            "id -u; "
            "touch /probe 2>/dev/null && echo rootfs-writable || echo rootfs-readonly; "
            "touch /tmp/probe && echo tmp-writable; "
            "grep -E '^(CapEff|NoNewPrivs)' /proc/self/status; "
            "test -S /var/run/docker.sock && echo socket-present || echo socket-absent"
        )
        spec = build_container_spec(
            image=_IMAGE,
            command=["sh", "-c", probe],
            env={"HOME": "/sandbox"},
            labels=labels,
            volume=volume,
            network=network,
            cpus=0.5,
            memory_mb=128,
            pids_limit=64,
            runtime=None,
        )
        engine.create_container(sandbox_id, spec)
        engine.start_container(sandbox_id)
        for _ in range(60):
            state = (engine.inspect_container(sandbox_id) or {}).get("State") or {}
            if state.get("Status") == "exited":
                break
            time.sleep(0.5)
        output = engine.container_logs(sandbox_id, 50)
        assert "1000660000" in output
        assert "rootfs-readonly" in output
        assert "tmp-writable" in output
        assert "CapEff:\t0000000000000000" in output
        assert "NoNewPrivs:\t1" in output
        assert "socket-absent" in output
    finally:
        launcher.terminate(sandbox_id)
    assert engine.inspect_container(sandbox_id) is None
    assert engine.inspect_network(network) is None
    launcher.terminate(sandbox_id)  # already gone: still success
    engine.close()


def test_probe_confirms_isolation_on_a_real_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from zof_neutral.onboarding.sandboxes import docker as docker_sbx

    # The test process is the "server", running on the Docker host itself.
    monkeypatch.setattr(docker_sbx, "_running_in_container", lambda: False)
    import threading

    listener = socket.socket()
    listener.bind(("0.0.0.0", 0))
    listener.listen()
    port = listener.getsockname()[1]

    def accept() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.close()

    threading.Thread(target=accept, daemon=True).start()
    engine = HttpDockerEngine()
    # Test daemons (Docker Desktop, CI runners) are plain rootful Docker.
    launcher = DockerSandboxLauncher(
        engine=engine,
        image="python:3.12-slim",
        instance="it-test",
        network="egress",
        allow_shared_kernel=True,
    )
    try:
        engine.pull_image("python:3.12-slim")
        results = launcher.diagnose(server_url=f"http://host.docker.internal:{port}")
    finally:
        listener.close()
        engine.remove_network("zof-neutral-gw-it-test")  # the test instance's shared network
    failed = [message for ok, message in results if not ok]
    assert not failed, results
    messages = " ".join(message for _, message in results)
    assert "cloud metadata" in messages
    assert "private and host addresses" in messages
    engine.close()


# A stand-in host image: the real host's user and state dir, and a `zof-neutral`
# that prints the names (never the values) of its env, then idles.
_FAKE_HOST_DOCKERFILE = """\
FROM python:3.12-slim
RUN useradd -l -u 1000660000 -m -d /sandbox sandbox \\
 && mkdir -p /var/lib/zof-neutral && chown 1000660000:1000660000 /var/lib/zof-neutral \\
 && printf '#!/bin/sh\\nenv | cut -d= -f1 | sed "s/^/ENV /"\\n' > /usr/local/bin/zof-neutral \\
 && printf 'echo host-started\\nexec sleep 600\\n' >> /usr/local/bin/zof-neutral \\
 && chmod +x /usr/local/bin/zof-neutral
"""
_FAKE_HOST_IMAGE = "zof-neutral-it-fakehost:test"


def test_real_sandbox_gets_no_credentials_and_ends_at_its_lifetime(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess

    from zof_neutral.onboarding.sandboxes import docker as docker_sbx

    if shutil.which("docker") is None:
        pytest.skip("needs the docker CLI to build the stand-in host image")
    (tmp_path / "Dockerfile").write_text(_FAKE_HOST_DOCKERFILE)
    subprocess.run(
        ["docker", "build", "-q", "-t", _FAKE_HOST_IMAGE, str(tmp_path)],
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(docker_sbx, "_running_in_container", lambda: False)
    monkeypatch.setenv("OPENAI_API_KEY", "server-side-model-key")
    monkeypatch.setenv("GIT_TOKEN", "server-side-git-token")
    engine = HttpDockerEngine()
    launcher = DockerSandboxLauncher(
        engine=engine,
        image=_FAKE_HOST_IMAGE,
        instance="it-test",
        allow_shared_kernel=True,
        max_lifetime_s=8,
    )
    sandbox_id = launcher.provision("it-life")
    try:
        launcher.start_host(
            sandbox_id,
            token="it-launch-token",
            host_id="host_it",
            host_name="it",
            server_url="http://host.docker.internal:18000",
        )
        details = engine.inspect_container(sandbox_id) or {}
        host = details["HostConfig"]
        assert host["ReadonlyRootfs"] is True
        assert host["CapDrop"] == ["ALL"]
        assert "no-new-privileges:true" in host["SecurityOpt"]
        assert host["PidsLimit"] > 0 and host["Memory"] > 0 and host["NanoCpus"] > 0
        assert not host.get("Binds")
        assert all(m["Type"] == "volume" for m in details["Mounts"])
        assert details["Config"]["User"] == "1000660000:1000660000"
        assert launcher.is_running(sandbox_id) is True

        logs = ""
        for _ in range(60):
            logs = engine.container_logs(sandbox_id, 200)
            if "host-started" in logs:
                break
            time.sleep(0.5)
        names = {line.split()[1] for line in logs.splitlines() if line.startswith("ENV ")}
        assert "ZOF_NEUTRAL_HOST_ID" in names
        assert not names & {"OPENAI_API_KEY", "GIT_TOKEN"}
        assert "server-side" not in logs

        for _ in range(80):
            if launcher.is_running(sandbox_id) is False:
                break
            time.sleep(0.5)
        assert launcher.is_running(sandbox_id) is False
        assert sandbox_id in launcher.sweep_orphans(now=time.time() + 3_600)
        assert engine.inspect_container(sandbox_id) is None
        assert engine.inspect_container(f"{sandbox_id}-gw") is None
        assert engine.inspect_network(f"{sandbox_id}-net") is None
    finally:
        launcher.terminate(sandbox_id)
        engine.remove_network("zof-neutral-gw-it-test")
        engine.close()
        subprocess.run(["docker", "rmi", "-f", _FAKE_HOST_IMAGE], capture_output=True)
